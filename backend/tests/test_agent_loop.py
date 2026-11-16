"""Tool-using agent loop for API providers (Anthropic Messages API and OpenAI-compatible /chat/completions),
plus trust labels on citations."""
import json
import uuid
import tomllib

import anthropic
import httpx
import httpx2
import pytest
import respx

from uacc import agent_loop, agent_tools, vault
from uacc.orchestrator import AGENT_SYSTEM_PROMPT, Evidence, check_citations, trust_label
from uacc import instance

OPENAI = "https://api.openai.com/v1/chat/completions"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


def _tool_use(n: int) -> dict:
    return {"content": [{"type": "text", "text": "Checking."},
                        {"type": "tool_use", "id": f"toolu_{n}", "name": "agents_status", "input": {}}],
            "stop_reason": "tool_use"}


TEXT = {"content": [{"type": "text", "text": "ORBIT is online [I:hermes-test]."}], "stop_reason": "end_turn"}


@pytest.fixture
def claude():
    """Scripts a sequence of Messages API replies at the SDK's httpx2 transport (the last one repeats)."""
    seen = {"requests": [], "replies": []}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["requests"].append(json.loads(request.content))
        n = len(seen["requests"])
        r = seen["replies"][min(n, len(seen["replies"])) - 1]
        r = r(n) if callable(r) else r
        return httpx2.Response(200, json={
            "id": f"msg_{n}", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": r["content"], "stop_reason": r["stop_reason"], "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0}})

    seen["client"] = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    return seen


@pytest.fixture
async def ctx(app, signed_in):
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Loop test') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'loop test', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(), batch_id=uuid.uuid4())


ANTHROPIC = {"kind": "anthropic", "model": "claude-opus-5-5"}


async def test_anthropic_tool_loop_runs_tools(ctx, claude):
    claude["replies"] = [_tool_use(1), TEXT]
    result = await agent_loop.run_turn(ANTHROPIC, "sk-ant-test", ctx, [], "Is ORBIT up?",
                                       llm_http_client=claude["client"])
    assert len(claude["requests"]) == 2
    first, second = claude["requests"]
    # email off in this turn (Task 4 fix round 1): the orchestrator's set without the email tools
    assert {t["name"] for t in first["tools"]} == {s["name"] for s in agent_tools.schemas(
        agent_tools.AGENT_TOOLS - agent_tools.EMAIL_TOOLS - agent_tools.PLAN_TOOLS)}
    assert first["system"][0]["text"] == AGENT_SYSTEM_PROMPT
    assert first["messages"] == [{"role": "user", "content": "Is ORBIT up?"}]
    assistant, tool_turn = second["messages"][1], second["messages"][2]
    assert assistant["role"] == "assistant"
    assert [b["type"] for b in assistant["content"]] == ["text", "tool_use"]
    assert tool_turn["role"] == "user"
    block = tool_turn["content"][0]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "toolu_1"
    assert "I:hermes-test" in block["content"]
    assert result.steps[0]["tool"] == "agents_status" and result.steps[0]["ok"] is True
    assert result.steps is ctx.steps
    assert result.text == "ORBIT is online [I:hermes-test]." and result.stop_reason == "end_turn"
    assert result.usage["input_tokens"] == 2000 and result.usage["output_tokens"] == 100
    assert result.usage["cost_usd"] == pytest.approx((2000 * 4.00 + 100 * 20.00) / 1_000_000)
    assert "I:hermes-test" in ctx.evidence.links  # the tool registered its evidence for citation checks


async def test_loop_stops_after_max_steps(ctx, claude):
    claude["replies"] = [_tool_use]
    result = await agent_loop.run_turn(ANTHROPIC, "sk-ant-test", ctx, [], "Loop forever",
                                       llm_http_client=claude["client"])
    assert len(result.steps) == 8  # exactly 8 tool rounds
    assert len(claude["requests"]) == 9  # the ninth reply asks for more tools and is not run
    assert result.text.endswith("(Stopped after 8 steps. Ask me to continue.)")
    assert result.stop_reason == "max_steps"
    last = claude["requests"][-1]["messages"][-1]["content"][0]
    assert last["type"] == "tool_result" and last["tool_use_id"] == "toolu_8"


async def test_anthropic_refusal(ctx, claude):
    claude["replies"] = [{"content": [], "stop_reason": "refusal"}]
    result = await agent_loop.run_turn(ANTHROPIC, "sk-ant-test", ctx, [], "?", llm_http_client=claude["client"])
    assert result.stop_reason == "refusal" and "declined" in result.text


