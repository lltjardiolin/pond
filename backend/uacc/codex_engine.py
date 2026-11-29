"""ChatGPT for the Chat tab, on the owner's own ChatGPT subscription, via the official Codex CLI (`codex exec --json`).

Each user has a private Codex home (CODEX_HOME, mode 0700, under the secrets dir) that keeps only their sign-in
(auth.json, which Codex refreshes in place, so the home persists across calls), the model list their sign-in reports
(models.json) and a config.toml Pond rewrites on every call. Everything else Codex writes there is deleted after each
call, and the session itself is `--ephemeral`, so no conversation history is kept.

The lock-down (proved by uacc.codex_probe, `python -m uacc.codex_probe`):
- no user config, rules, AGENTS.md or skills: the private home has none, HOME is an empty per-call directory and
  `--ignore-rules`, `project_doc_max_bytes = 0`;
- every tool-giving feature off (DISABLED_FEATURES, in config.toml and again on argv), web search disabled, read-only
  sandbox, approvals never;
- the model catalog Codex runs with is the sign-in's own catalog rewritten by `lockdown_catalog`: Codex's catalog
  puts the newest models in "code mode" (a JavaScript `exec` tool wrapping apply_patch, goals and MCP resources) and
  multi-agent v2 (collaboration.spawn_agent and friends) regardless of the feature flags; the rewrite turns both off
  and drops apply_patch and the experimental tools;
- the only MCP server is the Pond bridge (uacc.mcp_bridge with the "chat" tool set) and only when `tools` is on; the
  app's socket also refuses any tool outside that set;
- tools at all only when the caller asks, settings.chat_chatgpt_tools is on and the binary is the probed version
  (settings.codex_tools_version, checked with `codex --version`); otherwise the run is talk only.

The boundary is the catalog rewrite + feature flags + read-only sandbox + the app socket's allowed set. On top, the
--json event stream is watched as it arrives: any item that is not a message, reasoning or an Pond tool call (a
command, a file change, a web search, a helper agent, another MCP server...) kills the whole process group. That
watchdog is DETECTION, not prevention (Codex reports an item when it starts, so it may already be running): it makes a
breach visible and is logged at ERROR with the stable prefix "codex lock-down:" for alerting.

The prompt goes in on stdin; the system prompt goes in a file in the per-call directory (never argv).

Release 3.1: images attached in Chat go as `codex exec -i <file>`: each is written into the per-call directory
(mode 0600, a generated name, never the owner's file name) and goes with it on every exit path, timeout and Stop included.
Only when settings.chat_chatgpt_images is on and a `python -m uacc.codex_probe --image` PASS is recorded for this
exact binary ("chat_image" in PROBE_RECORD), on the pinned version, and for a model whose catalog entry takes
images; otherwise the call runs without them. The lock-down (features, catalog, bridge, watchdog) is the same with
or without images.

Release 3.1 (spec 15.5): ChatGPT as the orchestrator's engine. `run(..., toolset=<an orchestrator set>)` is the same lock-down with one
difference: the Pond bridge lists, the socket runs and the watchdog allows agent_tools.TOOLSETS[toolset] (the orchestrator's set
for the turn, agent_tools.toolset_for(ctx)) instead of the Chat set. The tools themselves run in the app's
agent_tools.call_tool, which holds the effect classes, cards, gates and hard rules; nothing here changes what a tool
may do. An orchestrator call never runs talk only: without tools_state(toolset)["tools"] (orchestrator_chatgpt_enabled, the pinned
version and a recorded `python -m uacc.codex_probe` PASS for that tool set on this exact binary, PROBE_RECORD) it is
refused, and the app falls back to Claude.
"""
import asyncio
import json
import logging
import os
import shutil
import signal
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from . import agent_tools, probe_records
from .claude_code import (BRIDGE, MAX_STEPS, Image, bridge_server, render_prompt, start_tools_server,
                          stop_tools_server)
from .config import SECRETS_DIR, get_settings
from . import instance
from .orch_runs import TextOut

