"""Adding Outlook calendar events: planned, put on an approval card, created only on approval
(fake Graph, no Microsoft account)."""
from __future__ import annotations

import asyncio
import sys
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jarvis_brain.approvals import ApprovalGate  # noqa: E402
from jarvis_brain.graph import CALENDAR_SCOPES, CALENDAR_WRITE_SCOPES, Graph  # noqa: E402
from jarvis_brain.outlook_calendar import (EVENT_KIND, Calendar, create_action,  # noqa: E402
                                           plan_event, rebuild_event)
from jarvis_brain.persona import SYSTEM_PROMPT  # noqa: E402
from jarvis_brain.selfupgrade import tool_schema_problems  # noqa: E402
from jarvis_brain.tools import REQUEST_TOOLS, ToolBox  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    BRISBANE = ZoneInfo("Australia/Brisbane")
except Exception:  # pragma: no cover
    BRISBANE = None

pytestmark = pytest.mark.skipif(BRISBANE is None, reason="no timezone database")
TODAY = date(2026, 12, 9)
FRIDAY = date(2026, 12, 11)
NOW = datetime(2026, 12, 9, 15, 0, tzinfo=BRISBANE)

BUSY_FRIDAY = {"value": [
    {"subject": "Stand-up", "isAllDay": False, "showAs": "busy",
     "start": {"dateTime": "2026-12-11T14:30:00", "timeZone": "E. Australia Standard Time"},
     "end": {"dateTime": "2026-12-11T15:15:00", "timeZone": "E. Australia Standard Time"}},
    {"subject": "Focus time", "isAllDay": False, "showAs": "free",
     "start": {"dateTime": "2026-12-11T14:00:00", "timeZone": "E. Australia Standard Time"},
     "end": {"dateTime": "2026-12-11T16:00:00", "timeZone": "E. Australia Standard Time"}},
]}


class FakeAuth:
    def __init__(self):
        self.asked = []

    async def token(self, scopes=None):
        self.asked.append(scopes)
        return "tok"

    def account(self):
        return "craig@v.dev"


def setup(day_events=BUSY_FRIDAY, made=None):
    calls = []

    async def fetch(method, url, headers, body):
        calls.append((method, unquote(url), headers, body))
        if method == "POST":
            return 201, {}, made or {"id": "new"}
        return 200, {}, day_events
    auth = FakeAuth()
    return Calendar(Graph(auth, fetch), now=lambda: NOW), calls, auth


def run(coro):
    return asyncio.run(coro)


def test_a_meeting_is_planned_with_clashes_invites_and_teams():
    cal, calls, _ = setup()
    plan = run(plan_event(cal, "Design review", FRIDAY, "3pm", "", 30, "Boardroom",
                          "Sam@V.dev, ronan@x.example sam@v.dev", "Bring the mock-ups", True))
    p = plan.payload
    assert p["subject"] == "Design review" and p["isAllDay"] is False
    assert p["start"] == {"dateTime": "2026-12-11T15:00:00", "timeZone": "E. Australia Standard Time"}
    assert p["end"]["dateTime"] == "2026-12-11T15:30:00"
    assert [a["emailAddress"]["address"] for a in p["attendees"]] == ["sam@v.dev", "ronan@x.example"]
    assert p["isOnlineMeeting"] and p["onlineMeetingProvider"] == "teamsForBusiness"
    assert p["location"]["displayName"] == "Boardroom" and p["body"]["content"] == "Bring the mock-ups"
    assert p["transactionId"]
    assert plan.card_title == "Add to calendar: Design review"
    assert "When: Fri 11 Dec 2026, 3:00 pm to 3:30 pm (Brisbane)" in plan.card_body
    assert "Approving sends them an Outlook invitation from your account." in plan.card_body
    assert "Clashes with: Stand-up" in plan.card_body and "Focus time" not in plan.card_body
    assert "inviting 2 people" in plan.said and "clashes with Stand-up" in plan.said
    assert all(c[0] == "GET" for c in calls)                  # planning never writes