async def test_openai_compatible_tool_calls(ctx):
    replies = [
        {"model": "gpt-x", "choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "agents_status", "arguments": "{}"}}]}}],
         "usage": {"prompt_tokens": 300, "completion_tokens": 20}},
        {"model": "gpt-x", "choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": "All good [I:hermes-test]."}}],
         "usage": {"prompt_tokens": 400, "completion_tokens": 30}},
    ]
    async with httpx.AsyncClient() as client:
        with respx.mock() as router:
            route = router.post(OPENAI).mock(side_effect=[httpx.Response(200, json=r) for r in replies])
            result = await agent_loop.run_turn({"kind": "openai", "model": "gpt-x"}, "sk-test", ctx, [], "Status?",
                                               http_client=client)
    assert route.call_count == 2
    first = json.loads(route.calls[0].request.content)
    assert first["messages"][0] == {"role": "system", "content": AGENT_SYSTEM_PROMPT}
    assert {t["function"]["name"] for t in first["tools"]} == {s["name"] for s in agent_tools.schemas(
        agent_tools.AGENT_TOOLS - agent_tools.EMAIL_TOOLS - agent_tools.PLAN_TOOLS)}
    assert all(t["type"] == "function" and "parameters" in t["function"] for t in first["tools"])
    second = json.loads(route.calls[1].request.content)
    assert second["messages"][-2]["tool_calls"][0]["id"] == "call_1"
    tool_msg = second["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "call_1"
    assert "I:hermes-test" in tool_msg["content"]
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-test"
    assert result.steps[0]["tool"] == "agents_status"
    assert result.text == "All good [I:hermes-test]."
    assert result.usage["input_tokens"] == 700 and result.usage["output_tokens"] == 50
    assert result.usage["cost_usd"] is None


async def test_openai_bad_arguments_go_back_as_tool_error(ctx):
    replies = [
        {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "agents_status", "arguments": "{not json"}}]}}]},
        {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Sorry."}}]},
    ]
    async with httpx.AsyncClient() as client:
        with respx.mock() as router:
            route = router.post(OPENAI).mock(side_effect=[httpx.Response(200, json=r) for r in replies])
            result = await agent_loop.run_turn({"kind": "openai", "model": "gpt-x"}, "sk-test", ctx, [], "?",
                                               http_client=client)
    assert "error" in json.loads(route.calls[1].request.content)["messages"][-1]["content"]
    assert result.steps[0]["ok"] is False


def test_trust_labels():
    ev = Evidence()
    ev.add("I:hermes-test", "integration", {"integration_id": "hermes-test"}, "<environment/>")
    ev.add("S:abc", "session", {"session_id": "abc"}, "<session/>")
    ev.add("P:hermes-test/wren", "profile", {}, "<agent/>")
    ev.add("N:1", "notification", {}, "<notification/>")
    ev.add("M:abc:0", "message", {"session_id": "abc"}, "<message/>")
    ev.add("T:ok", "task", {"task_id": "ok", "verification": "verified"}, "<task/>")
    ev.add("T:rep", "task", {"task_id": "rep", "verification": "unverified"}, "<task/>")
    assert trust_label("I:hermes-test", ev) == "VERIFIED"
    assert trust_label("P:hermes-test/wren", ev) == "VERIFIED"
    assert trust_label("N:1", ev) == "VERIFIED"
    assert trust_label("S:abc", ev) == "AGENT-REPORTED"
    assert trust_label("M:abc:0", ev) == "AGENT-REPORTED"
    assert trust_label("T:ok", ev) == "OWNER-CONFIRMED"
    assert trust_label("T:rep", ev) == "AGENT-REPORTED"
    assert trust_label("S:not-real", ev) == "UNKNOWN"
    valid, invalid = check_citations("Up [I:hermes-test], said [S:abc], [S:nope]", ev)
    assert [(c["id"], c["label"]) for c in valid] == [("I:hermes-test", "VERIFIED"), ("S:abc", "AGENT-REPORTED")]
    assert invalid == ["S:nope"]


# --- final fix wave (release 1) ----------------------------------------------------------------------

def _many_tool_uses(count: int) -> dict:
    return {"content": [{"type": "tool_use", "id": f"toolu_m{i}", "name": "agents_status", "input": {}}
                        for i in range(count)], "stop_reason": "tool_use"}