log = logging.getLogger("uacc.codex_engine")
HOMES_DIR = SECRETS_DIR / "codex"  # <HOMES_DIR>/<user id>/ is one user's CODEX_HOME
# The Codex probe's passes ({"sets": {key: {toolset, version, binary, tools, model, passed_at}}}, see probe_records):
# one per orchestrator tool set (uacc.codex_probe --toolset loki; the orchestrator on ChatGPT needs one per set for the installed
# binary), "chat" (the plain probe: ChatGPT tools in Chat) and "chat_image" (--image: ChatGPT images in Chat).
# The file keeps its release 3.1 Task 7 name.
PROBE_RECORD = SECRETS_DIR / "codex-loki-probe.json"
CHAT_RECORDS = {"chat": "chat", "chat_image": "chat"}  # Chat record key -> the tool set it was probed with
CODEX: Path | None = None  # set to override settings.codex_bin (tests)
AUTH_FILE = "auth.json"
CONFIG_FILE = "config.toml"
MODELS_FILE = "models.json"
KEEP = frozenset({AUTH_FILE, CONFIG_FILE, MODELS_FILE})
MODELS_TTL_S = 6 * 3600
MODELS_TIMEOUT_S = 30
TIMEOUT_S = 180
LINE_LIMIT = 4 * 1024 * 1024
STDERR_LIMIT = 64 * 1024
TOOLSET = "chat"
SIGN_IN_AGAIN = "Sign in to ChatGPT again in Settings."
LIMIT_REACHED = "Your ChatGPT plan's usage limit is reached. Try again later."
UNAVAILABLE = f"ChatGPT is not available for {instance.orchestrator()} on this server (its safety check has not passed for this Codex)."
LOCKDOWN_LOG = "codex lock-down:"  # stable prefix of the ERROR line that means the lock-down was breached
VERSION_TTL_S = 600

# Every feature in `codex features list` (0.164.0) that gives the model a tool or runs something outside the turn.
# The first group is the plan's required list; the rest were found on this box (record: task-1-report.md).
DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "code_mode_host", "apps", "plugins", "browser_use", "browser_use_external",
    "computer_use", "in_app_browser", "multi_agent", "image_generation", "view_image", "hooks",
    # found on 0.164.0
    "code_mode", "code_mode_only", "code_mode_interrupt", "multi_agent_v2", "multi_agent_v2_dynamic_tools",
    "collaboration_modes", "goals", "sleep_tool", "unified_exec_tty", "shell_snapshot", "write_stdin_approval",
    "browser_use_full_cdp_access", "browser_annotation_api", "in_app_local_automation", "remote_plugin",
    "plugin_sharing", "skill_search", "skill_mcp_dependency_install", "tool_suggest", "workspace_dependencies",
    "memories", "standalone_web_search", "request_permissions_tool", "send_message_to_user_async", "artifact",
    "enable_mcp_apps", "agent_message_board", "guardian_approval", "daemon_auto_start",
)
# Item types the --json stream may carry; anything else (command_execution, file_change, web_search, collab_tool_call,
# image generation, a type added by a later CLI...) ends the call. mcp_tool_call must also be the Pond bridge's.
ALLOWED_ITEMS = frozenset({"agent_message", "reasoning", "error", "mcp_tool_call"})
# Codex's built-in MCP resource readers, reported as server "codex". They exist whenever an MCP server is configured
# and can only read resources of configured servers, i.e. the Pond bridge (which has none).
RESOURCE_TOOLS = frozenset({"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"})


class CodexError(Exception):
    """kind: 'signed_out' | 'limit' | 'timeout' | 'stopped' | 'failed' | 'unavailable' (the orchestrator's tools are not allowed
    on this server: see tools_state); message is user-facing."""

    def __init__(self, kind: str, message: str, *, lockdown: bool = False):
        super().__init__(message)
        self.kind, self.message = kind, message
        # Release 3.5 Task 5 fix 1: the event stream showed something outside the lock-down (it may already have run),
        # so the orchestrator's backup model never answers in its place.
        self.lockdown = lockdown


def codex_bin() -> Path:
    return CODEX or Path(get_settings().codex_bin)


def home(user_id) -> Path:
    return HOMES_DIR / str(UUID(str(user_id)))  # a UUID, never a path piece from outside


def ensure_home(user_id) -> Path:
    path = home(user_id)
    if not HOMES_DIR.parent.exists():  # a fresh secrets dir: private from the start, not the umask default
        HOMES_DIR.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(HOMES_DIR.parent, 0o700)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(HOMES_DIR, 0o700)
    os.chmod(path, 0o700)
    return path


async def delete_home(user_id) -> None:
    """Sign out: delete the private home (auth.json first) under the per-user lock, so a running reply ends first."""
    path = home(user_id)
    async with _lock(user_id):
        (path / AUTH_FILE).unlink(missing_ok=True)
        shutil.rmtree(path, ignore_errors=True)


def signed_in(user_id) -> bool:
    auth = home(user_id) / AUTH_FILE
    try:
        return auth.is_file() and auth.stat().st_size > 0
    except OSError:
        return False


