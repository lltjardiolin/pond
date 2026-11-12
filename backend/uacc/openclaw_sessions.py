"""Read-only view of Nova's (NORTHWIND main agent) sessions through the OpenClaw CLI.

Two fixed commands only: `openclaw sessions --agent main --json --limit N` and
`openclaw gateway call chat.history` for one session key. Nothing here can send, delete or change a session.
Results are shaped like the Hermes connector's so the sessions API and screen need no second code path.
With the OpenClaw bridge (UACC_OPENCLAW_SOCKET) the same two reads go through its socket (deploy/openclaw/openclaw-turn.example).
"""
import asyncio
import json
import os
import re
import signal
from pathlib import Path

from .config import NODE_BIN
from .connectors.base import ContractMismatch, NotFound, Unreachable
from .openclaw_cli import AGENT_ID, BRIDGE_SOCKET, OPENCLAW, TRAILER

READ_TIMEOUT_S = 60
MAX_SESSIONS = 300
MAX_MESSAGES = 300
TOOL_TEXT = 4000  # tool output is long and rarely needed; the screen folds it anyway
SESSION_KEY = re.compile(rf"agent:{AGENT_ID}:[A-Za-z0-9:._@+-]{{1,200}}")


def _check_key(session_key: str) -> str:
    if not SESSION_KEY.fullmatch(session_key or ""):
        raise NotFound("not a NORTHWIND main-agent session")
    return session_key


def sessions_argv(limit: int) -> list[str]:
    return [str(OPENCLAW), "sessions", "--agent", AGENT_ID, "--json", "--limit", str(limit)]


def history_argv(session_key: str, limit: int) -> list[str]:
    params = json.dumps({"sessionKey": _check_key(session_key), "limit": limit})
    return [str(OPENCLAW), "gateway", "call", "chat.history", "--params", params, "--json"]


async def _bridge(request: str) -> bytes:
    reader, writer = await asyncio.open_unix_connection(BRIDGE_SOCKET, limit=32 * 1024 * 1024)
    try:
        writer.write(request.encode() + b"\n")
        await writer.drain()
        writer.write_eof()
        out = await asyncio.wait_for(reader.read(), timeout=READ_TIMEOUT_S + 15)
    except (OSError, asyncio.TimeoutError):
        raise Unreachable("OpenClaw bridge unavailable") from None
    finally:
        writer.close()
    body, sep, code = out.rpartition(TRAILER)
    if not sep or int(code.strip() or b"1") != 0:
        raise Unreachable("OpenClaw read failed")
    return body


async def _run(argv: list[str]) -> bytes:
    env = {"PATH": f"{NODE_BIN}:/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "C.UTF-8"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True)
    except OSError:
        raise Unreachable("openclaw CLI not found") from None
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=READ_TIMEOUT_S)
    except asyncio.TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        raise Unreachable("openclaw read timed out") from None
    if proc.returncode != 0:
        raise Unreachable(f"openclaw exited with code {proc.returncode}")
    return stdout


def _json(stdout: bytes) -> dict:
    text = stdout.decode("utf-8", "replace")
    start = text.find("{")
    try:
        data = json.loads(text[start:]) if start >= 0 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ContractMismatch("unreadable OpenClaw output")
    return data


def _secs(ms) -> float | None:
    return ms / 1000 if isinstance(ms, (int, float)) else None


def _source(key: str) -> str:
    rest = key.split(":")[2:]
    return rest[0] if rest else "unknown"


def _title(s: dict) -> str:
    if s.get("label"):
        return str(s["label"])
    rest = s["key"].split(":")[2:]
    return "Main session" if rest == ["main"] else " ".join(rest)


def map_session(s: dict) -> dict:
    return {
        "id": s["key"], "source": _source(s["key"]), "title": _title(s), "preview": None, "message_count": None,
        "started_at": _secs(s.get("sessionStartedAt")),
        "last_active": _secs(s.get("lastInteractionAt") or s.get("updatedAt")), "ended_at": None,
        "parent_session_id": s.get("parentSessionKey"), "model": s.get("model"),
        "input_tokens": s.get("totalTokens"), "estimated_cost_usd": None,
        "participants": [p.get("identity", {}).get("id") for p in s.get("participants") or []
                         if isinstance(p, dict)],
    }


def _tool_text(block: dict) -> str:
    if block.get("type") == "toolcall":
        body = json.dumps(block.get("arguments"), ensure_ascii=False)
        return f"{block.get('name', 'tool')} call: {body}"[:TOOL_TEXT]
    content = block.get("content")
    if isinstance(content, list):
        content = "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return f"{block.get('name', 'tool')} result: {content}"[:TOOL_TEXT]


def map_messages(raw: list[dict]) -> list[dict]:
    """One OpenClaw message -> its text as one entry, plus one folded 'tool' entry per tool call or result."""
    out = []
    for n, m in enumerate(raw):
        meta = m.get("__openclaw") or {}
        base_id = meta.get("id") or f"m{n}"
        content = m.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
        text = "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        common = {"timestamp": _secs(m.get("timestamp")), "sender_label": m.get("senderLabel")}
        if text.strip():
            out.append({"id": base_id, "role": m.get("role"), "content": text, "display_kind": None, **common})
        for k, b in enumerate(b for b in blocks if isinstance(b, dict) and b.get("type") in ("toolcall", "tool_result")):
            out.append({"id": f"{base_id}:t{k}", "role": "tool", "content": _tool_text(b), "display_kind": "tool",
                        **common})
    return out


async def list_sessions(*, limit: int = 50, offset: int = 0) -> dict:
    want = min(limit + offset, MAX_SESSIONS)
    stdout = await (_bridge(f"@sessions {want}") if BRIDGE_SOCKET else _run(sessions_argv(want)))
    data = _json(stdout)
    if not isinstance(data.get("sessions"), list):
        raise ContractMismatch("unexpected OpenClaw sessions shape")
    rows = sorted((s for s in data["sessions"] if isinstance(s, dict) and SESSION_KEY.fullmatch(str(s.get("key")))),
                  key=lambda s: s.get("updatedAt") or 0, reverse=True)
    page = rows[offset:offset + limit]
    total = data.get("totalCount") or len(rows)
    return {"data": [map_session(s) for s in page], "has_more": offset + limit < total}


async def get_messages(session_key: str, *, limit: int = 200) -> dict:
    limit = min(limit, MAX_MESSAGES)
    stdout = await (_bridge(f"@history {_check_key(session_key)} {limit}") if BRIDGE_SOCKET
                    else _run(history_argv(session_key, limit)))
    data = _json(stdout)
    if not isinstance(data.get("messages"), list):
        raise NotFound("session not found") if data.get("error") else ContractMismatch("unexpected history shape")
    return {"session_id": session_key, "data": map_messages(data["messages"]),
            "has_more": bool(data.get("hasMore")), "total": data.get("totalMessages")}
