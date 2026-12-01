"""Release 3.9 Task 7: work for Pond agents. An orchestrator card, a Chat tag or an agent session's round to a Pond
agent is a command of mode 'pond' that the worker runs in this process as one turn of the agent (pond_turns.run_turn,
via "pond_task"), in the task's own thread, with the shared OpenClaw tail; what the turn read marks the task.

Claude is the `fake_claude` fixture, Hermes (Wren) is respx, the webhook agent is the webhook fixture; no test reaches
Claude, Docker or the network."""
import asyncio
import uuid

import pytest

from uacc import agent_tools, calendar, mail, main, pond_agents, pond_turns, policy, sandbox as sbx, sessions, worker
from uacc.api import proposal_routes
from uacc.orchestrator import Evidence
from uacc.registry import POND

from .test_board import temp_master  # noqa: F401  (fixture)
from .test_chat import API, H, _conv, _messages  # noqa: F401
from .test_chat_tags import online  # noqa: F401  (fixture)
from .test_sessions import _approve_all, _deliver, _round_tasks, _session  # noqa: F401
from .test_sessions import _no_running_sessions, wrap  # noqa: F401  (fixtures)
from .test_webhook import ECHO_ID, ECHO_KEY, echo  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def quiet(tmp_path, monkeypatch):
    """No sandbox helper (Chaser's default Sandbox group is then not offered), and no daily cap in the way."""
    monkeypatch.setattr(sbx, "SOCKET", tmp_path / "no-helper.sock")
    sbx.forget_ready()
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    monkeypatch.setattr(proposal_routes, "DAILY_CARD_CAP", 10_000)
    yield
    sbx.forget_ready()


@pytest.fixture
async def orch(app, signed_in):
    """An orchestrator turn of the signed-in owner (a thread and a turn row)."""
    return await _loki(app, signed_in)


async def _loki(app, person, tainted=()):
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Pond dispatch') returning id",
            (person["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'pond dispatch', %s) returning id""",
            (person["user_id"], person["device_id"], thread))).fetchone())["id"]
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=person["user_id"],
        device_id=person["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(),
        tainted_by=list(tainted), steps=[], cards=[], instructions=[], batch_id=uuid.uuid4())


