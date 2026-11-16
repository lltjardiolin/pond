"""Release 3 Task 2: card kinds and snooze, reminders (tool, API, firing), tracker snooze, Decisions.

Snooze presets and reminder times are local wall time (UTC+8); every preset test drives a fake clock, including
around midnight (where the local date differs from the UTC date) and Sunday -> Monday."""
import hashlib
import secrets as pysecrets
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from uacc import agent_tools, reminders, vault
from uacc.api import orchestrator_routes, proposal_routes
from uacc.orchestrator import Evidence
from uacc.timeutil import LOCAL_TZ

H = {"x-uacc-request": "1"}


def _m(y, mo, d, h=0, mi=0):
    return datetime(2026 if y is None else y, mo, d, h, mi, tzinfo=LOCAL_TZ)


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else None


async def _other_user(app):
    return (await _rows(app, "insert into users (display_name, role) values ('Other', 'owner') returning id"))[0]["id"]


@pytest.fixture
async def online(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
        await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                           "and authority in ('orchestrator', 'card')")
        await conn.execute("update tasks set execution_state = 'failed' where execution_state in ('queued', 'running')")


@pytest.fixture
async def thread(app, signed_in):
    t = (await _rows(app, "insert into orchestrator_threads (user_id, title) values (%s, 'R3') returning id",
                     signed_in["user_id"]))[0]["id"]
    turn = (await _rows(app, """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
                                values (%s, %s, 'm', 'q', %s) returning id""",
                        signed_in["user_id"], signed_in["device_id"], t))[0]["id"]
    return {"thread_id": t, "turn_id": turn, **signed_in}


async def _card(app, t, *, kind="agent_message", expires_in=timedelta(hours=24), age=timedelta(0), title="Send quote",
                user_id=None):
    nonce = pysecrets.token_urlsafe(24)
    agent = kind == "agent_message"
    row = (await _rows(
        app,
        """insert into proposals (user_id, turn_id, integration_id, profile_key, title, instructions, nonce_hash,
               nonce_ciphertext, status, expires_at, effect, reason, thread_id, kind, payload, created_at)
           values (%s, %s, %s, %s, %s, 'Email the quote to the client', %s, %s, 'proposed', %s, 'external', 'outside',
                   %s, %s, '{"x": 1}', %s) returning id""",
        user_id or t["user_id"], t["turn_id"] if agent else None, "hermes-test" if agent else None,
        "wren" if agent else None, title, hashlib.sha256(nonce.encode()).digest(), vault.encrypt(nonce),
        datetime.now(UTC) + expires_in, t["thread_id"], kind, datetime.now(UTC) - age))[0]
    return {"id": str(row["id"]), "nonce": nonce}


# --- presets (pure, fake clock) -------------------------------------------------------------------------------------

def test_snooze_presets_in_local_time():
    now = _m(None, 11, 10, 14, 0)  # Tuesday 14:00 local
    assert reminders.snooze_until("1h", now) == now + timedelta(hours=1)
    assert reminders.snooze_until("evening", now) == _m(None, 11, 10, 18, 0)
    assert reminders.snooze_until("tomorrow", now) == _m(None, 11, 11, 9, 0)
    assert reminders.snooze_until("monday", now) == _m(None, 11, 16, 9, 0)
    # evening already past -> tomorrow 18:00
    assert reminders.snooze_until("evening", _m(None, 11, 10, 18, 0)) == _m(None, 11, 11, 18, 0)
    assert reminders.snooze_until("evening", _m(None, 11, 10, 17, 59)) == _m(None, 11, 10, 18, 0)


