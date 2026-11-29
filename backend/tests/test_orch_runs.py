"""Release 3.6 Task 1: a Orchestrator turn started from the app runs in its own tracked task (POST /runs answers at once), a
per-person registry keeps the run's event log in memory, and GET /runs/{turn_id}/events replays it and follows live
(AG-UI event names, hand-written SSE)."""
import asyncio
import hashlib
import json
import re
import secrets as pysecrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest

from uacc import agent_loop, agent_tools, orch_runs, orchestrator, vault
from uacc.agent_loop import TurnResult
from uacc.api import orchestrator_routes

H = {"x-uacc-request": "1"}
RUNS = "/api/v2/orchestrator/runs"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
def engines(monkeypatch):
    """Orchestrator's model stubbed per model name, as tests/test_orchestrator_backup.py: `script[model]` is an async
    function (ctx) -> TurnResult that may raise; it may call agent_tools.call_tool(ctx, ...) so step events fire."""
    script = {}

    async def build_evidence(*a, **kw):
        return orchestrator.Evidence()

    async def run_turn(provider, api_key, ctx, history, prompt, **kw):
        return await script[provider["model"]](ctx)

    monkeypatch.setattr(orchestrator, "build_evidence", build_evidence)
    monkeypatch.setattr(agent_loop, "run_turn", run_turn)
    return script


def _result(ctx, text):
    return TurnResult(text, "end_turn", {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01}, ctx.steps)


def _reads_then_answers(text: str, release: asyncio.Event | None = None):
    """One read (list_channels), then, once `release` is set (if given), the answer."""
    async def run(ctx):
        await agent_tools.call_tool(ctx, "list_channels", {})
        if release is not None:
            await release.wait()
        return _result(ctx, text)
    return run


async def _model(client, model="claude-opus-5-5"):
    r = await client.post("/api/v2/orchestrator/providers", headers=H,
                          json={"kind": "anthropic", "model": model, "api_key": "sk-ant-main-123456789"})
    assert r.status_code == 200, r.text
    return r.json()["provider"]


def _events(body: str) -> list[dict]:
    """The SSE body as events: each frame's id, event and data (JSON), keepalive comments skipped."""
    out = []
    for frame in body.split("\n\n"):
        lines = [ln for ln in frame.split("\n") if ln and not ln.startswith(":")]
        if not lines:
            continue
        fields = dict(ln.split(": ", 1) for ln in lines)
        data = json.loads(fields["data"])
        assert int(fields["id"]) == data["seq"] and fields["event"] == data["type"]
        out.append(data)
    return out


async def _start(client, question="Is ORBIT up?", **extra):
    r = await client.post(RUNS, headers=H, json={"question": question, **extra})
    assert r.status_code == 202, r.text
    return r.json()


def _run(app, signed_in, turn_id) -> orch_runs.Run:
    run = app.state.orch_runs.get(signed_in["user_id"], UUID(str(turn_id)))
    assert run is not None
    return run


async def _turn_row(app, turn_id):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute("select * from orchestrator_turns where id = %s", (turn_id,))).fetchone()


async def _turn_count(app, uid) -> int:
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute("select count(*) as n from orchestrator_turns where user_id = %s",
                                          (uid,))).fetchone())["n"]


