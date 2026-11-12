import asyncio
import json

import pytest

from uacc import openclaw_cli


async def _serve(tmp_path, monkeypatch, reply: bytes):
    seen = {}

    async def handle(reader, writer):
        data = await reader.read()
        seen["key"], _, seen["text"] = data.partition(b"\n")
        writer.write(reply)
        await writer.drain()
        writer.close()
    path = str(tmp_path / "bridge.sock")
    server = await asyncio.start_unix_server(handle, path)
    monkeypatch.setattr(openclaw_cli, "BRIDGE_SOCKET", path)
    return server, seen


async def test_bridge_sends_key_and_message_and_parses_reply(tmp_path, monkeypatch):
    out = json.dumps({"status": "ok", "runId": "r1", "result": {"payloads": [{"text": "Done."}]}}).encode()
    server, seen = await _serve(tmp_path, monkeypatch, b"log line\n" + out + b"\n__UACC_EXIT__ 0\n")
    async with server:
        result = await openclaw_cli.run_agent_turn("Hello Nova", session_key="agent:main:uacc-t1")
    assert seen == {"key": b"agent:main:uacc-t1", "text": b"Hello Nova"}
    assert result["text"] == "Done." and result["runId"] == "r1"


async def test_bridge_failures(tmp_path, monkeypatch):
    server, _ = await _serve(tmp_path, monkeypatch, b"\n__UACC_EXIT__ 3\n")
    async with server:
        with pytest.raises(openclaw_cli.OpenClawError, match="code 3"):
            await openclaw_cli.run_agent_turn("x", session_key="agent:main:uacc-t2")
        with pytest.raises(openclaw_cli.OpenClawError, match="sendable namespaces"):
            await openclaw_cli.run_agent_turn("x", session_key="agent:main:cron:job-1")
    server, _ = await _serve(tmp_path, monkeypatch, b"partial output, no trailer")
    async with server:
        with pytest.raises(openclaw_cli.OpenClawError, match="without a result"):
            await openclaw_cli.run_agent_turn("x", session_key="agent:main:uacc-t3")
