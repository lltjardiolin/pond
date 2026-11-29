"""Release 3.8 Task 6: the 07:00 morning plan sees the owner's busy times; the owner's Claude/ChatGPT reads their
calendar.

The morning run gets busy blocks only: start and end times and "all day", written by the app, never
a title, location, description or guest. They cannot steer the orchestrator or carry a meeting's content, so the run is
not marked `calendar` and every agent still gets its plan items. A sync failure never fails the run (no block).

The connector's `calendar` tool is read-only, for an owner's own connection, and runs the orchestrator's calendar_events
(same limits, same <agent_content> wrapping); the connection then keeps the mark calendar:<owner>, so whatever it later
asks for an agent (message_agent) meets the calendar rule. No test reaches Google: calendar_google.HTTP is a
FakeGoogle."""
import json
import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from mcp.server.mcpserver.exceptions import ToolError as McpToolError

from uacc import agent_tools, calendar, connector, connector_auth, daily_runs, vault
from uacc.agent_tools import calendar_label, calendar_refusal_text
from uacc.timeutil import LOCAL_TZ, at_local, local_date

from .conftest import insert_person
from .test_daily_runs import _approve, _morning, _plan_cards, _rows, owner, orch, online  # noqa: F401
from .test_leads_webhook import _connection
from .test_webhook import ctx, echo  # noqa: F401

SECRET = "Secret board meeting with Northgate Corp"
PLACE = "Riverside HQ room 12"
NOTES = "Bring the merger terms"
GUEST = "guest@example.com"
BUSY_LINE = "Owner is busy at the times in owner_busy: plan nothing that needs them then."
OWNER_ONLY = "The calendar is only for an owner's own connection."


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):  # the same key file the google fixture uses
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture(autouse=True)
def _cap(monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)


def _timed(day: date, start: str, end: str, **extra) -> dict:
    s, e = at_local(day, time.fromisoformat(start)), at_local(day, time.fromisoformat(end))
    return {"summary": "Meeting", "start": {"dateTime": s.isoformat()}, "end": {"dateTime": e.isoformat()}, **extra}


def _secret_event(day: date, start="10:00", end="11:00") -> dict:
    return _timed(day, start, end, summary=SECRET, location=PLACE, description=NOTES,
                  attendees=[{"email": GUEST, "displayName": "Ana Guest"}])


def _no_event_text(blob) -> None:
    text = json.dumps(blob, default=str)
    for word in (SECRET, "Northgate", PLACE, NOTES, GUEST, "Ana Guest"):
        assert word not in text, word


async def _daily_turns(app, uid):
    return await _rows(app, """select t.question, t.answer, t.steps, t.tainted_by, t.error from orchestrator_turns t
                               join daily_threads d on d.thread_id = t.thread_id where d.user_id = %s""", uid)


# --- the context (pure) ----------------------------------------------------------------------------------------------

def test_busy_text_takes_real_times_only():
    """Task 6 parked: 00:00-23:59 and 24:00 (a block that runs to midnight); never 24:01-24:59 or 25:00."""
    ok = [{"start": "00:00", "end": "23:59"}, {"start": "23:00", "end": "24:00"}]
    assert daily_runs.busy_text(ok) == "00:00\u201323:59; 23:00\u201324:00"
    bad = [{"start": "23:00", "end": "24:01"}, {"start": "24:30", "end": "24:59"}, {"start": "25:00", "end": "26:00"}]
    assert daily_runs.busy_text(bad) == "(none)"