def test_snooze_presets_use_the_local_date_not_utc_around_midnight():
    # 23:30 UTC on Nov 10 is 07:30 local on Nov 11 (Wednesday)
    now = datetime(2026, 11, 10, 23, 30, tzinfo=UTC)
    assert reminders.snooze_until("tomorrow", now) == _m(None, 11, 12, 9, 0)
    assert reminders.snooze_until("evening", now) == _m(None, 11, 11, 18, 0)
    # 15:59 UTC Nov 10 = 23:59 local Nov 10; one minute later it is Nov 11 in local
    late = datetime(2026, 11, 10, 15, 59, tzinfo=UTC)
    assert reminders.snooze_until("tomorrow", late) == _m(None, 11, 11, 9, 0)
    assert reminders.snooze_until("tomorrow", late + timedelta(minutes=1)) == _m(None, 11, 12, 9, 0)
    assert reminders.snooze_until("evening", late) == _m(None, 11, 11, 18, 0)


def test_monday_preset_sunday_and_monday():
    assert reminders.snooze_until("monday", _m(None, 11, 15, 23, 30)) == _m(None, 11, 16, 9, 0)  # Sunday night
    # Sunday 16:30 UTC = Monday 00:30 local: "next Monday" is a week later
    assert reminders.snooze_until("monday", datetime(2026, 11, 15, 16, 30, tzinfo=UTC)) == _m(None, 11, 23, 9, 0)
    assert reminders.snooze_until("monday", _m(None, 11, 16, 8, 0)) == _m(None, 11, 23, 9, 0)


def test_snooze_iso_must_be_future_and_within_30_days():
    now = _m(None, 11, 10, 14, 0)
    assert reminders.snooze_until("2026-11-12T15:30", now) == _m(None, 11, 12, 15, 30)  # naive = local
    assert reminders.snooze_until("2026-11-12T07:30:00Z", now) == _m(None, 11, 12, 15, 30)
    for bad in ("2026-11-10T13:59", "2026-11-10T14:00", "2026-12-11T14:01", "soon", "", "2026-13-01T00:00",
                "2026-11-12"):
        with pytest.raises(ValueError):
            reminders.snooze_until(bad, now)
    assert reminders.snooze_until("2026-12-10T14:00", now) == now + timedelta(days=30)


def test_parse_due_defaults_to_0900_local():
    now = _m(None, 11, 10, 8, 0)  # Tuesday 08:00
    assert reminders.parse_due(None, now) == _m(None, 11, 10, 9, 0)
    assert reminders.parse_due(None, _m(None, 11, 10, 9, 0)) == _m(None, 11, 11, 9, 0)
    assert reminders.parse_due("2026-11-17", now) == _m(None, 11, 17, 9, 0)
    assert reminders.parse_due("monday", now) == _m(None, 11, 16, 9, 0)
    assert reminders.parse_due("Friday 15:00", now) == _m(None, 11, 13, 15, 0)
    assert reminders.parse_due("tomorrow", now) == _m(None, 11, 11, 9, 0)
    assert reminders.parse_due("today 17:30", now) == _m(None, 11, 10, 17, 30)
    assert reminders.parse_due("2026-11-17T14:15", now) == _m(None, 11, 17, 14, 15)
    for bad in ("today 07:00", "2026-11-09", "2028-01-01", "someday", "monday 25:00"):
        with pytest.raises(ValueError):
            reminders.parse_due(bad, now)
    assert reminders.label(_m(None, 11, 16, 9, 0)) == "Monday 16 Nov, 09:00"
    assert reminders.label(datetime(2026, 11, 16, 1, 0, tzinfo=UTC)) == "Monday 16 Nov, 09:00"


# --- migration: kinds ----------------------------------------------------------------------------------------------

async def test_agent_message_cards_still_need_their_target(app, thread):
    with pytest.raises(psycopg.errors.CheckViolation):
        await _rows(app, """insert into proposals (user_id, title, instructions, nonce_hash, nonce_ciphertext,
                                status, expires_at) values (%s, 't', 'i', '\\x00', '\\x00', 'proposed', now())""",
                    thread["user_id"])
    with pytest.raises(psycopg.errors.CheckViolation):
        await _card(app, thread, kind="coffee")
    c = await _card(app, thread, kind="email_send")  # other kinds need no agent or turn
    (row,) = await _rows(app, "select kind, payload, integration_id from proposals where id = %s", c["id"])
    assert row == {"kind": "email_send", "payload": {"x": 1}, "integration_id": None}


