"""WebSocket server: one session per connected terminal.

Turn pipeline (all streamed so Jarvis starts talking quickly):
  mic audio -> speech-to-text -> Claude (text pieces) -> sentences -> text-to-speech -> audio out
  (or typed text/pictures from the screen straight into Claude)

Each sentence starts with a mood tag ([amused] ...) that becomes an Emote message timed to its
audio; tags are stripped from everything shown or spoken. A short spoken "approve"/"reject" is
handled here in code and never reaches Claude, and so is switching permanent listening on or
off ("listen to me from now on" / "stop listening"); while it's on, noise and scraps are dropped.
Task reminders (reminders.py) and scheduled briefings (briefings.py) are said unprompted on every
terminal once it's quiet, and the terminal then listens for an answer as it does after a reply.
A terminal that shares its drive (Hello.files) answers the file tools' FileRequests for it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import time
import uuid

import anthropic
from aiohttp import WSMsgType, web

from jarvis_protocol import (
    AudioEnd, AudioStart, Card, CardDone, CoderDecision, CoderEvent, Decision, Emote, Error,
    FileReply, FileRequest, Hello,
    ListenCancel, ListenEnd, ListenMode, ListenStart, ReplyText, SetTheme, State, Transcript,
    UserInput, WakeCheck, WakeResult, Welcome, decode, encode,
)

from .answerstyle import DETAILED, DETAILED_NOTE, AnswerStyles, style_command
from .approvals import ApprovalGate
from .config import REPO_ROOT, Settings
from .emotions import TagStripper, parse_sentence
from .files import FileAccessError
from .listenmode import addressed, is_noise, listen_mode_command
from .llm import Conversation
from .briefings import BriefingSchedule, BriefingService
from .reminders import ReminderService
from .publish import publish_later
from .selfupgrade import UpgradeManager, take_rollback_note
from .sentences import CodeFence, SentenceSplitter, speakable
from .stt import Transcriber
from .themes import DEFAULT_THEME, THEMES, ThemeStore, resolve
from .graph import Graph, GraphAuth
from .mail import REPLY_KIND, Mailbox
from .outlook_calendar import EVENT_KIND, Calendar, rebuild_event
from .mail_watch import Announcement, ImportantSenders, MailWatcher, Sorter, parse_quiet
from .tasks import TaskStore
from .vault import Vault
from .github import TOKEN_VAR as GITHUB_TOKEN_VAR, GitHubAccess
from .weather import ALERTS_VAR, Weather, WarningWatcher
from .phone import TEXT_KIND, Phone, rebuild_text
from .web import KEY_VAR as WEB_KEY_VAR, WebAccess
from .tools import CLAUDE_SEARCH_VAR, ToolBox, request_tools
from .tts import make_speaker
from .voicecommands import parse_voice_decision, pick_card
from .wakecheck import bare_wake_reply, heard_wake_phrase

log = logging.getLogger(__name__)

AUDIO_CHUNK_BYTES = 8192   # size of speech frames sent to terminals
MAX_UTTERANCE_S = 30       # ignore audio beyond this per turn
# A reminder waits this long after the last speech should have finished playing, so the
# terminal can open its mic for a follow-up first (it's then busy listening, and waits more)
REMINDER_GAP_S = 2.0
MAX_IMAGES = 5             # pictures per typed message
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
WS_MAX_BYTES = 32 * 1024 * 1024
SPEECH_CACHE_CHARS = 40    # short sentences ("Yes, Sir?") are synthesised once and kept
FILE_REPLY_S = 20.0        # a terminal's answer to a file request (searches stop at 8 s)
MAX_FILE_REPLY_CHARS = 40_000


class Brain:
    """Shared, expensive things: models, the Claude client, the approval gate."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.stt = Transcriber(settings.stt_model, settings.stt_device)
        self.tts = make_speaker(settings.voice, settings.voice_speed, settings.voices_dir)
        self.client = anthropic.AsyncAnthropic()
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            log.warning("No ANTHROPIC_API_KEY set (in .env or the environment). Jarvis can "
                        "hear and speak but can't answer until one is added, unless "
                        "`ant auth login` has been run for this account.")
        # Cards are saved here so they survive a restart (see approvals.py)
        self.approvals = ApprovalGate(store=REPO_ROOT / "data" / "approvals.json")
        self.sessions: set[TerminalSession] = set()
        self.upgrades = UpgradeManager(REPO_ROOT, self.approvals, self.announce)
        self.themes = ThemeStore(REPO_ROOT / "data" / "themes.json")
        # Pointed answers: brief (default) or detailed, per screen (answerstyle.py)
        self.answer_styles = AnswerStyles(REPO_ROOT / "data" / "answer-style.json")
        self.tasks = TaskStore(REPO_ROOT / "data" / "tasks.json")   # shared by every terminal
        self.vault = Vault.from_env()   # Sir's Obsidian notes (JARVIS_VAULT), if set
        log.info("notes vault: %s", self.vault.root or "not set (JARVIS_VAULT)")
        # Sir's Microsoft 365 mailbox (graph.py); tools say so if it isn't set up or signed in
        mail_auth = GraphAuth.from_env()
        self.mailbox = Mailbox(Graph(mail_auth))
        self.calendar = Calendar(self.mailbox.graph)   # same sign-in (outlook_calendar.py)
        self.approvals.register(EVENT_KIND, rebuild_event(self.calendar))   # new-event cards
        # Sir's phone through KDE Connect on this PC (phone.py); texts go through a card
        self.phone = Phone.from_env()
        if self.phone is not None:
            self.approvals.register(TEXT_KIND, rebuild_text(self.phone))
        self.approvals.register(REPLY_KIND, self.mailbox.rebuild_reply)   # reply cards
        self.approvals.restore()   # after every owner of saved cards has registered
        log.info("email: %s", "configured" if mail_auth.configured
                 else "not set up (JARVIS_GRAPH_CLIENT_ID, JARVIS_GRAPH_TENANT_ID)")
        # Step 2: watch the inbox and say when someone important writes (mail_watch.py)
        self.mailbox.important = ImportantSenders(REPO_ROOT / "data" / "email" / "important.json")
        self.mail_watch: MailWatcher | None = None
        if mail_auth.configured and os.environ.get("JARVIS_EMAIL_WATCH", "on").lower() not in {
                "0", "off", "false", "no"}:
            self.mail_watch = MailWatcher(
                self.mailbox.graph,
                Sorter(self.client, os.environ.get("JARVIS_EMAIL_SORT_MODEL") or "claude-sonnet-5-5"),
                self.mailbox.important, self.deliver_reminder,
                REPO_ROOT / "data" / "email" / "watch.json",
                every_s=float(os.environ.get("JARVIS_EMAIL_CHECK_S", "60")),
                announce_urgent=os.environ.get("JARVIS_EMAIL_ANNOUNCE_URGENT", "").lower()
                in {"1", "on", "true", "yes"},
                quiet=parse_quiet(os.environ.get("JARVIS_EMAIL_QUIET", "22:00-07:00")),
                on_announced=self.mailbox.remember_list)
        self._mail_loop: asyncio.Task | None = None
        # The internet (web.py): reading pages always works; searching needs a Brave key
        self.web = WebAccess.from_env()
        log.info("wide web search (Brave): %s", "configured" if self.web.search_configured
                 else f"not set up ({WEB_KEY_VAR})")
        # Quick questions use Claude's own web search (tools.WEB_SEARCH) unless switched off
        self.request_tools = request_tools()
        log.info("quick web search (Claude): %s",
                 "on" if any(t.get("name") == "web_search" for t in self.request_tools)
                 else f"off ({CLAUDE_SEARCH_VAR})")
        # Sir's GitHub repositories (github.py): read-only, with the token he adds to .env by hand
        self.github = GitHubAccess.from_env()
        # Weather (weather.py): the Bureau of Meteorology's public feeds, no key
        self.weather = Weather.from_env()
        log.info("weather: Bureau of Meteorology, usual place %s", self.weather.default_place)
        # Severe weather warnings for the usual place, said on every terminal (weather.py)
        self.weather_alerts: WarningWatcher | None = None
        if os.environ.get(ALERTS_VAR, "on").strip().lower() not in {"0", "off", "false", "no"}:
            self.weather_alerts = WarningWatcher(self.weather, self.deliver_reminder,
                                                 REPO_ROOT / "data" / "weather-warnings.json")
        log.info("weather warnings: %s", "spoken" if self.weather_alerts else f"off ({ALERTS_VAR})")
        self._warn_loop: asyncio.Task | None = None
        log.info("github: %s", "configured" if self.github.configured
                 else f"not set up ({GITHUB_TOKEN_VAR})")
        self.reminders = ReminderService(self.tasks, self.deliver_reminder)
        # Scheduled briefings (briefings.py): gathered with the same tools as daily_priorities,
        # reading Sir's notes through whichever terminal reaches Obsidian, then said like reminders
        self.briefings = BriefingSchedule(REPO_ROOT / "data" / "briefings.json")
        self._briefing_tools = ToolBox(self.upgrades, self.broadcast, tasks=self.tasks,
                                       approvals=self.approvals,
                                       obsidian_terminals=self.obsidian_terminals,
                                       vault=self.vault, calendar=self.calendar,
                                       briefings=self.briefings)
        self.briefing_service = BriefingService(self.briefings,
                                                self._briefing_tools.gather_briefing,
                                                self.deliver_reminder,
                                                ready=lambda: bool(self.sessions))
        self._briefing_loop: asyncio.Task | None = None
        self._coder_cards: dict[str, str] = {}    # a coder's request id -> its card
        self._reminder_loop: asyncio.Task | None = None
        # Said once to the first terminal that connects: (card title, what to say)
        rolled_back = take_rollback_note(REPO_ROOT)
        self.notice: tuple[str, str] | None = ("Upgrade rolled back", rolled_back) if rolled_back else None

    async def on_startup(self, app: web.Application) -> None:
        """Pick up an upgrade a restart interrupted (needs the event loop, so not in __init__)."""
        resumed = await self.upgrades.resume()
        if resumed and not self.notice:
            self.notice = ("Self-upgrade", resumed[0].upper() + resumed[1:])
        self._reminder_loop = asyncio.create_task(self.reminders.run())
        self._briefing_loop = asyncio.create_task(self.briefing_service.run())
        if self.mail_watch:
            self._mail_loop = asyncio.create_task(self.mail_watch.run())
        if getattr(self, "weather_alerts", None):
            self._warn_loop = asyncio.create_task(self.weather_alerts.run())
        # Self-upgrades are committed here; get them onto GitHub (publish.py)
        self._publish = asyncio.create_task(publish_later(REPO_ROOT))

    async def on_cleanup(self, app: web.Application) -> None:
        for loop in (self._reminder_loop, self._briefing_loop, self._mail_loop,
                     getattr(self, "_warn_loop", None), getattr(self, "_publish", None)):
            if loop:
                loop.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await loop
        await self.web.close()
        await self.github.close()

    async def deliver_reminder(self, due) -> bool:
        """Say a task reminder (or an email announcement) on every terminal, each as soon as
        it's free. False (try again later) if no terminal is connected to hear it."""
        if not self.sessions:
            return False
        for s in list(self.sessions):
            s.queue_reminder(due)
        return True

    async def decide(self, card_id: str, decision: str) -> str:
        """Approve/reject a card (from a tap or a spoken word) and take it down on every screen."""
        result = await self.approvals.decide(card_id, decision)
        # A rejected (or already expired) email reply: delete its draft. An approved one was
        # sent by the card's action and is no longer held, so this does nothing then.
        mailbox = getattr(self, "mailbox", None)
        if mailbox and await mailbox.discard_reply(card_id):
            result += " I've deleted the draft."
        await self.broadcast(CardDone(card_id))
        return result

    def file_terminals(self) -> dict:
        """Connected terminals that let Jarvis read their drives: name -> (op, args) -> text."""
        return {s.terminal_id: s.remote_file for s in list(self.sessions)
                if s.shares_files and not s.ws.closed}

    def obsidian_terminals(self) -> dict:
        """Connected terminals that reach Obsidian (its Local REST API): name -> (op, args) -> text."""
        return {s.terminal_id: s.remote_file for s in list(self.sessions)
                if s.uses_obsidian and not s.ws.closed}

    def coder_terminals(self) -> dict:
        """Connected terminals that run coding jobs (Claude Code): name -> (op, args) -> text."""
        return {s.terminal_id: s.remote_file for s in list(self.sessions)
                if s.runs_coder and not s.ws.closed}

    async def on_coder_event(self, terminal_id: str, event: CoderEvent) -> None:
        """A terminal's coder wants approval for something, or finished a job."""
        project = str(event.data.get("project") or "the project")
        if event.kind == "permission":
            if event.request_id in self._coder_cards:      # asked again after a reconnect
                card_id = self._coder_cards[event.request_id]
                card = next((c for c in self.approvals.pending() if c.card_id == card_id), None)
                if card:
                    await self.broadcast(card)
                    return

            async def answer(allow: bool) -> None:
                self._coder_cards.pop(event.request_id, None)
                for s in list(self.sessions):   # the terminal's current connection
                    if s.terminal_id == terminal_id and not s.ws.closed:
                        await s.send(CoderDecision(event.request_id, allow))

            async def approve() -> str:
                await answer(True)
                return "Approved. The coder carries on."

            async def refuse() -> str:
                await answer(False)
                return "Refused. The coder will carry on without it."

            detail = str(event.data.get("detail") or "")
            card = self.approvals.propose(
                f"Coder: {event.text[:90]}",
                f"Claude Code, working in {project}, wants to:\n{detail or event.text}",
                approve, data={"coder": True, "project": project}, on_reject=refuse,
                ttl_seconds=20 * 60)
            self._coder_cards[event.request_id] = card.card_id
            await self.announce(f"Sir, the coder in {project} needs your approval: "
                                f"{event.text[:140]}.", card)
            return
        if event.kind in ("done", "failed"):
            report = " ".join(event.text.split())
            spoken = report[:500] + ("..." if len(report) > 500 else "")
            text = (f"Sir, the coding job in {project} is finished. {spoken}" if event.kind == "done"
                    else f"Sir, the coding job in {project} ran into trouble. {spoken}")
            note = (f"[The coder (Claude Code on Sir's PC) finished a job in {project} "
                    f"({event.kind}). The task: {event.data.get('task', '')}. Its full report: "
                    f"{report[:3000]}. For more use code_status; to carry on or change "
                    "something use code_reply.]")
            await self.deliver_reminder(Announcement(text=text, note=note))

    async def broadcast(self, msg) -> None:
        for s in list(self.sessions):
            await s.send(msg)

    async def announce(self, text: str, card: Card | None = None) -> None:
        """Tell every terminal something unprompted: show the card, and say it if they're free."""
        for s in list(self.sessions):
            if card:
                await s.send(card)
            if not s.busy:
                asyncio.create_task(s.speak_aside(text))


