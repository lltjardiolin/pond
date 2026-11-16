"""Instruction tracker: one automatic status check (the fixed task_status request, sent into the instruction's own
conversation) after 2 h with no reply, then stuck + a notice; tracker API."""
import hashlib
import json
import secrets as pysecrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import respx

from uacc import agent_tools, policy, vault, worker
from uacc.orchestrator import Evidence

RUNS = "http://hermes.test/p/wren/v1/runs"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
async def online(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
        await conn.execute("update profiles set connectivity = 'online' where integration_id = 'hermes-test'")
        # Sweep counts are global: start with no earlier test's delivered instruction still waiting.
        await conn.execute("update tasks set tracker_state = 'done' where origin = 'orchestrator' "
                           "and tracker_state = 'sent'")
    yield
    async with app.state.pool.connection() as conn:  # leave no queued work or swept rows for later tests
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
        await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                           "and authority in ('orchestrator', 'card')")
        await conn.execute("update tasks set tracker_state = 'done' where origin = 'orchestrator' "
                           "and tracker_state = 'sent'")


TASK_STATUS = policy.render_request("task_status")


async def _instruction(app, user_id, device_id, title: str, *, age: timedelta = timedelta(0),
                       message: str | None = None, linked: bool = True):
    """An orchestrator instruction the worker has delivered ('sent'), last touched `age` ago; with `linked`, its run
    has named its Hermes conversation (tasks.session_id), as handle_poll records it."""
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Tracker test') returning id",
            (user_id,))).fetchone())["id"]
        task_id = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=user_id, device_id=device_id, thread_id=thread,
            integration_id="hermes-test", profile_key="wren", title=title,
            message=message or policy.render_request("status"))  # task 14: only fixed requests are sent
        if linked:
            sid = (await (await conn.execute(
                """insert into sessions (integration_id, profile_key, native_session_id, source, title, synced_at)
                   values ('hermes-test', 'wren', %s, 'api_server', %s, now()) returning id""",
                (f"native-{task_id}", title))).fetchone())["id"]
            await conn.execute("update tasks set session_id = %s where id = %s", (sid, task_id))
            await conn.execute("update message_commands set session_id = %s where id = "
                               "(select message_command_id from tasks where id = %s)", (sid, task_id))
        await conn.execute("update tasks set tracker_state = 'sent', updated_at = now() - %s where id = %s",
                           (age, task_id))
    return task_id, thread


async def _row(app, sql: str, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def test_sweep_nudges_once_then_marks_stuck(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, thread = await _instruction(app, uid, did, "Metro quote", age=timedelta(hours=3))
    orig_device = (await _row(app, "select c.device_id from tasks t join message_commands c "
                                   "on c.id = t.message_command_id where t.id = %s", task_id))["device_id"]
    now = datetime.now(UTC)

    assert await worker.tracker_sweep(app.state.pool, app.state.registry, now) == {"nudged": 1, "stuck": 0}
    t = await _row(app, "select * from tasks where id = %s", task_id)
    assert t["nudge_count"] == 1 and t["tracker_state"] == "sent" and t["updated_at"] == now
    nudge = await _row(app, "select * from tasks where owner_user_id = %s and origin = 'orchestrator' "
                            "and title = 'Status check: Metro quote'", uid)
    assert nudge["nudge_count"] == 1 and nudge["thread_id"] == thread and nudge["integration_id"] == "hermes-test"
    assert nudge["goal"] == TASK_STATUS  # task 14: the fixed task_status request, not the goal in a wrapper
    orig = await _row(app, "select session_id from tasks where id = %s", task_id)
    assert nudge["session_id"] == orig["session_id"] is not None
    cmd = await _row(app, "select * from message_commands where id = %s", nudge["message_command_id"])
    assert cmd["authority"] == "orchestrator" and cmd["device_id"] == orig_device and cmd["profile_key"] == "wren"
    assert cmd["mode"] == "session" and cmd["session_id"] == orig["session_id"]  # into the original conversation
    job = await _row(app, "select count(*) as n from jobs where kind = 'send_message' and status = 'pending' "
                          "and payload->>'command_id' = %s", str(cmd["id"]))
    assert job["n"] == 1

    # Still within the 2 h after the status check: nothing happens.
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, now + timedelta(hours=1)) == \
        {"nudged": 0, "stuck": 0}

    # No reply 3 h after the status check: stuck, and the owner is told.
    later = now + timedelta(hours=3)
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, later) == {"nudged": 0, "stuck": 1}
    assert (await _row(app, "select tracker_state from tasks where id = %s", task_id))["tracker_state"] == "stuck"
    n = await _row(app, "select * from notifications where user_id = %s and kind = 'failure' "
                        "and title = 'Wren is stuck'", uid)
    assert n["body"] == "Metro quote: no reply after a status check."
    assert n["link"]["task_id"] == str(task_id)

    # Nothing left to do; the nudge itself (never delivered here) is not nudged.
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, later) == {"nudged": 0, "stuck": 0}
    assert (await _row(app, "select count(*) as n from tasks where owner_user_id = %s and origin = 'orchestrator'",
                       uid))["n"] == 2