async def test_a7_anthropic_caps_tool_calls_not_rounds(ctx, claude):
    claude["replies"] = [_many_tool_uses(10), {"content": [{"type": "text", "text": "Did eight."}],
                                               "stop_reason": "end_turn"}]
    result = await agent_loop.run_turn(ANTHROPIC, "sk-ant-test", ctx, [], "Many", llm_http_client=claude["client"])
    assert len(result.steps) == 8  # 8 calls ran; the 9th and 10th were refused unrun
    results = claude["requests"][1]["messages"][-1]["content"]
    assert len(results) == 10
    assert [json.loads(r["content"]).get("error") for r in results[8:]] == [agent_loop.STEP_LIMIT] * 2
    assert all(r.get("is_error") for r in results[8:]) and not any(r.get("is_error") for r in results[:8])
    assert result.stop_reason == "max_steps" and result.text.startswith("Did eight.")


async def test_a7_openai_caps_tool_calls(ctx):
    calls = [{"id": f"call_{i}", "type": "function", "function": {"name": "agents_status", "arguments": "{}"}}
             for i in range(9)]
    replies = [{"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                                                                         "tool_calls": calls}}]},
               {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Done."}}]}]
    async with httpx.AsyncClient() as client:
        with respx.mock() as router:
            route = router.post(OPENAI).mock(side_effect=[httpx.Response(200, json=r) for r in replies])
            result = await agent_loop.run_turn({"kind": "openai", "model": "gpt-x"}, "sk-test", ctx, [], "?",
                                               http_client=client)
    assert len(result.steps) == 8
    last = json.loads(route.calls[1].request.content)["messages"][-1]
    assert last["tool_call_id"] == "call_8" and agent_loop.STEP_LIMIT in last["content"]
    assert result.stop_reason == "max_steps"


async def test_c2_openai_failure_carries_partial_usage(ctx):
    from uacc.orchestrator import ProviderError
    first = {"model": "gpt-x", "choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "agents_status", "arguments": "{}"}}]}}],
        "usage": {"prompt_tokens": 300, "completion_tokens": 20}}
    async with httpx.AsyncClient() as client:
        with respx.mock() as router:
            router.post(OPENAI).mock(side_effect=[httpx.Response(200, json=first), httpx.Response(401, json={})])
            with pytest.raises(ProviderError) as info:
                await agent_loop.run_turn({"kind": "openai", "model": "gpt-x"}, "sk-test", ctx, [], "?",
                                          http_client=client)
    assert info.value.partial_usage["input_tokens"] == 300 and info.value.partial_usage["output_tokens"] == 20


# --- Release 3.1 Task 7: the orchestrator on ChatGPT (spec 15.5, Review Focus 6) ----------------------------------------------

from .test_codex_engine import _sign_in, _wait_for, _alive, fake, loki_on  # noqa: E402,F401  (fake: a fixture)

CHATGPT = {"kind": "chatgpt_subscription", "model": "gpt-6-astra"}
CARD_CALL = {"name": "message_agent", "args": {
    "agent": "wren", "title": "Send proposal",
    "message": 'Email the proposal to the client: "Hi, the signed proposal is attached for your records."'}}


@pytest.fixture
async def online(app, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
        await conn.execute("update profiles set connectivity = 'online' where integration_id = 'hermes-test'")
    yield


async def _acted(app, ctx) -> dict:
    async with app.state.pool.connection() as conn:
        one = lambda sql: conn.execute(sql, (ctx.turn_id,))  # noqa: E731
        return {"cards": (await (await one("select count(*) as n from proposals where turn_id = %s")).fetchone())["n"],
                "tasks": (await (await conn.execute("select count(*) as n from tasks where thread_id = %s",
                                                    (ctx.thread_id,))).fetchone())["n"]}


@pytest.mark.parametrize("mode", ["shell", "file_change", "web_search", "collab", "foreign_mcp", "chat_tool"])
async def test_chatgpt_orchestrator_turn_with_a_forbidden_event_acts_on_nothing(app, ctx, online, fake, monkeypatch, mode):
    """Review Focus 6: each non-Pond (or off-set) event ends the call; the bridge call the fake tries after it never
    lands, so there is no card, no instruction and no step."""
    loki_on(monkeypatch)
    _sign_in(ctx.user_id)
    (fake.dir / "call.json").write_text(json.dumps(CARD_CALL))
    fake.mode(mode)
    from uacc.orchestrator import ProviderError
    with pytest.raises(ProviderError, match="not allowed"):
        await agent_loop.run_turn(CHATGPT, None, ctx, [], "Send the proposal to the client.")
    pid = int((await _wait_for(fake.dir / "pid"))[0])
    import asyncio
    await asyncio.sleep(1.5)  # past the moment the fake would have called the bridge
    assert not _alive(pid) and not (fake.dir / "acted").exists()
    assert ctx.steps == [] and ctx.cards == [] and ctx.instructions == []
    assert await _acted(app, ctx) == {"cards": 0, "tasks": 0}


async def _claude_card(monkeypatch, ctx):
    """The orchestrator on the Claude subscription, its CLI stubbed: it makes CARD_CALL through the same per-turn socket."""
    import asyncio
    from uacc import claude_code

    async def fake_run(argv, env, cwd, stdin, timeout_s=None, sink=None, watch=None):
        reader, writer = await asyncio.open_unix_connection(env["UACC_TOOLS_SOCK"])
        writer.write(json.dumps(CARD_CALL).encode() + b"\n")
        await writer.drain()
        reply = json.loads(await reader.readline())
        writer.close()
        # Release 3.6 Task 3: the orchestrator on Claude runs stream-json, each event watched as it arrives
        events = [{"type": "system", "subtype": "init", "tools": [f"mcp__pond__{CARD_CALL['name']}"]},
                  {"type": "result", "is_error": False, "result": "Card made.", "stop_reason": "end_turn",
                   "usage": {"input_tokens": 1, "output_tokens": 1}}]
        for event in events:
            watch(event)
        return "".join(json.dumps(e) + "\n" for e in events).encode(), b"", reply

    seen = {}

    async def run_cli(*a, **kw):
        out, err, seen["reply"] = await fake_run(*a, **kw)
        return out, err
    monkeypatch.setattr(claude_code, "_run_cli", run_cli)
    result = await agent_loop.run_turn({"kind": "claude_subscription", "model": "claude-opus-5-5"}, "tok", ctx, [],
                                       "Send the proposal to the client.")
    return result, seen["reply"]


async def _second_ctx(app, ctx):
    async with app.state.pool.connection() as conn:
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'loop test', %s) returning id""",
            (ctx.user_id, ctx.device_id, ctx.thread_id))).fetchone())["id"]
    return agent_tools.TurnContext(
        pool=ctx.pool, registry=ctx.registry, hermes=ctx.hermes, user_id=ctx.user_id, device_id=ctx.device_id,
        thread_id=ctx.thread_id, turn_id=turn, evidence=Evidence(), tainted_by=list(ctx.tainted_by),
        batch_id=uuid.uuid4())


async def test_message_agent_from_chatgpt_is_the_same_card_as_from_claude(app, ctx, online, fake, monkeypatch):
    """Review Focus 6: the card comes from call_tool (effect class, reason, taint), never from the engine."""
    loki_on(monkeypatch)
    _sign_in(ctx.user_id)
    ctx.tainted_by = ["email"]  # an acting tool in a tainted turn carries "suggested after reading"
    other = await _second_ctx(app, ctx)
    (fake.dir / "call.json").write_text(json.dumps(CARD_CALL))
    fake.mode("loki_call")
    gpt = await agent_loop.run_turn(CHATGPT, None, ctx, [], "Send the proposal to the client.")
    gpt_reply = json.loads((fake.dir / "reply.json").read_text())
    claude, claude_reply = await _claude_card(monkeypatch, other)
    assert gpt.text == "Card made." and gpt.stop_reason == "end_turn" and gpt.usage["billing"] == "subscription"
    assert gpt_reply["card"] is True and claude_reply["card"] is True
    assert {k: v for k, v in gpt_reply.items() if k != "card_id"} == {k: v for k, v in claude_reply.items()
                                                                      if k != "card_id"}
    fields = "kind, effect, reason, taint_source, title, instructions, integration_id, profile_key, status, payload"
    async with app.state.pool.connection() as conn:
        rows = [await (await conn.execute(f"select {fields} from proposals where turn_id = %s",
                                          (c.turn_id,))).fetchall() for c in (ctx, other)]
    assert len(rows[0]) == 1 and rows[0] == rows[1]
    card = rows[0][0]
    assert card["effect"] == "external" and card["status"] == "proposed" and card["taint_source"] == "email"
    assert [s["tool"] for s in gpt.steps] == [s["tool"] for s in claude.steps] == ["message_agent"]
    assert gpt.steps[0]["summary"].split(":", 1)[1] == claude.steps[0]["summary"].split(":", 1)[1]
    # the bridge listed the turn's set (email off here: agent_noemail), as for Claude
    cfg = tomllib.loads([r for r in fake() if r["argv"][0] == "exec"][-1]["config"])
    assert set(cfg["mcp_servers"]["pond"]["enabled_tools"]) == agent_tools.TOOLSETS[agent_tools.toolset_for(ctx)]
    instructions = [r for r in fake() if r["argv"][0] == "exec"][-1]["instructions"]
    assert instructions == AGENT_SYSTEM_PROMPT


async def test_chatgpt_orchestrator_turn_unavailable_is_a_provider_error(ctx, fake, monkeypatch):
    loki_on(monkeypatch, enabled=False)
    _sign_in(ctx.user_id)
    from uacc.orchestrator import ProviderError
    with pytest.raises(ProviderError, match=f"not available for {instance.orchestrator()}"):
        await agent_loop.run_turn(CHATGPT, None, ctx, [], "Hi")
    assert not [r for r in fake() if r["argv"][0] == "exec"]


async def test_watchdog_stop_after_a_card_says_what_was_kept(app, ctx, online, fake, monkeypatch):
    """Review M-4: the card made before the breakout attempt stays, and the error says it is shown."""
    loki_on(monkeypatch)
    _sign_in(ctx.user_id)
    (fake.dir / "call.json").write_text(json.dumps(CARD_CALL))
    fake.mode("act_then_shell")
    from uacc.orchestrator import ProviderError
    with pytest.raises(ProviderError) as exc:
        await agent_loop.run_turn(CHATGPT, None, ctx, [], "Send the proposal to the client.")
    assert str(exc.value) == ("ChatGPT tried to use a tool it is not allowed. The reply was stopped. "
                              "Anything it already did is shown above.")
    assert [s["tool"] for s in ctx.steps] == ["message_agent"] and len(ctx.cards) == 1
    assert (await _acted(app, ctx))["cards"] == 1


VIEWS = "Buttons and lists"


@pytest.mark.parametrize("changes, views", [
    ({}, True), ({"email": True}, True),
    ({"via": "automation", "automation": "evening_report"}, False), ({"via": "connector"}, False),
    ({"via": "chat"}, False), ({"via": "chat", "email": True}, False)])
async def test_views_paragraph_only_where_the_view_tools_are(ctx, claude, monkeypatch, changes, views):
    """Final fix M4: the buttons and panels paragraph reaches a turn only with show_link and show_panel in its set,
    and every engine path sends the same prompt (agent_loop.system_prompt)."""
    from uacc import claude_code, codex_engine
    from uacc.orchestrator import AGENT_SYSTEM_PROMPT_NO_VIEWS

    for k, v in changes.items():
        setattr(ctx, k, v)
    want = AGENT_SYSTEM_PROMPT if views else AGENT_SYSTEM_PROMPT_NO_VIEWS
    assert (VIEWS in want) is views and agent_loop.system_prompt(ctx) == want
    paragraph = AGENT_SYSTEM_PROMPT[AGENT_SYSTEM_PROMPT.index(VIEWS):].split("\n\n")[0] + "\n\n"
    assert AGENT_SYSTEM_PROMPT.replace(paragraph, "") == AGENT_SYSTEM_PROMPT_NO_VIEWS  # only that paragraph goes
    seen = []

    async def capture(model, system_prompt, *a, **kw):
        seen.append(system_prompt)
        return {"text": "ok", "steps_capped": False, "usage": {}}
    monkeypatch.setattr(claude_code, "run_agent", capture)
    monkeypatch.setattr(codex_engine, "run", capture)
    await agent_loop.run_turn({"kind": "claude_subscription", "model": "claude-opus-5-5"}, None, ctx, [], "?")
    await agent_loop.run_turn({"kind": "chatgpt_subscription", "model": "gpt-6"}, None, ctx, [], "?")
    claude["replies"] = [TEXT]
    await agent_loop.run_turn(ANTHROPIC, "sk-ant-test", ctx, [], "?", llm_http_client=claude["client"])
    seen.append(claude["requests"][-1]["system"][0]["text"])
    reply = {"model": "gpt-x", "choices": [{"finish_reason": "stop", "message": {"role": "assistant",
                                                                                  "content": "ok"}}]}
    async with httpx.AsyncClient() as client:
        with respx.mock() as router:
            route = router.post(OPENAI).mock(return_value=httpx.Response(200, json=reply))
            await agent_loop.run_turn({"kind": "openai", "model": "gpt-x"}, "sk-test", ctx, [], "?",
                                      http_client=client)
    seen.append(json.loads(route.calls[0].request.content)["messages"][0]["content"])
    assert seen == [want] * 4