async def test_start_returns_at_once_and_the_stream_ends_with_the_saved_turn(app, client, signed_in, engines):
    await _model(client)
    release = asyncio.Event()
    engines["claude-opus-5-5"] = _reads_then_answers("ORBIT is up.", release)
    started = await _start(client)
    run = _run(app, signed_in, started["turn_id"])
    assert not run.done and str(run.thread_id) == started["thread_id"]  # 202 came back while the turn runs
    release.set()
    r = await client.get(f"{RUNS}/{started['turn_id']}/events")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = _events(r.text)
    assert [e["type"] for e in events] == ["RUN_STARTED", "STEP_STARTED", "STEP_FINISHED", "RUN_FINISHED"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert events[0]["threadId"] == started["thread_id"] and events[0]["runId"] == started["turn_id"]
    assert events[1] == {"seq": 2, "type": "STEP_STARTED", "stepName": "list_channels"}
    row = await _turn_row(app, started["turn_id"])
    turn = events[-1]["result"]["turn"]
    assert turn["answer"] == row["answer"] == "ORBIT is up."
    assert turn["id"] == started["turn_id"] and turn["thread_id"] == started["thread_id"]
    assert events[-1]["runId"] == started["turn_id"] and events[-1]["threadId"] == started["thread_id"]
    assert turn["steps"] == row["steps"] and events[2]["step"] == row["steps"][0]


async def test_step_event_carries_the_stored_step_not_raw_args(app, client, signed_in, engines):
    await _model(client)
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', "
                           "send_verified = true where id = 'hermes-test'")
    seen = {}

    async def blocked(ctx):
        out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Pay",
                                                                "message": "Use card 4111 1111 1111 1111"})
        assert out["blocked"] == ["card_number"]
        seen["step"] = json.loads(json.dumps(ctx.steps[-1]))
        return _result(ctx, "Blocked it.")
    engines["claude-opus-5-5"] = blocked
    started = await _start(client)
    events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    step_started = next(e for e in events if e["type"] == "STEP_STARTED")
    step_finished = next(e for e in events if e["type"] == "STEP_FINISHED")
    assert step_started == {"seq": step_started["seq"], "type": "STEP_STARTED", "stepName": "message_agent"}
    assert step_finished["stepName"] == "message_agent" and step_finished["step"] == seen["step"]
    assert step_finished["step"]["args"]["message"].startswith("[redacted")
    # the card's digits nowhere: ids and times are taken out first, as a random id or a time could hold "4111"
    shown = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<id>", json.dumps(events))
    shown = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)?", "<time>", shown)
    assert "4111" not in shown


async def test_run_survives_the_viewer_leaving(app, client, signed_in, engines):
    await _model(client)
    release = asyncio.Event()
    engines["claude-opus-5-5"] = _reads_then_answers("Still saved.", release)
    started = await _start(client)
    run = _run(app, signed_in, started["turn_id"])
    async for event in run.follow(0):  # the phone locks right after the first event
        assert event["type"] == "RUN_STARTED"
        break
    release.set()
    await asyncio.wait_for(run.task, 5)
    assert run.done and run.events[-1]["type"] == "RUN_FINISHED"
    assert (await _turn_row(app, started["turn_id"]))["answer"] == "Still saved."


async def test_late_subscriber_gets_the_replay_then_live(app, client, signed_in, engines):
    await _model(client)
    release = asyncio.Event()
    engines["claude-opus-5-5"] = _reads_then_answers("Both see it.", release)
    started = await _start(client)
    run = _run(app, signed_in, started["turn_id"])

    async def watch():
        return [e["seq"] for e in [ev async for ev in run.follow(0)]], run.events[-1]["type"]
    first = asyncio.create_task(watch())
    for _ in range(100):  # until RUN_STARTED, STEP_STARTED (and STEP_FINISHED) are in the log
        if len(run.events) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(run.events) >= 2 and not run.done
    second = asyncio.create_task(watch())
    await asyncio.sleep(0)
    release.set()
    (a, last_a), (b, last_b) = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert a == b == list(range(1, len(run.events) + 1))
    assert run.events[-1]["type"] == "RUN_FINISHED"


async def test_after_skips_seen_events(app, client, signed_in, engines):
    await _model(client)
    engines["claude-opus-5-5"] = _reads_then_answers("Done.")
    started = await _start(client)
    await asyncio.wait_for(_run(app, signed_in, started["turn_id"]).task, 5)
    url = f"{RUNS}/{started['turn_id']}/events"
    by_query = _events((await client.get(url, params={"after": 2})).text)
    by_header = _events((await client.get(url, headers={"Last-Event-ID": "2"})).text)
    assert [e["seq"] for e in by_query] == [e["seq"] for e in by_header] == [3, 4]
    assert by_query[-1]["type"] == "RUN_FINISHED"


