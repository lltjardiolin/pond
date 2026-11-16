"""Release 3.6 Task 3: the answer's text goes live (TEXT_MESSAGE_START / CONTENT / END per model round, never a
uacc-memory block), a backup switch or a failure resets it, and Orchestrator on Claude runs stream-json with every event
checked as it arrives. The text is provisional: the stored answer is computed from the final text exactly as before."""
import json
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from uacc import agent_loop, agent_tools, claude_code, daily_runs, orch_runs, orchestrator, vault
from uacc.agent_loop import TurnResult
from uacc.agent_loop import run_turn as REAL_RUN_TURN

from . import test_codex_engine as codex_tests
from .test_claude_code import _init, _result, _tool_use, fake  # noqa: F401
from .test_daily_runs import _at, _rows, _runs, Clock, owner, orch, online  # noqa: F401
from .test_daily_runs_budget import _playbook, _task
from .test_orch_runs import _events, _start, engines, RUNS, temp_master  # noqa: F401
from .test_orchestrator_backup import _add

H = {"x-uacc-request": "1"}
TEXT = ("TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END")
codex_fake = pytest.fixture(name="codex_fake")(codex_tests.fake._get_wrapped_function())


@pytest.fixture
def no_evidence(monkeypatch):
    async def build_evidence(*a, **kw):
        return orchestrator.Evidence()
    monkeypatch.setattr(orchestrator, "build_evidence", build_evidence)