async def test_existing_agent_card_unchanged(app, client, thread, online):
    c = await _card(app, thread)
    r = await client.get(f"/api/v2/proposals/{c['id']}")
    assert r.json()["kind"] == "agent_message" and r.json()["ask_again"] is False and r.json()["snoozed_until"] is None
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"ok", "task_id", "can_send"}  # Release 3.1: says when the agent is busy
    (task,) = await _rows(app, "select proposal_id, origin from tasks where id = %s", r.json()["task_id"])
    assert str(task["proposal_id"]) == c["id"] and task["origin"] == "orchestrator"


@pytest.mark.parametrize("kind", ["email_send", "playbook", "morning_plan", "reminder"])
async def test_other_kinds_are_refused_until_their_approver_exists(app, client, thread, online, kind):
    c = await _card(app, thread, kind=kind)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 409
    if kind == "reminder":
        assert "done or snoozed" in r.json()["detail"]
    (p,) = await _rows(app, "select status from proposals where id = %s", c["id"])
    assert p["status"] == "proposed"
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", c["id"])


async def test_registered_approver_is_used(app, client, thread, online, monkeypatch):
    c = await _card(app, thread, kind="playbook")
    seen = []

    async def approve_playbook(conn, principal, p, opts):
        seen.append((p["kind"], opts.get("confirm")))
        await proposal_routes.consume_card(conn, principal, p)
        return {"playbook_version": 2}
    monkeypatch.setitem(proposal_routes.APPROVERS, "playbook", approve_playbook)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 200 and r.json() == {"ok": True, "playbook_version": 2}
    (p,) = await _rows(app, "select status from proposals where id = %s", c["id"])
    assert seen == [("playbook", False)] and p["status"] == "approved"
    with pytest.raises(ValueError):
        proposal_routes.register_approver("reminder", approve_playbook)


# --- card snooze ---------------------------------------------------------------------------------------------------

async def test_snoozed_card_leaves_decisions_until_due(app, client, thread):
    c = await _card(app, thread)
    d = (await client.get("/api/v2/decisions")).json()
    assert c["id"] in [x["id"] for x in d["data"]]
    r = await client.post(f"/api/v2/proposals/{c['id']}/snooze", headers=H, json={"until": "1h"})
    assert r.status_code == 200, r.text
    assert r.json()["past_expiry"] is False and r.json()["card"]["snoozed"] is True
    d = (await client.get("/api/v2/decisions")).json()
    assert c["id"] not in [x["id"] for x in d["data"]]
    (s,) = [x for x in d["snoozed"] if x["id"] == c["id"]]
    assert s["snoozed"] is True and s["thread_id"] == str(thread["thread_id"]) and "taint_source" in s
    await _rows(app, "update proposals set snoozed_until = now() - interval '1 second' where id = %s", c["id"])
    d = (await client.get("/api/v2/decisions")).json()
    card = next(x for x in d["data"] if x["id"] == c["id"])
    assert card["snoozed"] is False and card["nonce"] == c["nonce"]
    assert c["id"] not in [x["id"] for x in d["snoozed"]]
    assert {"effect", "reason", "taint_source", "batch_id", "thread_id"} <= card.keys()


