"""Run one NORTHWIND main-agent (Nova) turn through the OpenClaw CLI (Fable decision 2026-10-14).

No shell; a fixed argv with only the allowlisted flags. Delivery, routing, model and local-mode flags are never
passed, so the turn cannot post to Telegram or change models. Each task gets its own session key, never the
live Telegram session. The message travels in a 0600 file that is deleted afterwards.
"""
import asyncio
import json
import logging
import os
import re
import signal
import tempfile
from pathlib import Path

from .config import NODE_BIN, SECRETS_DIR

log = logging.getLogger("uacc.openclaw")
OPENCLAW = NODE_BIN / "openclaw"
AGENT_ID = "main"  # the OpenClaw main agent
TIMEOUT_S = 600
RUN_DIR = SECRETS_DIR / "openclaw-run"
# Production: the app runs as `uacc` and cannot run the agents' user's OpenClaw itself. A socket-activated unit running as
# that user (deploy/openclaw/openclaw-turn.example) takes the session key on the first line and the message on the rest,
# runs this same fixed command, and ends its output with an exit-code trailer.
BRIDGE_SOCKET = os.environ.get("UACC_OPENCLAW_SOCKET")
TRAILER = b"\n__UACC_EXIT__ "


class OpenClawError(Exception):
    def __init__(self, message: str, *, status: str = "failed", timed_out: bool = False, raw: dict | None = None):
        super().__init__(message)
        self.status, self.timed_out, self.raw = status, timed_out, raw or {}


# Existing Nova conversations the owner may continue from the Sessions screen. Automation transcripts
# (cron, subagent, recovered imports) are excluded: a turn there could resume a job's state.
TASK_KEY = re.compile(rf"agent:{AGENT_ID}:uacc-[A-Za-z0-9-]{{1,80}}")
SENDABLE_KEY = re.compile(rf"agent:{AGENT_ID}:(main|(telegram|discord|dashboard|openresponses):[A-Za-z0-9:._@+-]{{1,180}})")


def sendable(session_key: str) -> bool:
    return bool(TASK_KEY.fullmatch(session_key or "") or SENDABLE_KEY.fullmatch(session_key or ""))


def build_argv(message_file: Path, session_key: str) -> list[str]:
    if not sendable(session_key):
        raise OpenClawError("session key outside the sendable namespaces")
    return [str(OPENCLAW), "agent", "--agent", AGENT_ID, "--message-file", str(message_file), "--json",
            "--session-key", session_key, "--timeout", str(TIMEOUT_S)]


def parse_output(stdout: bytes) -> dict:
    text = stdout.decode("utf-8", "replace").strip()
    start = text.find("{")
    if start < 0:
        raise OpenClawError("no JSON in CLI output")
    try:
        data = json.loads(text[start:])
    except ValueError:
        raise OpenClawError("unreadable CLI output") from None
    payloads = ((data.get("result") or {}).get("payloads")) or data.get("payloads") or []
    reply = "\n\n".join(str(p.get("text", "")) for p in payloads if isinstance(p, dict) and p.get("text"))
    return {"status": data.get("status"), "runId": data.get("runId") or (data.get("result") or {}).get("runId"),
            "summary": data.get("summary"), "text": reply}


async def _via_bridge(text: str, session_key: str) -> tuple[int, bytes]:
    build_argv(Path("/dev/null"), session_key)  # same namespace check as the direct path
    reader, writer = await asyncio.open_unix_connection(BRIDGE_SOCKET, limit=16 * 1024 * 1024)
    try:
        writer.write(session_key.encode() + b"\n" + text.encode("utf-8"))
        await writer.drain()
        writer.write_eof()
        try:
            out = await asyncio.wait_for(reader.read(), timeout=TIMEOUT_S + 60)
        except asyncio.TimeoutError:
            raise OpenClawError("timed out", status="timeout", timed_out=True) from None
    finally:
        writer.close()
    body, sep, code = out.rpartition(TRAILER)
    if not sep:
        raise OpenClawError("OpenClaw bridge closed without a result")
    return int(code.strip() or b"1"), body


async def run_agent_turn(text: str, *, session_key: str) -> dict:
    if BRIDGE_SOCKET:
        code, stdout = await _via_bridge(text, session_key)
        if code != 0:
            log.warning("openclaw bridge exit %s (details in the uacc-openclaw journal)", code)
            raise OpenClawError(f"OpenClaw exited with code {code}")
        result = parse_output(stdout)
        if result["status"] not in ("ok", "completed", None):
            raise OpenClawError(f"agent status {result['status']}", status=str(result["status"]), raw=result)
        return result
    RUN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="task-", suffix=".txt", dir=RUN_DIR)
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        env = {"PATH": f"{NODE_BIN}:/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "C.UTF-8"}
        proc = await asyncio.create_subprocess_exec(
            *build_argv(path, session_key), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, start_new_session=True)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT_S + 60)
        except asyncio.TimeoutError:
            os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise OpenClawError("timed out", status="timeout", timed_out=True) from None
        if proc.returncode != 0:
            log.warning("openclaw agent exit %s: %s", proc.returncode, stderr.decode("utf-8", "replace")[-600:])
            raise OpenClawError(f"OpenClaw exited with code {proc.returncode}")
        result = parse_output(stdout)
        if result["status"] not in ("ok", "completed", None):
            raise OpenClawError(f"agent status {result['status']}", status=str(result["status"]), raw=result)
        return result
    finally:
        path.unlink(missing_ok=True)
