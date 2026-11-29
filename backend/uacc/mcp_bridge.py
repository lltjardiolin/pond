"""Private stdio MCP server that gives the locked-down Claude Code CLI the orchestrator's tools and nothing else.

The CLI starts it (`python -P -m uacc.mcp_bridge`) for one turn. It speaks newline-delimited JSON-RPC 2.0 on
stdin/stdout and runs no tool itself: each tools/call is forwarded as one JSON line over the per-turn Unix socket
named by UACC_TOOLS_SOCK to the app process, which runs agent_tools.call_tool with that turn's context. The tool
list comes from agent_tools.schemas(), narrowed to the set named by UACC_TOOLSET ("agent", the default, or "chat";
an unknown name lists nothing) and, when UACC_TOOL_NAMES is set (a Pond agent's turn), to those names; nothing here
opens the database. The app's socket enforces the same set.
"""
import asyncio
import json
import logging
import os
import sys
from typing import Awaitable, Callable

from . import agent_tools, instance

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": instance.get().bridge_name, "version": "1"}
LINE_LIMIT = 4 * 1024 * 1024

log = logging.getLogger("uacc.mcp_bridge")


def _ok(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _schemas() -> list[dict]:
    name = os.environ.get("UACC_TOOLSET", "agent")
    if name not in agent_tools.TOOLSETS:
        return []
    names = agent_tools.TOOLSETS[name]
    only = os.environ.get("UACC_TOOL_NAMES")
    if only is not None:  # Release 3.9: a Pond agent's own tools this turn (empty: none)
        names = names & frozenset(n for n in only.split(",") if n)
    return agent_tools.schemas(names)


async def handle(message: dict, forward: Callable[[str, dict], Awaitable[dict]]) -> dict | None:
    """One JSON-RPC message in, its response out (None for notifications)."""
    if not isinstance(message, dict):
        return _error(None, -32600, "invalid request")
    method, msg_id = message.get("method"), message.get("id")
    if "id" not in message:  # notifications (notifications/initialized, cancelled...) get no reply
        return None
    if method == "initialize":
        return _ok(msg_id, {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                            "serverInfo": SERVER_INFO})
    if method == "ping":
        return _ok(msg_id, {})
    if method == "tools/list":
        return _ok(msg_id, {"tools": [{"name": s["name"], "description": s["description"],
                                       "inputSchema": s["input_schema"]} for s in _schemas()]})
    if method == "tools/call":
        params = message.get("params") or {}
        name, args = params.get("name"), params.get("arguments")
        if not isinstance(name, str):
            return _error(msg_id, -32602, "tool name required")
        result = await forward(name, {} if args is None else args)
        return _ok(msg_id, {"content": [{"type": "text", "text": json.dumps(result, default=str, ensure_ascii=False)}],
                            "isError": "error" in result})
    return _error(msg_id, -32601, f"method not found: {method}")


async def forward(name: str, args) -> dict:
    """Send one tool call to the app over the turn's socket and return its result."""
    try:
        reader, writer = await asyncio.open_unix_connection(os.environ["UACC_TOOLS_SOCK"], limit=LINE_LIMIT)
    except (KeyError, OSError) as exc:
        log.warning("tool socket unavailable: %s", exc)
        return {"error": "the app's tool channel is unavailable"}
    try:
        writer.write(json.dumps({"name": name, "args": args}).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
        return json.loads(line) if line else {"error": "the app closed the tool channel"}
    except (OSError, ValueError) as exc:
        log.warning("tool call failed: %s", exc)
        return {"error": "the tool call failed in transit"}
    finally:
        writer.close()


async def serve() -> None:
    loop = asyncio.get_running_loop()
    out = sys.stdout.buffer
    while True:
        line = await loop.run_in_executor(None, sys.stdin.buffer.readline)
        if not line:
            return
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = _error(None, -32700, "parse error")
        else:
            response = await handle(message, forward)
        if response is not None:
            out.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
            out.flush()


if __name__ == "__main__":
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)  # stdout carries only JSON-RPC
    asyncio.run(serve())