def test_morning_context_and_prompt_busy_text():
    agents = [{"agent": "Wren"}]
    busy = [{"start": "10:00", "end": "11:00"}, {"start": "15:00", "end": "15:30"}, {"all_day": True}]
    text = daily_runs.morning_context(agents, {}, report=None, busy=busy)
    assert "<owner_busy>10:00–11:00; 15:00–15:30; all day</owner_busy>" in text
    assert len(text) <= daily_runs.CONTEXT_CHARS
    # without busy times (not connected, or not ok) the context is exactly as before
    assert daily_runs.morning_context(agents, {}, report=None) == \
        daily_runs.morning_context(agents, {}, report=None, busy=None)
    assert "owner_busy" not in daily_runs.morning_context(agents, {}, report=None)
    assert "<owner_busy>(none)</owner_busy>" in daily_runs.morning_context(agents, {}, report=None, busy=[])
    # a day of many small meetings is cut, and says so
    many = [{"start": f"{h:02d}:{m:02d}", "end": f"{h:02d}:{m + 1:02d}"} for h in range(24) for m in (0, 30)]
    cut = daily_runs.morning_context(agents, {}, report=None, busy=many)
    assert f"(cut, {len(many) - daily_runs.BUSY_MAX} more)" in cut
    # the prompt says what the block means only when it is there
    assert BUSY_LINE in daily_runs.morning_prompt(agents, email=False, busy=True)
    assert BUSY_LINE not in daily_runs.morning_prompt(agents, email=False)
    assert len(daily_runs.morning_prompt(agents, email=True, busy=True)) <= daily_runs.PROMPT_CHARS
    assert daily_runs.morning_prompt(agents, email=True, busy=True).endswith("was shortened to fit.")


# --- the morning run -------------------------------------------------------------------------------------------------

async def test_morning_context_has_busy_blocks_only(app, client, connected, google, owner, orch):  # noqa: F811
    today = datetime.now(LOCAL_TZ).date()
    google.add_event("primary", _secret_event(today))
    google.add_event("primary", _timed(today + timedelta(days=1), "15:00", "16:00", summary="Tomorrow's call"))
    status, clock = await _morning(app, owner, orch)
    assert status == "ok", orch.get("plan")
    (call,) = orch["calls"]
    assert "<owner_busy>10:00–11:00</owner_busy>" in call["prompt"]  # today only
    assert BUSY_LINE in call["prompt"]
    _no_event_text(call["prompt"])
    # the run stays untainted: busy times are the app's own words
    assert not agent_tools.calendar_taint(call["ctx"].tainted_by), call["ctx"].tainted_by
    assert call["ctx"].tainted_by == []
    (turn,) = await _daily_turns(app, owner["user_id"])
    assert turn["error"] is None
    assert not agent_tools.calendar_taint(turn["tainted_by"]), turn["tainted_by"]
    _no_event_text(turn)
    assert "<owner_busy>" not in turn["question"] and "10:00" not in turn["question"]  # context: never stored
    # an agent without access to the calendar still gets its plan items
    assert not await _rows(app, "select 1 from calendar_agent_access where user_id = %s", owner["user_id"])
    (card,) = await _plan_cards(app, owner["user_id"])
    assert not agent_tools.calendar_taint([card["taint_source"] or ""])
    r = await _approve(client, app, card["id"])
    assert r.status_code == 200, r.text
    (task,) = await _rows(app, "select * from tasks where proposal_id = %s", card["id"])
    assert [i["text"] for i in task["items"]][:1] == ["Review the open support tickets"]
    assert not [o for o in task["outside_sources"] or [] if o.startswith("calendar")]


async def test_morning_unchanged_when_not_connected(app, signed_in, owner, orch, monkeypatch):  # noqa: F811
    async def no_google(*a, **kw):
        raise AssertionError("no Google call without a connection")
    monkeypatch.setattr(calendar, "sync_user", no_google)
    status, _ = await _morning(app, owner, orch)
    assert status == "ok"
    (call,) = orch["calls"]
    assert "<owner_busy>" not in call["prompt"] and BUSY_LINE not in call["prompt"]


async def test_morning_reconnect_gives_no_block(app, connected, google, owner, orch):  # noqa: F811
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set status = 'reconnect' where user_id = %s",
                           (owner["user_id"],))
    status, _ = await _morning(app, owner, orch)
    assert status == "ok"
    assert "<owner_busy>" not in orch["calls"][0]["prompt"]


async def test_morning_sync_failure_does_not_fail_run(app, connected, google, owner, orch):  # noqa: F811
    today = datetime.now(LOCAL_TZ).date()
    google.add_event("primary", _secret_event(today))
    google.calendar_errors = {"primary": 503}  # Google does not answer: ensure_fresh says "error"
    status, _ = await _morning(app, owner, orch)
    assert status == "ok"
    assert "<owner_busy>" not in orch["calls"][0]["prompt"]


