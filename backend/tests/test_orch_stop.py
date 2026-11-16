"""Release 3.6 Task 2: Stop a running Orchestrator answer (POST /runs/{turn_id}/stop), the stopped and interrupted states of a
turn (orchestrator_turns.stopped_at, error text), and the startup sweep of turns a restart left running."""
import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from uacc import agent_loop, agent_tools, orch_runs, orchestrator, vault
from uacc.agent_loop import TurnResult
from uacc.api import orchestrator_routes

from .test_orch_runs import _events
from .test_orchestrator_backup import _main_and_backup, _patch_tool

H = {"x-uacc-request": "1"}
RUNS = "/api/v2/orchestrator/runs"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture(autouse=True)
def short_grace(monkeypatch):
    monkeypatch.setattr(orch_runs, "STOP_GRACE_S", 0.2)


@pytest.fixture
def engines(monkeypatch):
    """Orchestrator's model stubbed per model name (as test_orchestrator_backup.py): `script[model]` is an async (ctx) ->
    TurnResult; `calls` records each attempt's model and history."""
    calls, script = [], {}

    async def build_evidence(*a, **kw):
        return orchestrator.Evidence()

    async def run_turn(provider, api_key, ctx, history, prompt, **kw):
        calls.append({"model": provider["model"], "history": history})
        return await script[provider["model"]](ctx)

    monkeypatch.setattr(orchestrator, "build_evidence", build_evidence)
    monkeypatch.setattr(agent_loop, "run_turn", run_turn)
    return {"calls": calls, "script": script}


def _answers(text):
    async def run(ctx):
        return TurnResult(text, "end_turn", {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01}, ctx.steps)
    return run


def _reads_then_hangs(read_done: asyncio.Event | None = None):
    async def run(ctx):
        await agent_tools.call_tool(ctx, "list_channels", {})
        if read_done is not None:
            read_done.set()
        await asyncio.Event().wait()
    return run


async def _model(client, model="claude-opus-5-5"):
    r = await client.post("/api/v2/orchestrator/providers", headers=H,
                          json={"kind": "anthropic", "model": model, "api_key": "sk-ant-main-123456789"})
    assert r.status_code == 200, r.text


async def _start(client, question="Is ORBIT up?", **extra):
    r = await client.post(RUNS, headers=H, json={"question": question, **extra})
    assert r.status_code == 202, r.text
    return r.json()


def _run(app, signed_in, turn_id) -> orch_runs.Run:
    run = app.state.orch_runs.get(signed_in["user_id"], UUID(str(turn_id)))
    assert run is not None
    return run


async def _row(app, turn_id):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute("select * from orchestrator_turns where id = %s", (turn_id,))).fetchone()


async def _audit(app, turn_id):
    async with app.state.pool.connection() as conn:
        return [r["outcome"] for r in await (await conn.execute(
            "select outcome from audit_log where action = 'orchestrator.ask' and target = %s order by id",
            (str(turn_id),))).fetchall()]


async def _wait_for(cond, timeout=5):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


async def _stop(client, turn_id):
    r = await client.post(f"{RUNS}/{turn_id}/stop", headers=H)
    assert r.status_code == 200, r.text
    return r.json()


