"""Release 3.9 Task 5: Pond's side of the agents' sandboxes.

The root-run helper (`pond_sandbox/helper.py`) is the only thing that talks to Docker; Pond reaches it on a Unix socket
(`SOCKET`, set from settings at start): one JSON line out, one JSON line back, one connection per call. A refusal
comes back as {"ok": false, "error": <code>, "words": <plain English>} and is raised here as SandboxError with the
helper's own words. No helper socket means the sandbox is not set up: the app works, the sandbox tools are not offered
(Task 6), and the Files tab says NOT_SET_UP.

The six sandbox tools a Pond agent may have (agent_tools.SANDBOX_TOOLS) are handled here. Everything they read back
from the sandbox (a command's output, a file's text, file names, search matches) is outside text: wrapped as
untrusted and marking the turn "sandbox" (agent_tools.SANDBOX_TAINT), like email. Every command is audited on its own
connection (also when refused or failed) with its text cut at 200 characters, never its output; a file Pond writes is
audited by path and size, never its content; no command or text holding a key is run or written (KEY_REFUSED)."""
import asyncio
import base64
import binascii
import json
import logging
import shlex
import time
from pathlib import Path

from . import audit, memvault
from .agent_tools import SANDBOX_TAINT, ToolError, _taint, _untrusted
from .orchestrator import _esc
from .pond_agents import KEY_REFUSED
from .registry import POND

log = logging.getLogger("uacc.sandbox")

SOCKET: Path | None = None  # main.py: settings.sandbox_socket
NOT_SET_UP = "Sandbox not set up yet"
NO_ANSWER = "The sandbox did not answer. Try again in a minute."
TURN_SECONDS = 240  # sandbox time per answer
COMMAND_TIMEOUT_MAX = 120
COMMAND_TIMEOUT_DEFAULT = 60
READ_TEXT_BYTES = 64 * 1024
WRITE_TEXT_CHARS = 200_000
UPLOAD_BYTES = 25 * 2**20
OUT_OF_TIME = "This answer used its 4 minutes of sandbox time."
NOT_TEXT = "Not a text file"
SOCKET_MARGIN_S = 90  # R6: the helper's 30 s wait for an exec slot plus docker's start and kill
LINE_LIMIT = 48 * 2**20  # one answer line: a 25 MB file in base64 plus its framing
READY_TIMEOUT_S = 3
READY_CACHE_S = 30
SYNC_PAUSES_S = (1.0, 2.0)  # sync_skills waits these between tries while a long command holds the agent's lock
SYNC_BUSY = ("The agent's skills could not be copied into its sandbox: a long command is still running there. "
             "They are copied again next time.")
AUDIT_COMMAND_CHARS = 200
DISK_LOW = "The server is low on disk space, so sandboxes take no new work. Ask the server's admin to clear space."
TOTAL_FULL = "All sandboxes together are full (3 GB). Delete files or wipe an agent."
# What one tool result may carry back after HTML and JSON escaping (agent_tools.SANDBOX_RESULT_CHARS is 80,000):
# the handlers fit their text to this themselves, so the result is never cut mid-JSON.
RESULT_TEXT_CHARS = 72_000
OUTPUT_CUT = "[output cut]"

_ready_cache: dict = {}  # {"v": (socket path, monotonic time of the check, ready)}


class SandboxError(Exception):
    """A refusal or failure of the sandbox: `code` (the helper's, or not_set_up / no_answer) and `words` (plain
    English for people and the model)."""

    def __init__(self, code: str, words: str):
        super().__init__(words)
        self.code = code
        self.words = words