async def test_review_focus_3_snoozed_to_monday_comes_back_expired(app, client, thread, online):
    """A card snoozed to next Monday -> comes back "Expired: ask again", approve returns 409, no task created."""
    c = await _card(app, thread, expires_in=timedelta(hours=1), age=timedelta(hours=23))
    r = await client.post(f"/api/v2/proposals/{c['id']}/snooze", headers=H, json={"until": "monday"})
    assert r.status_code == 200 and r.json()["past_expiry"] is True
    until = datetime.fromisoformat(r.json()["snoozed_until"])
    assert until.astimezone(LOCAL_TZ).weekday() == 0 and until.astimezone(LOCAL_TZ).hour == 9
    # Time passes to Monday 09:00: move the card's clock back instead of the server's
    shift = until - datetime.now(UTC) + timedelta(minutes=1)
    await _rows(app, """update proposals set created_at = created_at - %s, expires_at = expires_at - %s,
                            snoozed_until = snoozed_until - %s where id = %s""", shift, shift, shift, c["id"])
    card = (await client.get(f"/api/v2/proposals/{c['id']}")).json()
    assert card["status"] == "expired" and card["ask_again"] is True and card["label"] == "Expired: ask again"
    assert card["nonce"] is None
    d = (await client.get("/api/v2/decisions")).json()
    assert c["id"] not in [x["id"] for x in d["data"]]
    assert c["id"] in [x["id"] for x in d["ask_again"]]
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 409
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", c["id"])
    # Snoozing it again is refused; clearing it takes it off the list
    r = await client.post(f"/api/v2/proposals/{c['id']}/snooze", headers=H, json={"until": "1h"})
    assert r.status_code == 409
    r = await client.post(f"/api/v2/proposals/{c['id']}/clear", headers=H)
    assert r.status_code == 200
    d = (await client.get("/api/v2/decisions")).json()
    assert c["id"] not in [x["id"] for x in d["ask_again"]]
    assert (await client.post(f"/api/v2/proposals/{c['id']}/clear", headers=H)).status_code == 409


async def test_expired_while_snoozed_stays_hidden_until_snooze_ends(app, client, thread):
    c = await _card(app, thread)
    await _rows(app, """update proposals set expires_at = now() - interval '1 minute',
                            snoozed_until = now() + interval '1 hour' where id = %s""", c["id"])
    d = (await client.get("/api/v2/decisions")).json()
    assert c["id"] not in [x["id"] for x in d["data"] + d["ask_again"]]


async def test_card_snooze_validation_and_foreign_404(app, client, thread):
    c = await _card(app, thread)
    for bad in ({"until": "later"}, {"until": "2020-01-01T00:00"}, {}):
        r = await client.post(f"/api/v2/proposals/{c['id']}/snooze", headers=H, json=bad)
        assert r.status_code == 422, (bad, r.text)
    other = await _other_user(app)
    foreign = await _card(app, thread, kind="email_send", user_id=other)
    r = await client.post(f"/api/v2/proposals/{foreign['id']}/snooze", headers=H, json={"until": "1h"})
    assert r.status_code == 404
    assert (await client.post(f"/api/v2/proposals/{foreign['id']}/clear", headers=H)).status_code == 404
    assert (await client.post(f"/api/v2/proposals/{c['id']}/snooze", json={"until": "1h"})).status_code == 403
    d = (await client.get("/api/v2/decisions")).json()
    assert foreign["id"] not in [x["id"] for x in d["data"]]


async def test_decisions_oldest_first_with_ages_and_count(app, client, thread):
    await _rows(app, "update proposals set status = 'dismissed' where user_id = %s and status = 'proposed'",
                thread["user_id"])
    new = await _card(app, thread, title="new")
    old = await _card(app, thread, kind="email_send", age=timedelta(hours=5), expires_in=timedelta(hours=19))
    d = (await client.get("/api/v2/decisions")).json()
    assert [x["id"] for x in d["data"]] == [old["id"], new["id"]] and d["count"] == 2
    assert (await client.get("/api/v2/decisions/count")).json() == {"count": 2}
    first = d["data"][0]
    assert first["kind"] == "email_send" and first["integration_id"] is None and first["turn_id"] is None
    assert 5 * 3600 - 60 <= first["age_s"] <= 5 * 3600 + 60
    assert 19 * 3600 - 60 <= first["expires_in_s"] <= 19 * 3600 + 60


# --- reminders -----------------------------------------------------------------------------------------------------

def _ctx(app, t):
    return agent_tools.TurnContext(pool=app.state.pool, registry=app.state.registry, hermes=None,
                                   user_id=t["user_id"], device_id=t["device_id"], thread_id=t["thread_id"],
                                   turn_id=t["turn_id"], evidence=Evidence())


