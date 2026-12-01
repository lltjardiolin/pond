"""Orchestrator on the owner's Claude subscription, via the official Claude Code CLI already signed in on this
server (claude.ai login). No API key is stored or used.

The CLI runs fully locked down: no built-in tools (`--tools ""`), restricted mode (no settings files, no
code-running tools), no slash commands or skills, no saved session, in an empty 0700 temporary directory. One-shot
answers (`ask`) get no MCP servers at all; acting turns (`run_agent`) get exactly one, uacc.mcp_bridge, which
forwards tool calls over a per-turn Unix socket back to this process. The prompt goes in on stdin. Usage counts
against the owner's subscription limits, shared with their own Claude Code.

Release 3.1: a Chat turn with images attached runs `--input-format stream-json --output-format stream-json
--verbose` and gets one user message on stdin holding the prompt and a base64 image block per image (never a file,
never a tool; `--tools ""` stays). The stream's init event lists the tools the session has: anything but the Pond
bridge's own ends the reply and is logged with the stable prefix "claude lock-down:".

Release 3.6 Task 3: the orchestrator's acting turns run stream-json too (`--include-partial-messages`, added for the orchestrator only, so
Chat's argv and lockdown() are unchanged). Every stream-json run is read line by line and checked as each event
arrives (Watch): a tool beyond the bridge's in the init list, or a tool_use / server_tool_use naming anything but an
allowed Pond tool, kills the CLI's process group at once (LockdownError); a result with no init event fails closed.
"""
import base64
import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import instance, probe_records
from .config import NODE_BIN, SECRETS_DIR, get_settings

log = logging.getLogger("uacc.claude_code")
CLAUDE = Path(os.environ.get("UACC_CLAUDE_BIN", NODE_BIN / "claude"))  # production: the uacc user's own install
# The Claude image probe's PASS ({"sets": {"chat_image": {version, binary, tools, model, passed_at}}}, see
# probe_records), written by `python -m uacc.claude_probe --image`; Claude gets images only while it matches the CLI.
IMAGE_PROBE_RECORD = SECRETS_DIR / "claude-image-probe.json"
IMAGE_RECORD = "chat_image"
TIMEOUT_S = 300
BACKEND_DIR = Path(__file__).resolve().parents[1]  # put on the bridge's PYTHONPATH
BRIDGE = instance.get().bridge_name  # the MCP server name the CLIs see; part of the probes' lock-down hash
LINE_LIMIT = 4 * 1024 * 1024
MAX_STEPS = 8  # tool calls per subscription turn, as agent_loop's API engines
CLOSE_TIMEOUT_S = 5  # closing the tool socket after the CLI ends never takes longer than this
STEP_LIMIT = "Step limit reached. Stop now and report what you did so far."
SIGN_IN_AGAIN = "Sign in to Claude again in Settings."
MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1"]


LOCKDOWN_LOG = "claude lock-down:"  # stable prefix of the ERROR line that means the session had a tool beyond Pond's
# An image block the API accepts: at most 5 MB base64 (so 3.75 MB of file) and 8,000 pixels a side.
IMAGE_BYTES = 5 * 1024 * 1024 * 3 // 4
IMAGE_SIDE = 8000


class ClaudeCodeError(Exception):
    pass


class LockdownError(ClaudeCodeError):
    """The session broke (or could not be checked against) the lock-down: something may have run outside the Pond
    bridge, so the orchestrator's backup model never answers in its place (Release 3.5 Task 5 fix 1)."""


@dataclass(frozen=True)
class Image:
    """An image for the model's own image input: the original bytes (never written to disk for Claude)."""
    name: str
    mime: str
    data: bytes


async def cli_identity() -> dict:
    """{path, sha256} of the claude CLI actually run (symlinks resolved, so the path names the installed version)."""
    return await probe_records.file_identity(CLAUDE)