class TerminalSession:
    def __init__(self, brain: Brain, ws: web.WebSocketResponse):
        self.brain = brain
        self.ws = ws
        self.terminal_id = "unknown"
        self.theme = THEMES[DEFAULT_THEME]
        s = brain.settings
        self.shares_files = False             # its Hello said the brain may read its drive
        self.uses_obsidian = False            # ... and that it reaches Obsidian on that machine
        self.runs_coder = False               # ... and runs coding jobs (Claude Code) there
        self._file_waits: dict[str, asyncio.Future] = {}   # FileRequests awaiting a FileReply
        tools = ToolBox(brain.upgrades, self.send, current_theme=lambda: self.theme.title,
                        set_theme=self.set_theme, tasks=brain.tasks, approvals=brain.approvals,
                        terminal_id=lambda: self.terminal_id,
                        file_terminals=lambda: brain.file_terminals(),
                        obsidian_terminals=lambda: (brain.obsidian_terminals()
                                                    if hasattr(brain, "obsidian_terminals") else {}),
                        coder_terminals=lambda: (brain.coder_terminals()
                                                 if hasattr(brain, "coder_terminals") else {}),
                        vault=getattr(brain, "vault", None),
                        mailbox=getattr(brain, "mailbox", None),
                        web=getattr(brain, "web", None),
                        github=getattr(brain, "github", None),
                        weather=getattr(brain, "weather", None),
                        phone=getattr(brain, "phone", None),
                        calendar=getattr(brain, "calendar", None),
                        briefings=getattr(brain, "briefings", None))
        self.conversation = Conversation(brain.client, s.model, s.effort, s.idle_reset_minutes,
                                         tools=getattr(brain, "request_tools", None)
                                         or request_tools(), run_tool=tools.run)
        self.listening = False
        self.listen_reason = ""
        self.always_listening = False   # permanent listening, per terminal; off at startup
        self.audio = bytearray()
        self.turn: asyncio.Task | None = None
        self.reminders: list = []             # task reminders waiting for a quiet moment
        self._reminding: asyncio.Task | None = None
        self._asides = 0                      # unprompted speech under way
        self.audio_until = 0.0                # when the speech sent so far ends (monotonic)
        self.turn_t0 = 0.0                    # when this turn's speech ended, for timing logs
        self._speech_cache: dict[tuple, bytes] = {}

    async def set_theme(self, name: str, announce: bool = True) -> str:
        theme = resolve(name)
        if theme is None:
            raise ValueError(f"no theme called {name!r}; options: {', '.join(THEMES)}")
        self.theme = theme
        self.brain.themes.set(self.terminal_id, theme)
        await self.send(SetTheme(theme.name))
        log.info("[%s] theme -> %s", self.terminal_id, theme.name)
        voice = " It has its own voice, so you'll hear a change." if theme.voice else ""
        return f"Switched this screen to the {theme.title} theme.{voice}"

    async def set_listen_mode(self, on: bool) -> str:
        """Permanent listening on/off for this terminal. Returns the spoken confirmation."""
        self.always_listening = on
        await self.send(ListenMode(on))
        log.info("[%s] permanent listening %s", self.terminal_id, "on" if on else "off")
        if on:
            return "[neutral] Very well, Sir. I'm listening until you tell me to stop."
        return "[neutral] Understood, Sir. I'll wait for my name again."

    async def send(self, msg) -> None:
        if not self.ws.closed:
            await self.ws.send_str(encode(msg))

    @property
    def busy(self) -> bool:
        return self.listening or bool(self.turn and not self.turn.done())

    async def speak_aside(self, text: str, follow_up: bool = False) -> None:
        """Say something outside a turn (approval results, announcements), then go idle.
        follow_up: the terminal listens for an answer afterwards."""
        self._asides += 1
        try:
            await self._speak_text(text, follow_up)
        finally:
            self._asides -= 1
        await self.send(State("idle"))

    @property
    def quiet(self) -> bool:
        """Nothing being heard, thought about or said here, nor still playing."""
        return (not self.busy and not self._asides
                and time.monotonic() > self.audio_until + REMINDER_GAP_S)

    def queue_reminder(self, due) -> None:
        self.reminders.append(due)
        if not self._reminding or self._reminding.done():
            self._reminding = asyncio.create_task(self._say_reminders())

    async def _say_reminders(self) -> None:
        """Say queued reminders one at a time, never over Jarvis or the person talking."""
        while self.reminders and not self.ws.closed:
            if not self.quiet:
                await asyncio.sleep(0.5)
                continue
            due = self.reminders.pop(0)
            # So "snooze it" or "mark it done" afterwards makes sense to Claude
            self.conversation.add_aside(due.note, due.text)
            log.info("[%s] reminder: %s", self.terminal_id, due.text)
            await self.speak_aside(due.text, follow_up=True)

    async def on_text(self, raw: str) -> None:
        msg = decode(raw)
        if isinstance(msg, CoderEvent):
            asyncio.create_task(self.brain.on_coder_event(self.terminal_id, msg))
            return
        if isinstance(msg, FileReply):
            waiting = self._file_waits.get(msg.request_id)
            if waiting and not waiting.done():
                waiting.set_result((bool(msg.ok), str(msg.text)[:MAX_FILE_REPLY_CHARS]))
            return
        if isinstance(msg, Hello):
            self.terminal_id = msg.terminal_id
            self.shares_files = bool(msg.files)
            self.uses_obsidian = bool(getattr(msg, "obsidian", False))
            self.runs_coder = bool(getattr(msg, "coder", False))
            log.info("terminal connected: %s%s%s%s", self.terminal_id,
                     " (sharing its files, read-only)" if self.shares_files else "",
                     " (with Obsidian)" if self.uses_obsidian else "",
                     " (runs coding jobs)" if self.runs_coder else "")
            await self.send(Welcome())
            self.theme = self.brain.themes.get(self.terminal_id)
            await self.send(SetTheme(self.theme.name))
            for card in self.brain.approvals.pending():
                await self.send(card)
            if self.brain.notice:
                (title, notice), self.brain.notice = self.brain.notice, None
                await self.send(Card(card_id=uuid.uuid4().hex, kind="info", title=title, body=notice))
                asyncio.create_task(self.speak_aside("Sir, " + notice[0].lower() + notice[1:]))
        elif isinstance(msg, ListenStart):
            await self._cancel_turn()  # talking over Jarvis interrupts it
            self.listening, self.audio = True, bytearray()
            self.listen_reason = msg.reason
            await self.send(State("listening"))
        elif isinstance(msg, ListenEnd):
            if self.listening:
                self.listening = False
                pcm, self.audio = bytes(self.audio), bytearray()
                self.turn_t0 = time.monotonic()
                self.turn =asyncio.create_task(self._run_turn(pcm))
        elif isinstance(msg, ListenCancel):
            self.listening, self.audio = False, bytearray()
            await self.send(State("idle"))
        elif isinstance(msg, WakeCheck):
            asyncio.create_task(self._wake_check(msg))
        elif isinstance(msg, Decision):
            result = await self.brain.decide(msg.card_id, msg.decision)
            await self.speak_aside(result)
        elif isinstance(msg, UserInput):
            await self._cancel_turn()
            self.listening, self.audio = False, bytearray()
            self.turn_t0 = time.monotonic()
            self.turn = asyncio.create_task(self._run_typed_turn(msg))
        elif isinstance(msg, SetTheme):
            with contextlib.suppress(ValueError):   # picked on the screen: switch, quietly
                await self.set_theme(msg.theme)
        elif isinstance(msg, ListenMode):
            # The toggle on the screen (say so), or a reconnecting terminal (quietly)
            said = await self.set_listen_mode(msg.on)
            if not msg.quiet and not self.busy:
                asyncio.create_task(self.speak_aside(said))

    async def remote_file(self, op: str, args: dict) -> str:
        """Ask this terminal to read something on its own drive (it checks the path itself).
        Raises FileAccessError with what to say if it refuses or doesn't answer."""
        request_id = uuid.uuid4().hex
        waiting = asyncio.get_running_loop().create_future()
        self._file_waits[request_id] = waiting
        try:
            await self.send(FileRequest(request_id, op, args))
            ok, text = await asyncio.wait_for(waiting, FILE_REPLY_S)
        except asyncio.TimeoutError:
            raise FileAccessError(f"The terminal {self.terminal_id} didn't answer in time.") from None
        finally:
            self._file_waits.pop(request_id, None)
        if not ok:
            raise FileAccessError(text)
        return text

    def close_file_requests(self) -> None:
        """The terminal went away: tell anything waiting on it."""
        for waiting in self._file_waits.values():
            if not waiting.done():
                waiting.set_exception(FileAccessError(
                    f"The terminal {self.terminal_id} disconnected before answering."))

    def on_audio(self, data: bytes) -> None:
        if self.listening and len(self.audio) < MAX_UTTERANCE_S * 16_000 * 2:
            self.audio.extend(data)

    async def _wake_check(self, msg: WakeCheck) -> None:
        """Speech-to-text second opinion on a borderline wake word."""
        try:
            pcm = base64.b64decode(msg.audio_b64)
            text = await asyncio.to_thread(self.brain.stt.transcribe, pcm)
            ok = heard_wake_phrase(text)
        except Exception as e:  # noqa: BLE001 - a failed check just means "not woken"
            log.warning("wake check failed: %s", e)
            text, ok = "", False
        log.info("[%s] wake check: %r -> %s", self.terminal_id, text, "wake" if ok else "ignore")
        await self.send(WakeResult(msg.check_id, ok, text))

    async def _cancel_turn(self) -> None:
        if self.turn and not self.turn.done():
            self.turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.turn
            await self.send(AudioEnd())

    async def _run_turn(self, pcm: bytes) -> None:
        # Opened by permanent listening (any voice), not by "hey Jarvis" or a tap
        ambient = self.listen_reason == "permanent"

        async def spoken():
            await self.send(State("thinking"))
            text = await asyncio.to_thread(self.brain.stt.transcribe, pcm)
            log.info("[%s] heard: %r (%.1fs of audio, speech-to-text %.2fs)", self.terminal_id,
                     text, len(pcm) / 32_000, self._since_turn())
            if not text:
                return
            if ambient and listen_mode_command(text) is None and is_noise(text):
                log.info("[%s] ignored as noise: %r", self.terminal_id, text)
                return
            await self.send(Transcript(text))
            if await self._voice_command(text, ambient):
                return
            if (ack := bare_wake_reply(text)) is not None:
                # Just "Hey Jarvis": answer now, and let the terminal listen for the request.
                # Recorded so Claude sees it was woken when the request comes.
                self.conversation.add_aside(text, ack)
                await self._speak_text(ack)
                return
            await self._speak_stream(self.conversation.reply(text + self._style_note()))
        await self._guarded(spoken())

    async def _run_typed_turn(self, msg: UserInput) -> None:
        async def typed():
            await self.send(State("thinking"))
            text = msg.text.strip()
            images = [i for i in msg.images if i.get("media_type") in IMAGE_TYPES and i.get("data")]
            images = images[:MAX_IMAGES]
            log.info("[%s] typed: %r (+%d pictures)", self.terminal_id, text, len(images))
            if not images and await self._voice_command(text):
                return
            if not text and not images:
                return
            content = [{"type": "image", "source": {"type": "base64", "media_type": i["media_type"],
                                                    "data": i["data"]}} for i in images]
            content.append({"type": "text", "text": (text or "Have a look at this.") +
                            "\n\n(Typed on the screen, not spoken.)" + self._style_note()})
            await self._speak_stream(self.conversation.reply(content))
        await self._guarded(typed())

    async def _voice_command(self, text: str, ambient: bool = False) -> bool:
        """Spoken switches, decided here in code: permanent listening on/off, and 'approve' /
        'reject' for the newest waiting card (or the newest one about what they named:
        'approve the upgrade')."""
        mode = listen_mode_command(text)
        if mode is not None:
            await self._speak_text(await self.set_listen_mode(mode))
            return True
        style = style_command(text)
        if style is not None and hasattr(self.brain, "answer_styles"):
            log.info("[%s] answer style: %s", self.terminal_id, style)
            await self._speak_text(self.brain.answer_styles.set(self.terminal_id, style))
            return True
        parsed = parse_voice_decision(text)
        if not parsed:
            return False
        decision, target = parsed
        if ambient and not addressed(text):
            # With the mic always open, a stray "approve" from across the room mustn't count
            await self._speak_text('[neutral] While I\'m always listening, please say "Jarvis, '
                                   'approve", or tap the card, Sir.')
            return True
        pending = self.brain.approvals.pending()
        card = pick_card(pending, target)
        if card is None:
            what = f"no {target}" if target and pending else "nothing"
            await self._speak_text(f"[neutral] There's {what} waiting for approval, Sir.")
            return True
        log.info("[%s] %s by voice: %s", self.terminal_id, decision, card.title)
        result = await self.brain.decide(card.card_id, decision)
        await self._speak_text(result)
        return True

    def _style_note(self) -> str:
        """Asks for fuller answers on a screen switched to detailed; brief is the default."""
        styles = getattr(self.brain, "answer_styles", None)
        return DETAILED_NOTE if styles and styles.get(self.terminal_id) == DETAILED else ""

    async def _guarded(self, turn) -> None:
        """Run a turn, turning failures into something Jarvis says instead of a crash."""
        try:
            await turn
        except asyncio.CancelledError:
            raise
        except anthropic.AuthenticationError as e:
            log.error("Claude rejected the API key: %s", e)
            await self.send(Error("Claude rejected the API key"))
            await self._speak_text("My Claude API key isn't working. Please check the brain's settings.")
        except anthropic.APIError as e:
            log.exception("Claude request failed")
            await self.send(Error(f"Claude request failed: {e}"))
            await self._speak_text("Sorry, I couldn't reach my brain just then.")
        except Exception as e:  # noqa: BLE001 - keep the session alive
            await self.send(Error(str(e)))
            if "authentication" in str(e).lower():
                log.error("no Claude credentials: add ANTHROPIC_API_KEY to .env")
                await self._speak_text("I don't have a Claude API key yet. Add one to the brain's settings file.")
            else:
                log.exception("turn failed")
                await self._speak_text("Sorry, something went wrong on my end.")
        finally:
            if not self.ws.closed:
                await self.send(State("idle"))

    async def _speak_text(self, text: str, follow_up: bool = False) -> None:
        async def once():
            yield text
        await self._speak_stream(once(), follow_up)

    async def _speak_stream(self, pieces, follow_up: bool = False) -> None:
        """Send reply text as it arrives and speak it sentence by sentence.

        Mood tags are stripped from the text shown on screen; each spoken sentence's tag becomes
        an Emote sent just before its audio. ``` code blocks go to the screen as they are (shown
        as copyable code there) and are never spoken.
        """
        sentences: asyncio.Queue[str | None] = asyncio.Queue()
        speaker = asyncio.create_task(self._speak_worker(sentences, follow_up))
        splitter = SentenceSplitter()
        shown = TagStripper()
        fence = CodeFence()
        first = True

        async def route(parts: list[tuple[bool, str]]) -> None:
            for is_code, part in parts:
                if is_code:
                    if text := shown.flush():      # prose before the block, then the code
                        await self.send(ReplyText(text))
                    await self.send(ReplyText(part))
                    continue
                if text := shown.feed(part):
                    await self.send(ReplyText(text))
                for sentence in splitter.feed(speakable(part)):
                    sentences.put_nowait(sentence)

        try:
            async for piece in pieces:
                if first and self.turn_t0:
                    first = False
                    log.info("[timing] first reply text %.2fs after end of speech", self._since_turn())
                await route(fence.feed(piece))
            await route(fence.flush())
            if text := shown.flush():
                await self.send(ReplyText(text))
            for sentence in splitter.flush():
                sentences.put_nowait(sentence)
            await self.send(ReplyText(done=True))
            sentences.put_nowait(None)
            await speaker
        finally:
            speaker.cancel()

    async def _speak_worker(self, sentences: asyncio.Queue, follow_up: bool = False) -> None:
        started = False
        try:
            while (sentence := await sentences.get()) is not None:
                emotion, clean = parse_sentence(sentence)
                if not any(c.isalnum() for c in clean):
                    continue
                t = time.monotonic()
                pcm = await self._synthesize(clean)
                if not started:
                    started = True
                    if self.turn_t0:   # not for asides and reminders
                        log.info("[timing] first audio %.2fs after end of speech (text-to-speech "
                                 "%.2fs)", self._since_turn(), time.monotonic() - t)
                        self.turn_t0 = 0.0
                    await self.send(State("speaking"))
                    await self.send(AudioStart(self.brain.tts.sample_rate, follow_up))
                await self.send(Emote(emotion))
                seconds = len(pcm) / 2 / self.brain.tts.sample_rate
                self.audio_until = max(self.audio_until, time.monotonic()) + seconds
                for i in range(0, len(pcm), AUDIO_CHUNK_BYTES):
                    await self.ws.send_bytes(pcm[i:i + AUDIO_CHUNK_BYTES])
        finally:
            if started and not self.ws.closed:
                await self.send(AudioEnd())

    async def _synthesize(self, text: str) -> bytes:
        key = (text, self.theme.voice, self.theme.speed)
        if key in self._speech_cache:
            return self._speech_cache[key]
        pcm = await asyncio.to_thread(self.brain.tts.synthesize, text,
                                      self.theme.voice, self.theme.speed)
        if len(text) <= SPEECH_CACHE_CHARS and len(self._speech_cache) < 100:
            self._speech_cache[key] = pcm
        return pcm

    def _since_turn(self) -> float:
        """Seconds since this turn's speech ended (or the message was typed)."""
        return time.monotonic() - self.turn_t0 if self.turn_t0 else 0.0


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    brain: Brain = request.app["brain"]
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=WS_MAX_BYTES)   # pictures can be big
    await ws.prepare(request)
    session = TerminalSession(brain, ws)
    brain.sessions.add(session)
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                await session.on_text(msg.data)
            elif msg.type == WSMsgType.BINARY:
                session.on_audio(msg.data)
    finally:
        brain.sessions.discard(session)
        session.close_file_requests()
        await session._cancel_turn()
        if session._reminding:
            session._reminding.cancel()
        log.info("terminal disconnected: %s", session.terminal_id)
    return ws


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "terminals": len(request.app["brain"].sessions)})


def build_app(settings: Settings) -> web.Application:
    app = web.Application()
    app["brain"] = Brain(settings)
    app.on_startup.append(app["brain"].on_startup)
    app.on_cleanup.append(app["brain"].on_cleanup)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/health", health)
    return app