async def test_create_reminder_tool(app, thread, monkeypatch):
    monkeypatch.setattr(reminders, "now", lambda: _m(None, 11, 13, 10, 0))  # Friday 10:00 local
    ctx = _ctx(app, thread)
    out = await agent_tools.call_tool(ctx, "create_reminder", {"text": "Call Mark", "due_at": "monday"})
    assert out["reminder"] is True and out["due"] == "Monday 16 Nov, 09:00", out
    assert ctx.steps[-1]["ok"] and ctx.steps[-1]["summary"] == "Reminder set for Monday 16 Nov, 09:00"
    (row,) = await _rows(app, "select user_id, text, due_at, status, thread_id from reminders where id = %s",
                         out["reminder_id"])
    assert row["text"] == "Call Mark" and row["status"] == "open" and row["due_at"] == _m(None, 11, 16, 9, 0)
    assert row["thread_id"] == thread["thread_id"] and row["user_id"] == thread["user_id"]
    out = await agent_tools.call_tool(ctx, "create_reminder", {"text": "Send Mark the proposal"})
    assert out["due"] == "Saturday 14 Nov, 09:00"
    out = await agent_tools.call_tool(ctx, "create_reminder", {"text": "x", "due_at": "yesterday-ish"})
    assert "error" in out
    out = await agent_tools.call_tool(ctx, "create_reminder", {"text": "  \n "})
    assert "error" in out


def test_create_reminder_tool_sets():
    t = agent_tools.TOOLS["create_reminder"]
    assert t.effect == agent_tools.Effect.INTERNAL
    assert "create_reminder" in agent_tools.AGENT_TOOLS and "create_reminder" not in agent_tools.CHAT_TOOLS
    assert "create_reminder" in orchestrator_routes.NON_TAINTING_TOOLS
    assert t.input_schema["required"] == ["text"]


async def test_chat_cannot_create_reminders(app, thread):
    ctx = _ctx(app, thread)
    ctx.chat = "claude"
    out = await agent_tools.call_tool(ctx, "create_reminder", {"text": "Call Mark"})
    assert "error" in out and "not available in Chat" in out["error"]


async def _reminder(app, user_id, text="Call Mark", due=None, status="open"):
    return (await _rows(app, """insert into reminders (user_id, text, due_at, status) values (%s, %s, %s, %s)
                               returning id""", user_id, text, due or datetime.now(UTC) + timedelta(days=1),
                        status))[0]["id"]


async def _notes(app, user_id):
    return await _rows(app, "select kind, title, dedupe_key, link from notifications where user_id = %s and "
                            "kind = 'reminder' order by id", user_id)


async def test_reminder_fires_once_and_again_after_snooze(app, signed_in):
    uid = signed_in["user_id"]
    await _rows(app, "update reminders set status = 'done' where status = 'open'")  # counts below are exact
    due = _m(None, 11, 20, 9, 0)
    rid = await _reminder(app, uid, due=due)
    pool = app.state.pool
    assert await reminders.fire_due(pool, due - timedelta(seconds=1)) == 0
    assert await reminders.fire_due(pool, due) == 1
    assert await reminders.fire_due(pool, due + timedelta(seconds=30)) == 0
    notes = await _notes(app, uid)
    assert len(notes) == 1 and notes[0]["title"] == "Reminder: Call Mark"
    assert notes[0]["link"] == {"reminder_id": str(rid)}
    async with pool.connection() as conn:
        await reminders.snooze(conn, uid, rid, due + timedelta(hours=1))
    assert await reminders.fire_due(pool, due + timedelta(minutes=30)) == 0
    assert await reminders.fire_due(pool, due + timedelta(hours=1)) == 1
    assert await reminders.fire_due(pool, due + timedelta(hours=2)) == 0
    notes = await _notes(app, uid)
    assert len(notes) == 2 and notes[0]["dedupe_key"] != notes[1]["dedupe_key"]
    # done and deleted reminders never fire
    done = await _reminder(app, uid, due=due, status="done")
    gone = await _reminder(app, uid, due=due, status="deleted")
    assert await reminders.fire_due(pool, due + timedelta(days=1)) == 0
    notes = str(await _notes(app, uid))
    assert str(done) not in notes and str(gone) not in notes