async def test_checked_instruction_goes_stuck(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Nudge row", age=timedelta(hours=3))
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set nudge_count = 1 where id = %s", (task_id,))
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 1}


async def _nudge(app, uid):
    return await _row(app, "select * from tasks where owner_user_id = %s and nudge_of is not null", uid)


async def _deliver(app, task, *, answer: bool) -> None:
    """Run the worker on a task's send job (and, when the agent answers, its poll)."""
    job = await _row(app, "select * from jobs where kind = 'send_message' and status = 'pending' "
                          "and payload->>'command_id' = %s", str(task["message_command_id"]))
    run = f"run_{task['id'].hex[:8]}"
    with respx.mock(assert_all_called=False) as router:
        router.post(RUNS).respond(202, json={"run_id": run, "status": "started"})
        router.get(f"{RUNS}/{run}").respond(json={"run_id": run, "status": "completed", "output": "In progress."})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        if answer:
            poll = await _row(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                              str(task["message_command_id"]))
            await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, poll)


async def _stuck_notices(app, uid) -> int:
    return (await _row(app, "select count(*) as n from notifications where user_id = %s and title like '%%is stuck'",
                       uid))["n"]


async def test_an_agent_reply_to_orchestrator_is_an_agent_reply_notice_opening_orchestrator(app, signed_in, online):
    """Final review I-3: a reply to an instruction the orchestrator sent is kind `agent_reply` (its own toggle, opens the orchestrator on the
    conversation), exactly one notice, not `review_required`."""
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, thread = await _instruction(app, uid, did, "Reply kind")
    task = await _row(app, "select * from tasks where id = %s", task_id)
    await _deliver(app, task, answer=True)
    async with app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            "select kind, title, link from notifications where dedupe_key like %s",
            (f"cmd:{task['message_command_id']}:%",))).fetchall()
    assert [r["kind"] for r in rows] == ["agent_reply"]
    assert rows[0]["link"]["thread_id"] == str(thread) and rows[0]["link"]["task_id"] == str(task_id)


async def test_answered_nudge_replies_original(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Quote total", age=timedelta(hours=3))
    now = datetime.now(UTC)
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, now) == {"nudged": 1, "stuck": 0}
    nudge = await _nudge(app, uid)
    assert nudge["nudge_of"] == task_id
    await _deliver(app, nudge, answer=True)
    assert (await _row(app, "select tracker_state from tasks where id = %s", nudge["id"]))["tracker_state"] == "replied"
    assert (await _row(app, "select tracker_state from tasks where id = %s", task_id))["tracker_state"] == "replied"
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, now + timedelta(hours=6)) == \
        {"nudged": 0, "stuck": 0}
    assert await _stuck_notices(app, uid) == 0