def image_probe_record() -> dict | None:
    """The last `claude_probe --image` PASS ({version, binary, tools, model, passed_at}), or None."""
    return probe_records.read(IMAGE_PROBE_RECORD).get(IMAGE_RECORD)


def lockdown() -> str:
    """Hash of everything that shapes what the claude CLI may do on a Chat turn with images: the argv (--tools "",
    --restricted, --strict-mcp-config with only the Pond bridge for the chat set, --allowedTools, no setting sources,
    stream-json input) and the env's shape. Placeholders stand for the model, prompt and per-call paths."""
    workdir = "/<workdir>"
    sock = f"{workdir}/tools.sock"
    argv = build_agent_argv(MODELS[0], "<system>", mcp_config(sock, "chat"), stream=True)[1:]
    env = _token_env(_base_env() | {"UACC_TOOLS_SOCK": sock}, "<token>", workdir)
    return probe_records.fingerprint({"argv": ["<model>" if a == MODELS[0] else a for a in argv],
                                      "env": {k: (v if k in ("HOME", "UACC_TOOLS_SOCK") else "<set>")
                                              for k, v in env.items()}})


def write_image_probe_record(version: str, binary: dict, model: str | None, tools: list[str]) -> dict:
    """Record a Claude image probe PASS (called by uacc.claude_probe only, after the verdict)."""
    record = {"toolset": "chat", "version": version, "binary": binary, "model": model, "tools": sorted(tools),
              "lockdown": lockdown(), "passed_at": datetime.now(UTC).isoformat()}
    return probe_records.write(IMAGE_PROBE_RECORD, IMAGE_RECORD, record)


async def images_state() -> dict:
    """{images}: whether Claude in Chat is given images at all: settings.chat_claude_images AND a recorded
    `claude_probe --image` PASS for this exact CLI build (path and sha256), the chat tool set and the lock-down
    (lockdown()) as they are now. An
    updated CLI or a changed chat set turns images off until the probe is run again."""
    if not get_settings().chat_claude_images:
        probe_records.warn_once(log, "Claude images in Chat", None, "")  # off on purpose: turning it on logs afresh
        return {"images": False}
    from .agent_tools import CHAT_TOOLS  # agent_tools sits above this module: lazy import
    binary = await cli_identity()
    # No version term: the CLI's version is only known by running it, and the resolved path + sha256 decide.
    reason = probe_records.mismatch(image_probe_record(), binary=binary, tools=CHAT_TOOLS, lockdown=lockdown())
    probe_records.warn_once(log, "Claude images in Chat", reason, f"claude {binary['path']}")
    return {"images": reason is None}


def sendable(image: Image, width: int | None, height: int | None) -> bool:
    """Whether the image fits what the API takes; a bigger one gets the text note instead."""
    return (len(image.data) <= IMAGE_BYTES and image.mime in ("image/png", "image/jpeg")
            and (width or 0) <= IMAGE_SIDE and (height or 0) <= IMAGE_SIDE)


def build_argv(model: str, system_prompt: str, *, stream: bool = False) -> list[str]:
    """The locked-down CLI. stream: the prompt comes as stream-json user messages (images) and the answer as a
    stream-json event list (the CLI requires both, and --verbose, together)."""
    if model not in MODELS:
        raise ClaudeCodeError(f"unsupported model {model}")
    io = (["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"] if stream
          else ["--output-format", "json"])
    return [str(CLAUDE), "-p", *io, "--model", model, "--tools", "", "--restricted",
            "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence",
            "--system-prompt", system_prompt]


def stream_input(prompt: str, images: list[Image]) -> bytes:
    """One stream-json user message: the prompt, then a base64 image block per image."""
    content = [{"type": "text", "text": prompt}] + [
        {"type": "image", "source": {"type": "base64", "media_type": i.mime,
                                     "data": base64.b64encode(i.data).decode()}} for i in images]
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}).encode() + b"\n"