async def test_reminder_firing_is_a_registered_scheduler_job(app):
    assert "reminders.fire" in app.state.scheduler._intervals


async def test_reminder_api(app, client, signed_in, monkeypatch):
    now = datetime.now(UTC)
    r = await client.post("/api/v2/reminders", headers=H, json={"text": "Pay BIR", "due_at": "tomorrow 10:00"})
    assert r.status_code == 200, r.text
    rem = r.json()
    assert rem["status"] == "open" and rem["due"] is False and rem["due_label"].endswith(", 10:00")
    rid = rem["id"]
    r = await client.patch(f"/api/v2/reminders/{rid}", headers=H, json={"text": "Pay BIR 2551Q"})
    assert r.json()["text"] == "Pay BIR 2551Q"
    iso = (now + timedelta(days=3)).astimezone(LOCAL_TZ).replace(second=0, microsecond=0)
    r = await client.patch(f"/api/v2/reminders/{rid}", headers=H, json={"due_at": iso.strftime("%Y-%m-%dT%H:%M")})
    assert datetime.fromisoformat(r.json()["due_at"]) == iso
    assert (await client.patch(f"/api/v2/reminders/{rid}", headers=H, json={"due_at": "2020-01-01"})).status_code == 422
    # due now -> listed as due; snooze moves it; done closes it
    await _rows(app, "update reminders set due_at = now() - interval '5 minutes' where id = %s", rid)
    listed = (await client.get("/api/v2/reminders")).json()["data"]
    mine = next(x for x in listed if x["id"] == rid)
    assert mine["due"] is True
    r = await client.post(f"/api/v2/reminders/{rid}/snooze", headers=H, json={"until": "evening"})
    assert r.status_code == 200 and r.json()["due"] is False and r.json()["snoozed_until"]
    # editing the time clears the snooze
    r = await client.patch(f"/api/v2/reminders/{rid}", headers=H, json={"due_at": "tomorrow"})
    assert r.json()["snoozed_until"] is None
    r = await client.post(f"/api/v2/reminders/{rid}/done", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["done_at"]
    assert (await client.post(f"/api/v2/reminders/{rid}/done", headers=H)).status_code == 409
    assert rid not in [x["id"] for x in (await client.get("/api/v2/reminders")).json()["data"]]
    assert rid in [x["id"] for x in (await client.get("/api/v2/reminders?status=done")).json()["data"]]
    r = await client.delete(f"/api/v2/reminders/{rid}", headers=H)
    assert r.status_code == 200
    assert rid not in [x["id"] for x in (await client.get("/api/v2/reminders?status=all")).json()["data"]]
    assert (await client.get("/api/v2/reminders?status=bogus")).status_code == 422
    assert (await client.post("/api/v2/reminders", headers=H, json={"text": ""})).status_code == 422


async def test_reminder_api_foreign_is_404(app, client, signed_in):
    other = await _other_user(app)
    rid = str(await _reminder(app, other))
    assert (await client.patch(f"/api/v2/reminders/{rid}", headers=H, json={"text": "x"})).status_code == 404
    assert (await client.delete(f"/api/v2/reminders/{rid}", headers=H)).status_code == 404
    assert (await client.post(f"/api/v2/reminders/{rid}/done", headers=H)).status_code == 404
    assert (await client.post(f"/api/v2/reminders/{rid}/snooze", headers=H, json={"until": "1h"})).status_code == 404
    assert rid not in [x["id"] for x in (await client.get("/api/v2/reminders?status=all")).json()["data"]]
    (row,) = await _rows(app, "select text, status from reminders where id = %s", rid)
    assert row == {"text": "Call Mark", "status": "open"}
    assert (await client.post(f"/api/v2/reminders/{uuid.uuid4()}/done", headers=H)).status_code == 404


# --- tracker snooze ------------------------------------------------------------------------------------------------

async def test_task_snooze(app, client, signed_in):
    tid = (await _rows(app, """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, origin,
                                   tracker_state) values (%s, 'hermes-test', 'wren', 'g', 'Metro quote', 'orchestrator',
                                   'stuck') returning id""", signed_in["user_id"]))[0]["id"]
    r = await client.post(f"/api/v2/tasks/{tid}/snooze", headers=H, json={"until": "tomorrow"})
    assert r.status_code == 200, r.text
    until = datetime.fromisoformat(r.json()["snoozed_until"]).astimezone(LOCAL_TZ)
    assert until.hour == 9 and until.minute == 0
    (row,) = await _rows(app, "select snoozed_until from tasks where id = %s", tid)
    assert row["snoozed_until"] == until
    tracker = (await client.get("/api/v2/tracker")).json()["data"]
    assert next(x for x in tracker if x["id"] == str(tid))["snoozed_until"] is not None
    assert (await client.post(f"/api/v2/tasks/{tid}/snooze", headers=H, json={"until": "x"})).status_code == 422
    other = await _other_user(app)
    foreign = (await _rows(app, """insert into tasks (owner_user_id, integration_id, profile_key, goal, origin)
                                  values (%s, 'hermes-test', 'wren', 'g', 'orchestrator') returning id""", other))[0]
    r = await client.post(f"/api/v2/tasks/{foreign['id']}/snooze", headers=H, json={"until": "1h"})
    assert r.status_code == 404


# --- fix round 1 ----------------------------------------------------------------------------------------------------

async def test_i1_approver_that_forgets_to_consume_is_rolled_back(app, client, thread, online, monkeypatch):
    c = await _card(app, thread, kind="playbook")

    async def sloppy(conn, principal, p, opts):
        await conn.execute("update proposals set title = 'changed' where id = %s", (p["id"],))
        return {"done": True}
    monkeypatch.setitem(proposal_routes.APPROVERS, "playbook", sloppy)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 500
    (p,) = await _rows(app, "select status, title from proposals where id = %s", c["id"])
    assert p == {"status": "proposed", "title": "Send quote"}  # everything the approver did was undone


async def test_i1_daily_cap_applies_to_every_kind_before_its_approver(app, client, thread, online, monkeypatch):
    c = await _card(app, thread, kind="email_send")
    called = []

    async def approver(conn, principal, p, opts):
        called.append(1)
        await proposal_routes.consume_card(conn, principal, p)
        return {}
    monkeypatch.setitem(proposal_routes.APPROVERS, "email_send", approver)
    monkeypatch.setattr(proposal_routes, "DAILY_CARD_CAP", 0)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 429 and not called


async def test_i4_approver_gets_the_request_body(app, client, thread, online, monkeypatch):
    c = await _card(app, thread, kind="email_send")
    seen = []

    async def approver(conn, principal, p, opts):
        seen.append(opts)
        await proposal_routes.consume_card(conn, principal, p)
        return {"sent": True}
    monkeypatch.setitem(proposal_routes.APPROVERS, "email_send", approver)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H,
                          json={"nonce": c["nonce"], "confirm": True})
    assert r.status_code == 200 and seen == [{"nonce": c["nonce"], "confirm": True}]


