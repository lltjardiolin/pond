"""Claude subscription engine: the private stdio MCP bridge, the locked-down agent argv, the per-turn tool socket,
and CLI error mapping. No real CLI runs here."""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from uacc import agent_tools, claude_code, mcp_bridge


async def _no_forward(name, args):
    raise AssertionError("forward must not be called")


async def test_bridge_lists_and_calls_tools():
    init = await mcp_bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "claude-code", "version": "x"}}}, _no_forward)
    assert init["id"] == 1 and init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["serverInfo"]["name"] == "pond" and "tools" in init["result"]["capabilities"]
    assert await mcp_bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, _no_forward) is None

    listed = await mcp_bridge.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, _no_forward)
    tools = listed["result"]["tools"]
    assert "message_agent" in {t["name"] for t in tools}
    assert all(t["inputSchema"]["type"] == "object" and t["description"] for t in tools)

    seen = []

    async def forward(name, args):
        seen.append((name, args))
        return {"agents": [{"name": "Wren"}]}

    called = await mcp_bridge.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                      "params": {"name": "agents_status", "arguments": {}}}, forward)
    assert seen == [("agents_status", {})]
    assert called["result"]["isError"] is False
    content = called["result"]["content"]
    assert content[0]["type"] == "text" and json.loads(content[0]["text"]) == {"agents": [{"name": "Wren"}]}

    async def failing(name, args):
        return {"error": "unknown tool 'x'"}

    err = await mcp_bridge.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                   "params": {"name": "x", "arguments": {}}}, failing)
    assert err["result"]["isError"] is True
    assert (await mcp_bridge.handle({"jsonrpc": "2.0", "id": 5, "method": "ping"}, _no_forward))["result"] == {}


async def test_bridge_unknown_method():
    resp = await mcp_bridge.handle({"jsonrpc": "2.0", "id": 9, "method": "resources/list"}, _no_forward)
    assert resp["id"] == 9 and resp["error"]["code"] == -32601 and "result" not in resp


