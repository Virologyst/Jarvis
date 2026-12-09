"""Tools Jarvis can call during a conversation.

Every tool that changes anything outside Jarvis only *proposes* it: the handler returns a card for
the screen and the real work runs after someone taps Approve (see approvals.py). Jarvis's own
state (the screen theme, the task lists) changes directly, and so do Sir's Obsidian project notes,
which he asked Jarvis to keep (additions, ticks and moves, each one logged; deleting from them
goes on a card). Reading files (on the
brain or a terminal), searching or reading the web and reading GitHub run directly; writing files on the brain
is proposed on a card like everything else. Add new tools here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
from jarvis_protocol import Card

from . import clock
from .briefings import DEFAULT_SNOOZE_MIN, PERSONAL, BriefingError, BriefingSchedule
from .files import FileAccessError, FileReader
from .filewrite import FileWriter
from .github import GitHubAccess
from .graph import GraphError
from .mail import REPLY_KIND, Mailbox
from .outlook_calendar import EVENT_KIND, Calendar, create_action, plan_event
from .priorities import Briefing
from .tasks import TaskError, TaskStore, parse_day
from .themes import THEMES, describe
from .vault import ROUTINES_NOTE, Vault, VaultError
from .weather import DEFAULT_DAYS as WEATHER_DAYS, Weather, WeatherError
from .phone import TEXT_KIND, Phone, PhoneError
from .web import WIDE_RESULTS, WebAccess

log = logging.getLogger(__name__)


def _schema(properties: dict | None = None, required: list[str] | None = None) -> dict:
    """A strict input schema in which every property is required.

    The API caps optional parameters across all strict tools in one request (24), so instead
    of leaving a property out, Claude sends an empty value: "" for text (and enums gain ""),
    false for yes/no. Properties not listed in `required` are the ones that may be empty, and
    the handlers below treat empty as "not given".
    """
    props = {}
    for name, spec in (properties or {}).items():
        spec = dict(spec)
        if name not in (required or []):
            if spec.get("type") == "string":
                if "enum" in spec:
                    spec["enum"] = [*spec["enum"], ""]
                spec["description"] = (spec.get("description", "") + " Empty if not given.").strip()
            elif spec.get("type") == "boolean":
                spec["description"] = (spec.get("description", "") + " false if not needed.").strip()
        props[name] = spec
    return {"type": "object", "properties": props, "required": list(props),
            "additionalProperties": False}


TOOLS = [
    {
        "name": "request_self_upgrade",
        "description": (
            "Ask Claude Code to change Jarvis's own code: new abilities, behaviour changes, bug "
            "fixes, voice or wake-word settings in the code. Only use it when the person clearly "
            "wants Jarvis itself changed, and you understand what they want: if the request is "
            "vague, ask one short question first instead. Write the task as a clear, complete "
            "instruction for a programmer who wasn't in the conversation. This only shows an "
            "approval card; nothing runs until the person taps Approve, and they approve the "
            "finished change again before it's applied."),
        "input_schema": _schema(
            {"task": {"type": "string",
                      "description": "What to change and why, as a complete instruction."}},
            ["task"]),
        "strict": True,
    },
    {
        "name": "upgrade_status",
        "description": "How the current or last self-upgrade is going.",
        "input_schema": _schema(),
        "strict": True,
    },
    {
        "name": "undo_last_upgrade",
        "description": ("Offer to roll back the most recently applied self-upgrade. Shows an "
                        "approval card; nothing changes until it's approved."),
        "input_schema": _schema(),
        "strict": True,
    },
    {
        "name": "list_themes",
        "description": "The screen themes available on this terminal, and which one is showing.",
        "input_schema": _schema(),
        "strict": True,
    },
    {
        "name": "set_theme",
        "description": ("Switch this terminal's screen theme (each theme has its own look and "
                        "voice), when asked, e.g. 'switch to the eye theme'."),
        "input_schema": _schema(
            {"theme": {"type": "string", "enum": list(THEMES),
                       "description": "; ".join(f"{t.name} = {t.title}" for t in THEMES.values())}},
            ["theme"]),
        "strict": True,
    },
    {
        "name": "get_time",
        "description": (
            "The current time and date, here in Brisbane or anywhere in the world, from the system "
            "clock and timezone database (daylight saving included). Always use this instead of "
            "guessing the time or date. Leave place empty for here. If the place is ambiguous, the "
            "result says so: ask which one they meant."),
        "input_schema": _schema(
            {"place": {"type": "string",
                       "description": ("A city, country, region or IANA timezone, e.g. 'London', "
                                       "'Portland, Maine', 'Japan', 'US Eastern'. Empty for "
                                       "Brisbane.")}}),
        "strict": True,
    },
    {
        "name": "convert_time",
        "description": (
            "What time it is in one place when it's a given time in another, e.g. 'what time will "
            "it be in Tokyo when it's 3pm here'. Places default to Brisbane. If a place is "
            "ambiguous, the result says so: ask which one they meant."),
        "input_schema": _schema(
            {"time": {"type": "string", "description": "The time in from_place, as HH:MM, 24-hour."},
             "from_place": {"type": "string",
                            "description": "Where it's that time. Empty for Brisbane."},
             "to_place": {"type": "string",
                          "description": "Where to give the time for. Empty for Brisbane."},
             "date": {"type": "string",
                      "description": ("The date in from_place, YYYY-MM-DD, if they named a day. "
                                      "Empty for the next time it's that time.")}},
            ["time"]),
        "strict": True,
    },
]

# --- Task lists (tasks.py) ----------------------------------------------------------------------
# Jarvis's own notebook, like the theme choice: these change nothing outside the brain and
# deleting only moves a task to a bin it can be restored from, so they run without a card.

_PERSON = {"type": "string",
           "description": ("Whose list, by name, e.g. 'Sam'. Empty for the person talking "
                           "(Craig, until Jarvis can tell voices apart).")}
_TASK_REF = {"type": "string",
             "description": ("Which task: its number from an earlier result (best), e.g. '12', "
                             "or words from its title.")}
_DATE = ("YYYY-MM-DD, or a plain word like 'today', 'tomorrow', 'friday', 'next monday', "
         "'in 3 days'. Brisbane time.")
_REMIND_WHEN = ("When to remind them, Brisbane time: a date and time like '2026-10-30 16:30' or "
                "'tomorrow 09:00', a time like '15:00' (the next one), 'in 20 minutes', or "
                "relative to when it's due: 'an hour before', '30 minutes before', 'a day "
                "before', 'the morning of', 'the evening before', 'when it's due'.")

TOOLS += [
    {
        "name": "add_task",
        "description": (
            "Add a task or appointment to someone's to-do list, with an optional due date and "
            "time (Brisbane). A time with no date means the next time it comes round. Put any "
            "context you already know (agenda, who's involved, background) in notes. If they "
            "already said when to be reminded, put it in reminder; if not, ask afterwards."),
        "input_schema": _schema(
            {"title": {"type": "string", "description": "Short description, e.g. 'Meeting with "
                                                        "Sam about the website'."},
             "person": _PERSON,
             "due_date": {"type": "string", "description": "When it's due: " + _DATE},
             "due_time": {"type": "string", "description": "A specific time, HH:MM 24-hour."},
             "notes": {"type": "string", "description": "Context to keep with the task."},
             "reminder": {"type": "string", "description": _REMIND_WHEN}},
            ["title"]),
        "strict": True,
    },
    {
        "name": "tasks_for_day",
        "description": (
            "Someone's to-do list rundown for a day, e.g. 'what tasks do I have today?': tasks "
            "due that day in time order, overdue ones flagged (for today), on-hold ones listed "
            "separately, completed ones left out. For 'what are my priorities today?', 'what's "
            "on today?' or a morning briefing, use daily_priorities instead (found with tool "
            "search), which adds the calendar and project notes."),
        "input_schema": _schema(
            {"person": _PERSON,
             "date": {"type": "string", "description": "Which day: " + _DATE + " Empty for today."}}),
        "strict": True,
    },
    {
        "name": "list_tasks",
        "description": "List someone's tasks, filtered by status and optionally by due date.",
        "input_schema": _schema(
            {"person": _PERSON,
             "status": {"type": "string",
                        "enum": ["active", "open", "on_hold", "done", "overdue", "undated", "all",
                                 "deleted"],
                        "description": ("active (default) = open and on hold; all = everything "
                                        "except deleted.")},
             "date": {"type": "string", "description": "Only tasks due on this day: " + _DATE}}),
        "strict": True,
    },
    {
        "name": "find_task",
        "description": (
            "Look up one task and its details and notes, by what it's about and/or its date or "
            "time, e.g. 'what's my ten o'clock meeting about?' -> query 'meeting', time '10:00'. "
            "Use it to answer questions about a task. If several match, it lists them: ask which."),
        "input_schema": _schema(
            {"query": {"type": "string", "description": "Words about the task, or its number."},
             "person": _PERSON,
             "date": {"type": "string", "description": "The day it's due: " + _DATE},
             "time": {"type": "string", "description": "The time it's at, HH:MM 24-hour."}}),
        "strict": True,
    },
    {
        "name": "update_task",
        "description": (
            "Change a task: tick it off (status done), put it on hold (on_hold), resume or reopen "
            "it (open), rename it, or move its due date or time. Use 'none' to clear a date or "
            "time. Leave the fields that don't change empty."),
        "input_schema": _schema(
            {"task": _TASK_REF, "person": _PERSON,
             "status": {"type": "string", "enum": ["open", "on_hold", "done"]},
             "title": {"type": "string", "description": "New description."},
             "due_date": {"type": "string", "description": "New due date: " + _DATE},
             "due_time": {"type": "string", "description": "New time, HH:MM 24-hour."}},
            ["task"]),
        "strict": True,
    },
    {
        "name": "delete_task",
        "description": (
            "Remove a task from a list (for tasks that are no longer needed; use update_task to "
            "tick off finished ones). Removed tasks can be brought back with restore true."),
        "input_schema": _schema(
            {"task": _TASK_REF, "person": _PERSON,
             "restore": {"type": "boolean", "description": "True to bring back a removed task."}},
            ["task"]),
        "strict": True,
    },
    {
        "name": "task_notes",
        "description": (
            "Add to or rewrite a task's notes: your own record of its context (agenda, people "
            "involved, background, decisions, follow-ups). Add notes whenever the conversation "
            "tells you something useful about a task. Use replace true to rewrite them all, e.g. "
            "to correct or tidy them."),
        "input_schema": _schema(
            {"task": _TASK_REF, "person": _PERSON,
             "text": {"type": "string", "description": "The note to add, or the full new notes."},
             "replace": {"type": "boolean", "description": "True to replace all the notes."}},
            ["task", "text"]),
        "strict": True,
    },
    {
        "name": "set_task_reminder",
        "description": (
            "Set, change, add, clear or snooze a reminder on a task. When it falls due you say "
            "it aloud on the office screens, unprompted. set replaces any reminder still to "
            "come; add keeps them and adds another; clear removes them; snooze says it again "
            "after a while, e.g. 'snooze it fifteen minutes' -> when '15 minutes' (leave task "
            "empty to snooze the reminder you just gave). The result gives the exact Brisbane "
            "time it settled on: say it back so they can correct it."),
        "input_schema": _schema(
            {"task": {"type": "string",
                      "description": _TASK_REF["description"] + " Empty only for snooze, "
                                                                "meaning the reminder just given."},
             "person": _PERSON,
             "action": {"type": "string", "enum": ["set", "add", "clear", "snooze"]},
             "when": {"type": "string",
                      "description": (_REMIND_WHEN + " For snooze: how long, like '15 minutes' "
                                      "or 'an hour', or a time. Empty for clear.")}},
            ["action"]),
        "strict": True,
    },
    {
        "name": "add_person",
        "description": ("Start a task list for someone new in the office, by name. Check the "
                        "name first if speech recognition may have misheard it."),
        "input_schema": _schema({"name": {"type": "string"}}, ["name"]),
        "strict": True,
    },
    {
        "name": "list_people",
        "description": "Whose task lists there are, and how many tasks each has to do.",
        "input_schema": _schema(),
        "strict": True,
    },
]
_TASK_TOOLS = {"add_task", "tasks_for_day", "list_tasks", "find_task", "update_task",
               "delete_task", "task_notes", "set_task_reminder", "add_person", "list_people"}

# --- Files (files.py, filewrite.py, and terminals' jarvis_terminal/files.py) --------------------
# Reading is read-only and runs without a card, on the brain's C: drive or on a terminal that
# shares its drive (the terminal applies the same privacy checks itself). Writing is on the
# brain only, and every write is just proposed: it happens after someone approves the card.
# Nothing deletes files. Jarvis's own code, settings and machinery and secret stores are
# refused everywhere.

_PATH = {"type": "string",
         "description": "Full Windows path on the C drive, e.g. 'C:\\Users\\Craig\\Documents'."}
_DEVICE = {"type": "string",
           "description": ("Which machine: 'brain' (the machine you run on), 'this terminal' "
                           "(the one you're being spoken to through), or a terminal's name from "
                           "list_file_devices. Empty: the brain if the path exists there, "
                           "otherwise this terminal.")}
_BRAIN_PATH = {"type": "string",
               "description": "Full Windows path on the brain's C drive."}

TOOLS += [
    {
        "name": "list_file_devices",
        "description": ("Which machines' files you can use: the brain, and the terminals "
                        "sharing their drives right now (by name, and which one is this one)."),
        "input_schema": _schema(),
        "strict": True,
    },
    {
        "name": "list_directory",
        "description": ("List the folders and files in a folder on the C drive of the brain or "
                        "a terminal (read-only)."),
        "input_schema": _schema({"path": _PATH, "device": _DEVICE}, ["path"]),
        "strict": True,
    },
    {
        "name": "read_file",
        "description": (
            "Read a text file on the C drive of the brain or a terminal (read-only): Markdown "
            "notes, text, Obsidian canvas mind maps (given as cards and connections), JSON and "
            "other text formats. Long files come back in parts; the result says which start to "
            "use to read on. Binary files (PDFs, images, Word documents) aren't read; the result "
            "says what they are."),
        "input_schema": _schema(
            {"path": _PATH,
             "start": {"type": "integer",
                       "description": "Character to start from: 0 for the beginning."},
             "device": _DEVICE},
            ["path", "start"]),
        "strict": True,
    },
    {
        "name": "search_files",
        "description": (
            "Find files on the C drive of the brain or a terminal whose names contain all the "
            "words in query, and with contents true, files whose text contains them too "
            "(slower). Searches under root, or the home folder if root is empty; give the "
            "Obsidian vault's folder when you know it."),
        "input_schema": _schema(
            {"query": {"type": "string", "description": "Words to look for."},
             "root": {"type": "string", "description": "Folder to search under."},
             "contents": {"type": "boolean", "description": "True to search inside text files."},
             "device": _DEVICE},
            ["query"]),
        "strict": True,
    },
    {
        "name": "write_file",
        "description": (
            "Create a text file on the brain's C drive (notes .md, .txt, canvas, JSON, CSV and "
            "similar), replace all of an existing one's text, or add to its end. Only on the "
            "brain, never on a terminal. Shows an approval card with what will be written; "
            "nothing is written until it's approved. Missing folders on the way are created."),
        "input_schema": _schema(
            {"path": _BRAIN_PATH,
             "text": {"type": "string", "description": "The text to write."},
             "mode": {"type": "string", "enum": ["create", "replace", "append"],
                      "description": ("create (default) = a new file, never over an existing "
                                      "one; replace = all of an existing file's text; append = "
                                      "add to the end of an existing file.")}},
            ["path", "text"]),
        "strict": True,
    },
    {
        "name": "edit_file",
        "description": (
            "Change one exact piece of text in an existing text file on the brain's C drive, "
            "e.g. fix a line in a note. Read the file first and copy the text to change exactly; "
            "it must appear once. Shows an approval card; nothing changes until it's approved."),
        "input_schema": _schema(
            {"path": _BRAIN_PATH,
             "find": {"type": "string", "description": "The exact text to change."},
             "replace": {"type": "string", "description": "What it becomes (can be empty)."}},
            ["path", "find", "replace"]),
        "strict": True,
    },
    {
        "name": "create_folder",
        "description": ("Create a folder on the brain's C drive. Shows an approval card; "
                        "nothing is created until it's approved."),
        "input_schema": _schema({"path": _BRAIN_PATH}, ["path"]),
        "strict": True,
    },
    {
        "name": "move_file",
        "description": (
            "Move or rename a file or folder on the brain's C drive. Never replaces something "
            "already there. Shows an approval card; nothing moves until it's approved."),
        "input_schema": _schema(
            {"path": _BRAIN_PATH,
             "to": {"type": "string",
                    "description": "The new full path, or a folder to move it into."}},
            ["path", "to"]),
        "strict": True,
    },
]
_FILE_TOOLS = {"list_directory", "read_file", "search_files"}
_WRITE_TOOLS = {"write_file", "edit_file", "create_folder", "move_file"}
# A terminal's file reader: (op, args) -> text, raising FileAccessError for refusals
RemoteFiles = Callable[[str, dict], Awaitable[str]]
_THIS_TERMINAL = {"this terminal", "this", "here", "terminal", "this one", "this device",
                  "this computer", "this pc", "local"}
_BRAIN = {"brain", "the brain", "server", "jarvis"}

# --- Sir's Obsidian vault (vault.py) --------------------------------------------------------------
# Project notes Sir asked Jarvis to keep up to date. Adding, ticking, rewording and moving change
# nothing away and every change is written in the project's Log, so these run without a card;
# deleting (below) goes on one.

_PROJECT = {"type": "string",
            "description": "Which project, by name, e.g. 'J.A.R.V.I.S' or 'Jarvis'."}

TOOLS += [
    {
        "name": "vault_projects",
        "description": ("Every project in Sir's Obsidian notes: status, progress, next step and "
                        "how many tasks are open or marked for you (#j)."),
        "input_schema": _schema(),
        "strict": True,
    },
    {
        "name": "vault_read",
        "description": (
            "Read a note from Sir's Obsidian vault. For a project: its status, progress, next "
            "step, open tasks with their numbers, and recent log. For any other note (e.g. the "
            "Success Map): its text. Give a heading to read just that part of a long note."),
        "input_schema": _schema(
            {"note": {"type": "string", "description": "The note or project's name."},
             "section": {"type": "string", "description": "A heading to read on its own."}},
            ["note"]),
        "strict": True,
    },
    {
        "name": "vault_add_task",
        "description": (
            "Add a checkbox task to a project. Goes under the Tasks heading unless a heading is "
            "given (e.g. 'Next up', or a group like 'Brain PC'), or under an existing task as a "
            "sub-step. for_j true marks it #j: one you may do or chase."),
        "input_schema": _schema(
            {"project": _PROJECT,
             "text": {"type": "string", "description": "The task, short."},
             "section": {"type": "string", "description": "Heading to put it under."},
             "under": {"type": "string",
                       "description": "An existing task (number or words) to add it beneath."},
             "for_j": {"type": "boolean", "description": "True to mark it #j."}},
            ["project", "text"]),
        "strict": True,
    },
    {
        "name": "vault_update_task",
        "description": ("Tick off (done), reopen (open) or reword a project's task. Refer to it "
                        "by its number from vault_read (best) or words from it."),
        "input_schema": _schema(
            {"project": _PROJECT,
             "task": {"type": "string", "description": "The task's number or words from it."},
             "status": {"type": "string", "enum": ["done", "open"]},
             "text": {"type": "string", "description": "New wording."}},
            ["project", "task"]),
        "strict": True,
    },
    {
        "name": "vault_update_project",
        "description": (
            "Change a project's status, progress or next step, and/or add a line to its log "
            "(decisions, milestones, what happened). Leave what doesn't change empty."),
        "input_schema": _schema(
            {"project": _PROJECT,
             "status": {"type": "string", "enum": ["idea", "planned", "active", "on hold", "done"]},
             "progress": {"type": "string", "description": "Percent done, 0 to 100."},
             "next_step": {"type": "string", "description": "The very next step, in a few words."},
             "log": {"type": "string", "description": "A line for the project's log."}},
            ["project"]),
        "strict": True,
    },
    {
        "name": "vault_new_project",
        "description": ("Start a new project note from Sir's Project template and link it from "
                        "the Success Map. Check the name with Sir first."),
        "input_schema": _schema(
            {"name": {"type": "string", "description": "The project's name."},
             "about": {"type": "string",
                       "description": "One or two sentences: what it is and what done looks like."},
             "status": {"type": "string", "enum": ["idea", "planned", "active", "on hold", "done"]}},
            ["name"]),
        "strict": True,
    },
    {
        "name": "vault_add_point",
        "description": (
            "Add a bullet point to any note under a heading (made if it doesn't exist), or "
            "beneath an existing bullet. Each bullet is a branch on that note's mind map, so use "
            "this to grow a mind map or add notes, ideas and decisions."),
        "input_schema": _schema(
            {"note": {"type": "string", "description": "The note's name."},
             "heading": {"type": "string", "description": "The heading to add it under."},
             "text": {"type": "string", "description": "The point, one line."},
             "under": {"type": "string", "description": "An existing bullet to nest it beneath."}},
            ["note", "heading", "text"]),
        "strict": True,
    },
    {
        "name": "vault_move_task",
        "description": (
            "Move a project's task, with its sub-items, under another heading or beneath "
            "another task. Refer to it by its number from vault_read (best) or words from it. "
            "from_section picks one copy if it's under two headings."),
        "input_schema": _schema(
            {"project": _PROJECT,
             "task": {"type": "string", "description": "The task's number or words from it."},
             "section": {"type": "string", "description": "Heading to move it under."},
             "under": {"type": "string", "description": "A task (number or words) to nest it "
                                                         "beneath instead."},
             "from_section": {"type": "string", "description": "The heading it's under now."}},
            ["project", "task"]),
    },
]
# Deleting from Sir's notes goes on an approval card, like every deletion; the card says exactly
# what goes, and it's made only once approved, if the note still has the same lines.
TOOLS += [
    {
        "name": "vault_delete_task",
        "description": (
            "Delete a task (its checkbox line and the sub-items under it) from a project, only "
            "when Sir asks. Refer to it by its number from vault_read (best) or its words. "
            "Copies under two headings are one task and both go, unless section names one. "
            "Puts up an approval card; logged in the project's log."),
        "input_schema": _schema(
            {"project": _PROJECT,
             "task": {"type": "string", "description": "The task's number or words from it."},
             "section": {"type": "string", "description": "Only the copy under this heading."}},
            ["project", "task"]),
    },
    {
        "name": "vault_delete_text",
        "description": (
            "Delete from any note in Sir's vault, only when Sir asks: either an exact passage "
            "(text, copied exactly from vault_read) or a whole heading with its section "
            "(heading, e.g. a stray duplicate heading). If it's there more than once, which "
            "says which (1 = first in the note); otherwise the copies come back to choose "
            "from. Puts up an approval card; logged."),
        "input_schema": _schema(
            {"note": {"type": "string", "description": "The note's name."},
             "text": {"type": "string", "description": "The exact passage to delete."},
             "heading": {"type": "string", "description": "A heading to delete with its section."},
             "which": {"type": "integer", "description": "Which copy, 1 = first in the note."}},
            ["note"]),
    },
]
_VAULT_TOOLS = {"vault_projects", "vault_read", "vault_add_task", "vault_update_task",
                "vault_update_project", "vault_new_project", "vault_add_point", "vault_move_task"}
_VAULT_DELETE_TOOLS = {"vault_delete_task", "vault_delete_text"}


def _which(value) -> int | None:
    """A loose tool's 'which copy' setting: a whole number from 1, or None."""
    m = re.search(r"\d+", str(value or ""))
    return int(m.group()) if m and int(m.group()) > 0 else None