async def _one(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def _all(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def _approve(client, app, card_id):
    from uacc import vault
    p = await _one(app, "select nonce_ciphertext from proposals where id = %s", uuid.UUID(str(card_id)))
    return await client.post(f"/api/v2/proposals/{card_id}/approve", headers=H,
                             json={"nonce": vault.decrypt(p["nonce_ciphertext"])})


async def _dispatch(app, task_id) -> dict:
    """The worker takes the task's send_message job; the Pond turn runs in the background until it settles."""
    t = await _one(app, "select message_command_id from tasks where id = %s", uuid.UUID(str(task_id)))
    job = await _one(app, "select * from jobs where kind = 'send_message' and status in ('pending', 'claimed') "
                          "and payload->>'command_id' = %s order by id desc limit 1", str(t["message_command_id"]))
    await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    await asyncio.gather(*list(worker._BACKGROUND))
    return await _one(app, "select * from message_commands where id = %s", t["message_command_id"])


async def _card_task(app, client, orch, message="List the leads that need a call this week.", title="Leads"):
    r = await agent_tools.message_agent(orch, {"agent": "Chaser", "title": title, "message": message})
    assert r.get("card"), r
    resp = await _approve(client, app, r["card_id"])
    assert resp.status_code == 200, resp.text
    return resp.json()["task_id"]


# --- an orchestrator card ---------------------------------------------------------------------------------------------

async def test_orchestrator_card_to_pond_agent_runs_turn_and_reports(app, client, signed_in, chaser, fake_claude, orch,
                                                             monkeypatch):
    def no_target(*a, **kw):
        raise AssertionError("registry.target() is never on the Pond path")
    monkeypatch.setattr(app.state.registry, "target", no_target)
    fake_claude.text = "Three leads need a call: Ana, Ben and Cy."
    task_id = await _card_task(app, client, orch)
    cmd = await _one(app, "select c.* from message_commands c join tasks t on t.message_command_id = c.id "
                          "where t.id = %s", uuid.UUID(task_id))
    assert cmd["mode"] == "pond" and cmd["session_key"] == f"agent:main:uacc-{task_id}" and cmd["session_id"] is None
    cmd = await _dispatch(app, task_id)
    (run,) = fake_claude.runs
    ctx = run["ctx"]
    assert ctx.via == "pond_task" and ctx.pond.agent_id == chaser["id"] and str(ctx.pond.task_id) == task_id
    assert run["prompt"].endswith("List the leads that need a call this week." + proposal_routes.CARD_FOOTER)
    assert cmd["state"] == "acknowledged" and cmd["delivered_at"] is not None and cmd["native_status"] == "completed"
    t = await _one(app, "select * from tasks where id = %s", uuid.UUID(task_id))
    assert t["execution_state"] == "completed_reported" and t["result_excerpt"] == fake_claude.text
    assert t["full_reply"] == fake_claude.text and t["tracker_state"] == "replied"
    # the task's thread is the agent's, under the task's key; the turn is the command's run
    thread = await _one(app, "select * from orchestrator_threads where pond_session_key = %s", cmd["session_key"])
    assert thread["pond_agent_id"] == chaser["id"] and thread["user_id"] == signed_in["user_id"]
    assert cmd["native_run_id"] == str(ctx.turn_id)
    # the orchestrator's tracker shows the reply
    reader = await _loki(app, signed_in)
    out = await agent_tools.tracker(reader, {})
    entry = next(e for e in out["instructions"] if e["instruction_id"] == task_id)
    assert entry["agent"] == "Chaser" and entry["tracker_state"] == "replied" and "Ana" in entry["reply"]
    n = await _one(app, "select * from notifications where dedupe_key = %s", f"cmd:{cmd['id']}:completed")
    assert n["kind"] == "agent_reply" and n["title"] == "Chaser replied" and n["body"] == "Pond · Chaser · Leads"


async def test_failed_pond_turn_is_failed_and_never_retried(app, client, signed_in, chaser, fake_claude, orch):
    fake_claude.error = "Claude stopped answering."
    task_id = await _card_task(app, client, orch)
    cmd = await _dispatch(app, task_id)
    assert cmd["state"] == "failed" and cmd["reconciliation"] == "Claude stopped answering."
    assert cmd["delivered_at"] is None  # it failed before the agent did anything
    t = await _one(app, "select execution_state, tracker_state from tasks where id = %s", uuid.UUID(task_id))
    assert t["execution_state"] == "failed" and t["tracker_state"] == "failed"
    n = await _one(app, "select * from notifications where dedupe_key = %s", f"cmd:{cmd['id']}:failed")
    assert n["title"] == "Pond task did not finish"
    assert n["body"] == "Chaser · Leads: Claude stopped answering. It was not retried automatically."
    assert (await _one(app, "select status from jobs where payload->>'command_id' = %s",
                       str(cmd["id"])))["status"] == "done"
    assert len(fake_claude.runs) == 1


# --- Chat tags -------------------------------------------------------------------------------------------------------

async def test_chat_tag_and_fixed_request(app, client, signed_in, chaser, fake_claude):
    fake_claude.text = "All three chases are on track."
    cid = await _conv(client)
    r = await client.post(f"{API}/conversations/{cid}/messages", headers=H, json={"text": "@chaser status"})
    assert r.status_code == 202, r.text
    (d,) = r.json()["dispatched"]
    assert d["kind"] == "sent" and d["agent"] == "Chaser" and d["request"] == "status"  # free: no card
    cmd = await _dispatch(app, d["task_id"])
    assert cmd["state"] == "acknowledged" and cmd["authority"] == "orchestrator" and cmd["mode"] == "pond"
    assert fake_claude.runs[-1]["prompt"].endswith(policy.render_request("status") + policy.TASK_FOOTER)
    replies = [m for m in (await _messages(client, cid))["messages"] if m["role"] == "agent"]
    assert [m["text"] for m in replies] == ["All three chases are on track."]
    r = await client.post(f"{API}/conversations/{cid}/messages", headers=H,
                          json={"text": "@chaser draft a note about the launch"})
    assert r.status_code == 202, r.text
    (d,) = r.json()["dispatched"]
    assert d["kind"] == "card" and d["agent"] == "Chaser"


# --- agent sessions --------------------------------------------------------------------------------------------------

async def test_session_rounds_continue_the_same_thread(app, client, signed_in, chaser, fake_claude, online):
    cid = await _conv(client)
    r = await client.post(f"{API}/conversations/{cid}/messages", headers=H,
                          json={"text": "@chaser @wren discuss: how do we price the new package"})
    assert r.status_code == 202, r.text
    out = r.json()
    s = await _session(app, cid)
    assert s is not None
    await _approve_all(client, cid, out)
    keys = []
    for n in (1, 2, 3):
        tasks = await _round_tasks(app, s["id"], n)
        mine = tasks[POND]
        fake_claude.text = f"Chaser, round {n}: start at the middle tier."
        cmd = await _dispatch(app, mine["id"])
        assert cmd["mode"] == "pond" and cmd["state"] == "acknowledged", cmd["reconciliation"]
        assert cmd["authority"] == ("card" if n == 1 else "session")
        keys.append(cmd["session_key"])
        await _deliver(app, tasks["hermes-test"], f"Wren, round {n}: lower first.")
    assert keys == [f"agent:main:uacc-{(await _round_tasks(app, s['id'], 1))[POND]['id']}"] * 3
    threads = await _all(app, "select id from orchestrator_threads where pond_agent_id = %s", chaser["id"])
    assert len(threads) == 1
    turns = await _all(app, "select id from orchestrator_turns where thread_id = %s", threads[0]["id"])
    assert len(turns) == 3
    assert [h["content"] for h in fake_claude.runs[2]["history"] if h["role"] == "assistant"] == [
        "Chaser, round 1: start at the middle tier.", "Chaser, round 2: start at the middle tier."]
    assert "Wren, round 1" in fake_claude.runs[1]["prompt"]  # round 2 quotes the other agent's reply


# --- marks -----------------------------------------------------------------------------------------------------------

async def test_reply_marks_reach_the_task_and_block_echo(app, client, signed_in, echo, chaser, fake_claude,
                                                        monkeypatch):
    # R17: Chaser has the Read email group (and email is on), so its turn may search email
    monkeypatch.setattr(app.state.settings, "email_enabled", True)
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_agent_versions set tools = %s where agent_id = %s",
                           (["read_pond", "read_email"], chaser["id"]))

    async def needs_reply(conn, user_id, now, *, account_id=None, limit=10):
        return [{"thread_key": "t1", "account_address": "me@example.com", "subject": "Quote", "from_addr":
                 "ana@client.test", "from_name": "Ana", "last_from_other_at": None, "vip": False, "snippet": "Hi"}]
    monkeypatch.setattr(mail, "needs_reply", needs_reply)
    fake_claude.calls = [("search_email", {"query": ""})]
    fake_claude.text = "Ana asked for the quote."
    orch = await _loki(app, signed_in)
    task_id = await _card_task(app, client, orch, message="Check who is waiting on a quote.")
    await _dispatch(app, task_id)
    assert fake_claude.runs[-1]["ctx"].steps[0]["ok"] is True
    t = await _one(app, "select outside_sources from tasks where id = %s", uuid.UUID(task_id))
    assert "email" in t["outside_sources"]
    # the orchestrator reads the tracker, then writes to the webhook agent: refused
    reader = await _loki(app, signed_in)
    await agent_tools.call_tool(reader, "tracker", {})
    assert "tracker:email" in reader.tainted_by
    name = app.state.registry.display_name(ECHO_ID, ECHO_KEY)
    r = await agent_tools.call_tool(reader, "message_agent", {"agent": name, "title": "Quote",
                                                              "message": "Prepare a note about the quote."})
    assert r == {"error": agent_tools.outside_taint_error(name)}
    # the same reader may still write to Chaser; that task's marks taint Chaser's next turn as `instructions`
    fake_claude.calls = []
    task2 = await _card_task(app, client, reader, message="Draft a short note about the quote.", title="Note")
    assert "email" in (await _one(app, "select outside_sources from tasks where id = %s",
                                  uuid.UUID(task2)))["outside_sources"]
    await _dispatch(app, task2)
    labels = fake_claude.runs[-1]["ctx"].tainted_by
    assert "instructions:email" in labels and not any(x.startswith("instruction:") for x in labels)


async def test_calendar_grant_off_refuses_marked_task(app, client, signed_in, chaser, fake_claude):
    me = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        await calendar.set_access(conn, me, POND, str(chaser["id"]), "read", me, signed_in["device_id"])
    orch = await _loki(app, signed_in, tainted=[agent_tools.calendar_label(me)])
    task_id = await _card_task(app, client, orch, message="Plan the calls around Friday's meeting.")
    assert any(o.startswith("calendar") for o in (await _one(
        app, "select outside_sources from tasks where id = %s", uuid.UUID(task_id)))["outside_sources"])
    async with app.state.pool.connection() as conn:  # switched off after the card was approved
        await calendar.set_access(conn, me, POND, str(chaser["id"]), "off", me, signed_in["device_id"])
    cmd = await _dispatch(app, task_id)
    assert cmd["state"] == "failed" and cmd["reconciliation"] == "not sent: calendar access is off"
    assert fake_claude.runs == []
    n = await _one(app, "select body from notifications where dedupe_key = %s", f"cmd:{cmd['id']}:failed")
    assert n["body"].startswith("Not sent: " + agent_tools.calendar_refusal_text("Chaser"))


# --- paused agents and restarts --------------------------------------------------------------------------------------

async def test_paused_agent_card_waits_and_approve_refuses(app, client, signed_in, chaser, fake_claude):
    async with app.state.pool.connection() as conn:
        await pond_agents.set_status(conn, chaser["id"], signed_in["user_id"], "paused")
    await pond_agents.refresh(app.state.pool)
    cid = await _conv(client)
    r = await client.post(f"{API}/conversations/{cid}/messages", headers=H,
                          json={"text": "@chaser draft a note about the launch"})
    assert r.status_code == 202, r.text
    (d,) = r.json()["dispatched"]
    assert d["kind"] == "card"  # the card waits for the agent
    resp = await _approve(client, app, d["card_id"])
    assert resp.status_code == 409 and resp.json()["detail"] == "Chaser is paused; nothing was sent"
    assert (await _one(app, "select status from proposals where id = %s", uuid.UUID(d["card_id"])))["status"] \
        == "proposed"
    async with app.state.pool.connection() as conn:
        await pond_agents.set_status(conn, chaser["id"], signed_in["user_id"], "active")
    await pond_agents.refresh(app.state.pool)
    resp = await _approve(client, app, d["card_id"])
    assert resp.status_code == 200, resp.text
    cmd = await _dispatch(app, resp.json()["task_id"])
    assert cmd["state"] == "acknowledged" and len(fake_claude.runs) == 1


async def test_agent_paused_after_approve_fails_the_task(app, client, signed_in, chaser, fake_claude, orch):
    task_id = await _card_task(app, client, orch)
    async with app.state.pool.connection() as conn:
        await pond_agents.set_status(conn, chaser["id"], signed_in["user_id"], "paused")
    await pond_agents.refresh(app.state.pool)
    cmd = await _dispatch(app, task_id)
    assert cmd["state"] == "failed" and cmd["reconciliation"] == "Chaser is paused, so the task was not run."
    assert cmd["delivered_at"] is None and fake_claude.runs == []


async def test_agent_archived_after_approve_fails_the_task(app, client, signed_in, chaser, fake_claude, orch):
    task_id = await _card_task(app, client, orch)
    async with app.state.pool.connection() as conn:
        await pond_agents.set_status(conn, chaser["id"], signed_in["user_id"], "archived")
    await pond_agents.refresh(app.state.pool)
    cmd = await _dispatch(app, task_id)
    assert cmd["state"] == "failed" and cmd["reconciliation"] == "Chaser is archived, so the task was not run."
    assert cmd["delivered_at"] is None and fake_claude.runs == []


async def test_talk_does_not_continue_the_trackers_task_thread(app, client, signed_in, chaser, fake_claude, orch):
    """Final review: the task's thread (the tracker's) is never listed or continued by the Talk box."""
    task_id = await _card_task(app, client, orch)
    cmd = await _dispatch(app, task_id)
    thread = await _one(app, "select id from orchestrator_threads where pond_session_key = %s", cmd["session_key"])
    tid = str(thread["id"])
    talk = f"/api/v2/pond/agents/{chaser['id']}"
    assert tid not in {t["id"] for t in (await client.get(f"{talk}/threads")).json()["data"]}
    r = await client.post(f"{talk}/runs", headers=H, json={"message": "And the rest?", "thread_id": tid})
    assert r.status_code == 404
    turns = await _all(app, "select id from orchestrator_turns where thread_id = %s", thread["id"])
    assert len(turns) == 1 and len(fake_claude.runs) == 1


async def test_restart_marks_running_pond_command_uncertain(app, signed_in, chaser):
    async with app.state.pool.connection() as conn:
        task_id = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=signed_in["user_id"], device_id=signed_in["device_id"], thread_id=None,
            integration_id=POND, profile_key=str(chaser["id"]), title="Status check",
            message=policy.render_request("status"), request_kind="status")
        t = await (await conn.execute("select message_command_id from tasks where id = %s", (task_id,))).fetchone()
        await conn.execute("update message_commands set state = 'sent' where id = %s", (t["message_command_id"],))
        await conn.execute("update tasks set execution_state = 'running' where id = %s", (task_id,))
    await main._sweep_interrupted(app.state.pool)
    cmd = await _one(app, "select * from message_commands where id = %s", t["message_command_id"])
    assert cmd["mode"] == "pond" and cmd["state"] == "uncertain"
    assert cmd["reconciliation"] == "interrupted by a restart; not retried"
    assert (await _one(app, "select execution_state from tasks where id = %s", task_id))["execution_state"] == "failed"
    n = await _one(app, "select * from notifications where dedupe_key = %s", f"cmd:{cmd['id']}:interrupted")
    assert n["title"] == "Pond task outcome unknown" and "while Chaser was working" in n["body"]


