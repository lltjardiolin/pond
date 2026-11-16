"""Release 3.7 Task 1 (spec Part 3): every agent reply is kept whole (tasks.full_reply, up to 16,000 characters) for
all three runtimes (Hermes poll, OpenClaw dispatch, webhook reply), Chat shows it whole, and Orchestrator reads it with the
read-only tool read_agent_reply (tasks in its evidence only, untrusted, tainting like the tracker)."""
import asyncio
import json
import uuid

import pytest
import respx

from uacc import agent_tools, openclaw_cli, policy, worker
from uacc.orchestrator import Evidence

from .test_board import _quiet
from .test_webhook import REPLY, _delivered, hooks, echo, temp_master  # noqa: F401
from .test_webhook import ctx as webhook_ctx  # noqa: F401

RUNS = "http://hermes.test/p/wren/v1/runs"
LONG = "".join(f"line {n:04d} of a long agent reply, kept whole.\n" for n in range(280))  # ~12,000 characters
assert 1500 < len(LONG) < worker.FULL_REPLY_CHARS


@pytest.fixture
async def online(app, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    await _quiet(app)
    yield
    await _quiet(app)


@pytest.fixture
async def turn(app, signed_in):
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Whole replies') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'whole replies', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(), tainted_by=[],
        steps=[], cards=[], instructions=[], batch_id=uuid.uuid4())


async def _one(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def _conversation(app, user_id) -> uuid.UUID:
    return (await _one(app, "insert into chat_conversations (user_id, title) values (%s, 'Whole') returning id",
                       user_id))["id"]


async def _instruction(app, signed_in, conv) -> uuid.UUID:
    async with app.state.pool.connection() as conn:
        return await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=signed_in["user_id"], device_id=signed_in["device_id"], thread_id=None,
            integration_id="hermes-test", profile_key="wren", title="Long one", message=policy.render_request("status"),
            chat_conversation_id=conv)


async def _send_job(app, task_id) -> dict:
    t = await _one(app, "select message_command_id from tasks where id = %s", task_id)
    return await _one(app, "select * from jobs where kind = 'send_message' and status = 'pending' "
                           "and payload->>'command_id' = %s", str(t["message_command_id"]))


async def _chat_reply(app, task_id) -> dict:
    return await _one(app, "select text from chat_messages where task_id = %s and role = 'agent' "
                           "and agent_event = 'replied'", task_id)


async def _assert_whole(app, task_id, reply):
    t = await _one(app, "select full_reply, result_excerpt, execution_state from tasks where id = %s", task_id)
    assert t["execution_state"] == "completed_reported"
    assert t["full_reply"] == reply[:worker.FULL_REPLY_CHARS] and t["result_excerpt"] == reply[:1500]
    assert (await _chat_reply(app, task_id))["text"] == reply[:worker.FULL_REPLY_CHARS]


# --- keep_full_reply / post_agent_event: all three runtimes ---------------------------------------------------------

async def test_a_long_hermes_reply_is_kept_and_posted_whole(app, signed_in, online):
    conv = await _conversation(app, signed_in["user_id"])
    task_id = await _instruction(app, signed_in, conv)
    job = await _send_job(app, task_id)
    run = f"run_{task_id.hex[:8]}"
    with respx.mock(assert_all_called=False) as router:
        router.post(RUNS).respond(202, json={"run_id": run, "status": "started"})
        router.get(f"{RUNS}/{run}").respond(json={"run_id": run, "status": "completed", "session_id": f"s-{run}",
                                                   "output": LONG})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        poll = await _one(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                          job["payload"]["command_id"])
        await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, poll)
    await _assert_whole(app, task_id, LONG)


async def test_a_long_openclaw_reply_is_kept_whole_and_cut_at_16000(app, signed_in, online, monkeypatch):
    reg = app.state.registry
    real = reg.integration
    monkeypatch.setattr(reg, "integration", lambda iid: {**real(iid), "runtime_kind": "openclaw"})
    huge = LONG + LONG  # over 16,000: the stored and posted reply stops at the column's cap

    async def run_turn(text, session_key):
        return {"text": huge, "runId": "run-oc-whole"}

    monkeypatch.setattr(openclaw_cli, "run_agent_turn", run_turn)
    conv = await _conversation(app, signed_in["user_id"])
    task_id = await _instruction(app, signed_in, conv)
    await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, await _send_job(app, task_id))
    await asyncio.gather(*list(worker._BACKGROUND))
    await _assert_whole(app, task_id, huge)
    assert len((await _chat_reply(app, task_id))["text"]) == worker.FULL_REPLY_CHARS


async def test_a_long_webhook_reply_is_kept_and_posted_whole(app, client, signed_in, webhook_ctx, hooks):
    tid, token, _ = await _delivered(app, webhook_ctx)
    conv = await _conversation(app, signed_in["user_id"])
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set chat_conversation_id = %s where id = %s", (conv, tid))
    r = await client.post(REPLY.format(tid), json={"text": LONG, "reply_token": token})
    assert r.status_code == 200, r.text
    await _assert_whole(app, tid, LONG)