def render_prompt(history: list[dict], prompt: str) -> str:
    """The CLI takes one prompt, so earlier turns of the thread are replayed as a labelled transcript."""
    if not history:
        return prompt
    turns = "\n\n".join(f"<{m['role']}>\n{m['content']}\n</{m['role']}>" for m in history)
    return f"<earlier_turns>\n{turns}\n</earlier_turns>\n\n{prompt}"


async def _run_cli(argv: list[str], env: dict, cwd: str, stdin: bytes,
                   timeout_s: float | None = None, sink: dict | None = None,
                   watch=None) -> tuple[bytes, bytes]:
    """Run the CLI to its end. sink (the probe): gets the exit code and the raw stdout. watch (a stream-json run,
    Release 3.6 Task 3): the output is read line by line and each event goes to watch(event) as it arrives; when
    it raises (a lock-down breach) the CLI's process group is killed at once."""
    if watch is not None:
        return await _run_watched(argv, env, cwd, stdin, timeout_s or TIMEOUT_S, sink, watch)
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        out = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout_s or TIMEOUT_S)
        if sink is not None:
            sink.update(returncode=proc.returncode, stdout=out[0])
        return out
    except asyncio.TimeoutError:
        _kill_group(proc.pid)
        await proc.wait()
        raise ClaudeCodeError("Claude Code timed out") from None
    except asyncio.CancelledError:  # a cancelled turn must not leave the CLI (and its bridge) running
        _kill_group(proc.pid)
        raise


async def _run_watched(argv: list[str], env: dict, cwd: str, stdin: bytes, timeout_s: float, sink: dict | None,
                       watch) -> tuple[bytes, bytes]:
    """_run_cli for stream-json, modelled on codex_engine._run_cli: stdout read line by line, each event checked by
    watch() on arrival, stderr drained beside it. The process group (the CLI and its bridge) is killed in `finally`:
    after a breach, a timeout, a cancel (Stop) and the CLI's own exit alike."""
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=LINE_LIMIT)
    out, err = bytearray(), bytearray()

    async def drain_stderr() -> None:
        while chunk := await proc.stderr.read(65536):
            err.extend(chunk)

    async def write() -> None:  # beside the reader (final fix M5), as communicate() does: no pipe can fill up
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):  # exited before reading the prompt: its output says why
            log.warning("claude closed stdin early (exit pending); reading its output")

    async def read() -> None:
        while line := await proc.stdout.readline():
            out.extend(line)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                watch(event)
        await proc.wait()

    stderr_task = asyncio.create_task(drain_stderr())
    writer = asyncio.create_task(write())
    reader = asyncio.create_task(read())
    try:
        done, _ = await asyncio.wait({reader}, timeout=timeout_s)
        if reader not in done:
            raise ClaudeCodeError("Claude Code timed out")
        try:
            reader.result()
        except (ValueError, asyncio.LimitOverrunError):  # a line over LINE_LIMIT: never checked, so fail closed
            log.error("%s a stream line over %d bytes could not be checked; process killed", LOCKDOWN_LOG,
                      LINE_LIMIT)
            raise LockdownError("Claude's session could not be checked. The reply was stopped.") from None
        except ConnectionError as exc:  # a closed pipe
            log.warning("claude output unreadable: %s; stderr: %s", type(exc).__name__,
                        bytes(err[-300:]).decode("utf-8", "replace"))
            raise ClaudeCodeError("Claude Code failed. Details are in the server log.") from None
    finally:
        _kill_group(proc.pid)
        for task in (reader, writer):
            if not task.done():
                task.cancel()
        await asyncio.gather(reader, writer, return_exceptions=True)
        if proc.returncode is None:
            # what is left on stdout is read away, so the pipe closes and wait() can return
            async def discard() -> None:
                while await proc.stdout.read(65536):
                    pass
            try:
                await asyncio.wait_for(discard(), 5)
            except (TimeoutError, ConnectionError, ValueError):
                pass
            await proc.wait()
        try:
            await asyncio.wait_for(asyncio.shield(stderr_task), 5)
        except TimeoutError:
            stderr_task.cancel()
        if sink is not None:
            sink.update(returncode=proc.returncode, stdout=bytes(out))
    return bytes(out), bytes(err)