async def test_unanswered_nudge_is_not_swept_one_notice(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Unanswered", age=timedelta(hours=3))
    now = datetime.now(UTC)
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, now) == {"nudged": 1, "stuck": 0}
    nudge = await _nudge(app, uid)
    await _deliver(app, nudge, answer=False)
    assert (await _row(app, "select tracker_state from tasks where id = %s", nudge["id"]))["tracker_state"] == "sent"
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, now + timedelta(hours=3)) == \
        {"nudged": 0, "stuck": 1}
    assert await worker.tracker_sweep(app.state.pool, app.state.registry, now + timedelta(hours=9)) == \
        {"nudged": 0, "stuck": 0}
    assert (await _row(app, "select tracker_state from tasks where id = %s", nudge["id"]))["tracker_state"] == "sent"
    assert (await _row(app, "select tracker_state from tasks where id = %s", task_id))["tracker_state"] == "stuck"
    assert await _stuck_notices(app, uid) == 1


async def test_nudge_passes_send_check_despite_action_title(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    await _instruction(app, uid, did, "Send proposal", age=timedelta(hours=3),
                       message="Finish the proposal draft for review")
    assert (await worker.tracker_sweep(app.state.pool, app.state.registry))["nudged"] == 1
    nudge = await _nudge(app, uid)
    assert nudge["title"] == "Status check: Send proposal"
    await _deliver(app, nudge, answer=False)
    cmd = await _row(app, "select state, reconciliation from message_commands where id = %s",
                     nudge["message_command_id"])
    assert cmd["state"] == "sent" and not (cmd["reconciliation"] or "").startswith("refused")
    assert (await _row(app, "select count(*) as n from notifications where user_id = %s and kind = 'security'",
                       uid))["n"] == 0


async def test_approved_card_gets_no_automatic_check(app, client, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Card thread') returning id",
            (uid,))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'card test', %s) returning id""", (uid, did, thread))).fetchone())["id"]
        nonce = pysecrets.token_urlsafe(24)
        card = (await (await conn.execute(
            """insert into proposals (user_id, turn_id, integration_id, profile_key, title, instructions, nonce_hash,
                   nonce_ciphertext, status, expires_at, effect, reason, thread_id)
               values (%s, %s, 'hermes-test', 'wren', 'Kickoff', %s, %s, %s, 'proposed', now() + interval '24 hours',
                       'external', 'asks agent to act outside', %s) returning id""",
            (uid, turn, "Email the client the signed proposal and schedule the kickoff call.",
             hashlib.sha256(nonce.encode()).digest(), vault.encrypt(nonce), thread))).fetchone())["id"]
    r = await client.post(f"/api/v2/proposals/{card}/approve", headers={"x-uacc-request": "1"}, json={"nonce": nonce})
    assert r.status_code == 200, r.text
    task = await _row(app, "select * from tasks where proposal_id = %s", card)
    assert task["origin"] == "orchestrator"
    await _deliver(app, task, answer=False)
    assert (await _row(app, "select tracker_state from tasks where id = %s", task["id"]))["tracker_state"] == "sent"
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set updated_at = now() - interval '3 hours' where id = %s", (task["id"],))
        # The card's own run is long gone by now; it must not hold the agent for the internal nudge below.
        await conn.execute("update message_commands set state = 'acknowledged' where id = %s",
                           (task["message_command_id"],))
    internal_id, _ = await _instruction(app, uid, did, "Internal", age=timedelta(hours=3))
    commands = (await _row(app, "select count(*) as n from message_commands"))["n"]

    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 1, "stuck": 1}
    assert (await _row(app, "select count(*) as n from message_commands"))["n"] == commands + 1
    assert (await _row(app, "select count(*) as n from tasks where nudge_of = %s", task["id"]))["n"] == 0
    assert (await _row(app, "select count(*) as n from tasks where nudge_of = %s", internal_id))["n"] == 1
    assert (await _row(app, "select tracker_state from tasks where id = %s", task["id"]))["tracker_state"] == "stuck"
    n = await _row(app, "select * from notifications where user_id = %s and link->>'task_id' = %s "
                        "and title = 'Wren is stuck'", uid, str(task["id"]))
    assert n["body"] == "Kickoff: no reply. A status check is not sent automatically for an approved card."
    assert (await _row(app, "select count(*) as n from notifications where user_id = %s and kind = 'security'",
                       uid))["n"] == 0


@pytest.mark.parametrize("gate", ["connectivity = 'offline'", "send_verified = false", "contract_state = 'contract_mismatch'"])
async def test_unreachable_agent_goes_stuck_without_nudge(app, signed_in, online, gate):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Unreachable", age=timedelta(hours=3))
    async with app.state.pool.connection() as conn:
        await conn.execute(f"update integrations set {gate} where id = 'hermes-test'")
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 1}
    assert await _nudge(app, uid) is None
    assert (await _row(app, "select tracker_state from tasks where id = %s", task_id))["tracker_state"] == "stuck"
    n = await _row(app, "select * from notifications where user_id = %s and title = 'Wren is stuck'", uid)
    assert n["body"] == "Unreachable: no reply, and the agent can't be reached for a status check."
    # Release 3.1: the board's Stuck reason is the one the sweep recorded
    t = await _row(app, "select stuck_reason, done_by from tasks where id = %s", task_id)
    assert t["stuck_reason"] == "agent can't be reached" and t["done_by"] is None


async def test_sweep_records_why_it_went_stuck(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    checked, _ = await _instruction(app, uid, did, "Checked once", age=timedelta(hours=3))
    unlinked, _ = await _instruction(app, uid, did, "No conversation", age=timedelta(hours=3), linked=False)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set nudge_count = 1 where id = %s", (checked,))
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 2}
    assert (await _row(app, "select stuck_reason from tasks where id = %s", checked))["stuck_reason"] == \
        "no reply after a status check"
    assert (await _row(app, "select stuck_reason from tasks where id = %s", unlinked))["stuck_reason"] == \
        "no reply; no conversation to send a status check into yet"


async def test_delivery_time_is_recorded(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Deliver me")
    task = await _row(app, "select * from tasks where id = %s", task_id)
    await _exec_sql(app, "update message_commands set state = 'prepared' where id = %s", task["message_command_id"])
    await _deliver(app, task, answer=False)
    cmd = await _row(app, "select state, delivered_at from message_commands where id = %s", task["message_command_id"])
    assert cmd["state"] == "sent" and cmd["delivered_at"] is not None


async def _exec_sql(app, sql: str, *args):
    async with app.state.pool.connection() as conn:
        await conn.execute(sql, args)


async def test_nudge_does_not_count_toward_cap(app, signed_in, online, monkeypatch):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    _, thread = await _instruction(app, uid, did, "Capped", age=timedelta(hours=3))
    async with app.state.pool.connection() as conn:
        before = await agent_tools.sent_today(conn, "hermes-test", "wren")
    assert (await worker.tracker_sweep(app.state.pool, app.state.registry))["nudged"] == 1
    async with app.state.pool.connection() as conn:
        assert await agent_tools.sent_today(conn, "hermes-test", "wren") == before  # the status check is free
    every = (await _row(app, "select count(*) as n from tasks where integration_id = 'hermes-test' "
                             "and profile_key = 'wren' and origin = 'orchestrator' and proposal_id is null "
                             "and nudge_of is not null and created_at >= %s", agent_tools._local_midnight()))["n"]
    assert every >= 1
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", before + 1)  # full if the nudge counted
    async with app.state.pool.connection() as conn:
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'cap test', %s) returning id""", (uid, did, thread))).fetchone())["id"]
    ctx = agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=uid, device_id=did,
        thread_id=thread, turn_id=turn, evidence=Evidence(), tainted_by=[], steps=[], cards=[], instructions=[],
        batch_id=uuid.uuid4())
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "wren", "kind": "status"})
    assert out.get("sent") is True, out