def test_agent_argv_is_locked_down():
    config = claude_code.mcp_config("/tmp/x/tools.sock")
    server = config["mcpServers"]["pond"]
    assert server["command"] == sys.executable and server["args"] == ["-P", "-m", "uacc.mcp_bridge"]
    assert server["env"]["UACC_TOOLS_SOCK"] == "/tmp/x/tools.sock"
    assert Path(server["env"]["PYTHONPATH"]).is_absolute() and (Path(server["env"]["PYTHONPATH"]) / "uacc").is_dir()

    argv = claude_code.build_agent_argv("claude-opus-5-5", "SYS", config)
    assert argv[argv.index("--tools") + 1] == ""
    for flag in ("-p", "--restricted", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        assert flag in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert json.loads(argv[argv.index("--mcp-config") + 1]) == config
    assert argv[argv.index("--allowedTools") + 1] == "mcp__pond"
    assert not any("Bash" in a for a in argv) and not any(a.startswith("--dangerously") for a in argv)
    with pytest.raises(claude_code.ClaudeCodeError):
        claude_code.build_agent_argv("some-other-model", "SYS", config)


async def test_socket_round_trip(tmp_path):
    ctx = SimpleNamespace(steps=[])  # an unknown tool needs nothing else from the context
    path = str(tmp_path / "tools.sock")
    server = await claude_code.start_tools_server(ctx, path)
    try:
        assert os.stat(path).st_mode & 0o077 == 0
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(json.dumps({"name": "no_such_tool", "args": {}}).encode() + b"\n")
        await writer.drain()
        result = json.loads(await reader.readline())
        assert result == {"error": "unknown tool 'no_such_tool'"}
        assert ctx.steps[0]["tool"] == "no_such_tool" and ctx.steps[0]["ok"] is False
        writer.write(b"not json\n")  # a malformed line gets an error, not a crash
        await writer.drain()
        assert "error" in json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


async def test_bridge_forwards_over_socket(tmp_path, monkeypatch):
    """The bridge's real forward() reaches the app's socket server, which runs call_tool with the turn's ctx."""
    calls = []

    async def fake_call_tool(ctx, name, args):
        calls.append((ctx, name, args))
        return {"agents": []}

    monkeypatch.setattr(agent_tools, "call_tool", fake_call_tool)
    ctx = SimpleNamespace(steps=[])
    path = str(tmp_path / "tools.sock")
    server = await claude_code.start_tools_server(ctx, path)
    try:
        monkeypatch.setenv("UACC_TOOLS_SOCK", path)
        assert await mcp_bridge.forward("agents_status", {}) == {"agents": []}
        assert calls == [(ctx, "agents_status", {})]
    finally:
        server.close()
        await server.wait_closed()
    assert "error" in await mcp_bridge.forward("agents_status", {})  # socket gone: an error result, no crash


def _stub_cli(monkeypatch, stdout: bytes, stderr: bytes = b""):
    seen = {}

    async def fake_run(argv, env, cwd, stdin):
        seen.update(argv=argv, env=env, cwd=cwd, stdin=stdin)
        seen["sock_existed"] = "UACC_TOOLS_SOCK" in env and os.path.exists(env["UACC_TOOLS_SOCK"])
        seen["cwd_mode"] = os.stat(cwd).st_mode & 0o777
        return stdout, stderr

    monkeypatch.setattr(claude_code, "_run_cli", fake_run)
    return seen


async def test_expired_token_maps_to_sign_in_again(monkeypatch):
    seen = _stub_cli(monkeypatch, json.dumps({"is_error": True, "result": "OAuth token has expired"}).encode())
    with pytest.raises(claude_code.ClaudeCodeError, match="Sign in to Claude again"):
        await claude_code.run_agent("claude-opus-5-5", "SYS", [], "hi", SimpleNamespace(steps=[]),
                                    oauth_token="tok")
    assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert not os.path.exists(seen["cwd"])  # workdir removed in finally
    # The one-shot ask path maps it the same way.
    _stub_cli(monkeypatch, json.dumps({"is_error": True, "result": "API Error: 401 authentication failed"}).encode())
    with pytest.raises(claude_code.ClaudeCodeError, match="Sign in to Claude again"):
        await claude_code.ask("claude-opus-5-5", "SYS", [], "hi")


async def test_run_agent_returns_turn_result(monkeypatch):
    from uacc.agent_loop import TurnResult

    out = {"is_error": False, "result": "Wren is online.", "stop_reason": "end_turn",
           "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 7},
           "modelUsage": {"claude-opus-5-5": {}}}
    seen = _stub_cli(monkeypatch, json.dumps(out).encode())
    ctx = SimpleNamespace(steps=[{"tool": "agents_status"}])
    result = await claude_code.run_agent("claude-opus-5-5", "SYS", [{"role": "user", "content": "q1"}], "Q2", ctx,
                                         oauth_token=None)
    assert isinstance(result, TurnResult)
    assert result.text == "Wren is online." and result.stop_reason == "end_turn" and result.steps is ctx.steps
    assert result.usage == {"input_tokens": 15, "output_tokens": 7, "served_by": "claude-opus-5-5",
                            "billing": "subscription", "cost_usd": None}
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"] and set(seen["env"]) == {"PATH", "HOME", "LANG",
                                                                                   "UACC_TOOLS_SOCK"}
    assert seen["sock_existed"] and seen["cwd_mode"] == 0o700
    assert seen["env"]["UACC_TOOLS_SOCK"] == str(Path(seen["cwd"]) / "tools.sock")
    assert seen["stdin"].decode().startswith("<earlier_turns>")
    assert not os.path.exists(seen["cwd"])

    _stub_cli(monkeypatch, json.dumps({**out, "stop_reason": "refusal"}).encode())
    refused = await claude_code.run_agent("claude-opus-5-5", "SYS", [], "q", ctx, oauth_token=None)
    assert refused.stop_reason == "refusal" and refused.text == "The model declined to answer this question."


async def test_tool_calls_capped_per_turn(tmp_path, monkeypatch):
    ran = []

    async def fake_call_tool(ctx, name, args):
        ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(agent_tools, "call_tool", fake_call_tool)
    budget = {"calls": 0, "capped": False}
    path = str(tmp_path / "tools.sock")
    server = await claude_code.start_tools_server(SimpleNamespace(steps=[]), path, budget)
    try:
        monkeypatch.setenv("UACC_TOOLS_SOCK", path)
        results = [await mcp_bridge.forward("agents_status", {}) for _ in range(10)]
    finally:
        server.close()
        await server.wait_closed()
    assert len(ran) == 8 and results[:8] == [{"ok": True}] * 8
    assert results[8:] == [{"error": "Step limit reached. Stop now and report what you did so far."}] * 2
    assert budget == {"calls": 8, "capped": True}