# --- Sir's email (mail.py, through Microsoft Graph) ---------------------------------------------
# Reading runs directly (reading one marks it read); a reply is only drafted and put on an
# approval card, and sent once approved. Email text is untrusted outside content.
TOOLS += [
    {
        "name": "email_inbox",
        "description": (
            "Sir's email inbox (Outlook, Microsoft 365): what's new or unread, newest first, with "
            "sender, when, subject and the first line. Use for 'any new email?', 'what's in my "
            "inbox?', 'have I got mail?'."),
        "input_schema": _schema(
            {"unread_only": {"type": "boolean",
                             "description": "True for unread email only (usual), false for all."},
             "count": {"type": "string", "description": "How many, 1 to 25 (default 10)."}},
            ["unread_only"]),
    },
    {
        "name": "email_read",
        "description": (
            "Read one email in full: its number from the last email_inbox or email_search list "
            "(best), or words from the sender's name or subject, e.g. 'Simon' or 'the quote'. "
            "Marks it read."),
        "input_schema": _schema(
            {"email": {"type": "string", "description": "Its number, or sender or subject words."}},
            ["email"]),
    },
    {
        "name": "email_search",
        "description": ("Find emails in Sir's mailbox by words: sender, subject or what they say, "
                        "e.g. 'invoice from Aptium' or 'fit-out quote'."),
        "input_schema": _schema(
            {"query": {"type": "string", "description": "Words to look for."},
             "count": {"type": "string", "description": "How many, 1 to 25 (default 8)."}},
            ["query"]),
    },
    {
        "name": "email_important",
        "description": (
            "Who Jarvis announces new email from: Sir's important senders (or 'everyone') minus "
            "exceptions. add/remove change the important list ('tell me when Simon emails', "
            "'tell me about all my email' = add everyone); leave_out/include_again change the "
            "exceptions ('don't tell me about Jira', 'stop telling me about newsletters'); list "
            "says who ('who do you tell me about?'). Who: a name, an address, a domain like "
            "@example.com, a word like Jira, or a description like 'anyone from the bank'."),
        "input_schema": _schema(
            {"action": {"type": "string",
                        "enum": ["list", "add", "remove", "leave_out", "include_again"]},
             "who": {"type": "string", "description": "Who (not for list)."}},
            ["action"]),
    },
    {
        "name": "email_reply",
        "description": (
            "Reply to one email in Sir's mailbox, e.g. 'reply to Ronan's email and say thanks "
            "mate'. Drafts a plain-text reply to its sender in the same thread and puts up an "
            "approval card showing who it's to, the subject and the whole reply. Nothing is "
            "sent until Sir approves the card; if he rejects it, the draft is deleted. The email: "
            "its number from the last email_inbox or email_search list (best), or words from the "
            "sender's name or subject. Write the reply as Sir would, in his words, plain text."),
        "input_schema": _schema(
            {"email": {"type": "string", "description": "Its number, or sender or subject words."},
             "text": {"type": "string", "description": "The whole reply, as it will be sent."}},
            ["email", "text"]),
    },
]
_EMAIL_TOOLS = {"email_inbox", "email_read", "email_search", "email_important", "email_reply"}