# --- the session key's thread (Task 6 review, carried) ---------------------------------------------------------------

async def test_session_key_thread_is_the_persons_and_not_archived(app, signed_in, second_owner, chaser, fake_claude):
    key = f"agent:main:uacc-{uuid.uuid4()}"

    async def turn(person):
        return await pond_turns.run_turn(app.state, chaser["id"], user_id=person["user_id"],
                                         device_id=person.get("device_id"), prompt="Who needs a call?",
                                         via="pond_task", session_key=key)
    first = (await turn(signed_in))["thread_id"]
    assert (await turn(signed_in))["thread_id"] == first  # the same key continues the thread
    async with app.state.pool.connection() as conn:
        await conn.execute("update orchestrator_threads set archived_at = now() where id = %s", (uuid.UUID(first),))
    second = (await turn(signed_in))["thread_id"]
    assert second != first  # an archived thread is never reused
    other = (await turn(second_owner))["thread_id"]
    assert other not in (first, second)  # nor another person's
    t = await _one(app, "select user_id from orchestrator_threads where id = %s", uuid.UUID(other))
    assert t["user_id"] == second_owner["user_id"]
    assert (await turn(signed_in))["thread_id"] == second


# --- Release 3.10 Task 10 fix round 1: a session's later rounds mark a Studio's delivery -----------------------------