async def test_stop_ends_the_run_and_saves_a_stopped_turn(app, client, signed_in, engines):
    await _model(client)
    read = asyncio.Event()
    engines["script"]["claude-opus-5-5"] = _reads_then_hangs(read)
    started = await _start(client)
    run = _run(app, signed_in, started["turn_id"])
    await asyncio.wait_for(read.wait(), 5)
    assert await _stop(client, started["turn_id"]) == {"stopped": True}
    assert run.task.done() and run.done
    last = run.events[-1]
    assert last["type"] == "RUN_ERROR" and last["code"] == "stopped"
    assert last["message"] == orch_runs.STOPPED_TEXT and last["threadId"] == started["thread_id"]
    streamed = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    assert streamed[-1] == last and [e["type"] for e in streamed][:2] == ["RUN_STARTED", "STEP_STARTED"]
    row = await _row(app, started["turn_id"])
    assert row["error"] == orch_runs.STOPPED_TEXT and row["stopped_at"] is not None and row["answer"] is None
    assert [s["tool"] for s in row["steps"]] == ["list_channels"] and row["steps"][0]["ok"]
    assert await _audit(app, started["turn_id"]) == ["stopped"]
    assert orchestrator_routes.question_gate(signed_in["user_id"]).users == 0
    engines["script"]["claude-opus-5-5"] = _answers("Again.")
    again = await _start(client, "Again?")  # the gate is free: a new run is accepted
    await asyncio.wait_for(_run(app, signed_in, again["turn_id"]).task, 5)
    t = (await client.get(f"/api/v2/orchestrator/threads/{started['thread_id']}")).json()
    (turn,) = t["turns"]
    assert turn["stopped"] is True and turn["answer"] == f"(error: {orch_runs.STOPPED_TEXT})"
    assert "stopped_at" not in turn


async def test_stop_refuses_new_tool_calls_and_lets_a_running_one_finish(app, client, signed_in, engines,
                                                                        monkeypatch):
    """A step already running finishes (within the grace); a call that starts after Stop is a failed step."""
    monkeypatch.setattr(orch_runs, "STOP_GRACE_S", 5)
    await _model(client)
    entered, release, after = asyncio.Event(), asyncio.Event(), {}

    async def tracker(ctx, args):
        entered.set()
        await release.wait()
        return {"instructions": []}
    _patch_tool(monkeypatch, "tracker", tracker)

    async def main(ctx):
        await agent_tools.call_tool(ctx, "tracker", {})
        after["out"] = await agent_tools.call_tool(ctx, "list_channels", {})
        await asyncio.Event().wait()
    engines["script"]["claude-opus-5-5"] = main
    started = await _start(client)
    await asyncio.wait_for(entered.wait(), 5)
    stop = asyncio.create_task(_stop(client, started["turn_id"]))
    await asyncio.sleep(0.1)
    assert not stop.done()  # waits for the running step
    release.set()
    assert await asyncio.wait_for(stop, 5) == {"stopped": True}
    assert after["out"] == {"error": "Stopped by you."}
    row = await _row(app, started["turn_id"])
    assert [(s["tool"], s["ok"]) for s in row["steps"]] == [("tracker", True), ("list_channels", False)]
    assert row["error"] == orch_runs.STOPPED_TEXT
    # final fix M3: the refused call is no live step (viewers never see it start or fail)
    steps = [(e["type"], e["stepName"]) for e in _run(app, signed_in, started["turn_id"]).events
             if e["type"].startswith("STEP_")]
    assert steps == [("STEP_STARTED", "tracker"), ("STEP_FINISHED", "tracker")]


async def test_stop_never_uses_the_backup(app, client, signed_in, engines):
    await _main_and_backup(client)
    read = asyncio.Event()
    engines["script"]["claude-opus-5-5"] = _reads_then_hangs(read)
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    started = await _start(client)
    await asyncio.wait_for(read.wait(), 5)
    assert await _stop(client, started["turn_id"]) == {"stopped": True}
    assert [c["model"] for c in engines["calls"]] == ["claude-opus-5-5"]
    row = await _row(app, started["turn_id"])
    assert row["error"] == orch_runs.STOPPED_TEXT and row["model"] == "claude-opus-5-5"