async def test_run_agent_reports_max_steps(monkeypatch):
    async def fake_call_tool(ctx, name, args):
        return {"ok": True}

    monkeypatch.setattr(agent_tools, "call_tool", fake_call_tool)
    out = {"is_error": False, "result": "Did some.", "stop_reason": "end_turn", "usage": {}}

    async def fake_run(argv, env, cwd, stdin):
        reader, writer = await asyncio.open_unix_connection(env["UACC_TOOLS_SOCK"])
        for _ in range(9):
            writer.write(b'{"name": "agents_status", "args": {}}\n')
            await writer.drain()
            last = json.loads(await reader.readline())
        writer.close()
        assert "Step limit" in last["error"]
        return json.dumps(out).encode(), b""

    monkeypatch.setattr(claude_code, "_run_cli", fake_run)
    result = await claude_code.run_agent("claude-opus-5-5", "SYS", [], "q", SimpleNamespace(steps=[]),
                                         oauth_token=None)
    assert result.stop_reason == "max_steps" and result.text.startswith("Did some.")
    assert "Stopped after 8 steps" in result.text

    _stub_cli(monkeypatch, json.dumps(out).encode())  # under the cap: the CLI's own stop reason stands
    assert (await claude_code.run_agent("claude-opus-5-5", "SYS", [], "q", SimpleNamespace(steps=[]),
                                        oauth_token=None)).stop_reason == "end_turn"


async def test_token_turn_gets_fresh_home(monkeypatch):
    out = json.dumps({"is_error": False, "result": "x", "stop_reason": "end_turn", "usage": {}}).encode()
    seen = _stub_cli(monkeypatch, out)
    await claude_code.run_agent("claude-opus-5-5", "SYS", [], "q", SimpleNamespace(steps=[]), oauth_token="tok")
    assert seen["env"]["HOME"] == seen["cwd"] and seen["cwd_mode"] == 0o700
    seen = _stub_cli(monkeypatch, out)
    await claude_code.run_agent("claude-opus-5-5", "SYS", [], "q", SimpleNamespace(steps=[]), oauth_token=None)
    assert seen["env"]["HOME"] == str(Path.home()) != seen["cwd"]


# --- final fix wave (release 1) ----------------------------------------------------------------------

async def test_c4_timeout_cancels_in_flight_tool_calls(monkeypatch):
    seen = {"started": asyncio.Event(), "completed": False, "cancelled": False}

    async def slow_call_tool(ctx, name, args):
        seen["started"].set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen["cancelled"] = True
            raise
        seen["completed"] = True
        return {"ok": True}

    async def hung_cli(argv, env, cwd, stdin):
        reader, writer = await asyncio.open_unix_connection(env["UACC_TOOLS_SOCK"])
        writer.write(b'{"name": "message_agent", "args": {}}\n')
        await writer.drain()
        await seen["started"].wait()
        seen["writer"] = writer  # the killed CLI's bridge never closes its end
        raise claude_code.ClaudeCodeError("Claude Code timed out")

    monkeypatch.setattr(agent_tools, "call_tool", slow_call_tool)
    monkeypatch.setattr(claude_code, "_run_cli", hung_cli)
    with pytest.raises(claude_code.ClaudeCodeError, match="timed out"):
        await asyncio.wait_for(claude_code.run_agent("claude-opus-5-5", "SYS", [], "q", SimpleNamespace(steps=[]),
                                                     oauth_token=None), 3)
    await asyncio.sleep(0.1)
    assert seen["cancelled"] and not seen["completed"]  # no tool call completes after "timed out"
    seen["writer"].close()


async def test_c4_stuck_close_is_bounded(monkeypatch, tmp_path):
    server = await claude_code.start_tools_server(SimpleNamespace(steps=[]), str(tmp_path / "t.sock"))

    async def never():
        await asyncio.sleep(30)

    monkeypatch.setattr(server, "wait_closed", never)
    monkeypatch.setattr(claude_code, "CLOSE_TIMEOUT_S", 0.2)
    await asyncio.wait_for(claude_code.stop_tools_server(server), 2)


def test_tool_server_runs_on_uvloop(tmp_path):
    """Production runs uvicorn on uvloop, whose Server objects take no new attributes (2026-11-10 outage)."""
    import uvloop

    async def main():
        budget = {"calls": 0}
        server = await claude_code.start_tools_server(SimpleNamespace(steps=[]), str(tmp_path / "u.sock"), budget)
        assert type(server).__module__.startswith("uvloop")
        await asyncio.wait_for(claude_code.stop_tools_server(server), 2)
        assert budget["closed"] is True
        assert id(server) not in claude_code._TOOL_SERVERS

    uvloop.run(main())