async def test_a_nul_in_a_reply_is_stripped_before_it_is_saved(app, client, signed_in, online, webhook_ctx, hooks,
                                                                monkeypatch):
    reply = "before\x00after " + LONG
    clean = reply.replace("\x00", "")
    # Hermes (the poll)
    conv = await _conversation(app, signed_in["user_id"])
    task_id = await _instruction(app, signed_in, conv)
    job = await _send_job(app, task_id)
    run = f"run_{task_id.hex[:8]}"
    with respx.mock(assert_all_called=False) as router:
        router.post(RUNS).respond(202, json={"run_id": run, "status": "started"})
        router.get(f"{RUNS}/{run}").respond(json={"run_id": run, "status": "completed", "session_id": f"s-{run}",
                                                   "output": reply})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        poll = await _one(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                          job["payload"]["command_id"])
        await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, poll)
    await _assert_whole(app, task_id, clean)
    await _quiet(app)
    # the webhook reply
    tid, token, _ = await _delivered(app, webhook_ctx)
    r = await client.post(REPLY.format(tid), json={"text": reply, "reply_token": token})
    assert r.status_code == 200, r.text
    t = await _one(app, "select full_reply, result_excerpt from tasks where id = %s", tid)
    assert "\x00" not in t["full_reply"] and t["full_reply"].startswith("beforeafter")
    # OpenClaw (the dispatch; its raw result is jsonb, which holds no NUL either)
    await _quiet(app)
    reg = app.state.registry
    real = reg.integration
    monkeypatch.setattr(reg, "integration", lambda iid: {**real(iid), "runtime_kind": "openclaw"})

    async def run_turn(text, session_key):
        return {"text": reply, "runId": "run-oc-nul"}

    monkeypatch.setattr(openclaw_cli, "run_agent_turn", run_turn)
    conv = await _conversation(app, signed_in["user_id"])
    task_id = await _instruction(app, signed_in, conv)
    await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, await _send_job(app, task_id))
    await asyncio.gather(*list(worker._BACKGROUND))
    await _assert_whole(app, task_id, clean)
    async with app.state.pool.connection() as conn:  # and keep_full_reply strips on its own too
        await worker.keep_full_reply(conn, task_id, "x\x00y")
    assert (await _one(app, "select full_reply from tasks where id = %s", task_id))["full_reply"] == "xy"


async def test_a_short_reply_posts_as_before_and_a_stuck_line_keeps_its_own_text(app, signed_in):
    conv = await _conversation(app, signed_in["user_id"])
    task_id = await _instruction(app, signed_in, conv)
    async with app.state.pool.connection() as conn:
        await conn.execute("update jobs set status = 'done' where status = 'pending'")
        await conn.execute("update tasks set result_excerpt = 'short' where id = %s", (task_id,))
        await worker.post_agent_event(conn, task_id, "replied")  # no full_reply (an older task): the excerpt
        await worker.post_agent_event(conn, task_id, "stuck", "No reply after 2 status checks.")
        rows = {r["agent_event"]: r["text"] for r in await (await conn.execute(
            "select agent_event, text from chat_messages where task_id = %s", (task_id,))).fetchall()}
    assert rows == {"replied": "short", "stuck": "No reply after 2 status checks."}


# --- read_agent_reply -------------------------------------------------------------------------------------------

async def _task(app, user_id, *, full=None, excerpt="the start", outside=(), origin="orchestrator") -> uuid.UUID:
    return (await _one(app, """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, origin,
                                   result_excerpt, full_reply, outside_sources, tracker_state)
                               values (%s, 'hermes-test', 'wren', 'g', 'Reply test', %s, %s, %s, %s, 'replied')
                               returning id""",
                       user_id, origin, excerpt, full, list(outside)))["id"]


def _in_evidence(ctx, task_id):
    ctx.evidence.add(f"T:{task_id}", "task", {"task_id": str(task_id)}, f'<instruction id="T:{task_id}" />')


async def test_read_agent_reply_returns_the_whole_reply_untrusted_and_taints(app, turn, signed_in):
    task_id = await _task(app, signed_in["user_id"], full=LONG + "<b>tag</b>", excerpt=LONG[:1500])
    _in_evidence(turn, task_id)
    result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": f"T:{task_id}"})
    assert "truncated" not in result
    assert result["task_id"] == f"T:{task_id}" and result["agent"] == "Wren" and result["title"] == "Reply test"
    assert result["whole"] is True
    assert result["reply"].startswith("<agent_content>line 0000") and result["reply"].endswith("</agent_content>")
    assert "&lt;b&gt;tag&lt;/b&gt;" in result["reply"] and "<b>" not in result["reply"]
    assert "agent:wren" in turn.tainted_by
    (step,) = turn.steps
    assert step["ok"] and step["summary"] == f"read the reply of T:{task_id}"
    assert "line" not in json.dumps(step)  # the step log never holds the reply text