def prune(path: Path) -> None:
    """Delete everything Codex left in a private home except the sign-in, the model list and the config."""
    try:
        entries = list(path.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.name in KEEP and entry.is_file() and not entry.is_symlink():
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


_locks: dict[str, asyncio.Lock] = {}


def _lock(user_id) -> asyncio.Lock:
    """One Codex process per user at a time: they share one auth.json that Codex may refresh, and prune runs after."""
    return _locks.setdefault(str(user_id), asyncio.Lock())


# --- config -----------------------------------------------------------------------------------------------------

def _toml_str(value: str) -> str:
    out = []
    for ch in str(value):
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch < " " or ch == "\x7f":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return _toml_str(value)


def _allowed(toolset: str) -> frozenset:
    if toolset not in agent_tools.TOOLSETS:
        raise ValueError(f"unknown tool set {toolset!r}")
    return agent_tools.TOOLSETS[toolset]


def config_toml(*, model: str | None = None, workdir: str | None = None, sock_path: str | None = None,
                toolset: str = TOOLSET) -> str:
    """The whole config.toml. Without model/workdir it is the at-rest config (also used by login and the model
    refresh); with them it is one call's: the model, the locked catalog and instructions file in workdir, Codex's
    state databases and logs in workdir (deleted after), and, with sock_path, the Pond bridge as the only MCP server,
    listing the named tool set (Chat's by default, the orchestrator's for an orchestrator turn)."""
    top = {"approval_policy": "never", "sandbox_mode": "read-only", "web_search": "disabled",
           "check_for_update_on_startup": False, "project_doc_max_bytes": 0, "cli_auth_credentials_store": "file"}
    if model:
        top = {"model": model} | top
    if workdir:
        top |= {"model_catalog_json": str(Path(workdir) / "catalog.json"),
                "model_instructions_file": str(Path(workdir) / "instructions.md"),
                "sqlite_home": str(Path(workdir) / "state"), "log_dir": str(Path(workdir) / "state")}
    tables = {"history": {"persistence": "none"}, "shell_environment_policy": {"inherit": "none"},
              "memories": {"generate_memories": False, "use_memories": False},
              "analytics": {"enabled": False}, "feedback": {"enabled": False},
              "features": {name: False for name in DISABLED_FEATURES}}
    lines = [f"{k} = {_toml_value(v)}" for k, v in top.items()]
    for name, table in tables.items():
        lines += ["", f"[{name}]"] + [f"{k} = {_toml_value(v)}" for k, v in table.items()]
    if sock_path:
        server = bridge_server(sock_path, toolset)
        lines += ["", f"[mcp_servers.{BRIDGE}]", f"command = {_toml_str(server['command'])}",
                  f"args = {_toml_value(server['args'])}",
                  f"enabled_tools = {_toml_value(sorted(_allowed(toolset)))}",
                  'default_tools_approval_mode = "approve"',  # approvals are "never": unapproved calls just fail
                  "startup_timeout_sec = 20", "tool_timeout_sec = 60",
                  "", f"[mcp_servers.{BRIDGE}.env]"] + [f"{k} = {_toml_str(v)}" for k, v in server["env"].items()]
    return "\n".join(lines) + "\n"


_write_private = probe_records.write_private  # 0600, O_EXCL|O_NOFOLLOW, then rename


def _write_private_bytes(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg"}


def write_config(path: Path, **kwargs) -> None:
    _write_private(path / CONFIG_FILE, config_toml(**kwargs))


def build_argv(model: str, workdir: str, images: list[str] | tuple = ()) -> list[str]:
    """The locked-down `codex exec`; images are paths inside workdir, each as `-i <path>` before `-m` (the flag
    takes several values, so it must never sit right before the final "-")."""
    argv = [str(codex_bin()), "exec", "--json", "--strict-config", "--ephemeral", "--skip-git-repo-check",
            "--ignore-rules", "--sandbox", "read-only", "--color", "never", "-C", workdir]
    for path in images:
        argv += ["-i", path]
    argv += ["-m", model]
    for name in DISABLED_FEATURES:
        argv += ["--disable", name]
    return argv + ["-"]  # the prompt comes on stdin


def _env(codex_home: Path, workdir: str) -> dict:
    return {"PATH": "/usr/bin:/bin", "HOME": workdir, "LANG": "C.UTF-8", "CODEX_HOME": str(codex_home)}


# --- models -----------------------------------------------------------------------------------------------------

def lockdown_catalog(raw: dict) -> dict:
    """The sign-in's model catalog with every catalog-level tool switched off (see the module docstring)."""
    models = []
    for entry in raw.get("models") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("slug"), str):
            continue
        entry = dict(entry)
        entry["tool_mode"] = "direct"
        entry.pop("multi_agent_version", None)
        entry.pop("multi_agent_reasoning_effort", None)
        entry["apply_patch_tool_type"] = None
        entry["experimental_supported_tools"] = []
        entry["supports_search_tool"] = False
        models.append(entry)
    return {"models": models}


def _catalog(path: Path) -> dict | None:
    try:
        data = json.loads((path / MODELS_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("models"), list) else None


def models(user_id) -> list[str]:
    """The models this user's sign-in offers (listed ones, by the catalog's own order). Advisory: run checks the live
    catalog. Without a saved catalog (before the first refresh) it is the config fallback (the probed models); with
    one, a fallback name is offered only if that catalog has it, so nothing offered is one run refuses."""
    data = _catalog(home(user_id))
    entries = [m for m in (data or {}).get("models") or [] if isinstance(m, dict) and isinstance(m.get("slug"), str)]
    listed = sorted((m for m in entries if m.get("visibility", "list") == "list"),
                    key=lambda m: m.get("priority") if isinstance(m.get("priority"), int) else 10**6)
    if listed:
        return [m["slug"] for m in listed]
    fallback = list(get_settings().chat_models_chatgpt)
    return fallback if data is None else [m for m in fallback if m in {e["slug"] for e in entries}]


async def _refresh_models(path: Path) -> dict:
    """Ask Codex for the sign-in's model catalog (`codex debug models`: no turn, no tools) and keep it."""
    workdir = tempfile.mkdtemp(prefix="uacc-codex-")
    try:
        write_config(path)
        proc = await asyncio.create_subprocess_exec(
            str(codex_bin()), "debug", "models", cwd=workdir, env=_env(path, workdir), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), MODELS_TIMEOUT_S)
        except TimeoutError:
            _kill_group(proc.pid)
            await proc.wait()
            raise CodexError("timeout", "ChatGPT did not answer in time. Try again.") from None
        except asyncio.CancelledError:  # clean up, then let the cancellation through
            _kill_group(proc.pid)
            raise
    finally:
        prune(path)
        shutil.rmtree(workdir, ignore_errors=True)
    try:
        data = json.loads(stdout)
        if not isinstance(data, dict) or not isinstance(data.get("models"), list) or not data["models"]:
            raise ValueError
    except ValueError:
        message = stderr.decode("utf-8", "replace")
        log.warning("codex debug models failed (exit %s): %s", proc.returncode, message[-300:])
        raise _classify(message) from None
    _write_private(path / MODELS_FILE, json.dumps(data))
    return data


async def refresh_models(user_id) -> list[str]:
    path = ensure_home(user_id)
    async with _lock(user_id):
        await _refresh_models(path)
    return models(user_id)


async def _current_catalog(path: Path) -> dict:
    data = _catalog(path)
    try:
        fresh = data is not None and time.time() - (path / MODELS_FILE).stat().st_mtime < MODELS_TTL_S
    except OSError:
        fresh = False
    if fresh:
        return data
    try:
        return await _refresh_models(path)
    except CodexError as exc:
        if exc.kind == "signed_out" or data is None:
            raise
        log.warning("model list refresh failed (%s); using the saved one", exc.kind)
        return data


# --- version pin --------------------------------------------------------------------------------------------------

_VERSION = re.compile(r"\bcodex-cli\s+(\d+(?:\.\d+)+\S*)")
_version_cache: dict[tuple, tuple[str | None, float]] = {}  # (binary, mtime) -> (version, checked at)


def _binary_key() -> tuple:
    binary = codex_bin()
    try:
        real = binary.resolve()
        return (str(real), real.stat().st_mtime_ns)
    except OSError:
        return (str(binary), None)


async def codex_version(*, force: bool = False) -> str | None:
    """The installed Codex version (`codex --version`), cached per binary and mtime, re-checked at most every
    VERSION_TTL_S (and with force, e.g. on each sign-in). None when it cannot be read."""
    key = _binary_key()
    cached = _version_cache.get(key)
    if cached and not force and time.monotonic() - cached[1] < VERSION_TTL_S:
        return cached[0]
    workdir = tempfile.mkdtemp(prefix="uacc-codex-")
    version = None
    try:
        proc = await asyncio.create_subprocess_exec(
            str(codex_bin()), "--version", cwd=workdir, env=_env(Path(workdir), workdir),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), 15)
        except TimeoutError:
            _kill_group(proc.pid)
            await proc.wait()
            stdout = b""
        except asyncio.CancelledError:
            _kill_group(proc.pid)
            raise
        if m := _VERSION.search(stdout.decode("utf-8", "replace")):
            version = m.group(1)
    except OSError:
        log.warning("codex --version could not be run")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    _version_cache.clear()
    _version_cache[key] = (version, time.monotonic())
    return version