async def test_session_round_two_marks_the_studios_delivery(app, client, signed_in, studio_agent, sandbox_with_studio,
                                                           fake_claude, online, connected_drive, google,
                                                           no_file_notices):
    """Round 1 is the owner's own words (a card): its delivery is clean and saves. Round 2 quotes the other agents'
    replies (here Wren, a Hermes agent): the Studio's turn carries "session", so its delivery is marked, waits in
    `ready` and nothing is uploaded; its command marks the agent's files too."""
    from uacc import drive_save
    from .test_studio_agent import PPTX, _make_the_file
    _make_the_file(sandbox_with_studio, studio_agent["id"])
    deliver = ("deliver_file", {"path": "out/a.pptx", "title": "Pricing deck", "kind": "deck", "venture": "northwind"})
    fake_claude.calls = [("run_command", {"command": "node pricing/build.js"}), deliver]
    cid = await _conv(client)
    r = await client.post(f"{API}/conversations/{cid}/messages", headers=H,
                          json={"text": "@studio @wren discuss: how do we price the new package"})
    assert r.status_code == 202, r.text
    out = r.json()
    s = await _session(app, cid)
    await _approve_all(client, cid, out)

    async def uploads() -> int:
        return len([p for p in google.paths() if p.startswith("/upload/drive/")])

    rows = []
    for n in (1, 2):
        tasks = await _round_tasks(app, s["id"], n)
        cmd = await _dispatch(app, tasks[POND]["id"])
        assert cmd["state"] == "acknowledged", cmd["reconciliation"]
        rows = await _all(app, "select * from pond_deliveries where agent_id = %s order by created_at",
                          studio_agent["id"])
        assert len(rows) == n
        await drive_save.drain()
        if n == 1:
            assert worker.SESSION_TAINT not in fake_claude.runs[0]["ctx"].tainted_by
            assert rows[0]["marked"] is False
            assert (await _one(app, "select status from pond_deliveries where id = %s", rows[0]["id"]))["status"] \
                == "saved"
            before = await uploads()
        await _deliver(app, tasks["hermes-test"], f"Wren, round {n}: lower first.")
    run = fake_claude.runs[1]
    assert "Wren, round 1" in run["prompt"] and worker.SESSION_TAINT in run["ctx"].tainted_by
    assert all(st["ok"] for st in run["ctx"].steps), run["ctx"].steps
    second = rows[1]
    assert second["marked"] is True and second["size"] == len(PPTX)
    assert (await _one(app, "select status from pond_deliveries where id = %s", second["id"]))["status"] == "ready"
    assert await uploads() == before
    mark = await _one(app, "select labels from pond_workspace_marks where agent_id = %s", studio_agent["id"])
    assert mark is not None and worker.SESSION_TAINT in mark["labels"]


@pytest.fixture
async def no_file_notices(app):
    """3.10's file notices are removed afterwards (test_route_roles re-runs an older migration whose notice-kind check
    does not know them)."""
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from notifications where kind in ('file_ready', 'file_saved', 'file_wait')")


def test_session_taint_rule():
    base = {"task_session": uuid.uuid4()}
    assert worker.session_taint({**base, "task_session_round": 1, "task_request_kind": None}) == ()
    assert worker.session_taint({**base, "task_session_round": 2, "task_request_kind": "session_round"}) == ("session",)
    assert worker.session_taint({**base, "task_session_round": None, "task_request_kind": "session_summary"}) \
        == ("session",)
    assert worker.session_taint({"task_session": None, "task_session_round": 3}) == ()
    from uacc import sandbox
    assert sandbox.outside_labels(["agent:studio", "session"], "Studio") == ["session"]