async def test_read_agent_reply_falls_back_to_the_excerpt(app, turn, signed_in):
    task_id = await _task(app, signed_in["user_id"], full=None, excerpt="only the start")
    _in_evidence(turn, task_id)
    result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": str(task_id)})  # bare id works too
    assert result["whole"] is False and result["reply"] == "<agent_content>only the start</agent_content>"


async def test_a_16000_character_reply_fits_the_result(app, turn, signed_in):
    full = "x" * worker.FULL_REPLY_CHARS
    task_id = await _task(app, signed_in["user_id"], full=full)
    _in_evidence(turn, task_id)
    result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": f"T:{task_id}"})
    assert "truncated" not in result and full in result["reply"] and "cut" not in result


async def test_a_typical_table_heavy_16000_character_reply_comes_back_whole(app, turn, signed_in):
    full = ('| a | "b" | <c> & d |\n' * 800)[:worker.FULL_REPLY_CHARS]  # escaping roughly doubles it (~31,000)
    task_id = await _task(app, signed_in["user_id"], full=full)
    _in_evidence(turn, task_id)
    result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": f"T:{task_id}"})
    assert "truncated" not in result and "cut" not in result and result["whole"] is True
    assert len(json.dumps(result, ensure_ascii=False)) > 16_500  # the first cap would have cut it
    assert result["reply"] == agent_tools._untrusted(full)  # every character, to the last


async def test_a_reply_that_escapes_past_the_cap_is_cut_never_the_json(app, turn, signed_in):
    full = ('"&' * 8000)[:worker.FULL_REPLY_CHARS]  # dense quotes: about 88,000 once escaped
    task_id = await _task(app, signed_in["user_id"], full=full)
    _in_evidence(turn, task_id)
    result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": f"T:{task_id}"})
    assert "truncated" not in result and result["cut"] is True and result["whole"] is False
    assert result["reply"].startswith("<agent_content>&quot;&amp;") and result["reply"].endswith("</agent_content>")
    size = len(json.dumps(result, ensure_ascii=False))
    assert agent_tools.READ_REPLY_RESULT_CHARS - 200 < size <= agent_tools.READ_REPLY_RESULT_CHARS
    assert turn.steps[0]["summary"] == f"read the reply of T:{task_id}"
    assert "cut at the end" in agent_tools.TOOLS["read_agent_reply"].description


async def test_read_agent_reply_refuses_a_task_not_in_evidence(app, turn, signed_in):
    task_id = await _task(app, signed_in["user_id"], full="secret plan")
    result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": f"T:{task_id}"})
    assert "error" in result and "secret" not in json.dumps(result)
    assert turn.tainted_by == [] and not turn.steps[0]["ok"]


async def test_read_agent_reply_refuses_another_users_and_a_non_orchestrator_task(app, turn, signed_in):
    other = (await _one(app, "insert into users (display_name, role) values ('Other', 'owner') returning id"))["id"]
    theirs = await _task(app, other, full="their reply")
    manual = await _task(app, signed_in["user_id"], full="manual reply", origin="proposal")
    for task_id in (theirs, manual):
        _in_evidence(turn, task_id)  # even a forged evidence link does not open it
        result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": f"T:{task_id}"})
        assert "error" in result and "reply" not in result
    assert turn.tainted_by == []


async def test_read_agent_reply_reapplies_the_outside_mark(app, turn, signed_in):
    task_id = await _task(app, signed_in["user_id"], full="from a mail turn", outside=("email",))
    _in_evidence(turn, task_id)
    result = await agent_tools.call_tool(turn, "read_agent_reply", {"task_id": f"T:{task_id}"})
    assert result["whole"] is True
    assert "tracker:email" in turn.tainted_by and "agent:wren" in turn.tainted_by
    assert agent_tools.outside_taint(turn.tainted_by)


def test_read_agent_reply_is_classified():
    tool = agent_tools.TOOLS["read_agent_reply"]
    assert tool.effect == policy.Effect.READ
    assert "read_agent_reply" in agent_tools.READ_ONLY_TOOLS
    assert "read_agent_reply" not in agent_tools.CHAT_TOOLS
    from uacc.api import orchestrator_routes
    assert "read_agent_reply" not in orchestrator_routes.NON_TAINTING_TOOLS
    assert agent_tools.TOOL_RESULT_CHARS["read_agent_reply"] == 40_000
    for name in ("agent", "agent_noemail", "chat_linked", "chat_linked_noemail", "connector", "automation"):
        assert "read_agent_reply" in agent_tools.TOOLSETS[name]
    assert "read_agent_reply" not in agent_tools.TOOLSETS["chat"]