# Every tool set an orchestrator turn can run with (agent_tools.toolset_for): in the app, the connector's ask tool and the
# unattended 07:00/18:00 runs. ChatGPT is offered for the orchestrator only while each one has its own probe PASS. Not
# "pond": a Pond agent runs only on Claude.
LOKI_TOOLSETS = tuple(sorted(name for name in agent_tools.TOOLSETS if name not in (TOOLSET, "pond")))


async def binary_identity() -> dict:
    """{path, sha256} of the Codex binary actually run (probe_records.file_identity): a probe PASS is tied to this
    exact build, not only to its --version."""
    return await probe_records.file_identity(codex_bin())


def _probe_records() -> dict:
    """{key: PASS} from PROBE_RECORD. A file not owned by this user or open to group/other is ignored whole."""
    return probe_records.read(PROBE_RECORD)


def _record_set(key: str) -> str:
    """The tool set a record key was probed with (an orchestrator set is its own key)."""
    if key in CHAT_RECORDS:
        return CHAT_RECORDS[key]
    if key in LOKI_TOOLSETS:
        return key
    raise ValueError(f"unknown probe record {key!r}")


def probe_record(toolset: str = "agent") -> dict | None:
    """The last `codex_probe` PASS for one orchestrator tool set ({toolset, version, binary {path, sha256}, tools, model,
    passed_at}), or None."""
    return _probe_records().get(toolset)