def _round(*parts):
    """One model round as `claude -p --include-partial-messages` prints it: the partial events, then the message."""
    ev = [{"type": "stream_event", "event": {"type": "message_start", "message": {"id": "msg_x"}}},
          {"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
                                             "content_block": {"type": "text", "text": ""}}}]
    ev += [{"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                              "delta": {"type": "text_delta", "text": p}}} for p in parts]
    ev += [{"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}},
           {"type": "stream_event", "event": {"type": "message_stop"}},
           {"type": "assistant", "message": {"content": [{"type": "text", "text": "".join(parts)}]}}]
    return ev


async def _claude_default(app, uid):
    async with app.state.pool.connection() as conn:
        await conn.execute("update llm_providers set is_default = false where user_id = %s", (uid,))
        return str((await (await conn.execute(
            """insert into llm_providers (user_id, kind, label, model, oauth_token_ciphertext, key_last4, is_default)
               values (%s, 'claude_subscription', 'Claude', 'claude-opus-5-5', %s, 'oken', true) returning id""",
            (uid, vault.encrypt("sk-ant-oat-token")))).fetchone())["id"])


async def _answer(app, turn_id):
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute("select answer, error from orchestrator_turns where id = %s",
                                          (turn_id,))).fetchone())


def _messages(events):
    """The text events as [(messageId, joined text)], checking each message is START, CONTENT..., END."""
    out, open_id = [], None
    for e in events:
        if e["type"] == "TEXT_MESSAGE_START":
            assert open_id is None
            open_id = e["messageId"]
            out.append([open_id, ""])
        elif e["type"] == "TEXT_MESSAGE_CONTENT":
            assert e["messageId"] == open_id and e["delta"]
            out[-1][1] += e["delta"]
        elif e["type"] == "TEXT_MESSAGE_END":
            assert e["messageId"] == open_id
            open_id = None
    return [tuple(m) for m in out]


def _custom(events, name):
    return [i for i, e in enumerate(events) if e["type"] == "CUSTOM" and e["name"] == name]


async def test_claude_deltas_become_text_events(app, client, signed_in, fake, no_evidence):  # noqa: F811
    await _claude_default(app, signed_in["user_id"])
    fake.play([_init("agent_noemail"), *_round("Checking ", "the channels."), {"__call": "list_channels"},
               *_round("ORBIT ", "is ", "up."), _result("ORBIT is up.")])
    started = await _start(client)
    events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    assert events[-1]["type"] == "RUN_FINISHED", events[-1]
    messages = _messages(events)
    assert [t for _, t in messages] == ["Checking the channels.", "ORBIT is up."]
    assert messages[0][0] != messages[1][0]  # a new message id per model round
    kinds = [e["type"] for e in events if e["type"] in TEXT or e["type"].startswith("STEP")]
    assert kinds == [*TEXT[:2], "TEXT_MESSAGE_CONTENT", TEXT[2], "STEP_STARTED", "STEP_FINISHED",
                     TEXT[0], *[TEXT[1]] * 3, TEXT[2]]
    row = await _answer(app, started["turn_id"])
    assert row["answer"] == events[-1]["result"]["turn"]["answer"] == "ORBIT is up."  # the result event's text
    argv = fake()[0]["argv"]
    assert "--include-partial-messages" in argv


async def test_memory_blocks_never_stream(fake):  # noqa: F811
    seen = []
    ctx = SimpleNamespace(steps=[], on_event=lambda type_, fields: seen.append({"type": type_, **fields}))
    block = '```uacc-memory\n{"note": "Owner takes his coffee black"}\n```'
    fake.play([_init(), *_round("Noted. ```uacc-mem", 'ory\n{"note": "Owner takes his', ' coffee black"}\n``` Done.'),
               _result(f"Noted. {block} Done.")])
    out = await claude_code.run_agent("claude-opus-5-5", "SYS", [], "q", ctx, oauth_token="tok", toolset="agent",
                                      allowed=agent_tools.TOOLSETS["agent"], live=True)
    assert out.text == f"Noted. {block} Done."  # the final text is untouched: run_ask post-processes it as before
    (message,) = _messages(seen)
    streamed = message[1]
    assert "uacc-memory" not in streamed and "coffee" not in streamed and "note" not in streamed
    assert streamed.startswith("Noted.") and streamed.endswith("Done.")


def test_text_filter_holds_back_only_what_may_be_a_block():
    f = orch_runs.TextFilter()
    assert f.feed("a `") == "a "  # a backtick may open a block
    assert f.feed("x") == "`x"
    assert f.feed("``") == ""
    assert f.feed("`uacc-memory {\"note\": 1}`") == ""
    assert f.feed("`` tail") == " tail"
    assert f.feed(" ```uacc-memory {") == " "
    assert f.flush() == ""  # an unclosed block never streams
    assert f.feed("``") == "" and f.flush() == "``"


async def test_backup_switch_resets_streamed_text(app, client, signed_in, engines):  # noqa: F811
    main, backup = await _main_and_backup(client)

    async def main_run(ctx):
        orch_runs.TextOut(ctx).delta("Hel")
        exc = orchestrator.ProviderError("Anthropic error 529. Try again shortly.")
        raise exc

    async def backup_run(ctx):
        out = orch_runs.TextOut(ctx)
        out.message("Hello from the backup.")
        return TurnResult("Hello from the backup.", "end_turn", {"input_tokens": 1, "output_tokens": 1}, ctx.steps)
    engines[main["model"]], engines[backup["model"]] = main_run, backup_run
    started = await _start(client)
    events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    assert events[-1]["type"] == "RUN_FINISHED"
    (reset,), (switch,) = _custom(events, "text_reset"), _custom(events, "backup_switch")
    assert events[reset]["value"] == {"reason": "backup"} and switch == reset + 1
    assert "Anthropic error 529" in events[switch]["value"]["notice"]
    first, second = _messages(events)
    assert first[1] == "Hel" and second[1] == "Hello from the backup."
    hel = next(i for i, e in enumerate(events) if e.get("delta") == "Hel")
    backup_start = next(i for i, e in enumerate(events) if e.get("messageId") == second[0])
    assert hel < reset < switch < backup_start
    # the failed attempt's open message was closed before the reset
    assert events[reset - 1] == {"seq": events[reset - 1]["seq"], "type": "TEXT_MESSAGE_END", "messageId": first[0]}
    assert events[-1]["result"]["turn"]["answer"] == "Hello from the backup."


async def _main_and_backup(client):
    main = await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    backup = await _add(client, "openai", "gpt-backup-1", "sk-openai-backup-123456789")
    r = await client.put(f"/api/v2/orchestrator/providers/{backup['id']}/backup", headers=H, json={"backup": True})
    assert r.status_code == 200, r.text
    return main, backup


async def test_lockdown_resets_streamed_text(app, client, signed_in, fake, no_evidence):  # noqa: F811
    await _claude_default(app, signed_in["user_id"])
    backup = await _add(client, "openai", "gpt-backup-1", "sk-openai-backup-123456789")
    r = await client.put(f"/api/v2/orchestrator/providers/{backup['id']}/backup", headers=H, json={"backup": True})
    assert r.status_code == 200, r.text
    fake.play([_init("agent_noemail"), *_round("Let me ", "check."), _tool_use("Bash"), {"__hang": 30}])
    started = await _start(client)
    events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    assert events[-1]["type"] == "RUN_ERROR" and "not allowed" in events[-1]["message"]
    (reset,) = _custom(events, "text_reset")
    assert events[reset]["value"] == {"reason": "lockdown"} and reset == len(events) - 2
    assert not _custom(events, "backup_switch")  # a breach never moves to the backup
    assert [t for _, t in _messages(events)] == ["Let me check."]


async def test_plain_failure_after_text_resets_it(app, client, signed_in, engines):  # noqa: F811
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")

    async def fails(ctx):
        orch_runs.TextOut(ctx).delta("Half an ans")
        raise orchestrator.ProviderError("Anthropic error 500. Try again shortly.")
    engines["claude-opus-5-5"] = fails
    started = await _start(client)
    events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    (reset,) = _custom(events, "text_reset")
    assert events[reset]["value"] == {"reason": "error"} and events[-1]["type"] == "RUN_ERROR"
    assert reset == len(events) - 2


def _sse(*events) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _anthropic_stream(text: str, tool: str | None = None) -> bytes:
    start = {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 1, "cache_read_input_tokens": 0,
                  "cache_creation_input_tokens": 0}}}
    words = text.split(" ")
    ev = [start, {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}]
    ev += [{"type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": w + ("" if i == len(words) - 1 else " ")}}
           for i, w in enumerate(words)]
    ev += [{"type": "content_block_stop", "index": 0}]
    if tool:
        ev += [{"type": "content_block_start", "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": tool, "input": {}}},
               {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
               {"type": "content_block_stop", "index": 1}]
    ev += [{"type": "message_delta", "delta": {"stop_reason": "tool_use" if tool else "end_turn",
                                               "stop_sequence": None}, "usage": {"output_tokens": 9}},
           {"type": "message_stop"}]
    return _sse(*ev)