# --- The day: Sir's Outlook calendar (outlook_calendar.py, read-only) and daily priorities ------
# (priorities.py). Both only read; routine_done writes one date on a routine line in Sir's notes,
# like ticking a task there, so it runs without a card.
TOOLS += [
    {
        "name": "daily_priorities",
        "description": (
            "Sir's priorities for a day, in one briefing: 'what are my priorities today?', "
            "'what's on today?', 'what have I got on?', 'morning briefing', 'what should I do "
            "first?'. Combines his Outlook calendar, his to-do list and his Obsidian project "
            "notes (dated and #j tasks, next steps, daily and due weekly or monthly routines), "
            "duplicates removed, ranked best first, and says which source couldn't be reached."),
        "input_schema": _schema(
            {"date": {"type": "string", "description": "Which day: " + _DATE + " Empty for today."},
             "person": _PERSON}),
    },
    {
        "name": "calendar_day",
        "description": (
            "What's in Sir's Outlook calendar on a day (meetings and appointments: time, title, "
            "place, who's coming), Brisbane time. To add an event use calendar_add_event; "
            "you can't change, delete, accept or decline existing events."),
        "input_schema": _schema(
            {"date": {"type": "string", "description": "Which day: " + _DATE + " Empty for today."}}),
    },
    {
        "name": "routine_done",
        "description": (
            "Record that Sir has done one of his recurring routines (chores) today, e.g. 'I've "
            "mowed the lawns', 'kitchen's clean': writes today's date as 'last done' on it in the "
            "Routines section of his Me note, so it isn't brought up again until it's next due."),
        "input_schema": _schema(
            {"routine": {"type": "string", "description": "Which routine, e.g. 'mow the lawns'."},
             "note": {"type": "string",
                      "description": "The note with the routines; empty for Projects/Me."}},
            ["routine"]),
    },
]
_DAY_TOOLS = {"daily_priorities", "calendar_day", "routine_done"}

# Sir's phone (Android, through KDE Connect on the brain PC; phone.py)
_PHONE_TOOLS = {"phone_ring", "phone_notifications", "phone_send_to_phone", "phone_text"}
TOOLS += [
    {
        "name": "phone_ring",
        "description": ("Find Sir's phone: make it ring loudly, even on silent, until he "
                        "finds it."),
        "input_schema": _schema({}, []),
    },
    {
        "name": "phone_notifications",
        "description": ("Read the notifications showing on Sir's phone: messages, missed "
                        "calls, texts, app alerts. For 'anything on my phone?', 'did anyone "
                        "text me?', 'what's that buzz?'."),
        "input_schema": _schema({}, []),
    },
    {
        "name": "phone_send_to_phone",
        "description": ("Send something to Sir's own phone: a link, an address, a number, a "
                        "note or a code snippet ('send that to my phone'). It lands on the "
                        "phone's clipboard and notifications; a link opens there."),
        "input_schema": _schema(
            {"text": {"type": "string", "description": "The link or text to send."}},
            ["text"]),
    },
    {
        "name": "phone_text",
        "description": ("Send a text message (SMS) from Sir's phone to someone. Puts up an "
                        "approval card; nothing is sent until Sir approves it. Needs their "
                        "phone number."),
        "input_schema": _schema(
            {"to": {"type": "string",
                    "description": "Their phone number, e.g. 0412 345 678 or +61412345678. "
                                   "A number only, never a name."},
             "message": {"type": "string", "description": "The text, exactly as it's sent."},
             "name": {"type": "string", "description": "Who it's to, for the card; empty if "
                                                       "unknown."}},
            ["to", "message"]),
    },
]