class Watch:
    """The live lock-down check of one stream-json run (Release 3.6 Task 3), one event at a time: the init event's
    tools may only be the Pond bridge's (of those only `allowed`, when given); every *_tool_use block (tool_use,
    server_tool_use, mcp_tool_use...), in an assistant message or a partial content_block_start, must name an
    allowed Pond tool; a result with no init event before it fails closed. A breach raises LockdownError (the runner
    then kills the CLI). With a live TextOut (`text`), partial text deltas (--include-partial-messages) become the
    turn's live text, one message per model round."""

    def __init__(self, allowed: frozenset | None, text=None):
        self.allowed, self.text, self.seen_init = allowed, text, False
        self.prefix = f"mcp__{BRIDGE}__"

    def _ok(self, name) -> bool:
        return isinstance(name, str) and name.startswith(self.prefix) and (
            self.allowed is None or name[len(self.prefix):] in self.allowed)

    def _tool_block(self, block) -> None:
        # any *_tool_use type (tool_use, server_tool_use, mcp_tool_use, a future one) is a tool use
        if isinstance(block, dict) and str(block.get("type", "")).endswith("tool_use") \
                and not self._ok(block.get("name")):
            log.error("%s %s %r in the event stream; process killed", LOCKDOWN_LOG, block.get("type"),
                      str(block.get("name")))
            raise LockdownError("Claude tried to use a tool it is not allowed. The reply was stopped.")

    def __call__(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.seen_init = True
            tools = event.get("tools") if isinstance(event.get("tools"), list) else []
            if extra := sorted(str(t) for t in tools if not self._ok(t)):
                log.error("%s tools beyond the Pond bridge in the session: %s", LOCKDOWN_LOG, extra)
                raise LockdownError("Claude had a tool it is not allowed. The reply was stopped.")
        elif kind == "assistant":
            content = (event.get("message") or {}).get("content") if isinstance(event.get("message"), dict) else None
            for block in content if isinstance(content, list) else []:
                self._tool_block(block)
        elif kind == "stream_event" and isinstance(event.get("event"), dict):
            inner = event["event"]
            if inner.get("type") == "content_block_start":
                self._tool_block(inner.get("content_block"))
            elif inner.get("type") == "content_block_delta" and self.text is not None:
                delta = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    self.text.delta(delta["text"])
            elif inner.get("type") in ("message_start", "message_stop") and self.text is not None:
                self.text.end()
        elif kind == "result":
            if not self.seen_init:
                log.error("%s no init event before the result: the session's tools were not checked",
                          LOCKDOWN_LOG)
                raise LockdownError("Claude's session could not be checked. The reply was stopped.")
            if self.text is not None:
                self.text.end()


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)  # the whole group: the CLI and its MCP bridge
    except ProcessLookupError:
        pass