async def test_tracker_lists_only_own(app, client, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    mine, thread = await _instruction(app, uid, did, "Mine")
    async with app.state.pool.connection() as conn:
        other = (await (await conn.execute(
            "insert into users (display_name, role) values ('Other', 'owner') returning id")).fetchone())["id"]
        other_dev = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'O', %s, %s) returning id",
            (other, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
    theirs, _ = await _instruction(app, other, other_dev, "Theirs")
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set result_excerpt = 'all done' where id = %s", (mine,))

    r = await client.get("/api/v2/tracker")
    assert r.status_code == 200
    rows = r.json()["data"]
    ids = [row["id"] for row in rows]
    assert str(mine) in ids and str(theirs) not in ids
    row = next(row for row in rows if row["id"] == str(mine))
    assert row["title"] == "Mine" and row["agent"] == "Wren" and row["integration_id"] == "hermes-test"
    assert row["tracker_state"] == "sent" and row["result_excerpt"] == "all done"
    assert row["thread_id"] == str(thread) and row["created_at"] and row["updated_at"]
    assert set(row) == {"id", "title", "agent", "integration_id", "tracker_state", "result_excerpt",
                        "created_at", "updated_at", "thread_id", "snoozed_until",
                        "session_round",  # Release 3.7 Task 6: a session round is labelled (null otherwise)
                        "session_summary"}  # polish (M-E): so is an outside agent's session summary
    assert row["session_summary"] is False

    assert str(mine) not in [x["id"] for x in (await client.get("/api/v2/tracker?state=stuck")).json()["data"]]
    assert str(mine) in [x["id"] for x in (await client.get("/api/v2/tracker?state=sent")).json()["data"]]

    # The other user sees only theirs.
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, now() + interval '1 hour', now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), other, other_dev))
    client.cookies.set("uacc_session", token)
    ids = [x["id"] for x in (await client.get("/api/v2/tracker")).json()["data"]]
    assert ids == [str(theirs)]
    assert uuid.UUID(ids[0])