@pytest.mark.parametrize("commit_first", [True, False])
async def test_stop_during_a_card_write_keeps_what_was_saved(app, client, signed_in, engines, monkeypatch,
                                                             commit_first):
    await _model(client)
    entered = asyncio.Event()

    async def message_agent(ctx, args):
        if commit_first:
            async with ctx.pool.connection() as conn:
                card = (await (await conn.execute(
                    """insert into proposals (user_id, turn_id, integration_id, profile_key, title, instructions,
                           nonce_hash, nonce_ciphertext, status, expires_at, effect, reason, thread_id, batch_id)
                       values (%s, %s, 'hermes-test', 'wren', 'Ping Wren', 'Hi', %s, %s, 'proposed',
                           now() + interval '1 day', 'internal', 'Orchestrator wrote this', %s, %s) returning id""",
                    (ctx.user_id, ctx.turn_id, hashlib.sha256(str(ctx.turn_id).encode()).digest(),
                     vault.encrypt("n" * 24), ctx.thread_id, ctx.batch_id))).fetchone())
            ctx.cards.append(card["id"])
        entered.set()
        await asyncio.Event().wait()  # stuck past the grace: Stop cancels it
    _patch_tool(monkeypatch, "message_agent", message_agent)

    async def main(ctx):
        await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Ping Wren", "message": "Hi"})
    engines["script"]["claude-opus-5-5"] = main
    started = await _start(client)
    await asyncio.wait_for(entered.wait(), 5)
    assert await _stop(client, started["turn_id"]) == {"stopped": True}
    t = (await client.get(f"/api/v2/orchestrator/threads/{started['thread_id']}")).json()
    (turn,) = t["turns"]
    assert turn["id"] == started["turn_id"] and turn["stopped"] is True
    if commit_first:
        assert [c["title"] for c in t["cards"]] == ["Ping Wren"]
        assert t["cards"][0]["id"] in {p["id"] for p in turn["proposals"]}
    else:
        assert t["cards"] == [] and turn["proposals"] == []
    assert not t["pending"]


async def test_stop_of_a_finished_run_is_a_no_op(app, client, signed_in, engines):
    await _model(client)
    engines["script"]["claude-opus-5-5"] = _answers("Done.")
    started = await _start(client)
    await asyncio.wait_for(_run(app, signed_in, started["turn_id"]).task, 5)
    before = await _row(app, started["turn_id"])
    assert await _stop(client, started["turn_id"]) == {"stopped": False}
    assert await _row(app, started["turn_id"]) == before and before["stopped_at"] is None
    assert await _stop(client, "00000000-0000-0000-0000-000000000000") == {"stopped": False}
    run = _run(app, signed_in, started["turn_id"])
    assert run.events[-1]["result"]["turn"]["stopped"] is False


async def test_the_final_write_survives_a_second_cancel(app, client, signed_in, engines, monkeypatch):
    await _model(client)
    read, writing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    engines["script"]["claude-opus-5-5"] = _reads_then_hangs(read)
    real = orchestrator_routes._finish_cancelled

    async def slow(*a, **kw):
        writing.set()
        await release.wait()
        return await real(*a, **kw)
    monkeypatch.setattr(orchestrator_routes, "_finish_cancelled", slow)
    started = await _start(client)
    run = _run(app, signed_in, started["turn_id"])
    await asyncio.wait_for(read.wait(), 5)
    run.task.cancel()  # Stop's cancel ...
    await asyncio.wait_for(writing.wait(), 5)
    run.task.cancel()  # ... and a second one while the final write runs
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.gather(run.task, return_exceptions=True)
    assert run.task.cancelled()
    row = await _row(app, started["turn_id"])
    assert row["error"] == orch_runs.STOPPED_TEXT and row["stopped_at"] is not None