def test_i2_now_line_is_local():
    from uacc import orchestrator
    assert orchestrator.now_line(datetime(2026, 11, 10, 23, 30, tzinfo=UTC)) == \
        '<now local="Wednesday 11 Nov 2026, 07:30" />\n'


async def test_i2_prompt_carries_the_local_now(app, client, signed_in):
    import json as _json

    import anthropic
    import httpx2
    import respx
    seen = []

    def handler(request):
        seen.append(_json.loads(request.content)["messages"][-1]["content"])
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "Noted."}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 2}})
    app.state.llm_http_client = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    try:
        await client.post("/api/v2/orchestrator/providers", headers=H,
                          json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
        before = datetime.now(UTC).astimezone(LOCAL_TZ)
        with respx.mock(assert_all_called=False) as router:
            router.route(host="hermes.test").respond(json={"data": [], "has_more": False})
            r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "remind me in 2 hours"})
        assert r.status_code == 200, r.text
    finally:
        del app.state.llm_http_client
    prompt = seen[0] if isinstance(seen[0], str) else " ".join(b.get("text", "") for b in seen[0])
    after = datetime.now(UTC).astimezone(LOCAL_TZ)  # the ask may straddle local midnight
    assert any(f'<now local="{n:%A} {n.day} {n:%b %Y}, ' in prompt for n in (before, after))
    assert prompt.index("<now local=") < prompt.index("<evidence")