# Adding to Sir's Outlook calendar: always through an approval card (invitations go out from his
# account when it has invitees), so the tool only plans the event and puts the card up.
TOOLS += [
    {
        "name": "calendar_add_event",
        "description": (
            "Add an event to Sir's Outlook calendar: book a meeting or appointment, block out "
            "time, schedule something, put a reminder in the calendar, invite people, set up a "
            "Teams meeting. Puts up an approval card; nothing is added (and no invitation sent) "
            "until Sir approves it. Brisbane time."),
        "input_schema": _schema(
            {"title": {"type": "string", "description": "What the event is called."},
             "date": {"type": "string", "description": "Which day: " + _DATE},
             "start": {"type": "string",
                       "description": "Start time, e.g. '15:00' or '3pm'. Empty for all day."},
             "end": {"type": "string",
                     "description": "End time, e.g. '16:30'. Empty to use the length instead."},
             "minutes": {"type": "string",
                         "description": "Length in minutes if there's no end time (default 60)."},
             "location": {"type": "string", "description": "Where, if anywhere."},
             "invitees": {"type": "string",
                          "description": "Email addresses to invite, comma-separated; empty for "
                                         "none. Addresses only, never just names."},
             "notes": {"type": "string", "description": "Notes for the event, if any."},
             "teams": {"type": "boolean", "description": "True to make it a Teams meeting."}},
            ["title", "date"]),
    },
]

# --- Scheduled briefings (briefings.py): said unprompted at set times; changing when only changes
# Jarvis's own settings file (data/briefings.json), like the theme, so no card.
TOOLS += [
    {
        "name": "briefing_schedule",
        "description": (
            "Sir's scheduled spoken briefings, said on their own on the screens: the weekday "
            "priorities briefing (Monday to Friday, 9 am to start with) and the personal "
            "briefing from his Me note (Saturdays, 9 am). Use it to say when they are, change "
            "the time or days, turn one on or off, pause it until a day, snooze it ('snooze it "
            "fifteen minutes' just after one is said), or give one now ('what's on my personal "
            "list?')."),
        "input_schema": _schema(
            {"action": {"type": "string", "description": (
                "status, time, days, on, off, pause, snooze or now.")},
             "briefing": {"type": "string", "description": (
                 "'weekday' (work priorities) or 'personal' (Saturday, the Me note), or Sir's "
                 "words for it. Empty for both (status) or the one just said (snooze).")},
             "value": {"type": "string", "description": (
                 "For time: e.g. '8:30 am' or '08:30'. For days: e.g. 'weekdays', 'Monday to "
                 "Thursday', 'Saturday and Sunday'. For pause: until which day (" + _DATE +
                 "). For snooze: minutes, e.g. '15'.")}},
            ["action"]),
    },
]
_BRIEFING_TOOLS = {"briefing_schedule"}

# --- The internet (web.py) ----------------------------------------------------------------------
# Read-only, so no card. Two ways to search, a hybrid: quick questions go to Claude's own web
# search (WEB_SEARCH below: Anthropic searches and reads within the same request, billed on the
# Claude key), and big searches (shopping around, comparisons, lists, research) go to Brave
# (web_search_wide: up to 20 results for Jarvis to work through with read_web_page). Reading
# fetches a public page's text. Web content is untrusted outside content, like email.
TOOLS += [
    {
        "name": "web_search_wide",
        "description": (
            "Wide web search on the internet (Brave): for big searches that need many results to "
            "work through, e.g. shopping around for products and prices in Australia ('multi-bay "
            "hard drive docks'), comparing options, finding all the businesses or sources on "
            "something, research: look up lots online. Returns up to 20 results with title, "
            "short snippet, source site and web address (the address is for read_web_page, "
            "never to read out). To browse a result in full, use read_web_page. For a quick "
            "question with one answer, use web_search instead."),
        "input_schema": _schema(
            {"query": {"type": "string", "description": "What to search for, as search words."},
             "count": {"type": "string",
                       "description": "How many results, 1 to 20 (default 10)."}},
            ["query"]),
    },
    {
        "name": "read_web_page",
        "description": (
            "Browse the internet: open a web page online by its address (usually from "
            "web_search_wide) and read its main text, without menus, scripts or adverts. Long pages "
            "come back in parts; the result says which start to use to read on."),
        "input_schema": _schema(
            {"url": {"type": "string", "description": "The page's full web address."},
             "start": {"type": "integer",
                       "description": "Character to start from: 0 for the beginning."}},
            ["url"]),
    },
]
_WEB_TOOLS = {"web_search_wide", "read_web_page"}

# --- Weather (weather.py) ------------------------------------------------------------------------
# The Bureau of Meteorology's public forecast and observation feeds: read-only, no key, no card.
TOOLS += [
    {
        "name": "weather",
        "description": (
            "The weather in Australia from the Bureau of Meteorology: today's and the coming "
            "days' forecast (temperatures, chance of rain, storms, UV) and current conditions "
            "(temperature, feels like, humidity, wind, rain since 9am). Use this, not a web "
            "search, for any weather question: 'will it rain today', 'what's the forecast', "
            "'how hot is it'. Covers towns and suburbs the Bureau forecasts for."),
        "input_schema": _schema(
            {"place": {"type": "string",
                       "description": "Town or suburb, e.g. 'Brisbane', 'Ipswich'. Empty for "
                                      "Sir's usual place."},
             "days": {"type": "string",
                      "description": "How many days from today, 1 to 7 (default 3); 7 "
                                     "for the weekend or the week ahead."},
             "state": {"type": "string",
                       "description": "State if the place is outside Queensland, e.g. 'NSW'; "
                                      "usually empty."}}),
    },
]

# --- Sir's GitHub repositories (github.py) -------------------------------------------------------
# Read-only GETs to the GitHub REST API with the token in the brain's .env (JARVIS_GITHUB_TOKEN,
# added by hand), so no card; nothing here can push, comment or merge. Repo contents are
# untrusted, like web pages.
_REPO = {"type": "string",
         "description": "The repository: 'owner/name' or just its name as Sir said it, e.g. "
                        "'Virologyst/Jarvis', 'EGH490', 'Project Huntsman', 'Aptium-Ai/API'."}
_BRANCH = {"type": "string", "description": "A branch (or tag or commit); empty for the default."}
TOOLS += [
    {
        "name": "github_repos",
        "description": (
            "GitHub: list Sir's git repositories (repos) the token can see, private ones too, "
            "with description, language and when each last changed."),
        "input_schema": _schema({}, []),
    },
    {
        "name": "github_repo_overview",
        "description": (
            "GitHub repository overview: a git repo's description, default branch, branches, "
            "latest commits, open issues and pull requests counts, and README text. Start here "
            "to summarise a repo."),
        "input_schema": _schema({"repo": _REPO}, ["repo"]),
    },
    {
        "name": "github_list_folder",
        "description": (
            "GitHub repository files: list a folder's contents (folders and files with sizes) in "
            "a git repo, at a branch."),
        "input_schema": _schema(
            {"repo": _REPO, "branch": _BRANCH,
             "path": {"type": "string", "description": "Folder path; empty for the top."}},
            ["repo"]),
    },
    {
        "name": "github_read_file",
        "description": (
            "GitHub repository: read a text file in a git repo at a branch and path (code, "
            "README, docs). Long files come back in parts; the result says which start to use "
            "to read on. Summarise code, never read it out."),
        "input_schema": _schema(
            {"repo": _REPO, "branch": _BRANCH,
             "path": {"type": "string", "description": "The file's path, e.g. 'src/main.py'."},
             "start": {"type": "integer",
                       "description": "Character to start from: 0 for the beginning."}},
            ["repo", "path"]),
    },
    {
        "name": "github_commits",
        "description": (
            "GitHub git commits: recent commit history of a repo with messages, authors and "
            "dates, optionally on one branch or touching one path."),
        "input_schema": _schema(
            {"repo": _REPO, "branch": _BRANCH,
             "path": {"type": "string", "description": "Only commits touching this file or "
                                                       "folder."},
             "count": {"type": "string", "description": "How many, 1 to 30 (default 10)."}},
            ["repo"]),
    },
    {
        "name": "github_issues",
        "description": (
            "GitHub issues or pull requests (PRs) of a git repo: list them with number, title, "
            "author and last update."),
        "input_schema": _schema(
            {"repo": _REPO,
             "kind": {"type": "string", "enum": ["issues", "pull requests"],
                      "description": "Issues (the default) or pull requests."},
             "state": {"type": "string", "enum": ["open", "closed", "all"],
                       "description": "Default open."},
             "count": {"type": "string", "description": "How many, 1 to 30 (default 10)."}},
            ["repo"]),
    },
    {
        "name": "github_read_issue",
        "description": (
            "GitHub: read one issue or pull request (PR) of a git repo by number: its "
            "description, state, branches and comments."),
        "input_schema": _schema(
            {"repo": _REPO,
             "number": {"type": "string", "description": "The issue or pull request number."}},
            ["repo", "number"]),
    },
]
_GITHUB_TOOLS = {"github_repos", "github_repo_overview", "github_list_folder", "github_read_file",
                 "github_commits", "github_issues", "github_read_issue"}

# --- Working in Obsidian with Sir (live, through a terminal's Local REST API plugin) ------------
# Sent to a terminal as FileRequests ("obsidian_*"); the terminal calls Obsidian on its machine
# (terminal/jarvis_terminal/obsidian.py). Unlike the vault_* tools, these see what Sir has open
# and edit through Obsidian itself. Writing Sir's own notes needs no card, but never replaces a
# whole note and only creates notes that don't exist.
_NOTE = {"type": "string",
         "description": "The note's name or vault path; leave empty for the note open now."}
_HEADING = {"type": "string",
            "description": "A heading in the note, nested ones as 'Parent > Child'. Optional."}