def _base_env() -> dict:
    return {"PATH": f"{NODE_BIN}:/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "C.UTF-8"}


def _signed_out(text: str) -> bool:
    low = text.lower()
    return "oauth token" in low or "401" in low or "expired" in low or "revoked" in low


def _unparsable(stdout: bytes, stderr: bytes) -> ClaudeCodeError:
    raw = (stdout + b"\n" + stderr).decode("utf-8", "replace")
    log.warning("claude CLI failed: %s", stderr.decode("utf-8", "replace")[-500:])
    if _signed_out(raw):
        return ClaudeCodeError(SIGN_IN_AGAIN)
    return ClaudeCodeError("Claude Code failed. Details are in the server log.")


def _parse(stdout: bytes, stderr: bytes) -> dict:
    try:
        data = json.loads(stdout.decode("utf-8", "replace"))
    except ValueError:
        raise _unparsable(stdout, stderr) from None
    return _result(data)


def _parse_stream(stdout: bytes, stderr: bytes, allowed: frozenset | None) -> dict:
    """The result event of a stream-json run, after checking the init event's tool list: only the Pond bridge's
    tools (and of those only `allowed`, when given) may be in the session. Fail closed: a result with no init
    event before it is refused, so the check can never pass by being skipped (review M-1/M-2). This is DETECTION
    after the CLI has exited, like codex_engine.forbidden; the prevention is `--tools ""` and the one MCP config."""
    result, prefix, seen_init = None, f"mcp__{BRIDGE}__", False
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "system" and event.get("subtype") == "init" and result is None:
            seen_init = True
            tools = event.get("tools") if isinstance(event.get("tools"), list) else []
            extra = sorted(str(t) for t in tools if not (isinstance(t, str) and t.startswith(prefix) and (
                allowed is None or t[len(prefix):] in allowed)))
            if extra:
                log.error("%s tools beyond the Pond bridge in the session: %s", LOCKDOWN_LOG, extra)
                raise LockdownError("Claude had a tool it is not allowed. The reply was stopped.")
        elif event.get("type") == "result" and result is None:
            if not seen_init:
                log.error("%s no init event before the result: the session's tools were not checked",
                          LOCKDOWN_LOG)
                raise LockdownError("Claude's session could not be checked. The reply was stopped.")
            result = event
    if result is None:
        raise _unparsable(stdout, stderr)
    return _result(result)


def _result(data) -> dict:
    if not isinstance(data, dict):
        raise ClaudeCodeError("Claude Code failed. Details are in the server log.")
    if data.get("is_error"):
        text = str(data.get("result") or "")
        if _signed_out(text):
            raise ClaudeCodeError(SIGN_IN_AGAIN)
        if "login" in text.lower() or "logged in" in text.lower():
            raise ClaudeCodeError("Claude Code on the server is not signed in to your subscription.")
        if "limit" in text.lower():
            raise ClaudeCodeError("Your Claude subscription usage limit is reached. Try again later.")
        log.warning("claude CLI error result: %s", text[:500])
        raise ClaudeCodeError("Claude Code returned an error. Details are in the server log.")
    return data


def subscription_usage(data: dict, model: str) -> dict:
    """Usage of one CLI run in the shape the orchestrator stores (billed to the subscription, no USD cost)."""
    u = data.get("usage") or {}
    served = next(iter(data.get("modelUsage") or {}), model)
    return {"input_tokens": (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
            + (u.get("cache_creation_input_tokens") or 0), "output_tokens": u.get("output_tokens"),
            "served_by": served, "billing": "subscription", "cost_usd": None}


def _token_env(env: dict, oauth_token: str | None, workdir: str) -> dict:
    """With the owner's own token the CLI needs nothing else, so it also gets a fresh, empty HOME (the 0700 workdir):
    nothing from the real HOME (CLAUDE.md, plugins, settings, other config) can load. The token goes in the
    environment only, never argv. Without a token the CLI uses the server's own login in the real HOME."""
    if oauth_token:
        return env | {"CLAUDE_CODE_OAUTH_TOKEN": oauth_token, "HOME": workdir}
    return env


async def ask(model: str, system_prompt: str, history: list[dict], prompt: str, *,
              oauth_token: str | None = None) -> dict:
    workdir = tempfile.mkdtemp(prefix="uacc-cc-")
    try:
        stdout, stderr = await _run_cli(build_argv(model, system_prompt), _token_env(_base_env(), oauth_token, workdir),
                                        workdir, render_prompt(history, prompt).encode())
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return _parse(stdout, stderr)


# --- Acting orchestrator: the app's own tools over a private MCP bridge ------------------------------------

def bridge_server(sock_path: str, toolset: str = "agent", tool_names: frozenset | None = None) -> dict:
    """How to start uacc.mcp_bridge for one turn, talking back to this process over sock_path and listing only the
    named tool set. -P (not -I) so PYTHONPATH still finds uacc while the CLI's cwd is never put on sys.path.
    `tool_names` (Release 3.9, a Pond agent's own tools this turn) narrows the set further: UACC_TOOL_NAMES,
    comma-separated (empty lists nothing)."""
    env = {"UACC_TOOLS_SOCK": sock_path, "PYTHONPATH": str(BACKEND_DIR)}
    if toolset != "agent":
        env["UACC_TOOLSET"] = toolset
    if tool_names is not None:
        env["UACC_TOOL_NAMES"] = ",".join(sorted(tool_names))
    return {"command": sys.executable, "args": ["-P", "-m", "uacc.mcp_bridge"], "env": env}


def mcp_config(sock_path: str, toolset: str = "agent", tool_names: frozenset | None = None) -> dict:
    """The one MCP server the agent CLI may use: uacc.mcp_bridge (see bridge_server)."""
    return {"mcpServers": {BRIDGE: bridge_server(sock_path, toolset, tool_names)}}


def build_agent_argv(model: str, system_prompt: str, mcp_config: dict, *, stream: bool = False,
                     live: bool = False) -> list[str]:
    """build_argv's lockdown (no built-in tools, restricted, no settings or slash commands) plus only our bridge.
    live (the orchestrator, Release 3.6 Task 3): stream-json with partial messages, for the live answer text. It is added here,
    never in build_argv's shared part, so Chat's argv and lockdown() (the image probe's pin) stay as they are."""
    if live and not stream:
        raise ValueError("live output needs stream-json")
    return build_argv(model, system_prompt, stream=stream) + (["--include-partial-messages"] if live else []) + [
        "--mcp-config", json.dumps(mcp_config), "--allowedTools", f"mcp__{BRIDGE}"]


_TOOL_SERVERS: dict[int, tuple[set, dict]] = {}  # id(server) -> (running handler tasks, call budget)


async def start_tools_server(ctx, path: str, budget: dict | None = None, *,
                             allowed: frozenset | None = None, max_steps: int = MAX_STEPS) -> asyncio.AbstractServer:
    """Unix socket for one turn: each line {"name", "args"} runs agent_tools.call_tool(ctx, ...) and gets one JSON
    line back. Calls run one at a time so per-turn state and daily caps never race (one lock for every connection
    of the turn: Release 3.10 relies on it, so a Studio turn's run_command and deliver_file never overlap). At most
    `max_steps` tools (MAX_STEPS, the same bound as the API engines; a Studio turn 12, Release 3.10) run per turn;
    later calls are refused unrun and `budget["capped"]` is set. With `allowed`, a tool outside that set is refused
    unrun (the bridge never lists it, this enforces it)."""
    from . import agent_tools

    lock = asyncio.Lock()
    budget = {"calls": 0, "capped": False} if budget is None else budget
    handlers: set[asyncio.Task] = set()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handlers.add(asyncio.current_task())
        try:
            while line := await reader.readline():
                try:
                    req = json.loads(line)
                    name, args = req["name"], req.get("args", {})
                    if not isinstance(name, str):
                        raise TypeError
                except (ValueError, KeyError, TypeError):
                    result = {"error": "malformed tool request"}
                else:
                    async with lock:
                        if budget.get("closed"):  # the turn is over (CLI exited, timed out or was killed)
                            break
                        if allowed is not None and name not in allowed:
                            result = {"error": f"tool {name!r} is not available here"}
                        elif budget["calls"] >= max_steps:
                            budget["capped"] = True
                            result = {"error": STEP_LIMIT}
                        else:
                            budget["calls"] += 1
                            try:
                                result = await agent_tools.call_tool(ctx, name, args)
                            except Exception:
                                log.exception("tool %s failed", name)
                                result = {"error": f"tool {name} failed; details are in the server log"}
                writer.write(json.dumps(result, default=str, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, ValueError):  # bridge went away, or an over-long line
            pass
        finally:
            handlers.discard(asyncio.current_task())
            writer.close()

    server = await asyncio.start_unix_server(serve, path=path, limit=LINE_LIMIT)
    os.chmod(path, 0o600)
    # uvloop servers (production) take no new attributes, so the per-turn state is kept beside the server.
    _TOOL_SERVERS[id(server)] = (handlers, budget)
    return server


async def stop_tools_server(server: asyncio.AbstractServer) -> None:
    """End a turn's tool socket: refuse further calls, cancel the ones still running (so none completes after the
    turn ended, e.g. after "timed out"), and wait at most CLOSE_TIMEOUT_S for the connections to close."""
    server.close()
    handlers, budget = _TOOL_SERVERS.pop(id(server), ((), {}))
    budget["closed"] = True
    for task in list(handlers):
        task.cancel()
    try:
        await asyncio.wait_for(server.wait_closed(), CLOSE_TIMEOUT_S)
    except TimeoutError:
        log.warning("tool socket did not close within %s s", CLOSE_TIMEOUT_S)


async def run_agent(model: str, system_prompt: str, history: list[dict], prompt: str, ctx, *,
                    oauth_token: str | None, toolset: str = "agent", allowed: frozenset | None = None,
                    timeout_s: float | None = None, images: list[Image] | tuple = (), live: bool = False,
                    tool_names: frozenset | None = None, max_steps: int = MAX_STEPS):
    """One acting turn on the subscription: the CLI may call the app's tools (and only those) through the bridge.
    `toolset` names the set the bridge lists and `allowed` the set the socket runs (the Chat tab passes "chat" and
    agent_tools.CHAT_TOOLS); `timeout_s` defaults to TIMEOUT_S. `images` (Chat) go in a stream-json user message.
    `live` (the orchestrator, Release 3.6 Task 3): stream-json in and out with partial messages; the answer text goes to the
    turn's viewers as it is written (orch_runs.TextOut). Every stream-json run (live, or Chat with images) is
    checked event by event as it arrives (Watch) and killed on a breach. Cancelling the task kills the CLI's
    process group. `tool_names` (Release 3.9, a Pond agent's turn) is the only part of `toolset` the bridge lists.
    `max_steps` (Release 3.10): the turn's tool calls, 12 for a Studio turn (studio.MAX_STEPS)."""
    from .agent_loop import TurnResult, _stopped
    from .orch_runs import TextOut

    workdir = tempfile.mkdtemp(prefix="uacc-cc-")  # 0700
    server = None
    budget = {"calls": 0, "capped": False}
    try:
        sock = str(Path(workdir) / "tools.sock")
        server = await start_tools_server(ctx, sock, budget, allowed=allowed, max_steps=max_steps)
        env = _token_env(_base_env() | {"UACC_TOOLS_SOCK": sock}, oauth_token, workdir)
        text = render_prompt(history, prompt)
        stream = live or bool(images)
        config = mcp_config(sock, toolset, tool_names)
        cli = (build_agent_argv(model, system_prompt, config, stream=stream, live=live), env,
               workdir, stream_input(text, list(images)) if stream else text.encode())
        kw = ({} if timeout_s is None else {"timeout_s": timeout_s}) | (
            {"watch": Watch(allowed, TextOut(ctx) if live else None)} if stream else {})
        stdout, stderr = await _run_cli(*cli, **kw)
    finally:
        try:
            if server is not None:
                await stop_tools_server(server)
        finally:  # also after a second cancel lands in the await above
            shutil.rmtree(workdir, ignore_errors=True)
    data = _parse_stream(stdout, stderr, allowed) if stream else _parse(stdout, stderr)
    usage = subscription_usage(data, model)
    if data.get("stop_reason") == "refusal":
        return TurnResult("The model declined to answer this question.", "refusal", usage, ctx.steps)
    text = str(data.get("result") or "")
    if budget["capped"]:
        return TurnResult(_stopped(text, max_steps), "max_steps", usage, ctx.steps)
    return TurnResult(text, data.get("stop_reason"), usage, ctx.steps)