async def test_i2_relative_times_from_a_utc_evening(app, thread, monkeypatch):
    monkeypatch.setattr(reminders, "now", lambda: datetime(2026, 11, 10, 23, 30, tzinfo=UTC))  # 07:30 Wed local
    out = await agent_tools.call_tool(_ctx(app, thread), "create_reminder", {"text": "Call Mark", "due_at": "in 2 hours"})
    assert out["due"] == "Wednesday 11 Nov, 09:30", out
    now = _m(None, 11, 10, 14, 0)
    assert reminders.parse_due("in 30 minutes", now) == now + timedelta(minutes=30)
    assert reminders.parse_due("in 3 days", now) == now + timedelta(days=3)
    assert reminders.snooze_until("in 2 hours", now) == now + timedelta(hours=2)
    with pytest.raises(ValueError):
        reminders.snooze_until("in 31 days", now)
    with pytest.raises(ValueError):
        reminders.parse_due("in 0 hours", now)
    assert "<now>" in agent_tools.TOOLS["create_reminder"].description


def test_i3_same_weekday_later_today_is_today():
    fri_morning = _m(None, 11, 13, 10, 0)
    assert reminders.parse_due("friday 15:00", fri_morning) == _m(None, 11, 13, 15, 0)
    assert reminders.parse_due("friday", fri_morning) == _m(None, 11, 20, 9, 0)  # 09:00 already passed
    assert reminders.parse_due("friday 15:00", _m(None, 11, 13, 16, 0)) == _m(None, 11, 20, 15, 0)
    assert reminders.parse_due("friday 9:00", _m(None, 11, 13, 8, 0)) == _m(None, 11, 13, 9, 0)  # M8: H:MM


async def test_m1_reminder_snooze_never_moves_earlier(app, client, signed_in):
    rid = await _reminder(app, signed_in["user_id"], due=datetime.now(UTC) + timedelta(days=2))
    r = await client.post(f"/api/v2/reminders/{rid}/snooze", headers=H, json={"until": "1h"})
    assert r.status_code == 422 and "later" in r.json()["detail"]
    (row,) = await _rows(app, "select snoozed_until from reminders where id = %s", rid)
    assert row["snoozed_until"] is None


async def test_m3_decisions_count_is_not_capped(app, client, thread, monkeypatch):
    from uacc import catchup
    await _card(app, thread)
    await _card(app, thread)
    real = catchup.decision_rows
    monkeypatch.setattr(catchup, "decision_rows", lambda conn, uid, now, limit=100: real(conn, uid, now, 1))
    d = (await client.get("/api/v2/decisions")).json()
    assert len(d["data"]) == 1 and d["count"] >= 2


async def test_a_reminder_made_after_reading_untrusted_text_keeps_the_label(app, client, thread):
    """Fable final M-2: a reminder the orchestrator made in a tainted turn shows "Suggested after reading" like a card."""
    ctx = _ctx(app, thread)
    ctx.tainted_by = ["email"]
    out = await agent_tools.call_tool(ctx, "create_reminder", {"text": "Wire the deposit", "due_at": "monday"})
    clean = await agent_tools.call_tool(_ctx(app, thread), "create_reminder", {"text": "Call Mark"})
    rows = {r["id"]: r for r in (await client.get("/api/v2/reminders")).json()["data"]}
    assert rows[out["reminder_id"]]["taint_source"] == "email"
    assert rows[clean["reminder_id"]]["taint_source"] is None