async def _request(req: dict, timeout_s: float) -> dict:
    """One request on its own connection; the helper's answer when ok, else SandboxError."""
    path = SOCKET
    if path is None:
        raise SandboxError("not_set_up", NOT_SET_UP)
    writer = None
    try:
        async with asyncio.timeout(timeout_s):
            try:
                reader, writer = await asyncio.open_unix_connection(str(path), limit=LINE_LIMIT)
            except (FileNotFoundError, ConnectionRefusedError, NotADirectoryError):
                raise SandboxError("not_set_up", NOT_SET_UP) from None
            writer.write(json.dumps(req).encode() + b"\n")
            await writer.drain()
            line = await reader.readline()
    except SandboxError:
        raise
    except (TimeoutError, OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        log.warning("sandbox: %s got no answer (%s)", req.get("op"), type(exc).__name__)
        raise SandboxError("no_answer", NO_ANSWER) from None
    finally:
        if writer is not None:
            writer.close()
    try:
        resp = json.loads(line)
    except ValueError:
        resp = None
    if not isinstance(resp, dict):
        log.warning("sandbox: %s got an unreadable answer", req.get("op"))
        raise SandboxError("no_answer", NO_ANSWER)
    if not resp.get("ok"):
        code = str(resp.get("error") or "docker")
        raise SandboxError(code, str(resp.get("words") or NO_ANSWER))
    return resp


async def call(op: str, **args) -> dict:
    """One helper operation (its fields as keyword arguments); the socket waits the command's timeout plus
    SOCKET_MARGIN_S (R6)."""
    return await _request({"op": op, **args}, float(args.get("timeout", 0) or 0) + SOCKET_MARGIN_S)


async def ready() -> bool:
    """Whether the helper answers `usage` within READY_TIMEOUT_S (remembered for READY_CACHE_S per socket)."""
    now = time.monotonic()
    cached = _ready_cache.get("v")
    if cached and cached[0] == SOCKET and now - cached[1] < READY_CACHE_S:
        return cached[2]
    try:
        await _request({"op": "usage"}, READY_TIMEOUT_S)
        ok = True
    except SandboxError:
        ok = False
    _ready_cache["v"] = (SOCKET, now, ok)
    return ok


def forget_ready() -> None:
    _ready_cache.clear()


async def status() -> dict:
    """{ready, set_up, words, total_bytes, free_bytes, caps} for the Tools and Files tabs and Settings. `set_up` is
    false only when there is no helper (NOT_SET_UP); a helper that is there but slow or busy is not ready, set up,
    with its own words."""
    try:
        u = await _request({"op": "usage"}, READY_TIMEOUT_S)
    except SandboxError as exc:
        return {"ready": False, "set_up": exc.code != "not_set_up", "words": exc.words, "total_bytes": None,
                "free_bytes": None, "caps": None}
    caps = u.get("caps") or {}
    words = u.get("words") if isinstance(u.get("words"), str) and u.get("words") else None  # the helper's own
    if words is None:  # fallback copies of the helper's words (pond_sandbox.helper.WORDS)
        words = "Sandbox ready."
        if u.get("free_bytes", 0) < caps.get("free_min_bytes", 0):
            words = DISK_LOW
        elif u.get("total_bytes", 0) >= caps.get("total_bytes", float("inf")):
            words = TOTAL_FULL
    return {"ready": True, "set_up": True, "words": words, "total_bytes": u.get("total_bytes"), "free_bytes": u.get("free_bytes"),
            "caps": caps}


# --- the operations -------------------------------------------------------------------------------------------------

async def ensure(agent_id) -> dict:
    """Make the agent's sandbox if it has none (and mount it again after a restart)."""
    return await call("ensure", agent=str(agent_id))


async def exec_command(agent_id, command: str, timeout_s: float) -> dict:
    """{exit_code, output, truncated, timed_out, seconds}."""
    return await call("exec", agent=str(agent_id), command=command, timeout=timeout_s)


async def read_bytes(agent_id, path: str) -> bytes:
    resp = await call("read", agent=str(agent_id), path=path)
    try:
        return base64.b64decode(resp.get("data_b64") or "", validate=True)
    except (binascii.Error, ValueError):
        raise SandboxError("no_answer", NO_ANSWER) from None


async def write_bytes(agent_id, path: str, data: bytes) -> dict:
    return await call("write", agent=str(agent_id), path=path, data_b64=base64.b64encode(data).decode("ascii"))


async def listdir(agent_id, path: str = "") -> dict:
    """{entries: [{name, type, size, modified}], cut}."""
    return await call("list", agent=str(agent_id), path=path or "")


async def delete(agent_id, path: str) -> dict:
    return await call("delete_path", agent=str(agent_id), path=path)


async def sync_skills(agent_id, skills: list[dict]) -> dict:
    """Copy the agent's skills ([{name, files: [{path, text}]}]) to its read-only /skills. While a long command holds
    the agent's lock the helper answers busy: tried again after each of SYNC_PAUSES_S, then SandboxError("busy",
    SYNC_BUSY). The caller notes it and goes on (the turn's other steps never fail on it)."""
    for pause in (*SYNC_PAUSES_S, None):
        try:
            return await call("sync_skills", agent=str(agent_id), skills=skills)
        except SandboxError as exc:
            if exc.code != "busy":
                raise
            if pause is None:
                raise SandboxError("busy", SYNC_BUSY) from None
            await asyncio.sleep(pause)
    raise AssertionError("unreachable")


async def wipe(agent_id) -> dict:
    return await call("wipe", agent=str(agent_id))


async def usage(agent_id=None) -> dict:
    """{total_bytes, free_bytes, agents: {agent: used_bytes}, caps}, with workspace_bytes for `agent_id`."""
    return await call("usage", **({"agent": str(agent_id)} if agent_id is not None else {}))


# --- the tools ------------------------------------------------------------------------------------------------------

def _pond(ctx):
    pond = getattr(ctx, "pond", None)
    if pond is None:  # call_tool refuses these outside a Pond turn already; never run one without its agent
        raise ToolError("The sandbox is only for agents that live in Pond.")
    return pond


async def _audit(ctx, action: str, outcome: str, detail: dict) -> None:
    """On a connection of its own, committed at once: it stays when the turn fails after it.

    What a row leaves out, and why: a command is cut at AUDIT_COMMAND_CHARS (200) characters, no command output and
    no file text is ever stored (paths and sizes only), and on a key refusal `command` is None. So an audit row never
    holds a key, and never bulky outside text from the sandbox.

    Trade-off: a failed audit write is logged and swallowed, not raised, because by then the command already ran (or
    was already refused): raising would hide its real result from the model without undoing anything."""
    pond = getattr(ctx, "pond", None)
    try:
        async with ctx.pool.connection() as conn, conn.transaction():
            await audit.record(conn, action=action, outcome=outcome, actor_user_id=ctx.user_id,
                               integration_id=POND, profile_key=str(pond.agent_id) if pond else None,
                               target=str(pond.agent_id) if pond else None, detail=detail)
    except Exception:
        log.exception("sandbox: the %s audit row could not be written", action)


async def _exec(ctx, command: str, asked_s: int, *, audit_text: str | None = None) -> dict:
    """Run one command within the turn's sandbox time, audited (sandbox.exec) whatever happens."""
    pond = _pond(ctx)
    shown = (command if audit_text is None else audit_text)[:AUDIT_COMMAND_CHARS]
    left = pond.sandbox_left_s
    if left < 1:
        await _audit(ctx, "sandbox.exec", "refused", {"agent_id": str(pond.agent_id), "command": shown,
                                                      "exit_code": None, "seconds": 0, "timed_out": False,
                                                      "reason": "out_of_time"})
        raise ToolError(OUT_OF_TIME)
    timeout = min(asked_s, COMMAND_TIMEOUT_MAX, left)
    timeout = int(timeout) if float(timeout).is_integer() else round(timeout, 3)
    started = time.monotonic()
    try:
        await ensure(pond.agent_id)
        r = await exec_command(pond.agent_id, command, timeout)
    except SandboxError as exc:
        spent = time.monotonic() - started
        pond.sandbox_left_s = max(0.0, left - spent)
        await _audit(ctx, "sandbox.exec", "refused", {"agent_id": str(pond.agent_id), "command": shown,
                                                      "exit_code": None, "seconds": round(spent, 3),
                                                      "timed_out": False, "reason": exc.code})
        raise ToolError(exc.words) from None
    except BaseException:
        spent = time.monotonic() - started
        pond.sandbox_left_s = max(0.0, left - spent)
        await _audit(ctx, "sandbox.exec", "failed", {"agent_id": str(pond.agent_id), "command": shown,
                                                     "exit_code": None, "seconds": round(spent, 3),
                                                     "timed_out": False})
        raise
    spent = time.monotonic() - started
    pond.sandbox_left_s = max(0.0, left - spent)
    await _audit(ctx, "sandbox.exec", "ok", {"agent_id": str(pond.agent_id), "command": shown,
                                             "exit_code": r.get("exit_code"), "seconds": r.get("seconds"),
                                             "timed_out": bool(r.get("timed_out"))})
    return r


def _has_key(*texts) -> bool:
    return any(isinstance(t, str) and memvault.looks_secret(t) for t in texts)


async def _refuse_key_exec(ctx, *texts) -> None:
    """A command (or a search) holding a key is never run, and audited without its text."""
    if _has_key(*texts):
        await _audit(ctx, "sandbox.exec", "refused", {"agent_id": str(ctx.pond.agent_id), "command": None,
                                                      "exit_code": None, "seconds": 0, "timed_out": False,
                                                      "reason": "key"})
        raise ToolError(KEY_REFUSED)


def _refuse_key(*texts) -> None:
    if _has_key(*texts):
        raise ToolError(KEY_REFUSED)


def _fit(text: str, budget: int = RESULT_TEXT_CHARS) -> tuple[str, int]:
    """`text` wrapped as untrusted, cut so its escaped form (HTML, then JSON) stays within `budget` characters:
    (wrapped, how many characters of `text` it keeps). A cut text ends with OUTPUT_CUT."""
    escaped = _untrusted(text)
    if len(json.dumps(escaped, ensure_ascii=False)) <= budget:
        return escaped, len(text)
    room, used, kept = budget - 200, 0, 0
    for kept, ch in enumerate(text):
        used += len(json.dumps(_esc(ch), ensure_ascii=False)) - 2
        if used > room:
            break
    return _untrusted(text[:kept] + "\n" + OUTPUT_CUT), kept


async def run_command(ctx, args: dict) -> dict:
    _pond(ctx)
    command = args["command"]
    await _refuse_key_exec(ctx, command)
    r = await _exec(ctx, command, args.get("timeout_s") or COMMAND_TIMEOUT_DEFAULT)
    _taint(ctx, SANDBOX_TAINT)
    raw = r.get("output") or ""
    output, kept = _fit(raw)
    return {"exit_code": r.get("exit_code"), "output": output, "cut": kept < len(raw) or bool(r.get("truncated")),
            "timed_out": bool(r.get("timed_out"))}


async def _read_text(ctx, path: str) -> str:
    pond = _pond(ctx)
    try:
        await ensure(pond.agent_id)
        data = await read_bytes(pond.agent_id, path)
    except SandboxError as exc:
        raise ToolError(exc.words) from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError(NOT_TEXT) from None


async def read_file(ctx, args: dict) -> dict:
    path = args["path"]
    _refuse_key(path)
    text = await _read_text(ctx, path)
    _taint(ctx, SANDBOX_TAINT)  # what comes back was written in the sandbox
    lines = text.splitlines(keepends=True)
    start = (args.get("start_line") or 1) - 1
    count = args.get("lines")
    window = lines[start:start + count] if count else lines[start:]
    shown = "".join(window)
    cut = start + len(window) < len(lines)
    raw = shown.encode("utf-8")
    if len(raw) > READ_TEXT_BYTES:
        shown, cut = raw[:READ_TEXT_BYTES].decode("utf-8", errors="ignore"), True
    wrapped, kept = _fit(shown)
    return {"path": path, "text": wrapped, "chars": kept, "cut": cut or kept < len(shown)}


async def _write_text(ctx, path: str, text: str) -> dict:
    pond = _pond(ctx)
    data = text.encode("utf-8")
    try:
        await ensure(pond.agent_id)
        r = await write_bytes(pond.agent_id, path, data)
    except SandboxError as exc:
        raise ToolError(exc.words) from None
    await _audit(ctx, "sandbox.write", "ok", {"agent_id": str(pond.agent_id), "path": path[:300],
                                              "bytes": len(data), "via": "agent"})
    return {"path": path, "size": r.get("size", len(data))}


async def write_file(ctx, args: dict) -> dict:
    _pond(ctx)
    _refuse_key(args["path"], args["text"])
    return await _write_text(ctx, args["path"], args["text"])


async def edit_file(ctx, args: dict) -> dict:
    _pond(ctx)
    path, old, new = args["path"], args["old_text"], args["new_text"]
    _refuse_key(path, new)
    text = await _read_text(ctx, path)  # not tainted: nothing read comes back to the model
    found = text.count(old)
    if found != 1:
        more = " Give more of the text around it." if found else ""
        raise ToolError(f"old_text was found {found} times in {path}; it must be found exactly once.{more}")
    edited = text.replace(old, new, 1)
    _refuse_key(edited)  # a key can be made by joining new_text to the text around it
    return await _write_text(ctx, path, edited)


async def list_files(ctx, args: dict) -> dict:
    pond = _pond(ctx)
    path = args.get("path") or ""
    _refuse_key(path)
    try:
        await ensure(pond.agent_id)
        r = await listdir(pond.agent_id, path)
    except SandboxError as exc:
        raise ToolError(exc.words) from None
    _taint(ctx, SANDBOX_TAINT)
    entries, used, cut = [], 0, bool(r.get("cut"))
    for e in r.get("entries", []):
        entry = {"name": _untrusted(e.get("name", "")), "type": e.get("type"), "size": e.get("size"),
                 "modified": e.get("modified")}
        used += len(json.dumps(entry, ensure_ascii=False, default=str)) + 2
        if used > RESULT_TEXT_CHARS:  # whole entries only
            cut = True
            break
        entries.append(entry)
    return {"path": path or "/workspace", "entries": entries, "cut": cut}


async def search_files(ctx, args: dict) -> dict:
    _pond(ctx)
    pattern, path = args["pattern"], args.get("path") or "."
    await _refuse_key_exec(ctx, pattern, path)
    command = f"grep -rIn --max-count=20 -e {shlex.quote(pattern)} -- {shlex.quote(path)}"
    r = await _exec(ctx, command, COMMAND_TIMEOUT_DEFAULT)
    _taint(ctx, SANDBOX_TAINT)
    if r.get("exit_code") not in (0, 1) or r.get("timed_out"):
        raise ToolError("The search could not finish: check the folder exists, or search a smaller folder.")
    output = r.get("output") or ""
    found = len([line for line in output.splitlines() if line])
    matches, kept = _fit(output)
    return {"path": path, "matches": matches, "match_count": found,
            "cut": kept < len(output) or bool(r.get("truncated"))}