async def test_startup_marks_orphaned_turns_interrupted(app, signed_in):
    uid = signed_in["user_id"]
    start = datetime.now(UTC)
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute("insert into orchestrator_threads (user_id, title) values (%s, 't') "
                                            "returning id", (uid,))).fetchone())["id"]

        async def turn(created, answer=None, error=None):
            return (await (await conn.execute(
                """insert into orchestrator_turns (user_id, device_id, model, question, thread_id, created_at, answer,
                       error) values (%s, %s, 'm', 'q', %s, %s, %s, %s) returning id""",
                (uid, signed_in["device_id"], thread, created, answer, error))).fetchone())["id"]
        orphan = await turn(start - timedelta(minutes=5))
        answered = await turn(start - timedelta(minutes=5), answer="Yes.")
        failed = await turn(start - timedelta(minutes=5), error="down")
        fresh = await turn(start + timedelta(seconds=1))
    await orchestrator_routes.sweep_interrupted_turns(app.state.pool, start)
    assert (await _row(app, orphan))["error"] == orch_runs.INTERRUPTED_TEXT
    assert (await _row(app, orphan))["stopped_at"] is None
    assert (await _row(app, answered))["error"] is None and (await _row(app, failed))["error"] == "down"
    fresh_row = await _row(app, fresh)
    assert fresh_row["error"] is None and fresh_row["answer"] is None


async def test_stopped_turns_stay_out_of_history(app, client, signed_in, engines):
    await _model(client)
    engines["script"]["claude-opus-5-5"] = _answers("First answer.")
    first = await _start(client, "First?")
    await asyncio.wait_for(_run(app, signed_in, first["turn_id"]).task, 5)
    read = asyncio.Event()
    engines["script"]["claude-opus-5-5"] = _reads_then_hangs(read)
    second = await _start(client, "Second?", thread_id=first["thread_id"])
    await asyncio.wait_for(read.wait(), 5)
    assert await _stop(client, second["turn_id"]) == {"stopped": True}
    engines["script"]["claude-opus-5-5"] = _answers("Third answer.")
    third = await _start(client, "Third?", thread_id=first["thread_id"])
    await asyncio.wait_for(_run(app, signed_in, third["turn_id"]).task, 5)
    history = engines["calls"][-1]["history"]
    assert [m["content"] for m in history] == ["First?", "First answer."]


# --- shutdown: interrupted, not stopped ------------------------------------------------------------------------------

async def test_shutdown_stores_the_running_turn_interrupted(app, client, signed_in, engines):
    await _model(client)
    read = asyncio.Event()
    engines["script"]["claude-opus-5-5"] = _reads_then_hangs(read)
    started = await _start(client)
    run = _run(app, signed_in, started["turn_id"])
    await asyncio.wait_for(read.wait(), 5)
    registry = app.state.orch_runs
    try:
        await registry.close()
    finally:
        registry.closing = False
    assert run.events[-1]["code"] == "interrupted" and run.events[-1]["message"] == orch_runs.INTERRUPTED_TEXT
    row = await _row(app, started["turn_id"])
    assert row["error"] == orch_runs.INTERRUPTED_TEXT and row["stopped_at"] is None
    assert [s["tool"] for s in row["steps"]] == ["list_channels"]
    assert await _audit(app, started["turn_id"]) == ["interrupted"]
    assert orchestrator_routes.question_gate(signed_in["user_id"]).users == 0


async def test_shutdown_stores_a_turn_without_a_sink_interrupted(app, client, signed_in, engines):
    """Automations, the connector and Send to Orchestrator call run_ask with no sink: at shutdown their turn is stored
    interrupted too, through the same shielded write (no row left with neither answer nor error)."""
    await _model(client)
    read = asyncio.Event()
    engines["script"]["claude-opus-5-5"] = _reads_then_hangs(read)
    principal = orchestrator_routes.Principal(user_id=signed_in["user_id"], device_id=signed_in["device_id"],
                                              role="owner")
    seen = {}

    async def on_turn(conn, turn_id):
        seen["turn"] = turn_id
    task = asyncio.create_task(orchestrator_routes.run_ask(
        app.state, principal, orchestrator_routes.AskIn(question="Quiet?"), via="automation", on_turn=on_turn))
    await asyncio.wait_for(read.wait(), 5)
    registry = app.state.orch_runs
    registry.closing = True
    try:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    finally:
        registry.closing = False
    assert task.cancelled()
    row = await _row(app, seen["turn"])
    assert row["error"] == orch_runs.INTERRUPTED_TEXT and row["stopped_at"] is None