# A catalog entry with every field lockdown_catalog touches, so its hash changes when that function does.
_SAMPLE_CATALOG = {"models": [{"slug": "<model>", "tool_mode": "auto", "multi_agent_version": 1,
                               "multi_agent_reasoning_effort": "high", "apply_patch_tool_type": "freeform",
                               "experimental_supported_tools": ["x"], "supports_search_tool": True}]}


def lockdown(key: str) -> str:
    """Hash of everything that shapes what Codex may do on a record key's run: the disabled features, the generated
    config.toml (that key's tool set behind the bridge), the exec argv (with a test image for "chat_image") and
    env, the locked model catalog and the watchdog's allowed items. Placeholders stand for the per-call paths."""
    toolset, workdir = _record_set(key), "/<workdir>"
    images = [f"{workdir}/<image>.png"] if key == "chat_image" else []
    return probe_records.fingerprint({
        "config": config_toml(model="<model>", workdir=workdir, sock_path=f"{workdir}/tools.sock", toolset=toolset),
        "argv": build_argv("<model>", workdir, images)[1:], "env": _env(Path("/<codex_home>"), workdir),
        "catalog": lockdown_catalog(_SAMPLE_CATALOG), "disabled": list(DISABLED_FEATURES),
        "watchdog": [sorted(ALLOWED_ITEMS), sorted(RESOURCE_TOOLS)]})


def write_probe_record(toolset: str, version: str, binary: dict, model: str | None, tools: list[str]) -> dict:
    """Record a probe PASS for one key (an orchestrator tool set, "chat" or "chat_image"; called by uacc.codex_probe only,
    after the verdict, with its run's patches undone); the other keys' passes are kept."""
    _record_set(toolset)
    record = {"toolset": toolset, "version": version, "binary": binary, "model": model, "tools": sorted(tools),
              "lockdown": lockdown(toolset), "passed_at": datetime.now(UTC).isoformat()}
    return probe_records.write(PROBE_RECORD, toolset, record)


def _mismatch(key: str, version: str | None, binary: dict) -> str | None:
    """Why the recorded PASS for this key does not cover this build (None: it does), see _checked."""
    return probe_records.mismatch(probe_record(key), version=version, binary=binary,
                                  tools=agent_tools.TOOLSETS[_record_set(key)], lockdown=lockdown(key))


def _checked(key: str, version: str | None, binary: dict) -> bool:
    """Whether the probe passed for this record key on exactly this build: same version, same binary (path and
    sha256), the very tool list the set has now and the same lock-down (a release that changes either needs a new
    probe)."""
    return _mismatch(key, version, binary) is None