async def test_anthropic_api_streams_text(app, client, signed_in, no_evidence):
    seen = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen.append({"url": str(request.url), "body": body, "beta": request.headers.get("anthropic-beta")})
        reply = _anthropic_stream("Let me look.", "list_channels") if len(seen) == 1 else \
            _anthropic_stream("All channels are fine.")
        return httpx2.Response(200, content=reply, headers={"content-type": "text/event-stream"})
    app.state.llm_http_client = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    try:
        await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
        started = await _start(client)
        events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    finally:
        del app.state.llm_http_client
    assert events[-1]["type"] == "RUN_FINISHED", events[-1]
    assert [t for _, t in _messages(events)] == ["Let me look.", "All channels are fine."]
    assert [e["stepName"] for e in events if e["type"] == "STEP_STARTED"] == ["list_channels"]  # tool rounds run
    assert len(seen) == 2 and all(s["body"]["stream"] is True for s in seen)
    # the server-side-fallback beta path is kept for the models that offer it
    assert all("server-side-fallback-2026-07-01" in (s["beta"] or "") for s in seen)
    assert seen[1]["body"]["messages"][-1]["content"][0]["type"] == "tool_result"
    turn = events[-1]["result"]["turn"]
    assert turn["answer"] == "All channels are fine." and turn["usage"]["input_tokens"] == 200


async def test_anthropic_stream_errors_map_like_create():
    def handler(request):
        return httpx2.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "x"}})
    client = anthropic.AsyncAnthropic(api_key="k", max_retries=0,
                                      http_client=anthropic.DefaultAsyncHttpxClient(
                                          transport=httpx2.MockTransport(handler)))
    params = {"model": "claude-opus-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    for model in ("claude-opus-5-5", "claude-haiku-5-5"):
        with pytest.raises(orchestrator.ProviderError, match="rate limit"):
            await orchestrator.anthropic_stream(client, model, params | {"model": model}, lambda t: None)
        with pytest.raises(orchestrator.ProviderError, match="rate limit"):
            await orchestrator.anthropic_create(client, model, params | {"model": model})


async def test_codex_agent_messages_stream(codex_fake, monkeypatch):
    codex_tests.loki_on(monkeypatch)
    import uuid
    user = uuid.uuid4()
    codex_tests._sign_in(user)
    seen = []
    ctx = SimpleNamespace(steps=[], on_event=lambda type_, fields: seen.append({"type": type_, **fields}))
    result = await codex_tests._run(user, tools=True, ctx=ctx, toolset="agent")
    assert result["text"] == "Hello Owner"  # the stored text is the last message, as before
    assert [t for _, t in _messages(seen)] == ["first", "Hello Owner"]
    assert len({m for m, _ in _messages(seen)}) == 2


async def test_automation_turns_have_no_text_events_and_unchanged_answers(app, owner, orch, fake,  # noqa: F811
                                                                          monkeypatch):
    uid = owner["user_id"]
    await _playbook(app, uid, "hermes-test:wren", "Wren standing work: triage tickets.")
    await _task(app, uid, "hermes-test", "wren", "Check the backup report", "replied", reply="all done")
    await _claude_default(app, uid)
    monkeypatch.setattr(agent_loop, "run_turn", REAL_RUN_TURN)
    sinks = []
    real_init = orch_runs.TextOut.__init__

    def spy(self, ctx):
        sinks.append(getattr(ctx, "on_event", None))
        real_init(self, ctx)
    monkeypatch.setattr(orch_runs.TextOut, "__init__", spy)
    final = _result("Plan drafted for Wren.")
    fake.play([_init("automation_noemail"),
               *_round("Drafting."), {"__call": "propose_morning_plan",
                                      "args": {"agents": [{"agent": "Wren", "items": ["Check the backup report"]}]}},
               *_round("Plan drafted ", "for Wren."), final])
    assert await _runs(app, Clock(_at(7, 0))).morning_plan(uid) == "ok"
    (row,) = await _rows(app, "select answer, steps from orchestrator_turns where user_id = %s and question like %s",
                         uid, daily_runs.MORNING_HEAD + "%")
    # the same answer the json-mode result of this script stores
    assert row["answer"] == claude_code._parse(json.dumps(final).encode(), b"")["result"]
    assert sinks and all(s is None for s in sinks)  # no viewer: nothing is emitted
    assert [s["tool"] for s in row["steps"] if not s.get("preloaded")] == ["propose_morning_plan"]


# --- fix round 1: a stream that breaks maps to the same ProviderError as create() ----------------------------------

class _Broken(httpx2.AsyncByteStream):
    """A response body that sends `head`, then the connection drops (or, with `tail`, sends that and ends)."""

    def __init__(self, head: bytes, tail: bytes | None = None):
        self.head, self.tail = head, tail

    async def __aiter__(self):
        yield self.head
        if self.tail is None:
            raise httpx2.ReadError("peer closed connection without sending complete message body")
        yield self.tail


def _start_event():
    return {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}}