async def test_a_cancel_without_a_sink_outside_shutdown_is_left_to_the_caller(app, client, signed_in, engines):
    """The connector's revocation cancels its job's run_ask: the job's own handler (connector._stopped) writes the
    turn's error, so run_ask writes nothing there."""
    await _model(client)
    read = asyncio.Event()
    engines["script"]["claude-opus-5-5"] = _reads_then_hangs(read)
    principal = orchestrator_routes.Principal(user_id=signed_in["user_id"], device_id=signed_in["device_id"],
                                              role="owner")
    seen = {}

    async def on_turn(conn, turn_id):
        seen["turn"] = turn_id
    task = asyncio.create_task(orchestrator_routes.run_ask(
        app.state, principal, orchestrator_routes.AskIn(question="Revoked?"), via="connector", on_turn=on_turn))
    await asyncio.wait_for(read.wait(), 5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    row = await _row(app, seen["turn"])
    assert row["error"] is None and row["answer"] is None


async def test_stop_after_the_answer_committed_ends_as_finished(app, client, signed_in, engines, monkeypatch):
    """Final fix M2: a Stop whose cancel lands after the answer's transaction committed changes nothing: the run
    ends with RUN_FINISHED and the saved turn, no RUN_ERROR, no stopped audit row, and /stop says it did not stop."""
    import psycopg

    await _model(client)
    engines["script"]["claude-opus-5-5"] = _answers("All good.")
    armed, committed, release = [False], asyncio.Event(), asyncio.Event()
    real_record, real_aexit = orchestrator_routes.audit.record, psycopg.AsyncTransaction.__aexit__

    async def record(conn, **kw):
        if kw.get("action") == "orchestrator.ask" and kw.get("outcome") == "ok":
            armed[0] = True
        return await real_record(conn, **kw)

    async def aexit(self, exc_type, exc, tb):
        out = await real_aexit(self, exc_type, exc, tb)
        if armed[0] and exc_type is None:
            armed[0] = False
            committed.set()
            await release.wait()  # the commit is done; Stop's cancel lands here
        return out
    monkeypatch.setattr(orchestrator_routes.audit, "record", record)
    monkeypatch.setattr(psycopg.AsyncTransaction, "__aexit__", aexit)
    started = await _start(client)
    await asyncio.wait_for(committed.wait(), 5)
    assert await _stop(client, started["turn_id"]) == {"stopped": False}
    run = _run(app, signed_in, started["turn_id"])
    await asyncio.wait_for(asyncio.gather(run.task, return_exceptions=True), 5)
    assert not run.task.cancelled()
    assert [e["type"] for e in run.events if e["type"] in orch_runs.TERMINAL] == ["RUN_FINISHED"]
    assert run.events[-1]["result"]["turn"]["answer"] == "All good."
    row = await _row(app, started["turn_id"])
    assert row["answer"] == "All good." and row["error"] is None and row["stopped_at"] is None
    assert await _audit(app, started["turn_id"]) == ["ok"]


async def test_an_internal_error_after_the_model_answered_fails_the_turn(app, client, signed_in, engines,
                                                                          monkeypatch):
    """Final fix M6: an exception in the finalising tail (here the buttons and panels) stores the turn failed, so it
    never stays running until the next restart."""
    await _model(client)
    engines["script"]["claude-opus-5-5"] = _answers("All good.")

    async def broken(*a, **kw):
        raise RuntimeError("views broke")
    monkeypatch.setattr(agent_tools, "views_for", broken)
    started = await _start(client)
    run = _run(app, signed_in, started["turn_id"])
    await asyncio.wait_for(asyncio.gather(run.task, return_exceptions=True), 5)
    assert run.events[-1]["type"] == "RUN_ERROR" and run.events[-1]["code"] == "internal"
    row = await _row(app, started["turn_id"])
    assert row["answer"] is None and row["error"] == "The orchestrator hit an internal error."
    assert await _audit(app, started["turn_id"]) == ["error"]