# --- final fix wave (release 1) ----------------------------------------------------------------------

@pytest.mark.parametrize("reachable", [True, False], ids=["online", "offline"])
async def test_b4_approved_card_is_never_nudged_even_if_text_looks_internal(app, signed_in, online, reachable):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Kickoff notes", age=timedelta(hours=3),
                                    message="Prepare the kickoff notes")
    async with app.state.pool.connection() as conn:
        turn_thread = await (await conn.execute("select thread_id from tasks where id = %s", (task_id,))).fetchone()
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'b4', %s) returning id""",
            (uid, did, turn_thread["thread_id"]))).fetchone())["id"]
        card = (await (await conn.execute(
            """insert into proposals (user_id, turn_id, integration_id, profile_key, title, instructions, nonce_hash,
                   nonce_ciphertext, status, expires_at, effect, reason, task_id)
               values (%s, %s, 'hermes-test', 'wren', 'Kickoff notes', 'Prepare the kickoff notes', %s, %s,
                       'approved', now() + interval '24 hours', 'external', 'x', %s) returning id""",
            (uid, turn, hashlib.sha256(b"n").digest(), vault.encrypt("n" * 24), task_id))).fetchone())["id"]
        await conn.execute("update tasks set proposal_id = %s where id = %s", (card, task_id))
        if not reachable:
            await conn.execute("update integrations set connectivity = 'offline' where id = 'hermes-test'")
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 1}
    assert (await _row(app, "select count(*) as n from tasks where nudge_of = %s", task_id))["n"] == 0
    n = await _row(app, "select body from notifications where link->>'task_id' = %s", str(task_id))
    assert n["body"] == "Kickoff notes: no reply. A status check is not sent automatically for an approved card."


async def test_c1_registry_display_name_falls_back_to_profile_key(app, client, signed_in, online):
    reg = app.state.registry
    assert reg.display_name("hermes-test", "wren") == "Wren"
    assert reg.display_name("hermes-test", "ghost") == "ghost"
    assert reg.display_name("gone-integration", "atlas") == "atlas"
    task_id, _ = await _instruction(app, signed_in["user_id"], signed_in["device_id"], "Orphan")
    async with app.state.pool.connection() as conn:  # an agent no longer in the registry
        await conn.execute("""insert into integrations select (jsonb_populate_record(null::integrations,
                                  to_jsonb(i) || '{"id": "gone-integration"}')).* from integrations i
                              where id = 'hermes-test' on conflict do nothing""")
        await conn.execute("""insert into profiles select (jsonb_populate_record(null::profiles,
                                  to_jsonb(p) || '{"integration_id": "gone-integration", "profile_key": "atlas"}')).*
                              from profiles p where integration_id = 'hermes-test' and profile_key = 'wren'
                              on conflict do nothing""")
        await conn.execute("update tasks set integration_id = 'gone-integration', profile_key = 'atlas' where id = %s",
                           (task_id,))
    try:
        rows = (await client.get("/api/v2/tracker")).json()["data"]
        assert next(r for r in rows if r["id"] == str(task_id))["agent"] == "atlas"
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update tasks set integration_id = 'hermes-test', profile_key = 'wren' where id = %s",
                               (task_id,))
            await conn.execute("delete from profiles where integration_id = 'gone-integration'")
            await conn.execute("delete from integrations where id = 'gone-integration'")



async def test_f1_nudge_never_carries_the_goal(app, signed_in, online):
    # Task 14: was "a nudge for an instruction naming someone is not sent". The status check no longer quotes the
    # goal at all: it is the fixed task_status request, whatever the original said.
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Pass it on", age=timedelta(hours=3),
                                    message="Tell Owner's client the quote is ready")
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 1, "stuck": 0}
    nudge = await _row(app, "select * from tasks where nudge_of = %s", task_id)
    job = await _row(app, "select payload from jobs where payload->>'command_id' = %s", str(nudge["message_command_id"]))
    assert job["payload"]["text"] == TASK_STATUS + policy.TASK_FOOTER and "client" not in job["payload"]["text"]


# --- task 14 (R14-4): the status check is the fixed task_status request, sent into the original conversation -----

async def test_t14_nudge_goes_into_the_original_hermes_session(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Deck", age=timedelta(hours=3))
    orig = await _row(app, "select t.session_id, s.native_session_id from tasks t join sessions s "
                           "on s.id = t.session_id where t.id = %s", task_id)
    assert (await worker.tracker_sweep(app.state.pool, app.state.registry))["nudged"] == 1
    nudge = await _row(app, "select * from tasks where nudge_of = %s", task_id)
    assert nudge["goal"] == TASK_STATUS and nudge["session_id"] == orig["session_id"]
    job = await _row(app, "select * from jobs where kind = 'send_message' and status = 'pending' "
                          "and payload->>'command_id' = %s", str(nudge["message_command_id"]))
    run = "run_t14_session"
    with respx.mock(assert_all_called=False) as router:
        runs = router.post(RUNS).respond(202, json={"run_id": run, "status": "started"})
        router.get(f"{RUNS}/{run}").respond(json={"run_id": run, "status": "completed", "output": "Blocked on X."})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        assert runs.call_count == 1  # the worker accepted it as a fixed request
        body = json.loads(runs.calls[0].request.content)
        assert body == {"input": TASK_STATUS + policy.TASK_FOOTER, "session_id": orig["native_session_id"]}
        poll = await _row(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                          str(nudge["message_command_id"]))
        await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, poll)
    # the reply answers the original too (nudge_of linkage)
    assert (await _row(app, "select tracker_state from tasks where id = %s", task_id))["tracker_state"] == "replied"
    assert (await _row(app, "select count(*) as n from notifications where user_id = %s and kind = 'security'",
                       uid))["n"] == 0


async def test_t14_no_linked_session_goes_stuck(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Unlinked", age=timedelta(hours=3), linked=False)
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 1}
    assert (await _row(app, "select count(*) as n from tasks where nudge_of = %s", task_id))["n"] == 0
    n = await _row(app, "select body from notifications where link->>'task_id' = %s", str(task_id))
    assert n["body"] == "Unlinked: no reply, and there is no conversation to send a status check into yet."


@pytest.fixture
def as_openclaw(app, monkeypatch):
    reg = app.state.registry
    real = reg.integration
    monkeypatch.setattr(reg, "integration", lambda iid: {**real(iid), "runtime_kind": "openclaw"})


async def test_t14_openclaw_nudge_uses_the_original_session_key(app, signed_in, online, as_openclaw):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Crons", age=timedelta(hours=3), linked=False)
    orig = await _row(app, "select c.session_key from tasks t join message_commands c on c.id = t.message_command_id "
                           "where t.id = %s", task_id)
    assert orig["session_key"] == f"agent:main:uacc-{task_id}"
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 1, "stuck": 0}
    nudge = await _row(app, "select * from tasks where nudge_of = %s", task_id)
    cmd = await _row(app, "select * from message_commands where id = %s", nudge["message_command_id"])
    assert cmd["mode"] == "openclaw_cli" and cmd["session_key"] == f"agent:main:uacc-{task_id}"
    job = await _row(app, "select payload from jobs where payload->>'command_id' = %s", str(cmd["id"]))
    from uacc import dispatch_sig
    dispatch_sig.verify(job["payload"]["sig"], command_id=cmd["id"], integration_id="hermes-test", profile_key="wren",
                        mode="openclaw_cli", session_id=None, session_key=f"agent:main:uacc-{task_id}",
                        text=TASK_STATUS + policy.TASK_FOOTER, authorised_by=did, authority="orchestrator",
                        effect="internal")


async def test_t14_openclaw_without_its_task_key_goes_stuck(app, signed_in, online, as_openclaw):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Keyless", age=timedelta(hours=3), linked=False)
    async with app.state.pool.connection() as conn:
        await conn.execute("update message_commands set session_key = null where id = "
                           "(select message_command_id from tasks where id = %s)", (task_id,))
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 1}


async def test_t14_poll_links_the_session_while_the_run_is_open(app, signed_in, online):
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Open run", linked=False)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set tracker_state = null where id = %s", (task_id,))
    task = await _row(app, "select * from tasks where id = %s", task_id)
    job = await _row(app, "select * from jobs where kind = 'send_message' and status = 'pending' "
                          "and payload->>'command_id' = %s", str(task["message_command_id"]))
    run = "run_t14_open"
    with respx.mock(assert_all_called=False) as router:
        router.post(RUNS).respond(202, json={"run_id": run, "status": "started"})
        router.get(f"{RUNS}/{run}").respond(json={"run_id": run, "status": "running", "session_id": "native-open"})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        poll = await _row(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                          str(task["message_command_id"]))
        await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, poll)
    t = await _row(app, "select t.tracker_state, s.native_session_id from tasks t join sessions s "
                        "on s.id = t.session_id where t.id = %s", task_id)
    assert t["native_session_id"] == "native-open" and t["tracker_state"] == "sent"



async def test_t14_r1_open_original_run_goes_stuck_without_nudge(app, signed_in, online):
    # Fix round 1: while the original run is still open (command 'sent') a status check would only meet a busy
    # session; the original goes stuck and the owner is told.
    uid, did = signed_in["user_id"], signed_in["device_id"]
    task_id, _ = await _instruction(app, uid, did, "Still running", age=timedelta(hours=3))
    async with app.state.pool.connection() as conn:
        await conn.execute("update message_commands set state = 'sent' where id = "
                           "(select message_command_id from tasks where id = %s)", (task_id,))
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 1}
    assert (await _row(app, "select count(*) as n from tasks where nudge_of = %s", task_id))["n"] == 0
    n = await _row(app, "select body from notifications where link->>'task_id' = %s", str(task_id))
    assert n["body"] == "Still running: no reply, and its run is still open, so no status check was sent."