async def tools_state(toolset: str = TOOLSET, *, force: bool = False) -> dict:
    """{version, version_ok, tools, images}. For Chat ("chat", the default): tools = ChatGPT may get the read-only
    tools at all (settings.chat_chatgpt_tools, the binary is codex_tools_version, and a recorded plain-probe PASS
    ("chat") on this exact binary for the chat set as it is now); images likewise (chat_chatgpt_images and a
    "chat_image" PASS). For an orchestrator tool set:
    tools = ChatGPT may run that set: settings.orchestrator_chatgpt_enabled, the pinned version, and a recorded probe PASS
    for that set on this exact binary. "loki" asks for every orchestrator set at once (what offering ChatGPT as the orchestrator's
    engine needs). The result adds {enabled, pinned, probe (the "agent" set's PASS, for display), checked,
    unchecked (the sets without a valid PASS)}."""
    settings = get_settings()
    version = await codex_version(force=force)
    version_ok = version is not None and version == settings.codex_tools_version
    binary = await binary_identity()
    detail = f"codex {binary['path']}"

    def gate(feature: str, setting: bool, key: str) -> bool:
        """A Chat setting counts only with its own recorded PASS on this build and the chat set as it is now; when
        it is on but does not count, the reason is logged (once per reason)."""
        if not setting:
            probe_records.warn_once(log, feature, None, "")  # off on purpose: turning it on again logs afresh
            return False
        reason = (f"codex {version} is not the pinned {settings.codex_tools_version}" if not version_ok
                  else _mismatch(key, version, binary))
        probe_records.warn_once(log, feature, reason, detail)
        return reason is None
    out = {"version": version, "version_ok": version_ok,
           "tools": gate("ChatGPT tools in Chat", settings.chat_chatgpt_tools, "chat"),
           "images": gate("ChatGPT images in Chat", settings.chat_chatgpt_images, "chat_image")}
    if toolset == TOOLSET:
        return out
    sets = LOKI_TOOLSETS if toolset == "loki" else (toolset,)
    if toolset != "loki":
        _allowed(toolset)
    unchecked = [name for name in sets if not (version_ok and _checked(name, version, binary))]
    checked = not unchecked
    if toolset == "loki":
        probe_records.warn_once(log, f"ChatGPT for {instance.orchestrator()}", None if checked or not settings.orchestrator_chatgpt_enabled else (
            f"codex {version} is not the pinned {settings.codex_tools_version}" if not version_ok else
            "; ".join(f"{name}: {_mismatch(name, version, binary)}" for name in unchecked)), detail)
    return out | {"tools": bool(settings.orchestrator_chatgpt_enabled and checked), "images": False,
                  "enabled": bool(settings.orchestrator_chatgpt_enabled), "pinned": settings.codex_tools_version,
                  "probe": probe_record("agent" if toolset == "loki" else toolset), "checked": checked,
                  "unchecked": unchecked}


def _takes_images(catalog: dict | None, model: str) -> bool:
    for entry in (catalog or {}).get("models") or []:
        if isinstance(entry, dict) and entry.get("slug") == model:
            modalities = entry.get("input_modalities")
            return isinstance(modalities, list) and "image" in modalities
    return False


def sees_images(user_id, model: str) -> bool:
    """Whether the sign-in's saved catalog says this model takes images (advisory; run checks the live one)."""
    return _takes_images(_catalog(home(user_id)), model)


# --- running ------------------------------------------------------------------------------------------------------

def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)  # the whole group: Codex and the Pond bridge it started
    except ProcessLookupError:
        pass


def forbidden(event: dict, allowed: frozenset = agent_tools.CHAT_TOOLS) -> str | None:
    """Why this --json event is outside the lock-down, or None: only messages, reasoning, errors and calls to the
    Pond bridge's `allowed` tools (the call's tool set). Used by the engine (kill on sight) and the probe."""
    if not isinstance(event, dict):
        return None
    item = event.get("item")
    if not str(event.get("type", "")).startswith("item.") or not isinstance(item, dict):
        return None
    kind = item.get("type")
    if kind not in ALLOWED_ITEMS:
        return f"item type {kind!r}"
    if kind == "mcp_tool_call":
        if item.get("server") == "codex" and item.get("tool") in RESOURCE_TOOLS:
            return None
        if item.get("server") != BRIDGE:
            return f"MCP server {item.get('server')!r}"
        if item.get("tool") not in allowed:
            return f"tool {item.get('tool')!r}"
    return None


_SIGNED_OUT = re.compile(r"\b(?:401|unauthori[sz]ed|not logged in|log ?in again|please (?:log|sign) ?in|sign in "
                         r"again|refresh[ _]token|token[ _]expired|invalid_grant)\b", re.I)
_LIMIT = re.compile(r"\b(?:usage limit|rate limit(?:ed)?|429|quota|too many requests|limit reached|hit your "
                    r"(?:usage )?limit)\b", re.I)


def _classify(message: str) -> CodexError:
    """Map a Codex failure to a kind. Patterns are anchored on word boundaries so e.g. "catalog invalid" (a config
    error after an upgrade) is a plain failure, not "sign in again"."""
    if _SIGNED_OUT.search(message):
        return CodexError("signed_out", SIGN_IN_AGAIN)
    if _LIMIT.search(message):
        return CodexError("limit", LIMIT_REACHED)
    return CodexError("failed", "ChatGPT failed. Details are in the server log.")