async def test_refusals_happen_before_anything_starts(app, client, signed_in, engines):
    uid = signed_in["user_id"]
    r = await client.post(RUNS, headers=H, json={"question": "Anyone there?"})  # no model connected
    assert r.status_code == 409 and "connect a model first" in r.json()["detail"]
    assert await _turn_count(app, uid) == 0 and app.state.orch_runs.current(uid) is None

    await _model(client)
    engines["claude-opus-5-5"] = _reads_then_answers("never")
    gate = orchestrator_routes.question_gate(uid)
    assert gate.try_enter()
    try:
        r = await client.post(RUNS, headers=H, json={"question": "Busy?"})
    finally:
        gate.leave()
    assert r.status_code == 429 and r.json()["detail"] == {"message": "one question at a time", "reason": "in_app"}

    r = await client.post(RUNS, headers=H, json={"question": "Here?",
                                                 "thread_id": "00000000-0000-0000-0000-000000000001"})
    assert r.status_code == 404 and r.json()["detail"] == "conversation not found"
    r = await client.post(RUNS, headers=H, json={"question": "Here?",
                                                 "channel_id": "00000000-0000-0000-0000-000000000001"})
    assert r.status_code == 404 and r.json()["detail"] == "channel not found"
    assert await _turn_count(app, uid) == 0

    async with app.state.pool.connection() as conn:
        await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, answer, usage)
               values (%s, %s, 'm', 'spent', 'ok', '{"cost_usd": 6}')""", (uid, signed_in["device_id"]))
    r = await client.post(RUNS, headers=H, json={"question": "Over the cap?"})
    assert r.status_code == 429 and r.json()["detail"].startswith("daily orchestrator limit reached")
    assert await _turn_count(app, uid) == 1 and app.state.orch_runs.current(uid) is None
    assert gate.users == 0  # every refusal gave the gate back


async def test_failure_ends_with_run_error(app, client, signed_in, engines):
    await _model(client)

    async def fails(ctx):
        raise orchestrator.ProviderError("Anthropic is overloaded.")
    engines["claude-opus-5-5"] = fails
    asked = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Up?"})
    assert asked.status_code == 502
    detail = asked.json()["detail"]
    started = await _start(client, "Up?")
    events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    assert [e["type"] for e in events] == ["RUN_STARTED", "RUN_ERROR"]
    assert events[-1] == {"seq": 2, "type": "RUN_ERROR", "message": detail["message"], "code": "failed",
                          "threadId": detail["thread_id"]}
    assert detail["thread_id"] is None  # a new conversation that did nothing stays hidden

    # in an existing conversation the thread is shown
    engines["claude-opus-5-5"] = _reads_then_answers("ok")
    first = await _start(client, "First")
    await asyncio.wait_for(_run(app, signed_in, first["turn_id"]).task, 5)
    engines["claude-opus-5-5"] = fails
    again = await _start(client, "Again?", thread_id=first["thread_id"])
    events = _events((await client.get(f"{RUNS}/{again['turn_id']}/events")).text)
    assert events[-1]["code"] == "failed" and events[-1]["threadId"] == first["thread_id"]
    assert (await _turn_row(app, again["turn_id"]))["error"] == "Anthropic is overloaded."


async def test_internal_error_ends_with_run_error_internal(app, client, signed_in, engines):
    await _model(client)

    async def breaks(ctx):
        raise RuntimeError("bug")
    engines["claude-opus-5-5"] = breaks
    started = await _start(client)
    events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    assert events[-1]["type"] == "RUN_ERROR" and events[-1]["code"] == "internal"
    assert "bug" not in events[-1]["message"]


async def test_current_and_keep_window(app, client, signed_in, engines, monkeypatch):
    await _model(client)
    release = asyncio.Event()
    engines["claude-opus-5-5"] = _reads_then_answers("Kept a minute.", release)
    started = await _start(client)
    current = (await client.get(f"{RUNS}/current")).json()
    assert current == {"turn_id": started["turn_id"], "thread_id": started["thread_id"], "done": False}
    release.set()
    await asyncio.wait_for(_run(app, signed_in, started["turn_id"]).task, 5)
    assert (await client.get(f"{RUNS}/current")).json()["done"] is True
    clock = orch_runs._clock()
    monkeypatch.setattr(orch_runs, "_clock", lambda: clock + orch_runs.KEEP_S - 1)
    assert (await client.get(f"{RUNS}/current")).json()["turn_id"] == started["turn_id"]
    monkeypatch.setattr(orch_runs, "_clock", lambda: clock + orch_runs.KEEP_S + 1)
    assert (await client.get(f"{RUNS}/current")).json() == {"run": None}
    r = await client.get(f"{RUNS}/{started['turn_id']}/events")
    assert r.status_code == 404 and r.json()["detail"] == {"message": "This answer is no longer live."}


async def test_other_users_run_is_invisible(app, client, signed_in, engines):
    await _model(client)
    release = asyncio.Event()
    engines["claude-opus-5-5"] = _reads_then_answers("Mine.", release)
    started = await _start(client)
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        other = (await (await conn.execute(
            "insert into users (display_name, role) values ('Other', 'owner') returning id")).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'X', %s, %s) returning id",
            (other, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), other, device, datetime.now(UTC) + timedelta(hours=1)))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:9140",
                                     headers={"origin": "http://localhost:9140"},
                                     cookies={"uacc_session": token}) as theirs:
            assert (await theirs.get(f"{RUNS}/current")).json() == {"run": None}
            r = await theirs.get(f"{RUNS}/{started['turn_id']}/events")
            assert r.status_code == 404
    finally:
        release.set()
        await asyncio.wait_for(_run(app, signed_in, started["turn_id"]).task, 5)


async def test_ask_without_a_sink_emits_nothing(app, client, signed_in, engines):
    await _model(client)
    seen = {}

    async def run(ctx):
        seen["on_event"] = ctx.on_event
        await agent_tools.call_tool(ctx, "list_channels", {})
        return _result(ctx, "Quiet.")
    engines["claude-opus-5-5"] = run
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Quiet?"})
    assert r.status_code == 200, r.text
    assert "on_event" in seen and seen["on_event"] is None
    assert app.state.orch_runs.current(signed_in["user_id"]) is None


# --- the registry and Run, directly -------------------------------------------------------------------------------

async def test_on_event_errors_never_break_the_tool(app, client, signed_in, engines):
    await _model(client)

    async def run(ctx):
        def explode(type_, fields):
            raise RuntimeError("viewer bug")
        ctx.on_event = explode
        out = await agent_tools.call_tool(ctx, "list_channels", {})
        assert "error" not in out and ctx.steps[-1]["ok"]
        return _result(ctx, "Fine.")
    engines["claude-opus-5-5"] = run
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Fine?"})
    assert r.status_code == 200, r.text


async def test_follow_after_and_terminal():
    run = orch_runs.Run(user_id=None)
    run.emit("RUN_STARTED", threadId="t", runId="r")
    run.emit("STEP_STARTED", stepName="x")
    got = []

    async def consume():
        async for ev in run.follow(1):
            got.append(ev["seq"])
    task = asyncio.create_task(consume())
    await asyncio.sleep(0)
    run.emit("RUN_FINISHED", threadId="t", runId="r", result={})
    run.emit("STEP_STARTED", stepName="late")  # nothing after the terminal event
    await asyncio.wait_for(task, 1)
    assert got == [2, 3] and run.done and len(run.events) == 3


async def test_close_interrupts_running_runs():
    registry = orch_runs.Registry()
    run = orch_runs.Run(user_id="u")
    run.turn_id, run.thread_id = "turn", "thread"

    async def forever():
        await asyncio.Event().wait()
    run.task = asyncio.create_task(forever())
    registry.register(run)
    run.emit("RUN_STARTED", threadId="thread", runId="turn")
    await registry.close()
    assert run.task.cancelled() and run.done
    assert run.events[-1]["type"] == "RUN_ERROR" and run.events[-1]["code"] == "interrupted"
    assert run.events[-1]["threadId"] == "thread"


async def test_sse_keepalive(monkeypatch):
    monkeypatch.setattr(orch_runs, "KEEPALIVE_S", 0.01)
    run = orch_runs.Run(user_id=None)
    run.emit("RUN_STARTED", threadId="t", runId="r")
    frames = []

    async def read():
        async for chunk in orch_runs.sse(run, 0):
            frames.append(chunk)
    task = asyncio.create_task(read())
    await asyncio.sleep(0.05)
    run.emit("RUN_FINISHED", threadId="t", runId="r", result={})
    await asyncio.wait_for(task, 1)
    assert frames[0] == 'id: 1\nevent: RUN_STARTED\ndata: {"seq": 1, "type": "RUN_STARTED", "threadId": "t", ' \
                        '"runId": "r"}\n\n'
    assert ": keepalive\n\n" in frames and frames[-1].startswith("id: 2\nevent: RUN_FINISHED\n")


# --- fix round 1 ----------------------------------------------------------------------------------------------------

async def test_a_stream_ends_after_stream_max_s_and_the_next_one_continues(app, client, signed_in, engines,
                                                                           monkeypatch):
    monkeypatch.setattr(orch_runs, "STREAM_MAX_S", 0.1)
    await _model(client)
    release = asyncio.Event()
    engines["claude-opus-5-5"] = _reads_then_answers("Reconnected.", release)
    started = await _start(client)
    url = f"{RUNS}/{started['turn_id']}/events"
    first = _events((await asyncio.wait_for(client.get(url), 5)).text)
    assert first and not {"RUN_FINISHED", "RUN_ERROR"} & {e["type"] for e in first}  # ended with the run going
    assert not _run(app, signed_in, started["turn_id"]).done
    release.set()
    rest = _events((await client.get(url, params={"after": first[-1]["seq"]})).text)
    assert [e["seq"] for e in first + rest] == list(range(1, len(first) + len(rest) + 1))
    assert rest[-1]["type"] == "RUN_FINISHED" and rest[-1]["result"]["turn"]["answer"] == "Reconnected."


async def test_never_started_runs_are_pruned():
    registry = orch_runs.Registry()
    run = orch_runs.Run(user_id="u")

    async def refused():
        raise RuntimeError("refused before the turn row")
    run.task = asyncio.create_task(refused())
    registry.register(run)
    await asyncio.gather(run.task, return_exceptions=True)
    assert registry.current("u") is None and registry._live("u") == []


async def test_refusal_race_inside_run_ask(app, client, signed_in, engines, monkeypatch):
    """The cap is reached between POST /runs' checks and run_ask's own: POST /runs answers with run_ask's 429, and
    nothing is left behind (no turn row, the gate free, no run kept)."""
    await _model(client)
    engines["claude-opus-5-5"] = _reads_then_answers("never")
    calls = []
    real = orchestrator_routes.daily_cap_reached

    async def cap(conn, user_id):
        calls.append(user_id)
        return None if len(calls) == 1 else "daily orchestrator limit reached (raced)"
    monkeypatch.setattr(orchestrator_routes, "daily_cap_reached", cap)
    uid = signed_in["user_id"]
    r = await client.post(RUNS, headers=H, json={"question": "Race?"})
    assert r.status_code == 429 and r.json()["detail"] == "daily orchestrator limit reached (raced)"
    assert len(calls) == 2 and await _turn_count(app, uid) == 0
    assert orchestrator_routes.question_gate(uid).users == 0
    assert app.state.orch_runs.current(uid) is None and app.state.orch_runs._live(uid) == []
    monkeypatch.setattr(orchestrator_routes, "daily_cap_reached", real)


async def test_a_run_cancelled_before_its_first_step_gives_the_gate_back(app, signed_in):
    gate = orchestrator_routes.QuestionGate()
    assert gate.try_enter()
    run = orch_runs.Run(signed_in["user_id"])
    task = orchestrator_routes.start_run_task(app.state, None, None, gate, run)
    task.cancel()  # before the job ever ran (shutdown in that instant)
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)  # the done callback
    assert task.cancelled() and gate.users == 0 and gate.try_enter()
