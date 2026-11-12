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
                   timeout_s: float | None = None, sink: dict | None = None) -> tuple[bytes, bytes]:
    """Run the CLI to its end. sink (the probe): gets the exit code and the raw stdout."""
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
                raise ClaudeCodeError("Claude had a tool it is not allowed. The reply was stopped.")
        elif event.get("type") == "result" and result is None:
            if not seen_init:
                log.error("%s no init event before the result: the session's tools were not checked",
                          LOCKDOWN_LOG)
                raise ClaudeCodeError("Claude's session could not be checked. The reply was stopped.")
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

def bridge_server(sock_path: str, toolset: str = "agent") -> dict:
    """How to start uacc.mcp_bridge for one turn, talking back to this process over sock_path and listing only the
    named tool set. -P (not -I) so PYTHONPATH still finds uacc while the CLI's cwd is never put on sys.path."""
    env = {"UACC_TOOLS_SOCK": sock_path, "PYTHONPATH": str(BACKEND_DIR)}
    if toolset != "agent":
        env["UACC_TOOLSET"] = toolset
    return {"command": sys.executable, "args": ["-P", "-m", "uacc.mcp_bridge"], "env": env}


def mcp_config(sock_path: str, toolset: str = "agent") -> dict:
    """The one MCP server the agent CLI may use: uacc.mcp_bridge (see bridge_server)."""
    return {"mcpServers": {BRIDGE: bridge_server(sock_path, toolset)}}


def build_agent_argv(model: str, system_prompt: str, mcp_config: dict, *, stream: bool = False) -> list[str]:
    """build_argv's lockdown (no built-in tools, restricted, no settings or slash commands) plus only our bridge."""
    return build_argv(model, system_prompt, stream=stream) + ["--mcp-config", json.dumps(mcp_config),
                                                              "--allowedTools", f"mcp__{BRIDGE}"]


_TOOL_SERVERS: dict[int, tuple[set, dict]] = {}  # id(server) -> (running handler tasks, call budget)


async def start_tools_server(ctx, path: str, budget: dict | None = None, *,
                             allowed: frozenset | None = None) -> asyncio.AbstractServer:
    """Unix socket for one turn: each line {"name", "args"} runs agent_tools.call_tool(ctx, ...) and gets one JSON
    line back. Calls run one at a time so per-turn state and daily caps never race. At most MAX_STEPS tools run per
    turn (the same bound as the API engines); later calls are refused unrun and `budget["capped"]` is set. With
    `allowed`, a tool outside that set is refused unrun (the bridge never lists it, this enforces it)."""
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
                        elif budget["calls"] >= MAX_STEPS:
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
                    timeout_s: float | None = None, images: list[Image] | tuple = ()):
    """One acting turn on the subscription: the CLI may call the app's tools (and only those) through the bridge.
    `toolset` names the set the bridge lists and `allowed` the set the socket runs (the Chat tab passes "chat" and
    agent_tools.CHAT_TOOLS); `timeout_s` defaults to TIMEOUT_S. `images` (Chat) go in a stream-json user message.
    Cancelling the task kills the CLI's process group."""
    from .agent_loop import TurnResult, _stopped

    workdir = tempfile.mkdtemp(prefix="uacc-cc-")  # 0700
    server = None
    budget = {"calls": 0, "capped": False}
    try:
        sock = str(Path(workdir) / "tools.sock")
        server = await start_tools_server(ctx, sock, budget, allowed=allowed)
        env = _token_env(_base_env() | {"UACC_TOOLS_SOCK": sock}, oauth_token, workdir)
        text = render_prompt(history, prompt)
        stream = bool(images)
        cli = (build_agent_argv(model, system_prompt, mcp_config(sock, toolset), stream=stream), env, workdir,
               stream_input(text, list(images)) if stream else text.encode())
        stdout, stderr = await (_run_cli(*cli) if timeout_s is None else _run_cli(*cli, timeout_s=timeout_s))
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
        return TurnResult(_stopped(text, MAX_STEPS), "max_steps", usage, ctx.steps)
    return TurnResult(text, data.get("stop_reason"), usage, ctx.steps)
