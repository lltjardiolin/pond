import json

import anthropic
import httpx2
import pytest
import respx

from uacc import agent_tools, openclaw_cli, vault

H = {"x-uacc-request": "1"}
CARD_CALL = [{"type": "text", "text": "Drafting it."},
             {"type": "tool_use", "id": "toolu_1", "name": "message_agent",
              "input": {"agent": "wren", "title": "Send quote", "message": 'Email the quote to the client: "Hi, here is our quote for the portal, valid for 30 days."'}}]


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
async def online(app, signed_in, monkeypatch):
    # The per-agent daily cap counts every test's cards and instructions to wren today; this file is not about it.
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
        await conn.execute("update tasks set execution_state = 'failed' where execution_state in ('queued', 'running')")


@pytest.fixture
def claude(app):
    """First round asks to message the agent with an outside action (a card); the round after the tool result ends."""
    def handler(request):
        last = json.loads(request.content)["messages"][-1]["content"]
        after_tool = isinstance(last, list) and last[0].get("type") == "tool_result"
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "Waiting for your tap."}] if after_tool else CARD_CALL,
            "stop_reason": "end_turn" if after_tool else "tool_use", "stop_sequence": None,
            "usage": {"input_tokens": 900, "output_tokens": 120}})
    app.state.llm_http_client = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    yield
    del app.state.llm_http_client


async def _ask(client):
    await client.post("/api/v2/orchestrator/providers", headers=H,
                      json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
    with respx.mock(assert_all_called=False) as router:
        router.route(host="hermes.test").respond(json={"data": [], "has_more": False})
        r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "anything to do?"})
    assert r.status_code == 200, r.text
    return r.json()["turn"]


async def _approve(client, proposal, nonce=None):
    return await client.post(f"/api/v2/proposals/{proposal['id']}/approve", headers=H,
                             json={"nonce": nonce or proposal["nonce"]})


async def test_busy_agent_queues_and_wrong_nonce_is_refused(app, client, online, claude):
    first = (await _ask(client))["cards"][0]
    r = await _approve(client, first)
    assert r.status_code == 200, r.text
    second = (await _ask(client))["cards"][0]
    assert (await _approve(client, second, "x" * 32)).status_code == 409  # wrong code
    r = await _approve(client, second)  # agent still busy with the first: queued, not refused
    assert r.status_code == 200, r.text
    async with app.state.pool.connection() as conn:
        job = await (await conn.execute(
            """select j.status from jobs j join tasks t on j.payload->>'command_id' = t.message_command_id::text
               where t.id = %s""", (r.json()["task_id"],))).fetchone()
        assert job["status"] == "pending"
        await conn.execute("update tasks set execution_state = 'failed' where execution_state = 'queued'")
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
        await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                           "and authority in ('orchestrator', 'card')")


def test_openclaw_argv_is_fixed_and_namespaced(tmp_path):
    argv = openclaw_cli.build_argv(tmp_path / "m.txt", "agent:main:uacc-123")
    assert argv[1:4] == ["agent", "--agent", "main"] and "--deliver" not in argv and "--channel" not in argv
    assert set(a for a in argv if a.startswith("--")) == {"--agent", "--message-file", "--json", "--session-key", "--timeout"}
    with pytest.raises(openclaw_cli.OpenClawError):
        openclaw_cli.build_argv(tmp_path / "m.txt", "agent:main:subagent:x")
    out = openclaw_cli.parse_output(b'log line\n{"status": "ok", "runId": "r1", "result": {"payloads": [{"text": "Done."}]}}')
    assert out == {"status": "ok", "runId": "r1", "summary": None, "text": "Done."}