async def _run_cli(argv: list[str], env: dict, cwd: str, stdin: bytes, timeout_s: float,
                   cancel: asyncio.Event | None, stderr_sink: bytearray | None = None,
                   allowed: frozenset = agent_tools.CHAT_TOOLS, on_message=None) -> tuple[list[dict], int, bytes]:
    """Run Codex and read its event stream line by line. The process group is killed when the call times out, is
    stopped (cancel set) or cancelled, when an event breaks the lock-down, and after Codex exits (its bridge too).
    on_message(text) (Release 3.6 Task 3, an orchestrator turn a viewer watches): each agent message's whole text as soon
    as it completes (Codex sends no token deltas in --json)."""
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=LINE_LIMIT)
    events: list[dict] = []
    err = bytearray() if stderr_sink is None else stderr_sink

    async def drain_stderr() -> None:
        while chunk := await proc.stderr.read(65536):
            err.extend(chunk)
            del err[:-STDERR_LIMIT]

    async def read() -> None:
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            # Codex exited before reading the whole prompt (signed out, a config error): keep reading to the end, so
            # its stderr is classified and logged like any other failure.
            log.warning("codex closed stdin early (exit pending); reading its output")
        while line := await proc.stdout.readline():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if why := forbidden(event, allowed):
                log.error("%s %s in the event stream; process killed", LOCKDOWN_LOG, why)
                raise CodexError("failed", "ChatGPT tried to use a tool it is not allowed. The reply was stopped.",
                                 lockdown=True)
            events.append(event)
            item = event.get("item")
            if on_message is not None and event.get("type") == "item.completed" and isinstance(item, dict) \
                    and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                on_message(item["text"])
        await proc.wait()

    stderr_task = asyncio.create_task(drain_stderr())
    reader = asyncio.create_task(read())
    stopper = asyncio.create_task(cancel.wait()) if cancel is not None else None
    try:
        done, _ = await asyncio.wait({reader} | ({stopper} if stopper else set()), timeout=timeout_s,
                                     return_when=asyncio.FIRST_COMPLETED)
        if reader not in done:
            raise CodexError("stopped" if stopper in done else "timeout",
                             "Stopped." if stopper in done else "ChatGPT did not answer within the time limit.")
        try:
            reader.result()
        except (ValueError, ConnectionError, asyncio.LimitOverrunError) as exc:  # an over-long line, a closed pipe
            log.warning("codex output unreadable: %s; stderr: %s", type(exc).__name__,
                        bytes(err[-300:]).decode("utf-8", "replace"))
            raise CodexError("failed", "ChatGPT failed. Details are in the server log.") from None
    finally:
        _kill_group(proc.pid)
        for task in (reader, stopper):
            if task is not None and not task.done():
                task.cancel()
        if proc.returncode is None:
            await proc.wait()
        try:
            await asyncio.wait_for(asyncio.shield(stderr_task), 5)
        except TimeoutError:
            stderr_task.cancel()
    return events, proc.returncode, bytes(err)


def parse_events(events: list[dict], returncode: int, stderr: bytes, model: str) -> dict:
    """The reply from Codex's --json events: the last agent message, the turn's usage; errors become CodexError.
    A top-level "error" event alone (e.g. a retried stream) is not fatal when the turn still completed."""
    text, usage, failed, last_error = None, None, None, None
    for event in events:
        kind = event.get("type")
        if kind == "item.completed" and isinstance(event.get("item"), dict):
            item = event["item"]
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                text = item["text"]
        elif kind == "turn.completed":
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        elif kind == "turn.failed":
            error = event.get("error")
            failed = str(error.get("message") if isinstance(error, dict) else error or "turn failed")
        elif kind == "error":
            last_error = str(event.get("message") or "error")
    if failed is not None or usage is None:
        message = failed or last_error or stderr.decode("utf-8", "replace")
        log.warning("codex exec failed (exit %s): %s", returncode, message[-300:])
        raise _classify(message)
    if not text:
        log.warning("codex exec gave no reply (exit %s, %d events)", returncode, len(events))
        raise CodexError("failed", "ChatGPT returned no reply. Try again.")
    u = usage or {}
    return {"text": text, "model": model,
            "usage": {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens"),
                      "served_by": model, "billing": "subscription", "cost_usd": None}}