def _broken_client(head: bytes, tail: bytes | None = None):
    def handler(request):
        return httpx2.Response(200, stream=_Broken(head, tail), headers={"content-type": "text/event-stream"})
    return anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))


HEAD = _sse(_start_event(), {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}})


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-haiku-5-5"])  # the fallback beta path and the plain one
async def test_a_dropped_stream_maps_like_create(model):
    client = anthropic.AsyncAnthropic(api_key="k", max_retries=0, http_client=_broken_client(HEAD))
    got = []
    params = {"model": model, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(orchestrator.ProviderError) as info:
        await orchestrator.anthropic_stream(client, model, params, got.append)
    assert str(info.value) == "Couldn't reach Anthropic from the server." and got == ["Hel"]


@pytest.mark.parametrize("kind, message", [
    ("overloaded_error", "Anthropic error 529. Try again shortly."),
    ("rate_limit_error", "Anthropic rate limit reached. Try again in a minute."),
    ("api_error", "Anthropic error 500. Try again shortly.")])
async def test_an_error_event_mid_stream_is_readable(kind, message):
    tail = _sse({"type": "error", "error": {"type": kind, "message": "Overloaded"}})
    client = anthropic.AsyncAnthropic(api_key="k", max_retries=0, http_client=_broken_client(HEAD, tail))
    params = {"model": "claude-opus-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(orchestrator.ProviderError) as info:
        await orchestrator.anthropic_stream(client, "claude-opus-5-5", params, lambda t: None)
    assert str(info.value) == message and "200" not in str(info.value)


async def test_a_dropped_stream_falls_over_to_the_backup(app, client, signed_in, no_evidence, monkeypatch):
    app.state.llm_http_client = _broken_client(HEAD)
    try:
        main, backup = await _main_and_backup(client)

        async def run_turn(provider, api_key, ctx, history, prompt, **kw):
            if provider["kind"] == "openai":
                orch_runs.TextOut(ctx).message("Backup answer.")
                return TurnResult("Backup answer.", "end_turn", {"input_tokens": 1, "output_tokens": 1}, ctx.steps)
            return await REAL_RUN_TURN(provider, api_key, ctx, history, prompt, **kw)
        monkeypatch.setattr(agent_loop, "run_turn", run_turn)
        started = await _start(client)
        events = _events((await client.get(f"{RUNS}/{started['turn_id']}/events")).text)
    finally:
        del app.state.llm_http_client
    assert events[-1]["type"] == "RUN_FINISHED", events[-1]
    (reset,), (switch,) = _custom(events, "text_reset"), _custom(events, "backup_switch")
    assert events[reset]["value"] == {"reason": "backup"} and "Couldn't reach Anthropic" in events[switch]["value"][
        "notice"]
    assert [t for _, t in _messages(events)] == ["Hel", "Backup answer."]
    assert events[-1]["result"]["turn"]["answer"] == "Backup answer."