def test_all_day_default_hour_and_what_gets_refused():
    cal, _, _ = setup(day_events={"value": []})
    plan = run(plan_event(cal, "Mum's birthday", FRIDAY))
    assert plan.payload["isAllDay"] is True
    assert plan.payload["start"]["dateTime"] == "2026-12-11T00:00:00"
    assert plan.payload["end"]["dateTime"] == "2026-12-12T00:00:00"
    assert "attendees" not in plan.payload and "all day" in plan.card_body
    assert "Clashes" not in plan.card_body
    hour = run(plan_event(cal, "Dentist", FRIDAY, "09:30"))
    assert hour.payload["end"]["dateTime"] == "2026-12-11T10:30:00"
    for args, words in [(("", FRIDAY), "called"),
                        (("Old", date(2026, 12, 1)), "already passed"),
                        (("Back to front", FRIDAY, "3pm", "2pm"), "end before it starts"),
                        (("Late", FRIDAY, "23:30", "", 120), "past midnight"),
                        (("Lunch", FRIDAY, "12:00", "", 0, "", "Sam"), "email addresses")]:
        with pytest.raises(ValueError, match=words):
            run(plan_event(cal, *args))


def test_only_approving_creates_it_and_cards_survive_a_restart(tmp_path):
    cal, calls, auth = setup(made={"id": "e1", "onlineMeeting": {"joinUrl": "https://t"}})
    shown = []

    async def show(card):
        shown.append(card)
    store = tmp_path / "approvals.json"
    gate = ApprovalGate(store=store)
    gate.register(EVENT_KIND, rebuild_event(cal))
    tools = ToolBox(None, show, approvals=gate, calendar=cal)
    tools._today = lambda: TODAY
    said = run(tools.run("calendar_add_event", {
        "title": "Design review", "date": "2026-12-11", "start": "15:00", "end": "", "minutes": "",
        "location": "", "invitees": "sam@v.dev", "notes": "", "teams": True}))
    assert said.startswith("An approval card is up: Design review, Friday the eleventh")
    assert "no invitation goes out until Sir approves" in said
    assert len(shown) == 1 and not any(c[0] == "POST" for c in calls)
    # A restart: the card comes back and still works
    gate2 = ApprovalGate(store=store)
    gate2.register(EVENT_KIND, rebuild_event(cal))
    assert gate2.restore() == 1
    result = run(gate2.decide(shown[0].card_id, "approve"))
    assert "Added to your calendar: Design review." in result
    assert "Invitations sent to 1." in result and "Teams link" in result
    posts = [c for c in calls if c[0] == "POST"]
    assert len(posts) == 1 and posts[0][1].endswith("/me/events")
    assert posts[0][3]["subject"] == "Design review"
    assert auth.asked[-1] == CALENDAR_WRITE_SCOPES and CALENDAR_SCOPES in auth.asked


def test_rejecting_adds_nothing_and_bad_input_is_explained():
    cal, calls, _ = setup()

    async def show(card):
        pass
    gate = ApprovalGate()
    tools = ToolBox(None, show, approvals=gate, calendar=cal)
    tools._today = lambda: TODAY
    run(tools.run("calendar_add_event", {"title": "X", "date": "friday", "start": "10am"}))
    card = gate.pending()[0]
    run(gate.decide(card.card_id, "reject"))
    assert not any(c[0] == "POST" for c in calls)
    assert run(tools.run("calendar_add_event", {"title": "X", "date": ""})) == (
        "Which day should it go on?")
    assert "couldn't read the date 'someday'" in run(tools.run(
        "calendar_add_event", {"title": "X", "date": "someday"}))
    assert "email addresses" in run(tools.run("calendar_add_event", {
        "title": "X", "date": "friday", "invitees": "Sam Smith"}))
    assert run(ToolBox(None, show, approvals=gate).run(
        "calendar_add_event", {"title": "X", "date": "friday"})) == (
        "The Outlook calendar isn't connected here.")


def test_create_action_reports_microsoft_refusing():
    async def fetch(method, url, headers, body):
        return 403, {}, {"error": {"message": "Access is denied."}}
    cal = Calendar(Graph(FakeAuth(), fetch), now=lambda: NOW)
    out = run(create_action(cal, {"subject": "X"})())
    assert "refused" in out and "Access is denied." in out


def test_the_tool_is_findable_valid_and_in_the_prompt():
    tool = next(t for t in REQUEST_TOOLS if t.get("name") == "calendar_add_event")
    assert tool["defer_loading"] and "approval card" in tool["description"]
    assert tool_schema_problems(REQUEST_TOOLS) == []
    prompt = " ".join(SYSTEM_PROMPT.split())
    assert "use calendar_add_event" in prompt and "never guess an address" in prompt
    assert "you can only read the calendar" not in prompt