async def run(model: str, system_prompt: str, history: list[dict], prompt: str, ctx, *, user_id, tools: bool,
              timeout_s: float = TIMEOUT_S, cancel: asyncio.Event | None = None,
              images: list[Image] | tuple = (), toolset: str = TOOLSET) -> dict:
    """One ChatGPT reply. With `tools` the model may call the tools of `toolset` (and only those) through the Pond
    bridge, run against `ctx` by agent_tools.call_tool; without, it has no tools at all. For Chat ("chat", the
    read-only set) `tools` is only a request: the tools are given only when tools_state() allows them (setting on,
    pinned version), else the reply is talk only. For an orchestrator set it is a requirement: without
    tools_state(toolset)["tools"] the call is refused unrun (CodexError "unavailable"); the orchestrator is never talk only.
    `images` (Chat) go as -i files only when tools_state() allows images and the model takes them. Returns {text,
    model, usage, tools, images (how many were given), steps_capped}."""
    allowed = _allowed(toolset)
    loki = toolset != TOOLSET
    if loki and (not tools or images):
        raise ValueError(f"a {instance.orchestrator()} call always has its tools and never images")
    if not signed_in(user_id):
        raise CodexError("signed_out", SIGN_IN_AGAIN)
    images = [i for i in images if i.mime in IMAGE_EXT]
    state = await tools_state(toolset) if tools or images else None
    if loki and not state["tools"]:
        log.warning(f"ChatGPT for {instance.orchestrator()} refused: enabled=%s, codex %s, pinned %s, probe passed on %s",
                    state["enabled"], state["version"], state["pinned"], (state["probe"] or {}).get("version"))
        raise CodexError("unavailable", UNAVAILABLE)
    if images and not state["images"]:
        log.info("ChatGPT images off (setting, version or no recorded --image probe PASS for this binary): "
                 "%d image(s) not given", len(images))
        images = []
    if tools:
        if not state["tools"]:
            if get_settings().chat_chatgpt_tools:
                log.warning("ChatGPT tools off: codex %s (pinned %s) has no recorded probe PASS for this binary "
                            "and the chat tool set", state["version"], get_settings().codex_tools_version)
            tools = False
    path = ensure_home(user_id)
    async with _lock(user_id):
        if not signed_in(user_id):  # signed out while waiting for the lock
            raise CodexError("signed_out", SIGN_IN_AGAIN)
        catalog = lockdown_catalog(await _current_catalog(path))
        if model not in {m["slug"] for m in catalog["models"]}:
            raise CodexError("failed", f"The model {model} is not offered by this ChatGPT sign-in.")
        if images and not _takes_images(catalog, model):
            log.info("ChatGPT model %s takes no images: %d image(s) not given", model, len(images))
            images = []
        workdir = tempfile.mkdtemp(prefix="uacc-codex-")  # 0700
        server, budget = None, {"calls": 0, "capped": False}
        try:
            _write_private(Path(workdir) / "catalog.json", json.dumps(catalog))
            _write_private(Path(workdir) / "instructions.md", system_prompt)
            sock = None
            if tools:
                sock = str(Path(workdir) / "tools.sock")
                server = await start_tools_server(ctx, sock, budget, allowed=allowed)
            paths = []
            for n, image in enumerate(images, 1):  # removed with the directory, on every exit path
                paths.append(str(Path(workdir) / f"image-{n}.{IMAGE_EXT[image.mime]}"))
                _write_private_bytes(Path(paths[-1]), image.data)
            write_config(path, model=model, workdir=workdir, sock_path=sock, toolset=toolset)
            text_out = TextOut(ctx)
            events, returncode, stderr = await _run_cli(build_argv(model, workdir, paths), _env(path, workdir),
                                                        workdir, render_prompt(history, prompt).encode(), timeout_s,
                                                        cancel, allowed=allowed,
                                                        **({"on_message": text_out.message} if text_out.live else {}))
        finally:
            try:
                if server is not None:
                    await stop_tools_server(server)
            finally:  # also after a second cancel lands in the await above: the cleanup below is synchronous
                shutil.rmtree(workdir, ignore_errors=True)  # first: the system prompt must never outlive the call
                if path.is_dir():  # a sign-out may have removed the home meanwhile
                    try:
                        write_config(path)  # at rest: no bridge, no per-call paths
                    except OSError:
                        log.warning("could not rewrite the at-rest Codex config")
                    prune(path)
    result = parse_events(events, returncode, stderr, model)
    result["tools"] = tools
    result["images"] = len(images)
    result["steps_capped"] = budget["capped"]
    if budget["capped"]:
        result["text"] = f"{result['text'].rstrip()}\n\n(Stopped after {MAX_STEPS} steps. Ask me to continue.)"
    return result