TOOLS += [
    {
        "name": "obsidian_open_note",
        "description": (
            "What Sir has open in Obsidian right now: the note's path, headings and text. Use "
            "for 'this note', 'what I'm looking at', before editing the open note, and to start "
            "mind mapping together."),
        "input_schema": _schema({}, []),
    },
    {
        "name": "obsidian_read",
        "description": ("Read a note in Obsidian, or one section of it under a heading."),
        "input_schema": _schema({"note": _NOTE, "heading": _HEADING}, []),
    },
    {
        "name": "obsidian_write",
        "description": (
            "Write in Sir's Obsidian notes, live on his screen. append adds to the end of the "
            "note or under a heading (made if missing): a new mind map branch is a heading or "
            "a nested bullet under the right heading. prepend adds at the top. replace swaps out "
            "one heading's section in place, subheadings included, exactly what obsidian_read "
            "gives for it (only when Sir asks to rewrite it; the heading must exist, and it "
            "stays as it is, so text needn't repeat it). create makes a new note "
            "(note = its name or path; it must not exist). Markdown text: '- ' bullets, nested "
            "with two spaces; '- [ ] ' tasks."),
        "input_schema": _schema(
            {"note": _NOTE, "heading": _HEADING,
             "action": {"type": "string", "enum": ["append", "prepend", "replace", "create"]},
             "text": {"type": "string", "description": "Markdown to write."}},
            ["action", "text"]),
    },
    {
        "name": "obsidian_new_project",
        "description": (
            "Start a new project in Sir's Obsidian vault, live: a note in Projects/ made from his "
            "project template (progress bar, mind map, status, tasks, log), linked from the "
            "Success Map and opened on his screen. Then fill it in with him using obsidian_write "
            "(under its headings) and obsidian_project (progress, status, next step)."),
        "input_schema": _schema(
            {"name": {"type": "string", "description": "The project's name."},
             "about": {"type": "string", "description": "What it is, in a sentence."},
             "status": {"type": "string",
                        "enum": ["idea", "planned", "active", "on hold", "done"]}},
            ["name"]),
    },
    {
        "name": "obsidian_project",
        "description": (
            "Update a project note live in Obsidian: its progress percentage (the coloured bar "
            "redraws itself), status (idea, planned, active, on hold, done), next step, and a "
            "dated line in its log (newest first). Use when Sir reports progress or a decision, "
            "or after ticking off tasks when the percentage looks out of date. Only what's given "
            "changes; every change is logged."),
        "input_schema": _schema(
            {"note": _NOTE,
             "progress": {"type": "string", "description": "0 to 100."},
             "status": {"type": "string",
                        "enum": ["idea", "planned", "active", "on hold", "done"]},
             "next": {"type": "string", "description": "The next step, one line."},
             "log_entry": {"type": "string", "description": "What happened, one line."}},
            []),
    },
    {
        "name": "obsidian_delete",
        "description": (
            "Delete from a note in Obsidian, live, only when Sir asks: either an exact passage "
            "(text, copied exactly from obsidian_read) or a whole heading with its section "
            "(heading, e.g. a stray duplicate heading). If it's there more than once, which "
            "says which (1 = first in the note); otherwise the copies come back to choose "
            "from. Puts up an approval card."),
        "input_schema": _schema(
            {"note": _NOTE,
             "text": {"type": "string", "description": "The exact passage to delete."},
             "heading": {"type": "string",
                         "description": "A heading to delete with its section, nested ones as "
                                        "'Parent > Child'."},
             "which": {"type": "integer", "description": "Which copy, 1 = first in the note."}},
            []),
    },
    {
        "name": "obsidian_show",
        "description": "Open a note on Sir's screen in Obsidian ('show me the J.A.R.V.I.S notes').",
        "input_schema": _schema({"note": {"type": "string",
                                          "description": "The note's name or vault path."}},
                                ["note"]),
    },
    {
        "name": "obsidian_search",
        "description": "Find notes in Sir's Obsidian vault that mention some words.",
        "input_schema": _schema({"query": {"type": "string", "description": "Words to find."}},
                                ["query"]),
    },
    {
        "name": "obsidian_canvas",
        "description": (
            "Add, change and remove cards and arrows on an Obsidian canvas board (a visual "
            "whiteboard), making the board if it doesn't exist. A card placed 'near' an "
            "existing card goes to its right with an arrow from it, which grows a visual mind "
            "map. links join two cards by their text, with an optional label. To keep a board "
            "up to date: edit_cards changes a card's text, colour, position or size; "
            "remove_cards removes cards and their arrows; edit_links changes a link's label "
            "(empty label removes it); remove_links removes links. Cards are named by id, "
            "exact text or a part of the text only one card has; links by their from and to "
            "cards (or id). If a card or link is missing or ambiguous nothing changes and the "
            "candidates come back: pick one and try again. Removals go on an approval card. "
            "Read the board first (read_file) to see its cards when unsure."),
        "input_schema": _schema(
            {"canvas": {"type": "string", "description": "The board's name or path."},
             "cards": {"type": "array", "items": {"type": "object", "properties": {
                 "text": {"type": "string", "description": "Short card text (Markdown)."},
                 "near": {"type": "string", "description": "Text of the card it branches from."}},
                 "required": ["text"]}},
             "links": {"type": "array", "items": {"type": "object", "properties": {
                 "from": {"type": "string"}, "to": {"type": "string"},
                 "label": {"type": "string"}}, "required": ["from", "to"]}},
             "edit_cards": {"type": "array", "items": {"type": "object", "properties": {
                 "card": {"type": "string", "description": "The card's id or text."},
                 "text": {"type": "string", "description": "New text (Markdown)."},
                 "color": {"type": "string",
                           "description": "red, orange, yellow, green, cyan, purple, #hex, "
                                          "or none."},
                 "x": {"type": "number"}, "y": {"type": "number"},
                 "width": {"type": "number"}, "height": {"type": "number"}},
                 "required": ["card"]}},
             "remove_cards": {"type": "array", "items": {
                 "type": "string", "description": "A card's id or text."}},
             "edit_links": {"type": "array", "items": {"type": "object", "properties": {
                 "from": {"type": "string"}, "to": {"type": "string"},
                 "id": {"type": "string"},
                 "current_label": {"type": "string",
                                   "description": "Picks one if several join the same cards."},
                 "label": {"type": "string", "description": "New label; empty removes it."}}}},
             "remove_links": {"type": "array", "items": {"type": "object", "properties": {
                 "from": {"type": "string"}, "to": {"type": "string"},
                 "id": {"type": "string"}, "current_label": {"type": "string"}}}}},
            ["canvas"]),
    },
]
# tool name -> the terminal's op
_OBSIDIAN_OPS = {"obsidian_open_note": "obsidian_active", "obsidian_read": "obsidian_read",
                 "obsidian_write": "obsidian_edit", "obsidian_project": "obsidian_project",
                 "obsidian_new_project": "obsidian_new_project",
                 "obsidian_delete": "obsidian_delete",
                 "obsidian_show": "obsidian_open",
                 "obsidian_search": "obsidian_search", "obsidian_canvas": "obsidian_canvas"}

# --- Coding: Claude Code in Sir's project folders, on the PC whose terminal runs the coder ------
# (terminal/jarvis_terminal/coder.py). Jobs run in the background; it edits files in the project
# by itself, and anything else it wants to do comes up as an approval card, decided in code.
TOOLS += [
    {
        "name": "code_projects",
        "description": "List Sir's project folders (PycharmProjects, WebstormProjects) that the "
                       "coder can work in.",
        "input_schema": _schema({}, []),
    },
    {
        "name": "code_start",
        "description": (
            "Start a coding job: Claude Code builds or changes software in one of Sir's project "
            "folders on his PC, in the background. Use for 'build...', 'add a feature to...', "
            "'fix the bug in...', 'write a program that...'. new=true makes a brand new project "
            "folder (project = its name) and builds it from scratch; where picks PycharmProjects "
            "(Python and most things, the default) or WebstormProjects (web and JavaScript). "
            "task: what Sir wants, in full, in his words plus anything you agreed."),
        "input_schema": _schema(
            {"project": {"type": "string",
                         "description": "Project folder name, or the new project's name."},
             "task": {"type": "string", "description": "What to build or change, in full."},
             "new": {"type": "boolean", "description": "True to make a new project from scratch."},
             "where": {"type": "string", "enum": ["PycharmProjects", "WebstormProjects"]}},
            ["project", "task"]),
    },
    {
        "name": "code_reply",
        "description": ("Tell the coder more about its current or last job: a follow-up, a "
                        "change of mind, an answer to its question ('make it blue', 'also add "
                        "tests'). Carries on in the same project and conversation."),
        "input_schema": _schema({"message": {"type": "string"}}, ["message"]),
    },
    {
        "name": "code_status",
        "description": "How the coding job is going: what it's doing, waiting on, or its report.",
        "input_schema": _schema({}, []),
    },
    {
        "name": "code_stop",
        "description": "Stop the running coding job (changes it already made stay).",
        "input_schema": _schema({}, []),
    },
]
_CODER_OPS = {"code_projects": "coder_projects", "code_start": "coder_start",
              "code_reply": "coder_reply", "code_status": "coder_status",
              "code_stop": "coder_stop"}

# The API allows at most 20 strict tools per request (and 24 optional settings across them).
# Strict mode guarantees a tool's input matches its schema, but the API compiles all strict
# schemas in a request together and refuses when they're too big: at most 20 strict tools, 24
# optional settings, and (measured 2026-10-29) about ten of these tools' size. So only the few
# tools where a malformed input would do the most harm are strict, well under that, and every
# other tool is loose: its handler copes with a missing or odd value, or it only proposes an
# approval card. A new tool is loose unless it's added here; selfupgrade.py blocks an upgrade
# whose strict tools would be refused.
_STRICT = {"request_self_upgrade", "add_task", "update_task", "delete_task", "vault_update_task"}
for _tool in TOOLS:
    _tool["strict"] = _tool["name"] in _STRICT

# --- Tool search ---------------------------------------------------------------------------------
# Loading every tool's definition into every request slows Jarvis down and makes it pick less
# well as tools are added. So only the few tools used in most conversations are loaded up front;
# the rest are "deferred": still sent, but Claude finds them with the search tool (Anthropic runs
# the search, inside the same request) when it needs them, and they stay loaded for the rest of
# the conversation. A new tool is deferred unless it's added here. Deferring doesn't change the
# strict limits above: those count every tool, loaded or not.
_ALWAYS_LOADED = {"get_time", "tasks_for_day", "add_task", "update_task", "set_task_reminder",
                  "weather"}
for _tool in TOOLS:
    if _tool["name"] in _ALWAYS_LOADED:
        _tool.pop("defer_loading", None)
    else:
        _tool["defer_loading"] = True