async def test_morning_google_error_escaping_does_not_fail_run(app, connected, google, owner, orch,  # noqa: F811
                                                               monkeypatch, caplog):
    async def boom(pool, user_id, now):
        raise calendar.GoogleError("unavailable")
    monkeypatch.setattr(calendar, "ensure_fresh", boom)
    with caplog.at_level(logging.INFO, logger="uacc.daily_runs"):
        status, _ = await _morning(app, owner, orch)
    assert status == "ok"
    assert "<owner_busy>" not in orch["calls"][0]["prompt"]
    lines = [r.getMessage() for r in caplog.records if "busy" in r.getMessage()]
    assert lines and str(owner["user_id"]) in lines[-1]
    assert (await _plan_cards(app, owner["user_id"]))  # the plan was still made


# --- the connector's calendar tool -----------------------------------------------------------------------------------

def _today() -> date:
    return local_date(datetime.now(UTC))


async def test_connector_calendar_tool_owner_only_and_marks_connection(app, connected, google, ctx):  # noqa: F811
    uid = ctx.user_id
    google.add_event("primary", _secret_event(_today() + timedelta(days=1)))
    link = await _connection(app, ctx)
    out = await connector._calendar(app, link, {"from": None, "to": None, "query": None})
    (ev,) = out["events"]
    assert ev["title"] == f"<agent_content>{SECRET}</agent_content>"
    assert ev["location"] == f"<agent_content>{PLACE}</agent_content>"
    assert ev["attendees"] == 1 and GUEST not in json.dumps(out)
    assert out["range"] == {"from": _today().isoformat(), "to": (_today() + timedelta(days=7)).isoformat()}
    # the connection keeps whose calendar it read
    (row,) = await _rows(app, "select outside_sources from connections where id = %s", uuid.UUID(link.connection_id))
    assert row["outside_sources"] == [calendar_label(uid)]
    assert await connector.connection_origins(app, link) == [calendar_label(uid)]
    # so a message from that connection to an agent without the grant is refused, and no card is made
    with pytest.raises(McpToolError) as err:
        await connector._message_agent(app, link, "Wren", "Prep", "Prepare the notes for the board meeting")
    assert calendar_refusal_text("Wren") in str(err.value)
    assert not await _rows(app, "select 1 from proposals where user_id = %s and title = 'Prep'", uid)
    # same limits as the orchestrator's tool
    with pytest.raises(McpToolError) as err:
        await connector._calendar(app, link, {"from": _today().isoformat(),
                                              "to": (_today() + timedelta(days=40)).isoformat()})
    assert f"at most {calendar.RANGE_DAYS_MAX} days" in str(err.value)


async def test_connector_calendar_tool_refuses_a_member(app, google):
    person = await insert_person(app, "member", "Member")
    from .conftest import connect_user
    await connect_user(app, google, person["user_id"], email="member@example.com")
    google.add_event("primary", _secret_event(_today() + timedelta(days=1)))
    fake_ctx = type("C", (), {"user_id": person["user_id"], "device_id": person["device_id"]})()
    link = await _connection(app, fake_ctx)
    with pytest.raises(McpToolError) as err:
        await connector._calendar(app, link, {})
    assert str(err.value) == OWNER_ONLY
    (row,) = await _rows(app, "select outside_sources from connections where id = %s", uuid.UUID(link.connection_id))
    assert not row["outside_sources"]
    assert not [r for r in google.requests if "/events" in r.url.path]  # refused before anything was read


async def test_connector_calendar_not_connected(app, signed_in, google, ctx):  # noqa: F811
    link = await _connection(app, ctx)
    with pytest.raises(McpToolError) as err:
        await connector._calendar(app, link, {})
    assert str(err.value) == agent_tools.CALENDAR_NOT_CONNECTED


def test_connector_lists_13_tools(settings):
    assert len(connector_auth.CONNECTOR_TOOLS) == 13 and "calendar" in connector_auth.CONNECTOR_TOOLS
    server = connector.build_server(None, connector.Runtime(settings))
    tools = {t.name: t for t in server._tool_manager.list_tools()}
    assert set(tools) == set(connector_auth.CONNECTOR_TOOLS)
    cal = tools["calendar"]
    assert cal.annotations.read_only_hint is True and cal.annotations.destructive_hint is False
    assert set(cal.parameters["properties"]) == {"from", "to", "query"}
    assert not set(tools) & agent_tools.CALENDAR_WRITE_TOOLS
    assert not {n for n in tools if "event" in n or "share" in n}