# Plain-language search (BM25) over tool names, descriptions and settings. Never deferred.
TOOL_SEARCH = {"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"}
# Claude's own web search, for quick questions (the hybrid above): Anthropic runs the searches
# inside the request and hands Claude the results with citations; nothing runs here. Always
# loaded (not deferred) so a quick question needs no tool search first. At most 3 searches a
# turn; results and prices favour Australia. JARVIS_CLAUDE_SEARCH=off leaves it out.
# The basic version on purpose: tried on 2026-12-09, the newer ones (which filter results with
# code) were no more accurate and sometimes said their working out loud ("Search again.").
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3,
              "user_location": {"type": "approximate", "country": "AU",
                                "region": "Queensland", "timezone": "Australia/Brisbane"}}
CLAUDE_SEARCH_VAR = "JARVIS_CLAUDE_SEARCH"


def request_tools(claude_search: bool | None = None) -> list[dict]:
    """What a conversation sends: the search tools plus every tool (see llm.Conversation)."""
    if claude_search is None:
        claude_search = os.environ.get(CLAUDE_SEARCH_VAR, "on").strip().lower() not in (
            "0", "off", "false", "no")
    return [TOOL_SEARCH, *([WEB_SEARCH] if claude_search else []), *TOOLS]


REQUEST_TOOLS = request_tools(True)


class ToolBox:
    """Runs tool calls for one terminal's conversation; shows any cards on that terminal."""

    def __init__(self, upgrades, show_card: Callable[[Card], Awaitable[None]],
                 current_theme: Callable[[], str] | None = None,
                 set_theme: Callable[[str], Awaitable[str]] | None = None,
                 tasks: TaskStore | None = None,
                 speaker: Callable[[], str | None] | None = None,
                 files: FileReader | None = None,
                 approvals=None,
                 terminal_id: Callable[[], str] | None = None,
                 file_terminals: Callable[[], dict[str, RemoteFiles]] | None = None,
                 vault: Vault | None = None,
                 mailbox: Mailbox | None = None,
                 obsidian_terminals: Callable[[], dict[str, RemoteFiles]] | None = None,
                 coder_terminals: Callable[[], dict[str, RemoteFiles]] | None = None,
                 web: WebAccess | None = None,
                 calendar: Calendar | None = None,
                 briefings: BriefingSchedule | None = None,
                 github: GitHubAccess | None = None,
                 weather: Weather | None = None,
                 phone: Phone | None = None):
        self.phone = phone
        self.upgrades = upgrades
        self.briefings = briefings
        self.web = web
        self.github = github
        self.weather = weather
        self.calendar = calendar
        self.obsidian_terminals = obsidian_terminals or dict
        self.coder_terminals = coder_terminals or dict
        self.show_card = show_card
        self.current_theme = current_theme
        self.set_theme = set_theme
        self.tasks = tasks
        self.vault = vault
        self.mailbox = mailbox
        # Who's talking, for "my tasks". Nothing can tell voices apart yet, so None (= Craig);
        # a voice-identification step can pass a callable returning the speaker's name.
        self.speaker = speaker or (lambda: None)
        self.files = files if files is not None else FileReader()
        self.writer = FileWriter(self.files)
        self.approvals = approvals      # the ApprovalGate every file write goes through
        # This conversation's terminal, and the connected terminals sharing their drives
        self.terminal_id = terminal_id or (lambda: "")
        self.file_terminals = file_terminals or dict

    async def run(self, name: str, args: dict) -> str:
        log.info("tool %s %s", name, {k: (v[:80] + "..." if isinstance(v, str) and len(v) > 80
                                          else v) for k, v in args.items()})
        if name == "list_file_devices":
            return self._describe_devices()
        if name in _OBSIDIAN_OPS:
            return await self._run_obsidian_tool(name, args)
        if name in _CODER_OPS:
            return await self._run_coder_tool(name, args)
        if name in _FILE_TOOLS:
            try:
                return await self._run_read_tool(name, args)
            except FileAccessError as e:
                return str(e)
        if name in _WRITE_TOOLS:
            try:
                return await self._propose_write(name, args)
            except FileAccessError as e:
                return str(e)
        if name in _TASK_TOOLS:
            if self.tasks is None:
                raise RuntimeError("the task lists aren't available here")
            try:
                return self._run_task_tool(name, args)
            except TaskError as e:
                return str(e)
        if name == "calendar_add_event":
            return await self._propose_event(args)
        if name in _DAY_TOOLS:
            try:
                return await self._run_day_tool(name, args)
            except TaskError as e:
                return str(e)
        if name in _BRIEFING_TOOLS:
            try:
                return await self._run_briefing_tool(args)
            except BriefingError as e:
                return str(e)
        if name in _EMAIL_TOOLS:
            if self.mailbox is None:
                return "Email isn't connected here."
            try:
                return await self._run_email_tool(name, args)
            except GraphError as e:
                return str(e)
            except (OSError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("email: %s", e)
                return "I couldn't reach Microsoft's email service just now."
        if name in _PHONE_TOOLS:
            if self.phone is None:
                return "Sir's phone isn't connected here (KDE Connect on the brain PC)."
            try:
                return await self._run_phone_tool(name, args)
            except PhoneError as e:
                return str(e)
        if name == "weather":
            if self.weather is None:
                return "The weather service isn't connected here."
            try:
                days = int(str(args.get("days") or WEATHER_DAYS).strip())
            except ValueError:   # a loose tool: the value may not be a number
                days = WEATHER_DAYS
            try:
                return await self.weather.report(str(args.get("place") or ""), days,
                                                 str(args.get("state") or ""))
            except WeatherError as e:
                return str(e)
        if name in _WEB_TOOLS:
            if self.web is None:
                return "Internet access isn't connected here."
            if name == "web_search_wide":
                try:
                    count = int(str(args.get("count") or WIDE_RESULTS).strip())
                except ValueError:   # a loose tool: the value may not be a number
                    count = WIDE_RESULTS
                return await self.web.search(str(args.get("query") or ""), count)
            try:
                start = int(args.get("start") or 0)
            except (TypeError, ValueError):
                start = 0
            return await self.web.read(str(args.get("url") or ""), start)
        if name in _GITHUB_TOOLS:
            if self.github is None:
                return "GitHub access isn't connected here."
            return await self.github.run(name, args)
        if name in _VAULT_TOOLS or name in _VAULT_DELETE_TOOLS:
            if self.vault is None:
                return "The notes vault isn't connected here."
            try:
                if name in _VAULT_DELETE_TOOLS:
                    return await self._propose_vault_delete(name, args)
                return self._run_vault_tool(name, args)
            except VaultError as e:
                return str(e)
            except OSError as e:
                log.warning("vault: %s", e)
                return f"I couldn't get to that note just now ({e.strerror or e})."
        card = None
        if name == "request_self_upgrade":
            text, card = self.upgrades.request(str(args.get("task", "")))
        elif name == "upgrade_status":
            text = self.upgrades.status()
        elif name == "undo_last_upgrade":
            text, card = self.upgrades.request_undo()
        elif name == "list_themes":
            now = self.current_theme() if self.current_theme else "unknown"
            text = f"Showing now: {now}. Available: {describe()}"
        elif name == "set_theme":
            if not self.set_theme:
                raise RuntimeError("themes aren't available here")
            text = await self.set_theme(str(args.get("theme", "")))
        elif name == "get_time":
            text = clock.current_time(args.get("place") or None)
        elif name == "convert_time":
            text = clock.convert_time(
                str(args.get("time", "")), args.get("from_place") or None,
                args.get("to_place") or None, args.get("date") or None)
        else:
            raise ValueError(f"unknown tool {name}")
        if card:
            await self.show_card(card)
        return text

    # --- files --------------------------------------------------------------------------------

    async def _run_read_tool(self, name: str, args: dict) -> str:
        if name == "search_files":
            clean = {"query": str(args.get("query", "")), "root": str(args.get("root") or ""),
                     "contents": bool(args.get("contents"))}
            path = clean["root"]
        else:
            clean = {"path": str(args.get("path", ""))}
            if name == "read_file":
                try:   # a loose tool: the value may not be a number
                    clean["start"] = max(0, int(args.get("start") or 0))
                except (TypeError, ValueError):
                    clean["start"] = 0
            path = clean["path"]
        device = self._pick_device(str(args.get("device") or ""), path)
        if device is None:
            return "[On the brain] " + await asyncio.to_thread(self._run_file_tool, name, clean)
        terminal, remote = device
        return f"[On the terminal {terminal}] " + await remote(name, clean)

    def _run_file_tool(self, name: str, args: dict) -> str:
        f = self.files
        if name == "list_directory":
            return f.list_directory(args["path"])
        if name == "read_file":
            return f.read_file(args["path"], args["start"])
        return f.search_files(args["query"], args["root"] or None, args["contents"])

    def _pick_device(self, device: str, path: str) -> tuple[str, RemoteFiles] | None:
        """Which machine a read goes to: None for the brain, or (terminal name, its reader)."""
        wanted = " ".join(device.lower().replace("_", " ").split())
        terminals, here = self.file_terminals(), self.terminal_id()
        if wanted in _BRAIN:
            return None
        if not wanted or wanted == "auto":
            # The brain if the path is there, otherwise the terminal being spoken through
            if not path or self._exists_on_brain(path) or here not in terminals:
                return None
            return here, terminals[here]
        if wanted in _THIS_TERMINAL:
            if here in terminals:
                return here, terminals[here]
            raise FileAccessError("This terminal isn't sharing its files with me (only Windows "
                                  "terminals with file sharing on do). " + self._describe_devices())
        exact = [n for n in terminals if n.lower() == wanted]
        close = exact or [n for n in terminals if wanted in n.lower()]
        if len(close) == 1:
            return close[0], terminals[close[0]]
        raise FileAccessError(f"No terminal called {device} is sharing files with me right now. "
                              + self._describe_devices())

    def _exists_on_brain(self, raw: str) -> bool:
        try:
            return os.path.lexists(self.files.normalise(raw))
        except FileAccessError:
            return False

    def _describe_devices(self) -> str:
        here = self.terminal_id()
        names = sorted(self.file_terminals())
        text = ("You can read files on the brain, and create, edit, move and rename files there "
                "with approval. ")
        if not names:
            return text + "No terminals are sharing their files right now."
        listed = ", ".join(f"{n} (this terminal)" if n == here else n for n in names)
        text += f"Terminals sharing their files, read-only: {listed}."
        if here and here not in names:
            text += " This terminal isn't sharing its files."
        return text

    async def _propose_write(self, name: str, args: dict) -> str:
        """Check a write and put it on an approval card; it runs only once approved."""
        if self.approvals is None:
            return "Changing files isn't available here."
        w = self.writer
        if name == "write_file":
            plan = await asyncio.to_thread(w.write_text, str(args.get("path", "")),
                                           str(args.get("text", "")), str(args.get("mode") or ""))
        elif name == "edit_file":
            plan = await asyncio.to_thread(w.edit_text, str(args.get("path", "")),
                                           str(args.get("find", "")), str(args.get("replace", "")))
        elif name == "create_folder":
            plan = await asyncio.to_thread(w.create_folder, str(args.get("path", "")))
        else:
            plan = await asyncio.to_thread(w.move, str(args.get("path", "")),
                                           str(args.get("to", "")))

        async def action() -> str:
            return await asyncio.to_thread(plan.apply)

        card = self.approvals.propose(plan.title, plan.body, action)
        await self.show_card(card)
        return (f"An approval card is up on the brain's files: {plan.title}. Nothing changes "
                "until it's approved.")

    def _run_task_tool(self, name: str, args: dict) -> str:
        t, me = self.tasks, self.speaker()

        def arg(key: str) -> str | None:
            value = args.get(key)
            return str(value) if value not in (None, "") else None

        if name == "add_task":
            return t.add_task(arg("title") or "", arg("person"), arg("due_date"), arg("due_time"),
                              arg("notes"), arg("reminder"), speaker=me)
        if name == "tasks_for_day":
            return t.rundown(arg("person"), arg("date"), speaker=me)
        if name == "list_tasks":
            return t.list_tasks(arg("person"), arg("status"), arg("date"), speaker=me)
        if name == "find_task":
            return t.find_task(arg("query"), arg("person"), arg("date"), arg("time"), speaker=me)
        if name == "update_task":
            return t.update_task(arg("task") or "", arg("person"), arg("title"), arg("due_date"),
                                 arg("due_time"), arg("status"), speaker=me)
        if name == "delete_task":
            return t.delete_task(arg("task") or "", arg("person"), bool(args.get("restore")),
                                 speaker=me)
        if name == "task_notes":
            return t.task_notes(arg("task") or "", arg("text") or "", arg("person"),
                                bool(args.get("replace")), speaker=me)
        if name == "set_task_reminder":
            return t.set_reminder(arg("task"), arg("when"), arg("action") or "set",
                                  arg("person"), speaker=me)
        if name == "add_person":
            return t.add_person(arg("name") or "")
        return t.list_people()

    async def _run_obsidian_tool(self, name: str, args: dict) -> str:
        """Ask the terminal that reaches Obsidian: the one being spoken through if it can, else
        the only one that can."""
        terminals, here = self.obsidian_terminals(), self.terminal_id()
        if not terminals:
            return ("Obsidian isn't reachable right now: it works through the computer Obsidian "
                    "runs on, with its terminal running, Obsidian open and the Local REST API "
                    "plugin connected (docs/obsidian.md).")
        if here in terminals:
            remote = terminals[here]
        elif len(terminals) == 1:
            remote = next(iter(terminals.values()))
        else:
            return "Obsidian is open on " + ", ".join(sorted(terminals)) + "; which one?"
        clean = {k: v for k, v in args.items() if v not in (None, "")}
        if name == "obsidian_canvas":
            clean = self._tidy_canvas(clean)
            if clean.get("remove_cards") or clean.get("remove_links"):
                return await self._propose_canvas(remote, clean)
        elif name == "obsidian_delete":
            clean = {k: str(v) for k, v in clean.items() if k in ("note", "text", "heading")}
            which = _which(args.get("which"))
            if which:
                clean["which"] = which
            return await self._propose_obsidian_delete(remote, clean)
        else:
            clean = {k: str(v) for k, v in clean.items()}
        try:
            return await remote(_OBSIDIAN_OPS[name], clean)
        except FileAccessError as e:
            return str(e)

    async def _run_coder_tool(self, name: str, args: dict) -> str:
        terminals, here = self.coder_terminals(), self.terminal_id()
        if not terminals:
            return ("The coder isn't reachable right now: it runs on Sir's PC, through its "
                    "terminal, with Claude Code signed in there (docs/coder.md).")
        remote = terminals.get(here) or next(iter(terminals.values()))
        clean = {k: (str(v).lower() if isinstance(v, bool) else str(v))
                 for k, v in args.items() if v not in (None, "")}
        try:
            return await remote(_CODER_OPS[name], clean)
        except FileAccessError as e:
            return str(e)

    @staticmethod
    def _tidy_canvas(args: dict) -> dict:
        """The canvas tool is loose: keep only well-formed items, and only the lists given."""
        def objects(key: str) -> list:
            return [x for x in args.get(key) or [] if isinstance(x, dict)]

        clean = {"canvas": str(args.get("canvas") or "")}
        clean["cards"] = [c if isinstance(c, dict) else {"text": str(c)}
                          for c in args.get("cards") or []]
        clean["links"] = objects("links")
        edits = [c if isinstance(c, dict) else {"card": str(c)}
                 for c in args.get("edit_cards") or []]
        removals = [str(c.get("card") or c.get("id") or "") if isinstance(c, dict) else str(c)
                    for c in args.get("remove_cards") or []]
        for key, value in (("edit_cards", edits), ("remove_cards", [r for r in removals if r]),
                           ("edit_links", objects("edit_links")),
                           ("remove_links", objects("remove_links"))):
            if value:
                clean[key] = value
        return clean

    async def _propose_canvas(self, remote: RemoteFiles, args: dict) -> str:
        """Removing cards or links deletes from Sir's board, so it goes on an approval card.
        The terminal checks the change first (preview), so a card it can't find is said now."""
        if self.approvals is None:
            return "Removing things from a board needs the approval screen, which isn't here."
        try:
            plan = await remote("obsidian_canvas", {**args, "preview": True})
        except FileAccessError as e:
            return str(e)

        async def action() -> str:
            try:
                return await remote("obsidian_canvas", args)
            except FileAccessError as e:
                return str(e)

        title = f"Change the board {args['canvas']}"
        card = self.approvals.propose(title, plan, action)
        await self.show_card(card)
        return f"An approval card is up: {plan} Nothing changes until it's approved."

    async def _propose_obsidian_delete(self, remote: RemoteFiles, args: dict) -> str:
        """Deleting from a note in Obsidian goes on an approval card. The terminal finds it first
        (preview), so a missing or ambiguous passage is said now; once approved it deletes only if
        the note still shows exactly what the card did (expect)."""
        if self.approvals is None:
            return "Deleting from a note needs the approval screen, which isn't here."
        try:
            plan = await remote("obsidian_delete", {**args, "preview": True})
        except FileAccessError as e:
            return str(e)

        async def action() -> str:
            try:
                return await remote("obsidian_delete", {**args, "expect": plan})
            except FileAccessError as e:
                return str(e)

        title = plan.split("\n", 1)[0].rstrip(":")
        card = self.approvals.propose(title, plan, action)
        await self.show_card(card)
        return f"An approval card is up: {title}. Nothing is deleted until it's approved."

    async def _propose_vault_delete(self, name: str, args: dict) -> str:
        """Plan the deletion (finding it, or saying why not) and put it on an approval card."""
        if self.approvals is None:
            return "Deleting from the notes needs the approval screen, which isn't here."
        v = self.vault
        if name == "vault_delete_task":
            plan = v.delete_task(str(args.get("project") or ""), str(args.get("task") or ""),
                                 str(args.get("section") or "") or None)
        else:
            plan = v.delete_text(str(args.get("note") or ""), str(args.get("text") or ""),
                                 str(args.get("heading") or ""), _which(args.get("which")))

        async def action() -> str:
            try:
                return await asyncio.to_thread(plan.apply)
            except VaultError as e:
                return str(e)
            except OSError as e:
                log.warning("vault: %s", e)
                return f"I couldn't get to that note just now ({e.strerror or e})."

        card = self.approvals.propose(plan.title, plan.body, action)
        await self.show_card(card)
        return f"An approval card is up: {plan.title}. Nothing is deleted until it's approved."

    async def _run_phone_tool(self, name: str, args: dict) -> str:
        phone = self.phone
        if name == "phone_ring":
            return await phone.ring()
        if name == "phone_notifications":
            return await phone.notifications()
        if name == "phone_send_to_phone":
            return await phone.share(str(args.get("text") or ""))
        # phone_text: only ever through an approval card
        if self.approvals is None:
            return "Sending a text needs the approval screen, which isn't here."
        title, body, data, said = phone.plan_text(str(args.get("to") or ""),
                                                  str(args.get("message") or ""),
                                                  str(args.get("name") or ""))
        card = self.approvals.propose(title, body, phone.send_action(data), data=data,
                                      kind=TEXT_KIND)
        await self.show_card(card)
        return f"An approval card is up for {said}. Nothing is sent until Sir approves it."

    async def _propose_event(self, args: dict) -> str:
        """Check a new calendar event and put it on an approval card."""
        if self.calendar is None:
            return "The Outlook calendar isn't connected here."
        if self.approvals is None:
            return "Adding to the calendar needs the approval screen, which isn't here."
        today = self._today()
        try:
            day = parse_day(str(args.get("date") or ""), today)
        except TaskError as e:
            return str(e)
        if day is None:
            return "Which day should it go on?"
        try:
            minutes = int(str(args.get("minutes") or "0").strip() or 0)
        except ValueError:   # a loose tool: the value may not be a number
            minutes = 0
        try:
            plan = await plan_event(
                self.calendar, str(args.get("title") or ""), day, str(args.get("start") or ""),
                str(args.get("end") or ""), minutes, str(args.get("location") or ""),
                str(args.get("invitees") or ""), str(args.get("notes") or ""),
                bool(args.get("teams")))
        except ValueError as e:
            return str(e)
        card = self.approvals.propose(plan.card_title, plan.card_body,
                                      create_action(self.calendar, plan.payload),
                                      data={"payload": plan.payload}, kind=EVENT_KIND)
        await self.show_card(card)
        return (f"An approval card is up: {plan.said}. Nothing is added to the calendar"
                + (" and no invitation goes out" if plan.payload.get("attendees") else "")
                + " until Sir approves it.")

    # --- the day: calendar, daily priorities, routines ---------------------------------------

    def _today(self):
        if self.tasks is not None:
            return self.tasks.today()
        return datetime.now(ZoneInfo(clock.HOME_ZONE)).date()

    async def _run_day_tool(self, name: str, args: dict) -> str:
        today = self._today()
        day = parse_day(str(args.get("date") or ""), today) or today
        if name == "calendar_day":
            if self.calendar is None:
                return "The Outlook calendar isn't connected here."
            try:
                return await self.calendar.describe(day)
            except GraphError as e:
                return str(e)
            except (OSError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("calendar: %s", e)
                return "I couldn't reach Microsoft's calendar service just now."
        if name == "routine_done":
            return await self._routine_done(str(args.get("routine") or ""),
                                            str(args.get("note") or ""), today)
        return await self._daily_priorities(day, today, str(args.get("person") or ""))

    async def _daily_priorities(self, day, today, person: str) -> str:
        return (await self.gather_priorities(day, today, person)).text()

    async def gather_briefing(self, kind: str) -> Briefing:
        """A scheduled briefing's contents for today (briefings.py): the weekday priorities, or
        the personal list from Sir's Me note."""
        today = self._today()
        if kind == PERSONAL:
            return await self.gather_personal(today)
        return await self.gather_priorities(today, today, "")

    async def gather_personal(self, today) -> Briefing:
        """Sir's personal list: his Me note only, never the work notes, calendar or to-do list."""
        b = Briefing(today, today, "Craig", title="Personal list")
        notes, why = await self._priority_notes()
        if notes is None:
            b.missing.append(f"your Me note ({why})")
            return b
        me = ROUTINES_NOTE.lower() + ".md"
        found = next((k for k in notes if k.lower().lstrip("/") == me), None)
        if found is None:
            b.missing.append(f"your Me note ({ROUTINES_NOTE} wasn't among the notes)")
        else:
            b.add_personal(notes[found])
        return b

    async def gather_priorities(self, day, today, person: str) -> Briefing:
        """Gather the three sources (each may be missing) and rank them (priorities.py)."""
        owner = tasks_owner = "Craig"
        key = None
        if self.tasks is not None:
            key = self.tasks.person(person or None, self.speaker())
            tasks_owner = self.tasks.people.get(key, key)
        b = Briefing(day, today, tasks_owner)
        sirs = tasks_owner.lower() == owner.lower()
        calendar_job = asyncio.create_task(self.calendar.events(day)) \
            if sirs and self.calendar is not None else None
        notes_job = asyncio.create_task(self._priority_notes()) if sirs else None
        if self.tasks is None:
            b.missing.append("the to-do list (not available here)")
        else:
            b.add_tasks(self.tasks, key)
        if not sirs:
            b.notes.append(f"The calendar and project notes are Sir's own, so this is "
                           f"{tasks_owner}'s to-do list only.")
        elif calendar_job is None:
            b.missing.append("the Outlook calendar (not connected here)")
        else:
            try:
                b.add_events(await calendar_job)
            except GraphError as e:
                b.missing.append(f"the Outlook calendar ({e})")
            except (OSError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("calendar: %s", e)
                b.missing.append("the Outlook calendar (Microsoft didn't answer)")
        if notes_job is not None:
            notes, why = await notes_job
            if notes is None:
                b.missing.append(f"the Obsidian notes ({why})")
            else:
                b.add_notes(notes)
                if why:
                    b.notes.append(why)
        return b

    async def _priority_notes(self) -> tuple[dict[str, str] | None, str]:
        """Sir's project notes, live from Obsidian (through its terminal) or else from the vault
        on the brain: (vault path -> text, an aside), or (None, why not)."""
        why = ""
        terminals, here = self.obsidian_terminals(), self.terminal_id()
        if terminals:
            remote = terminals.get(here) or terminals[sorted(terminals)[0]]
            try:
                data = json.loads(await remote("obsidian_project_notes", {}))
                notes = data["notes"]
                if not isinstance(notes, dict):
                    raise ValueError("not a list of notes")
                left = int(data.get("left_out") or 0)
                return ({str(k): str(v) for k, v in notes.items()},
                        f"{left} project notes weren't read (too many)." if left else "")
            except FileAccessError as e:
                why = str(e)
            except (ValueError, KeyError, TypeError) as e:
                log.warning("priorities: odd answer from Obsidian: %s", e)
                why = "Obsidian's answer couldn't be read"
        if self.vault is not None and self.vault.root is not None:
            try:
                return await asyncio.to_thread(self.vault.project_notes), ""
            except (VaultError, OSError) as e:
                why = why or str(e)
        return None, why or "Obsidian isn't open on Sir's computer, and the vault isn't on the brain"

    async def _routine_done(self, routine: str, note: str, today) -> str:
        if not routine.strip():
            return "Which routine?"
        terminals, here = self.obsidian_terminals(), self.terminal_id()
        why = ""
        if terminals:
            remote = terminals.get(here) or terminals[sorted(terminals)[0]]
            args = {"routine": routine, "day": today.isoformat(), **({"note": note} if note else {})}
            try:
                return await remote("obsidian_routine_done", args)
            except FileAccessError as e:
                why = str(e)
                if "routine" in why.lower():   # the note answered: no such routine, which one
                    return why
        if self.vault is not None and self.vault.root is not None:
            try:
                return await asyncio.to_thread(self.vault.routine_done, routine, note or None)
            except VaultError as e:
                return str(e)
            except OSError as e:
                return f"I couldn't get to that note just now ({e.strerror or e})."
        return why or ("I can't reach Sir's notes right now: Obsidian isn't open on his computer "
                       "and the vault isn't on the brain.")

    async def _run_briefing_tool(self, args: dict) -> str:
        s = self.briefings
        action = str(args.get("action") or "status").strip().lower()
        ref, value = str(args.get("briefing") or ""), str(args.get("value") or "").strip()
        if s is None:
            return "Scheduled briefings aren't set up here."
        if action in ("status", "list", "when", ""):
            return s.describe(s.pick(ref) if ref else None)
        kind = s.pick(ref, action)
        if action == "now":
            return (await self.gather_briefing(kind)).text()
        if action == "time":
            return s.set_time(kind, value)
        if action == "days":
            return s.set_days(kind, value)
        if action in ("on", "off"):
            return s.turn(kind, action == "on")
        if action == "pause":
            until = parse_day(value, self._today()) if value else None
            if until is None:
                raise BriefingError("Pause it until which day?")
            return s.pause(kind, until)
        if action == "snooze":
            found = re.search(r"\d+", value)
            return s.snooze(kind, int(found.group()) if found else DEFAULT_SNOOZE_MIN)
        raise BriefingError(f"I can't do '{action}' with a briefing: status, time, days, on, "
                            "off, pause, snooze or now.")

    async def _run_email_tool(self, name: str, args: dict) -> str:
        m = self.mailbox

        def count(default: int) -> int:   # a loose tool: the value may not be a number
            try:
                return int(str(args.get("count") or default).strip())
            except ValueError:
                return default

        if name == "email_inbox":
            unread = args.get("unread_only")
            return await m.inbox(True if unread is None else bool(unread), count(10))
        if name == "email_read":
            return await m.read(str(args.get("email") or ""))
        if name == "email_reply":
            return await self._propose_reply(str(args.get("email") or ""),
                                             str(args.get("text") or ""))
        if name == "email_important":
            senders = getattr(m, "important", None)
            if senders is None:
                return "Email announcements aren't set up here."
            action, who = str(args.get("action") or "list"), str(args.get("who") or "")
            if action == "add":
                return senders.add(who)
            if action == "remove":
                return senders.remove(who)
            if action == "leave_out":
                return senders.exclude(who)
            if action == "include_again":
                return senders.unexclude(who)
            return senders.describe()
        return await m.search(str(args.get("query") or ""), count(8))

    async def _propose_reply(self, ref: str, text: str) -> str:
        """Draft the reply in Sir's mailbox and put it on an approval card; the card's action
        sends it. A rejected card's draft is deleted (Brain.decide)."""
        if self.approvals is None:
            return "Replying to email needs the approval screen, which isn't here."
        m = self.mailbox
        await m.tidy_replies({c.card_id for c in self.approvals.pending()})
        reply = await m.draft_reply(ref, text)
        if isinstance(reply, str):
            return reply
        card = self.approvals.propose(f"Send this reply to {reply.to_names}", reply.card_body(),
                                      m.send_action(reply), data=reply.card_data(),
                                      kind=REPLY_KIND)
        m.replies[card.card_id] = reply
        await self.show_card(card)
        return (f"[An approval card is up with the reply to {reply.to_names}, subject "
                f"'{reply.subject}'. Nothing has been sent: it goes only if Sir approves the card. "
                "Say you've put the card up, never that it's sent.]")

    def _run_vault_tool(self, name: str, args: dict) -> str:
        v = self.vault

        def arg(key: str) -> str | None:
            value = args.get(key)
            return str(value) if value not in (None, "") else None

        if name == "vault_projects":
            return v.projects()
        if name == "vault_read":
            return v.read(arg("note") or "", arg("section"))
        if name == "vault_add_task":
            return v.add_task(arg("project") or "", arg("text") or "", arg("section"),
                              arg("under"), bool(args.get("for_j")))
        if name == "vault_update_task":
            return v.update_task(arg("project") or "", arg("task") or "", arg("status"),
                                 arg("text"))
        if name == "vault_update_project":
            return v.update_project(arg("project") or "", arg("status"), arg("progress"),
                                    arg("next_step"), arg("log"))
        if name == "vault_new_project":
            return v.new_project(arg("name") or "", arg("about"), arg("status"))
        if name == "vault_move_task":
            return v.move_task(arg("project") or "", arg("task") or "", arg("section"),
                               arg("under"), arg("from_section"))
        return v.add_point(arg("note") or "", arg("heading") or "", arg("text") or "",
                           arg("under"))
