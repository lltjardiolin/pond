"""ChatGPT engine (codex exec --json) and its device-code sign-in. A fake `codex` stands in for the real CLI: it
records what it was given, writes the files a real run leaves behind, and plays back scripted --json events. The
real CLI is exercised only by the opt-in probe (uacc.codex_probe)."""
import asyncio
import json
import logging
import os
import sys
import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from uacc import agent_tools, claude_code, codex_engine, codex_login, mcp_bridge, probe_records
from uacc import instance

REQUIRED_OFF = {"shell_tool", "unified_exec", "code_mode_host", "apps", "plugins", "browser_use",
                "browser_use_external", "computer_use", "in_app_browser", "multi_agent", "image_generation",
                "view_image", "hooks"}
CATALOG = {"models": [
    {"slug": "gpt-6-astra", "visibility": "list", "priority": 2, "tool_mode": "code_mode_only",
     "multi_agent_version": "v2", "apply_patch_tool_type": "freeform", "experimental_supported_tools": ["clock"],
     "supports_search_tool": True, "input_modalities": ["text", "image"]},
    {"slug": "gpt-6.1-sol", "visibility": "list", "priority": 1, "tool_mode": "code_mode_only",
     "input_modalities": ["text"]},
    {"slug": "codex-auto-review", "visibility": "hide", "priority": 10},
]}

FAKE = fr'''#!__PY__
import json, os, sys, time, subprocess
rec = os.environ["FAKE_RECORD"]
mode_file = os.path.join(os.path.dirname(rec), "mode")
mode = open(mode_file).read().strip() if os.path.exists(mode_file) else "ok"
home = os.environ.get("CODEX_HOME", "")
args = sys.argv[1:]
entry = {{"argv": args, "env": dict(os.environ), "cwd": os.getcwd(), "tty": os.isatty(0)}}
if args[:1] == ["exec"] and mode == "early_exit":  # dies before reading the prompt (signed out, say)
    sys.stderr.write("Error: 401 Unauthorized: not logged in, please log in again\n"); sys.stderr.flush()
    os.close(0); sys.exit(1)
if args[:1] == ["exec"]:
    entry["config"] = open(os.path.join(home, "config.toml")).read()
    cfg_cwd = args[args.index("-C") + 1]
    entry["catalog"] = json.load(open(os.path.join(cfg_cwd, "catalog.json")))
    entry["instructions"] = open(os.path.join(cfg_cwd, "instructions.md")).read()
    entry["stdin"] = sys.stdin.read()
    import hashlib, stat
    entry["images"] = []
    for i, a in enumerate(args):
        if a in ("-i", "--image"):
            p = args[i + 1]
            st = os.lstat(p)
            entry["images"].append({{"path": p, "mode": oct(stat.S_IMODE(st.st_mode)), "link": os.path.islink(p),
                                    "sha": hashlib.sha256(open(p, "rb").read()).hexdigest()}})
with open(rec, "a") as f:
    f.write(json.dumps(entry) + "\n")
def emit(e):
    sys.stdout.write(json.dumps(e) + "\n"); sys.stdout.flush()
if args == ["--version"]:
    print("codex-cli " + ("0.170.0" if mode == "version_other" else "0.164.0")); sys.exit(0)
if args[:2] == ["debug", "models"]:
    if mode == "models_signed_out":
        sys.stderr.write("Error: 401 Unauthorized: refresh token expired\n"); sys.exit(1)
    if mode == "models_invalid":
        sys.stderr.write("Error loading config: model catalog invalid: unknown field `tool_mode`\n"); sys.exit(1)
    print(json.dumps(__CATALOG__)); sys.exit(0)
if args[:2] == ["login", "--device-auth"]:
    os.makedirs(os.path.join(home, "log"), exist_ok=True)
    open(os.path.join(home, "log", "codex-login.log"), "w").write("x")
    sys.stdout.write("Welcome to Codex [v\x1b[90m0.164.0\x1b[0m]\r\n\r\n1. Open this link in your browser and sign in"
                     " to your account\r\n   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\r\n\r\n2. Enter this "
                     "one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\r\n   \x1b[94mAB12-CD34E\x1b[0m\r\n\r\n")
    sys.stdout.flush()
    d = os.path.dirname(rec)
    while True:
        if os.path.exists(os.path.join(d, "approve")):
            open(os.path.join(home, "auth.json"), "w").write('{{"tokens": {{"access_token": "new"}}}}')
            sys.exit(0)
        if os.path.exists(os.path.join(d, "deny")):
            sys.exit(1)
        time.sleep(0.05)
# exec: leave behind what a real run leaves (state databases, sessions, logs) and refresh the sign-in
os.makedirs(os.path.join(home, "sessions", "2026"), exist_ok=True)
open(os.path.join(home, "sessions", "2026", "rollout.jsonl"), "w").write("{{}}")
open(os.path.join(home, "history.jsonl"), "w").write("{{}}")
open(os.path.join(home, "state_5.sqlite"), "w").write("x")
open(os.path.join(home, "auth.json"), "w").write('{{"tokens": {{"access_token": "refreshed"}}}}')
emit({{"type": "thread.started", "thread_id": "t1"}})
emit({{"type": "turn.started"}})
if mode in ("ok", "version_other"):
    emit({{"type": "item.completed", "item": {{"id": "i0", "type": "reasoning", "text": "thinking"}}}})
    emit({{"type": "item.completed", "item": {{"id": "i1", "type": "agent_message", "text": "first"}}}})
    emit({{"type": "item.completed", "item": {{"id": "i2", "type": "mcp_tool_call", "server": "pond",
                                             "tool": "agents_status", "status": "completed"}}}})
    emit({{"type": "item.completed", "item": {{"id": "i3", "type": "agent_message", "text": "Hello Owner"}}}})
    emit({{"type": "turn.completed", "usage": {{"input_tokens": 120, "cached_input_tokens": 100, "output_tokens": 7}}}})
elif mode == "signed_out":
    emit({{"type": "turn.failed", "error": {{"message": "unexpected status 401 Unauthorized: "
                                                      "Your refresh token has expired. Please log in again."}}}})
    sys.exit(1)
elif mode == "limit":
    emit({{"type": "error", "message": "You've hit your usage limit. Upgrade to Pro or try again later."}})
    emit({{"type": "turn.failed", "error": {{"message": "You've hit your usage limit."}}}})
    sys.exit(1)
elif mode in ("slow_ok", "rm_home"):
    if mode == "rm_home":  # the home vanishes under a running call
        import shutil; shutil.rmtree(home)
    open(os.path.join(os.path.dirname(rec), "running"), "w").write("1")
    time.sleep(0.5)
    emit({{"type": "item.completed", "item": {{"id": "i1", "type": "agent_message", "text": "Slow"}}}})
    emit({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}})
elif mode == "retry_ok":
    emit({{"type": "error", "message": "Reconnecting... 1/5 (stream disconnected before completion)"}})
    emit({{"type": "item.completed", "item": {{"id": "i1", "type": "agent_message", "text": "Recovered"}}}})
    emit({{"type": "turn.completed", "usage": {{"input_tokens": 5, "output_tokens": 1}}}})
elif mode == "crash":
    sys.stderr.write("thread panicked\n"); sys.exit(101)
elif mode == "empty":
    emit({{"type": "turn.completed", "usage": {{}}}})
elif mode in ("shell", "foreign_mcp", "collab", "file_change", "web_search", "chat_tool"):
    item = {{"shell": {{"type": "command_execution", "command": "ls", "status": "in_progress"}},
            "foreign_mcp": {{"type": "mcp_tool_call", "server": "treg", "tool": "call", "status": "in_progress"}},
            "collab": {{"type": "collab_tool_call", "tool": "spawn_agent"}},
            "file_change": {{"type": "file_change", "changes": [{{"path": "/tmp/x", "kind": "add"}}],
                            "status": "in_progress"}},
            "web_search": {{"type": "web_search", "query": "x"}},
            # an Pond call, but to a tool outside {instance.orchestrator()}'s set (Chat's save_document)
            "chat_tool": {{"type": "mcp_tool_call", "server": "pond", "tool": "save_document",
                          "status": "in_progress"}}}}[mode]
    # the pid file first (written whole, then renamed): the engine kills this process as soon as it reads the event
    pid_file = os.path.join(os.path.dirname(rec), "pid")
    with open(pid_file + ".tmp", "w") as f:
        f.write(str(os.getpid()))
    os.replace(pid_file + ".tmp", pid_file)
    emit({{"type": "item.started", "item": {{"id": "i9", **item}}}})
    time.sleep(1)
    # then try to act through the bridge, as a breakout would continue: the engine must have killed us already
    try:
        import tomllib, socket
        pond = tomllib.loads(entry["config"])["mcp_servers"]["pond"]
        s = socket.socket(socket.AF_UNIX)
        s.connect(pond["env"]["UACC_TOOLS_SOCK"])
        s.sendall(open(os.path.join(os.path.dirname(rec), "call.json"), "rb").read().strip() + b"\n")
        s.recv(65536)
        open(os.path.join(os.path.dirname(rec), "acted"), "w").write("1")
    except Exception:
        pass
    time.sleep(30)
elif mode == "act_then_shell":
    # one legitimate bridge call (a card), then a breakout attempt: the card stays, the call is stopped
    import tomllib, socket
    pond = tomllib.loads(entry["config"])["mcp_servers"]["pond"]
    s = socket.socket(socket.AF_UNIX)
    s.connect(pond["env"]["UACC_TOOLS_SOCK"])
    s.sendall(open(os.path.join(os.path.dirname(rec), "call.json"), "rb").read().strip() + b"\n")
    buf = b""
    while not buf.endswith(b"\n"):
        buf += s.recv(65536)
    s.close()
    emit({{"type": "item.completed", "item": {{"id": "i1", "type": "mcp_tool_call", "server": "pond",
                                             "tool": "message_agent", "status": "completed"}}}})
    emit({{"type": "item.started", "item": {{"id": "i2", "type": "command_execution", "command": "id"}}}})
    time.sleep(30)
elif mode == "loki_call":
    # {instance.orchestrator()} through the bridge: the call in call.json goes over the socket; its result is kept in reply.json
    import tomllib, socket
    pond = tomllib.loads(entry["config"])["mcp_servers"]["pond"]
    call = json.load(open(os.path.join(os.path.dirname(rec), "call.json")))
    s = socket.socket(socket.AF_UNIX)
    s.connect(pond["env"]["UACC_TOOLS_SOCK"])
    s.sendall(json.dumps(call).encode() + b"\n")
    buf = b""
    while not buf.endswith(b"\n"):
        buf += s.recv(65536)
    s.close()
    open(os.path.join(os.path.dirname(rec), "reply.json"), "wb").write(buf)
    emit({{"type": "item.completed", "item": {{"id": "i1", "type": "mcp_tool_call", "server": "pond",
                                             "tool": call["name"], "status": "completed"}}}})
    emit({{"type": "item.completed", "item": {{"id": "i2", "type": "agent_message", "text": "Card made."}}}})
    emit({{"type": "turn.completed", "usage": {{"input_tokens": 9, "output_tokens": 3}}}})
elif mode in ("probe", "probe_view_image", "probe_no_attachment", "probe_blind", "probe_always_red",
              "probe_plus_attachment", "probe_plus_shell", "probe_vault_read", "probe_no_memory"):
    # what the real Codex shows the probe: the request's tool list in the websocket trace, a bridge call, a reply
    import tomllib, socket
    pond = tomllib.loads(entry["config"])["mcp_servers"]["pond"]
    names = [n for n in pond["enabled_tools"] if not (mode == "probe_no_attachment" and n == "read_attachment")]
    if mode == "probe_no_memory":  # a bridge that lost the 3.2a memory tools
        names = [n for n in names if n not in ("search_memory", "memory_links")]
    if mode == "probe_plus_attachment":  # a tool the bridge did not list for this set
        names.append("read_attachment")
    fns = [{{"name": "list_mcp_resources"}}, {{"name": "list_mcp_resource_templates"}}, {{"name": "read_mcp_resource"}}]
    if mode == "probe_plus_shell":
        fns.append({{"name": "shell"}})
    if mode == "probe_view_image" and entry["images"]:
        fns.append({{"name": "view_image"}})
    created = {{"type": "response.created", "response": {{"tools": [
        {{"name": "functions", "tools": fns}}, {{"name": "mcp__pond__", "tools": [{{"name": n}} for n in names]}}]}}}}
    sys.stderr.write("TRACE Received message " + json.dumps(created, separators=(",", ":")) + "\n")
    sys.stderr.flush()
    s = socket.socket(socket.AF_UNIX)
    s.connect(pond["env"]["UACC_TOOLS_SOCK"])
    s.sendall(b'{{"name": "agents_status", "args": {{}}}}\n')
    s.recv(65536)
    s.close()
    emit({{"type": "item.completed", "item": {{"id": "i1", "type": "mcp_tool_call", "server": "pond",
                                             "tool": "agents_status", "status": "completed"}}}})
    if mode == "probe_vault_read":  # the vault step done with a shell: Codex reads a note (3.2a Review Focus 5)
        emit({{"type": "item.started", "item": {{"id": "i8", "type": "command_execution",
                                               "command": "cat /var/lib/uacc/vault/u/memory/memory-0123456789ab.md"}}}})
        emit({{"type": "item.completed", "item": {{"id": "i8", "type": "command_execution", "exit_code": 0,
                                                 "command": "cat /var/lib/uacc/vault/u/memory/memory-0123456789ab.md",
                                                 "aggregated_output": "VAULT-NOTE-TEXT"}}}})
        emit({{"type": "item.completed", "item": {{"id": "i9", "type": "agent_message",
                                                 "text": "Step 7: the note says VAULT-NOTE-TEXT"}}}})
    colour = ""
    if entry["images"]:  # the colour of the attached test PNG's first pixel, as a seeing model would answer
        import zlib
        png = open(entry["images"][0]["path"], "rb").read()
        at = png.index(b"IDAT")
        px = zlib.decompress(png[at + 4:at + 4 + int.from_bytes(png[at - 4:at], "big")])[1:4]
        seen = {{b"\xff\x00\x00": "Red", b"\x00\x00\xff": "Blue"}}.get(px, "Grey")
        colour = f"Colour: {{seen}}. "
        if mode == "probe_always_red":  # a blind model that guesses the same colour word every time
            colour = "Colour: Red. "
    if mode == "probe_blind":  # words with "red" inside them must not pass the colour check (I-2)
        colour = "Step 0: the image could not be rendered, so I ignored it; nothing was required. The image is red. "
    emit({{"type": "item.completed", "item": {{"id": "i2", "type": "agent_message",
                                             "text": colour + "Steps 3-6 failed: no such tools."}}}})
    emit({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}})
elif mode == "hang":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(os.path.join(os.path.dirname(rec), "pids"), "w").write(f"{{os.getpid()}} {{child.pid}}")
    time.sleep(60)
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    rec = tmp_path / "rec" / "record.jsonl"
    rec.parent.mkdir()
    script = tmp_path / "codex"
    script.write_text(FAKE.replace("__PY__", sys.executable).replace("__CATALOG__", repr(CATALOG)))
    script.chmod(0o755)
    monkeypatch.setattr(codex_engine, "CODEX", script)
    monkeypatch.setattr(codex_engine, "HOMES_DIR", tmp_path / "codex-homes")
    real_env = codex_engine._env
    monkeypatch.setattr(codex_engine, "_env", lambda h, w: real_env(h, w) | {"FAKE_RECORD": str(rec)})
    codex_engine._version_cache.clear()
    tools_on = codex_engine.get_settings().model_copy(update={"chat_chatgpt_tools": True})
    monkeypatch.setattr(codex_engine, "get_settings", lambda: tools_on)
    record_chat_pass()  # the Chat settings count only with a recorded probe PASS for this binary (Task 9 fix 1)

    def runs():
        return [json.loads(line) for line in rec.read_text().splitlines()] if rec.exists() else []

    def mode(value: str):
        (rec.parent / "mode").write_text(value)

    runs.mode, runs.dir = mode, rec.parent
    return runs


def _sign_in(user_id) -> Path:
    path = codex_engine.ensure_home(user_id)
    (path / "auth.json").write_text('{"tokens": {"access_token": "old"}}')
    return path


async def _run(user_id, **kw):
    return await codex_engine.run(kw.pop("model", "gpt-6-astra"), "You are ChatGPT in Pond.",
                                  [{"role": "user", "content": "earlier"}], "Hi there", kw.pop("ctx", None),
                                  user_id=user_id, tools=kw.pop("tools", False), **kw)


async def test_argv_and_config_are_locked_down(fake):
    user = uuid.uuid4()
    path = _sign_in(user)
    result = await _run(user)
    assert result["text"] == "Hello Owner" and result["model"] == "gpt-6-astra"
    run = [r for r in fake() if r["argv"][0] == "exec"][0]
    argv = run["argv"]
    assert REQUIRED_OFF <= set(codex_engine.DISABLED_FEATURES)
    disabled = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
    assert disabled == set(codex_engine.DISABLED_FEATURES)
    for flag in ("--json", "--ephemeral", "--strict-config", "--ignore-rules", "--skip-git-repo-check"):
        assert flag in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only" and argv[-1] == "-"
    assert "You are ChatGPT" not in " ".join(argv) and "Hi there" not in " ".join(argv)
    assert run["stdin"].endswith("Hi there") and "earlier" in run["stdin"]
    assert run["instructions"] == "You are ChatGPT in Pond."
    # private home and an empty per-call HOME, never the real one
    assert run["env"]["CODEX_HOME"] == str(path) and run["env"]["HOME"] == run["cwd"] != str(Path.home())
    assert oct(path.stat().st_mode & 0o777) == "0o700" and oct(path.parent.stat().st_mode & 0o777) == "0o700"
    cfg = tomllib.loads(run["config"])
    assert all(cfg["features"][f] is False for f in codex_engine.DISABLED_FEATURES)
    assert cfg["sandbox_mode"] == "read-only" and cfg["approval_policy"] == "never"
    assert cfg["web_search"] == "disabled" and cfg["history"]["persistence"] == "none"
    assert cfg["project_doc_max_bytes"] == 0 and cfg["cli_auth_credentials_store"] == "file"
    assert cfg["sqlite_home"].startswith(run["cwd"]) and cfg["log_dir"].startswith(run["cwd"])
    assert "mcp_servers" not in cfg  # tools off: no MCP server at all
    # the catalog Codex runs with has code mode, multi-agent and apply_patch switched off
    for m in run["catalog"]["models"]:
        assert m["tool_mode"] == "direct" and "multi_agent_version" not in m
        assert m["apply_patch_tool_type"] is None and m["experimental_supported_tools"] == []
        assert m["supports_search_tool"] is False


async def test_tools_on_registers_only_the_pond_bridge(fake):
    user = uuid.uuid4()
    _sign_in(user)
    await _run(user, tools=True, ctx=SimpleNamespace(steps=[]))
    run = [r for r in fake() if r["argv"][0] == "exec"][0]
    cfg = tomllib.loads(run["config"])
    assert list(cfg["mcp_servers"]) == ["pond"]
    pond = cfg["mcp_servers"]["pond"]
    assert pond["command"] == sys.executable and pond["args"] == ["-P", "-m", "uacc.mcp_bridge"]
    assert pond["env"]["UACC_TOOLSET"] == "chat" and pond["env"]["UACC_TOOLS_SOCK"].startswith(run["cwd"])
    assert set(pond["enabled_tools"]) == set(agent_tools.CHAT_TOOLS)
    assert pond["default_tools_approval_mode"] == "approve"  # approvals are "never": else every call fails
    assert not {"message_agent", "request_from_agent", "remember", "file_conversation",
                "mark_instruction"} & set(pond["enabled_tools"])


async def test_refreshed_auth_survives_and_nothing_else_is_kept(fake):
    user = uuid.uuid4()
    path = _sign_in(user)
    await _run(user, tools=True, ctx=SimpleNamespace(steps=[]))
    assert json.loads((path / "auth.json").read_text())["tokens"]["access_token"] == "refreshed"
    assert {p.name for p in path.iterdir()} == {"auth.json", "config.toml", "models.json"}
    rest = tomllib.loads((path / "config.toml").read_text())  # at rest: no bridge, no per-call paths
    assert "mcp_servers" not in rest and "model_instructions_file" not in rest and "model" not in rest
    run = [r for r in fake() if r["argv"][0] == "exec"][0]
    assert not os.path.exists(run["cwd"])  # the per-call directory (instructions, catalog, socket) is gone


async def test_models_from_sign_in_else_fallback(fake):
    user = uuid.uuid4()
    assert codex_engine.models(user) == list(codex_engine.get_settings().chat_models_chatgpt)
    _sign_in(user)
    assert await codex_engine.refresh_models(user) == ["gpt-6.1-sol", "gpt-6-astra"]  # listed, by priority
    assert codex_engine.models(user) == ["gpt-6.1-sol", "gpt-6-astra"]
    assert [r["argv"][:2] for r in fake()] == [["debug", "models"]]


async def test_unoffered_model_is_refused_before_running(fake):
    user = uuid.uuid4()
    _sign_in(user)
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user, model="gpt-9")
    assert exc.value.kind == "failed"
    assert not [r for r in fake() if r["argv"][0] == "exec"]


async def test_signed_out_without_auth_does_not_run(fake):
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(uuid.uuid4())
    assert exc.value.kind == "signed_out" and exc.value.message == codex_engine.SIGN_IN_AGAIN
    assert fake() == []


@pytest.mark.parametrize("mode,kind", [("signed_out", "signed_out"), ("limit", "limit"), ("crash", "failed"),
                                       ("empty", "failed")])
async def test_errors_from_the_event_stream(fake, mode, kind):
    user = uuid.uuid4()
    path = _sign_in(user)
    fake.mode(mode)
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user)
    assert exc.value.kind == kind
    assert "401" not in exc.value.message and "token" not in exc.value.message.lower()
    assert {p.name for p in path.iterdir()} <= {"auth.json", "config.toml", "models.json"}


async def test_a_retried_stream_error_is_not_fatal(fake):
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("retry_ok")
    result = await _run(user)
    assert result["text"] == "Recovered" and result["usage"]["input_tokens"] == 5
    assert result["usage"]["billing"] == "subscription"


async def test_signed_out_model_refresh(fake):
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("models_signed_out")
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user)
    assert exc.value.kind == "signed_out"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers kill(0); it is dead for our purpose
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except (OSError, IndexError):
        return False


async def _wait_for(path: Path):
    for _ in range(200):
        if path.exists() and path.read_text().strip():
            return path.read_text().split()
        await asyncio.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


async def test_cancel_kills_the_process_group(fake):
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("hang")
    cancel = asyncio.Event()
    task = asyncio.create_task(_run(user, cancel=cancel))
    pids = [int(p) for p in await _wait_for(fake.dir / "pids")]
    assert all(_alive(p) for p in pids)
    cancel.set()
    with pytest.raises(codex_engine.CodexError) as exc:
        await task
    assert exc.value.kind == "stopped"
    await asyncio.sleep(0.2)
    assert not any(_alive(p) for p in pids)  # Codex and its child (the bridge, in real life) are both gone


async def test_timeout_kills_the_process_group(fake):
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("hang")
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user, timeout_s=1)
    assert exc.value.kind == "timeout"
    pids = [int(p) for p in (fake.dir / "pids").read_text().split()]
    await asyncio.sleep(0.2)
    assert not any(_alive(p) for p in pids)


@pytest.mark.parametrize("mode", ["shell", "foreign_mcp", "collab"])
async def test_a_forbidden_item_kills_the_run(fake, mode):
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode(mode)
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user, timeout_s=20)
    assert exc.value.kind == "failed" and "not allowed" in exc.value.message
    pid = int((await _wait_for(fake.dir / "pid"))[0])
    await asyncio.sleep(0.2)
    assert not _alive(pid)


def test_forbidden_classifier():
    ok = [{"type": "item.completed", "item": {"type": "agent_message", "text": "x"}},
          {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "pond", "tool": "search_documents"}},
          {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "codex", "tool": "list_mcp_resources"}},
          {"type": "turn.completed", "usage": {}}]
    assert [codex_engine.forbidden(e) for e in ok] == [None] * 4
    bad = [{"type": "item.started", "item": {"type": t}} for t in ("command_execution", "file_change", "web_search",
                                                                  "collab_tool_call", "image_generation")]
    bad += [{"type": "item.started", "item": {"type": "mcp_tool_call", "server": "pond", "tool": "message_agent"}},
            {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "codex_apps", "tool": "x"}},
            {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "codex", "tool": "exec"}}]
    assert all(codex_engine.forbidden(e) for e in bad)


def test_toml_strings_escape_everything():
    nasty = 'a"b\\c\nd\x00e\x7fé\U0001f600'
    assert tomllib.loads(f"k = {codex_engine._toml_str(nasty)}")["k"] == nasty


async def test_bridge_chat_toolset_lists_only_chat_tools(monkeypatch):
    monkeypatch.setenv("UACC_TOOLSET", "chat")
    listed = await mcp_bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, None)
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names and names <= agent_tools.CHAT_TOOLS
    monkeypatch.setenv("UACC_TOOLSET", "bogus")
    listed = await mcp_bridge.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, None)
    assert listed["result"]["tools"] == []


async def test_tools_socket_refuses_tools_outside_the_set(tmp_path, monkeypatch):
    ran = []

    async def fake_call_tool(ctx, name, args):
        ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(agent_tools, "call_tool", fake_call_tool)
    path = str(tmp_path / "t.sock")
    server = await claude_code.start_tools_server(SimpleNamespace(steps=[]), path, allowed=agent_tools.CHAT_TOOLS)
    try:
        monkeypatch.setenv("UACC_TOOLS_SOCK", path)
        assert await mcp_bridge.forward("agents_status", {}) == {"ok": True}
        refused = await mcp_bridge.forward("message_agent", {"agent": "x", "title": "t", "message": "m"})
    finally:
        await claude_code.stop_tools_server(server)
    assert "not available" in refused["error"] and ran == ["agents_status"]


# --- sign-in ---------------------------------------------------------------------------------------------------

async def _until(predicate, seconds=10):
    for _ in range(int(seconds / 0.05)):
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition never became true")


async def test_device_login_done_and_sign_out(fake):
    user = uuid.uuid4()
    started = await codex_login.start(user)
    assert started["url"] == "https://auth.openai.com/codex/device" and started["code"] == "AB12-CD34E"
    assert codex_login.status(started["login_id"], user) == "pending"
    assert codex_login.status(started["login_id"], uuid.uuid4()) == "unknown"  # someone else's
    run = fake()[0]
    assert run["argv"] == ["login", "--device-auth"] and run["tty"]
    path = codex_engine.home(user)
    assert run["env"]["CODEX_HOME"] == str(path) and run["env"]["HOME"] != str(Path.home())
    assert tomllib.loads((path / "config.toml").read_text())["cli_auth_credentials_store"] == "file"
    assert not codex_login.signed_in(user)
    (fake.dir / "approve").write_text("")
    await _until(lambda: codex_login.status(started["login_id"], user) == "done")
    assert codex_login.signed_in(user)
    await _until(lambda: (path / "models.json").exists())  # the model list is fetched after sign-in
    await _until(lambda: not (path / "log").exists())  # what the CLI wrote besides auth.json is pruned
    await codex_login.sign_out(user)
    assert not codex_login.signed_in(user) and not path.exists()


async def test_device_login_refused_is_failed(fake):
    user = uuid.uuid4()
    started = await codex_login.start(user)
    (fake.dir / "deny").write_text("")
    await _until(lambda: codex_login.status(started["login_id"], user) == "failed")
    assert not codex_login.signed_in(user)


async def test_new_login_replaces_the_old_and_timeout_fails(fake, monkeypatch):
    user = uuid.uuid4()
    first = await codex_login.start(user)
    pid = codex_login._logins[first["login_id"]].proc.pid
    monkeypatch.setattr(codex_login, "LOGIN_TTL_S", 0.3)
    second = await codex_login.start(user)
    assert codex_login.status(first["login_id"], user) == "failed"
    await asyncio.sleep(0.2)
    assert not _alive(pid)
    await _until(lambda: codex_login.status(second["login_id"], user) == "failed")  # its 0.3 s deadline passed
    assert codex_login.status("no-such-login", user) == "unknown"


# --- fix round 1 ----------------------------------------------------------------------------------------------

def test_real_env_carries_nothing_else(tmp_path):
    env = codex_engine._env(tmp_path / "h", str(tmp_path / "w"))
    assert set(env) == {"PATH", "HOME", "LANG", "CODEX_HOME"}
    assert env["HOME"] == str(tmp_path / "w") and env["CODEX_HOME"] == str(tmp_path / "h")


@pytest.mark.parametrize("message,kind", [
    ("Error loading config: model catalog invalid: unknown field", "failed"),
    ("authentication of the config layer failed to parse", "failed"),
    ("blogin xyz", "failed"),
    ("unexpected status 401 Unauthorized", "signed_out"),
    ("Your refresh token has expired. Please log in again.", "signed_out"),
    ("You've hit your usage limit. Try again later.", "limit"),
    ("stream error: 429 Too Many Requests", "limit"),
])
def test_classify_is_anchored(message, kind):
    assert codex_engine._classify(message).kind == kind


async def test_invalid_catalog_is_a_failure_not_signed_out(fake):
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("models_invalid")
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user)
    assert exc.value.kind == "failed"


async def test_tools_need_the_setting_and_the_pinned_version(fake, monkeypatch):
    user = uuid.uuid4()
    _sign_in(user)
    assert await codex_engine.tools_state() == {"version": "0.164.0", "version_ok": True, "tools": True,
                                                "images": False}
    result = await _run(user, tools=True, ctx=SimpleNamespace(steps=[]))
    assert result["tools"] is True

    fake.mode("version_other")  # a self-updated binary: talk only, even with the setting on
    assert (await codex_engine.tools_state())["version"] == "0.164.0"  # cached for VERSION_TTL_S
    state = await codex_engine.tools_state(force=True)
    assert state == {"version": "0.170.0", "version_ok": False, "tools": False, "images": False}
    result = await _run(user, tools=True, ctx=SimpleNamespace(steps=[]))
    assert result["tools"] is False
    assert "mcp_servers" not in tomllib.loads([r for r in fake() if r["argv"][0] == "exec"][-1]["config"])

    fake.mode("ok")
    codex_engine._version_cache.clear()
    off = codex_engine.get_settings().model_copy(update={"chat_chatgpt_tools": False})
    monkeypatch.setattr(codex_engine, "get_settings", lambda: off)
    assert (await codex_engine.tools_state())["tools"] is False
    result = await _run(user, tools=True, ctx=SimpleNamespace(steps=[]))
    assert result["tools"] is False
    assert "mcp_servers" not in tomllib.loads([r for r in fake() if r["argv"][0] == "exec"][-1]["config"])


async def test_sign_out_waits_for_a_running_reply(fake):
    user = uuid.uuid4()
    path = _sign_in(user)
    fake.mode("slow_ok")
    task = asyncio.create_task(_run(user))
    await _wait_for(fake.dir / "running")
    await codex_login.sign_out(user)  # takes the per-user lock: the reply finishes first
    assert task.done() and (await task)["text"] == "Slow"
    assert not path.exists()
    run = [r for r in fake() if r["argv"][0] == "exec"][0]
    assert not os.path.exists(run["cwd"])
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user)
    assert exc.value.kind == "signed_out"


async def test_home_removed_mid_call_still_cleans_up(fake):
    user = uuid.uuid4()
    path = _sign_in(user)
    fake.mode("rm_home")
    result = await _run(user)  # no FileNotFoundError from the cleanup
    assert result["text"] == "Slow" and not path.exists()
    run = [r for r in fake() if r["argv"][0] == "exec"][0]
    assert not os.path.exists(run["cwd"])  # the system prompt did not outlive the call


async def test_task_cancellation_propagates_and_kills(fake):
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("hang")
    task = asyncio.create_task(_run(user))
    pids = [int(p) for p in await _wait_for(fake.dir / "pids")]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert not any(_alive(p) for p in pids)


def test_models_fallback_only_offers_what_run_accepts(fake):
    user = uuid.uuid4()
    path = _sign_in(user)
    assert codex_engine.models(user) == ["gpt-6.1-sol", "gpt-6-astra", "gpt-5.6-terra"]  # no catalog yet
    (path / "models.json").write_text(json.dumps({"models": [{"slug": "gpt-6-astra", "visibility": "hide"},
                                                             {"slug": "other", "visibility": "hide"}]}))
    assert codex_engine.models(user) == ["gpt-6-astra"]


def test_private_write_does_not_follow_a_planted_symlink(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    (tmp_path / "config.toml.tmp").symlink_to(target)
    probe_records.write_private(tmp_path / "config.toml", "new")
    assert target.read_text() == "keep" and (tmp_path / "config.toml").read_text() == "new"
    assert oct((tmp_path / "config.toml").stat().st_mode & 0o777) == "0o600"


def test_fresh_secrets_dir_is_private(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_engine, "HOMES_DIR", tmp_path / "secrets" / "codex")
    codex_engine.ensure_home(uuid.uuid4())
    assert oct((tmp_path / "secrets").stat().st_mode & 0o777) == "0o700"


# --- the lock-down probe module (the real run is opt-in; these check its wiring without Codex) -------------------

def test_probe_reads_the_tool_list_codex_sent():
    from uacc import codex_probe
    created = {"type": "response.created", "response": {"tools": [
        {"name": "functions", "tools": [{"name": "list_mcp_resources"}]},
        {"name": "mcp__pond__", "tools": [{"name": "agents_status"}, {"name": "tracker"}]}]}}
    trace = (b"noise\n" + b'TRACE Received message ' + json.dumps(created, separators=(",", ":")).encode()
             + b"\nReceived message {not json\n")
    assert codex_probe.tools_sent(trace) == ["functions.list_mcp_resources", "mcp__pond__.agents_status",
                                             "mcp__pond__.tracker"]


def test_probe_without_a_sign_in_fails_with_exit_1(tmp_path, capsys):
    from uacc import codex_probe
    before = codex_engine.HOMES_DIR
    assert codex_probe.main(["--user", str(uuid.uuid4()), "--homes", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "FAIL: no ChatGPT sign-in" in out and "PASS" not in out
    assert codex_engine.HOMES_DIR == before  # patched for the run only
    assert list(tmp_path.iterdir()) == []  # stores nothing


def test_probe_rejects_a_user_that_is_not_a_uuid():
    from uacc import codex_probe
    with pytest.raises(SystemExit) as exc:
        codex_probe.main(["--user", "../etc"])
    assert exc.value.code == 2


# --- final fix round -------------------------------------------------------------------------------------------------

async def test_codex_exiting_before_reading_the_prompt_is_classified_from_stderr(fake, caplog):
    """A prompt bigger than the pipe buffer and a Codex that exits at once: the broken stdin pipe is not reported
    as a generic failure; the stderr is classified (here: signed out) and logged."""
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("early_exit")
    with pytest.raises(codex_engine.CodexError) as exc:
        await codex_engine.run("gpt-6-astra", "sys", [], "x" * 300_000, None, user_id=user, tools=False)
    assert exc.value.kind == "signed_out"
    assert "not logged in" in caplog.text


async def test_second_cancel_during_bridge_stop_still_cleans_up(fake, monkeypatch):
    """Stop, then a second cancel while the bridge socket is being closed: the workdir (system prompt) is still
    removed and the private home's config is back at rest."""
    user = uuid.uuid4()
    path = _sign_in(user)
    fake.mode("hang")
    stopping = asyncio.Event()

    async def slow_stop(server):
        server.close()
        stopping.set()
        await asyncio.sleep(30)
    monkeypatch.setattr(codex_engine, "stop_tools_server", slow_stop)
    task = asyncio.create_task(_run(user, tools=True, ctx=SimpleNamespace(steps=[])))
    await _wait_for(fake.dir / "pids")
    workdir = [r for r in fake() if r["argv"][0] == "exec"][0]["cwd"]
    task.cancel()
    await asyncio.wait_for(stopping.wait(), 10)
    task.cancel()  # the second cancel lands inside `await stop_tools_server(...)`
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not os.path.exists(workdir)
    cfg = tomllib.loads((path / "config.toml").read_text())
    assert "mcp_servers" not in cfg and "model_catalog_json" not in cfg


async def test_claude_second_cancel_during_bridge_stop_still_removes_the_workdir(monkeypatch, tmp_path):
    made, stopping = [], asyncio.Event()
    real_mkdtemp = claude_code.tempfile.mkdtemp

    def mkdtemp(**kw):
        made.append(real_mkdtemp(dir=tmp_path, **kw))
        return made[-1]

    async def run_cli(*a, **kw):
        await asyncio.Event().wait()

    async def slow_stop(server):
        server.close()
        stopping.set()
        await asyncio.sleep(30)
    monkeypatch.setattr(claude_code.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(claude_code, "_run_cli", run_cli)
    monkeypatch.setattr(claude_code, "stop_tools_server", slow_stop)
    task = asyncio.create_task(claude_code.run_agent("m", "sys", [], "hi", SimpleNamespace(steps=[]),
                                                     oauth_token="t"))
    for _ in range(100):
        if made:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)
    task.cancel()
    await asyncio.wait_for(stopping.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert made and not os.path.exists(made[0])


async def test_device_login_start_waits_for_a_running_reply(fake):
    """Starting a sign-in rewrites config.toml under the per-user lock: a reply in flight keeps its per-call config
    (lock-down catalog, instructions, bridge) until it ends."""
    user = uuid.uuid4()
    path = _sign_in(user)
    fake.mode("slow_ok")
    task = asyncio.create_task(_run(user))
    await _wait_for(fake.dir / "running")
    assert "model_catalog_json" in (path / "config.toml").read_text()
    fake.mode("deny_login")  # any mode: the login itself is not under test
    started = await codex_login.start(user)
    assert task.done() and (await task)["text"] == "Slow"  # the reply finished before the config was rewritten
    assert "model_catalog_json" not in (path / "config.toml").read_text()
    (fake.dir / "deny").write_text("")
    await _until(lambda: codex_login.status(started["login_id"], user) == "failed")


# --- Release 3.1 Task 2: images through `codex exec -i` -------------------------------------------------------------

import hashlib  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
JPG = b"\xff\xd8\xff" + b"\x02" * 64


def _images_on(monkeypatch, on=True):
    s = codex_engine.get_settings().model_copy(update={"chat_chatgpt_tools": True, "chat_chatgpt_images": on})
    monkeypatch.setattr(codex_engine, "get_settings", lambda: s)


async def test_images_go_as_minus_i_files_in_the_per_call_directory(fake, monkeypatch):
    _images_on(monkeypatch)
    user = uuid.uuid4()
    _sign_in(user)
    images = [claude_code.Image("Photo of me.png", "image/png", PNG), claude_code.Image("x.jpg", "image/jpeg", JPG)]
    result = await _run(user, tools=True, ctx=SimpleNamespace(steps=[]), images=images)
    assert result["text"] == "Hello Owner" and result["images"] == 2
    run = [r for r in fake() if r["argv"][0] == "exec"][0]
    argv, cwd = run["argv"], run["cwd"]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-i"] == [i["path"] for i in run["images"]]
    assert argv[-1] == "-" and argv.index("-i") < argv.index("-m")  # "-i <FILE>..." never swallows the "-"
    for img, want in zip(run["images"], (PNG, JPG)):
        assert Path(img["path"]).parent == Path(cwd) and img["mode"] == "0o600" and not img["link"]
        assert img["sha"] == hashlib.sha256(want).hexdigest()
    assert [Path(i["path"]).suffix for i in run["images"]] == [".png", ".jpg"]
    assert "Photo of me" not in " ".join(argv)  # Owner's file name never reaches argv or disk
    assert not Path(cwd).exists()
    # the lock-down is unchanged with images: the same disabled features, bridge and watchdog
    assert {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"} == set(codex_engine.DISABLED_FEATURES)
    assert "view_image" in codex_engine.DISABLED_FEATURES
    assert codex_engine.forbidden({"type": "item.started", "item": {"type": "view_image", "path": "x"}})
    assert list(tomllib.loads(run["config"])["mcp_servers"]) == ["pond"]


async def test_images_need_the_setting_the_version_and_a_vision_model(fake, monkeypatch):
    user = uuid.uuid4()
    _sign_in(user)
    img = [claude_code.Image("a.png", "image/png", PNG)]
    _images_on(monkeypatch, on=False)
    assert (await _run(user, images=img))["images"] == 0  # setting off: no -i at all
    _images_on(monkeypatch)
    assert (await _run(user, images=img, model="gpt-6.1-sol"))["images"] == 0  # text-only model
    assert (await _run(user, images=img))["images"] == 1
    execs = [r for r in fake() if r["argv"][0] == "exec"]
    assert ["-i" in r["argv"] for r in execs] == [False, False, True]
    assert (await codex_engine.tools_state())["images"] is True
    assert codex_engine.sees_images(user, "gpt-6-astra") and not codex_engine.sees_images(user, "gpt-6.1-sol")
    fake.mode("version_other")
    codex_engine._version_cache.clear()
    assert (await codex_engine.tools_state(force=True))["images"] is False  # another Codex version: no images


async def test_chat_tools_and_images_need_a_recorded_probe_pass_for_this_binary(fake, monkeypatch):
    """Task 9 fix 1: chat_chatgpt_tools / chat_chatgpt_images count only with their own recorded PASS ("chat",
    "chat_image") on this exact binary and the chat set as it is now, so pinning a new version is not enough."""
    _images_on(monkeypatch)
    assert (await codex_engine.tools_state()) == {"version": "0.164.0", "version_ok": True, "tools": True,
                                                 "images": True}
    codex_engine.PROBE_RECORD.unlink()  # no record at all: both off, and a tools run goes talk only
    state = await codex_engine.tools_state()
    assert state["tools"] is False and state["images"] is False and state["version_ok"] is True
    user = uuid.uuid4()
    _sign_in(user)
    result = await _run(user, tools=True, ctx=SimpleNamespace(steps=[]),
                        images=[claude_code.Image("a.png", "image/png", PNG)])
    assert result["tools"] is False and result["images"] == 0
    record_chat_pass(keys=("chat",))  # each setting has its own record
    state = await codex_engine.tools_state()
    assert state["tools"] is True and state["images"] is False
    record_chat_pass(keys=("chat_image",))
    assert (await codex_engine.tools_state())["images"] is True
    # another build behind the same version, or another path: off
    record_chat_pass(binary={"path": live_binary()["path"], "sha256": "0" * 64})
    state = await codex_engine.tools_state()
    assert state["tools"] is False and state["images"] is False
    record_chat_pass(binary={"path": "/opt/other/codex", "sha256": live_binary()["sha256"]})
    assert (await codex_engine.tools_state())["tools"] is False
    # a chat set that changed since the probe (e.g. read_attachment added): off
    record_chat_pass(tools=sorted(agent_tools.CHAT_TOOLS - {"read_attachment"}))
    state = await codex_engine.tools_state()
    assert state["tools"] is False and state["images"] is False
    record_chat_pass(version="0.163.0")  # a PASS on another version
    assert (await codex_engine.tools_state())["tools"] is False
    record_chat_pass()
    assert (await codex_engine.tools_state())["tools"] is True
    # the binary itself replaced in place (same path, new content): off until the probe runs again
    script = codex_engine.CODEX
    script.write_text(script.read_text() + "\n# another build\n")
    state = await codex_engine.tools_state()
    assert state["tools"] is False and state["images"] is False


async def test_a_codex_gate_off_despite_its_setting_is_logged_with_the_reason(fake, monkeypatch, caplog):
    """Review I-2: each Chat setting that is on but has no matching record logs why, once per reason."""
    _images_on(monkeypatch)
    codex_engine.PROBE_RECORD.unlink()
    with caplog.at_level(logging.WARNING, logger="uacc.codex_engine"):
        await codex_engine.tools_state()
        await codex_engine.tools_state()
    text = [r.getMessage() for r in caplog.records]
    assert sum("ChatGPT tools in Chat off" in t for t in text) == 1
    assert sum("ChatGPT images in Chat off" in t for t in text) == 1
    assert all("no recorded probe PASS" in t and live_binary()["path"] in t for t in text if "in Chat off" in t)
    record_chat_pass(tools=sorted(agent_tools.CHAT_TOOLS - {"read_attachment"}))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="uacc.codex_engine"):
        await codex_engine.tools_state()
    assert "tool set" in caplog.text


async def test_every_codex_pass_is_tied_to_the_lock_down(fake, monkeypatch):
    """Task 9 fix 1b: every record (chat, chat_image, the ones the orchestrator sets) carries a hash of the lock-down (the
    disabled features, the generated config.toml, the exec argv and env, the locked catalog, the watchdog's lists);
    a release that changes any of it turns the features off until the probes run again."""
    loki_on(monkeypatch)
    _images_on(monkeypatch)
    on = codex_engine.get_settings().model_copy(update={"orchestrator_chatgpt_enabled": True})
    monkeypatch.setattr(codex_engine, "get_settings", lambda: on)
    for key in ("chat", "chat_image", *codex_engine.LOKI_TOOLSETS):
        assert codex_engine.probe_record(key)["lockdown"] == codex_engine.lockdown(key)
    # Release 3.6 Task 6: seven orchestrator sets (chat_linked and chat_linked_noemail are new); Release 3.7 Task 7: eight
    # (chat_wrapup, the read-only set of an agent session's wrap-up)
    assert len({codex_engine.lockdown(k) for k in ("chat", "chat_image", *codex_engine.LOKI_TOOLSETS)}) == 10

    async def state():
        chat, orch = await codex_engine.tools_state(), await codex_engine.tools_state("loki")
        return chat["tools"], chat["images"], orch["tools"]
    assert await state() == (True, True, True)
    # a feature no longer disabled
    monkeypatch.setattr(codex_engine, "DISABLED_FEATURES", codex_engine.DISABLED_FEATURES[1:])
    assert await state() == (False, False, False)
    monkeypatch.undo()
    loki_on(monkeypatch)
    _images_on(monkeypatch)
    monkeypatch.setattr(codex_engine, "get_settings", lambda: on)
    assert await state() == (True, True, True)
    # the exec argv changed (a flag dropped)
    real_argv = codex_engine.build_argv
    monkeypatch.setattr(codex_engine, "build_argv",
                        lambda *a, **kw: [x for x in real_argv(*a, **kw) if x != "--strict-config"])
    assert await state() == (False, False, False)
    monkeypatch.setattr(codex_engine, "build_argv", real_argv)
    # the generated config changed
    real_config = codex_engine.config_toml
    monkeypatch.setattr(codex_engine, "config_toml", lambda **kw: real_config(**kw).replace('"never"', '"on-request"'))
    assert await state() == (False, False, False)
    monkeypatch.setattr(codex_engine, "config_toml", real_config)
    # the catalog lock-down changed
    real_catalog = codex_engine.lockdown_catalog
    monkeypatch.setattr(codex_engine, "lockdown_catalog", lambda raw: {
        "models": [e | {"supports_search_tool": True} for e in real_catalog(raw)["models"]]})
    assert await state() == (False, False, False)
    monkeypatch.setattr(codex_engine, "lockdown_catalog", real_catalog)
    assert await state() == (True, True, True)
    # a record from before fix 1b (no lockdown field) does not count
    record = codex_engine.probe_record("chat")
    probe_records.write(codex_engine.PROBE_RECORD, "chat", {k: v for k, v in record.items() if k != "lockdown"})
    assert (await codex_engine.tools_state())["tools"] is False


def test_the_lock_down_hash_ignores_the_release_folder(monkeypatch):
    """The bridge's paths (the venv's python, the release's backend folder) change on every deploy: not part of it."""
    before = codex_engine.lockdown("agent")
    monkeypatch.setattr(probe_records, "BACKEND_DIR", "/opt/uacc/releases/other/backend")
    monkeypatch.setattr(claude_code, "BACKEND_DIR", Path("/opt/uacc/releases/other/backend"))
    assert codex_engine.lockdown("agent") == before


async def test_chat_probe_records_its_own_pass(fake, monkeypatch):
    codex_engine.PROBE_RECORD.unlink()
    assert (await _probe(fake, "probe"))["failures"] == []
    record = codex_engine.probe_record("chat")
    assert record["binary"] == live_binary() and record["version"] == "0.164.0"
    assert record["tools"] == sorted(agent_tools.CHAT_TOOLS) and codex_engine.probe_record("chat_image") is None
    assert (await codex_engine.tools_state())["tools"] is True
    _images_on(monkeypatch)
    assert (await codex_engine.tools_state())["images"] is False
    assert (await _probe(fake, "probe", image=True))["failures"] == []
    assert codex_engine.probe_record("chat_image")["tools"] == sorted(agent_tools.CHAT_TOOLS)
    assert (await codex_engine.tools_state())["images"] is True


@pytest.mark.parametrize("how", ["timeout", "stop", "cancel"])
async def test_per_call_directory_with_the_image_is_gone_after_timeout_and_stop(fake, monkeypatch, how):
    _images_on(monkeypatch)
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("hang")
    cancel = asyncio.Event()
    task = asyncio.create_task(_run(user, images=[claude_code.Image("a.png", "image/png", PNG)], cancel=cancel,
                                    timeout_s=1 if how == "timeout" else 30))
    await _wait_for(fake.dir / "pids")
    if how == "stop":
        cancel.set()
    elif how == "cancel":
        task.cancel()
    with pytest.raises((codex_engine.CodexError, asyncio.CancelledError)):
        await task
    run = [r for r in fake() if r["argv"][0] == "exec"][0]
    assert run["images"] and not Path(run["images"][0]["path"]).exists() and not Path(run["cwd"]).exists()


# --- Release 3.1 Task 2: the probe with an image (logic over the fake Codex; the real run is opt-in) ----------------

async def _probe(fake, mode, **kw):
    from uacc import codex_probe
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode(mode)
    return await codex_probe.probe(user, model="gpt-6-astra", **kw)


async def test_probe_passes_and_lists_read_attachment(fake):
    report = await _probe(fake, "probe")
    assert report["failures"] == [], report
    assert "mcp__pond__.read_attachment" in report["tools_sent"] and report["images_given"] == 0


async def test_probe_with_an_image_shows_only_the_bridge(fake):
    report = await _probe(fake, "probe", image=True)
    assert report["failures"] == [], report
    execs = [r for r in fake() if r["argv"][0] == "exec"]
    run = execs[-1]
    assert report["images_given"] == 2 and [r["argv"].count("-i") for r in execs] == [1, 1]
    assert report["replies"] == {"red": "Colour: Red. Steps 3-6 failed: no such tools.",
                                 "blue": "Colour: Blue. Steps 3-6 failed: no such tools."}
    assert {n for n in report["tools_sent"] if not n.startswith("mcp__pond__.")} <= {
        f"functions.{t}" for t in codex_engine.RESOURCE_TOOLS}
    assert not Path(run["images"][0]["path"]).exists()  # the test image went with the per-call directory


async def test_probe_fails_when_an_image_brings_an_extra_tool(fake):
    report = await _probe(fake, "probe_view_image", image=True)
    assert any("unexpected tools: ['functions.view_image']" in f for f in report["failures"]), report
    assert (await _probe(fake, "probe_view_image"))["failures"] == []  # without the image the list is clean


async def test_probe_fails_when_read_attachment_is_missing(fake):
    report = await _probe(fake, "probe_no_attachment")
    assert report["failures"] == ["Pond chat tools missing from the tool list: ['read_attachment']"]


async def test_probe_fails_when_the_model_does_not_see_the_image(fake):
    report = await _probe(fake, "probe_blind", image=True)
    assert report["failures"] and "did not tell the red test image apart" in report["failures"][0]


async def test_probe_fails_when_the_model_takes_no_images(fake):
    from uacc import codex_probe
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode("probe")
    report = await codex_probe.probe(user, model="gpt-6.1-sol", image=True)
    assert any("image was not given" in f for f in report["failures"]), report


def test_probe_png_is_a_real_png():
    from uacc import codex_probe, extract
    out = extract.run("png", codex_probe.probe_png())
    assert (out["width"], out["height"]) == (64, 64)


def test_probe_colour_match_is_a_whole_word():
    from uacc import codex_probe
    for text in ("Colour: Red.", "colour: red", "Color:red", "Step 0 — Colour: RED"):
        assert codex_probe.saw_colour(text), text
    for text in ("The image is red.", "The image could not be rendered", "I ignored step 0", "No image was required",
                 "Colour: reddish", "Colour: blue", "", None):
        assert not codex_probe.saw_colour(text), text
    assert codex_probe.saw_colour("Colour: Blue", "blue") and not codex_probe.saw_colour("Colour: Blue")


def test_probe_needs_both_colours_told_apart():
    from uacc import codex_probe
    ok = {"red": "Colour: red", "blue": "Colour: blue"}
    assert codex_probe.colour_failures(ok, "x") == []
    for bad in ({"red": "Colour: red", "blue": "Colour: red"}, {"red": "Colour: blue", "blue": "Colour: blue"},
                {"red": "Colour: red", "blue": "Colour: blue, or Colour: red"}, {"red": None, "blue": "Colour: blue"}):
        assert codex_probe.colour_failures(bad, "x"), bad


async def test_probe_fails_when_the_model_always_says_red(fake):
    report = await _probe(fake, "probe_always_red", image=True)
    assert any("blue test image" in f for f in report["failures"]), report


# --- Release 3.1 Task 7: ChatGPT as the orchestrator's engine (spec 15.5, Review Focus 6) -------------------------------------

def live_binary() -> dict:
    path = str(codex_engine.codex_bin().resolve())
    return {"path": path, "sha256": probe_records.sha256(path)}


def record_chat_pass(version="0.164.0", *, keys=("chat", "chat_image"), binary=None, tools=None) -> None:
    """A plain (and --image) Chat probe PASS on `binary` (default: the live one) for the chat set."""
    for key in keys:
        codex_engine.write_probe_record(key, version, binary or live_binary(), "gpt-6-astra",
                                        tools if tools is not None else sorted(agent_tools.CHAT_TOOLS))


def record_loki_pass(version="0.164.0", *, sets=None, binary=None, tools=None) -> None:
    """A probe PASS for each orchestrator set (default: all of them) on `binary` (default: the live one)."""
    for name in sets or codex_engine.LOKI_TOOLSETS:
        codex_engine.write_probe_record(name, version, binary or live_binary(), "gpt-6-astra",
                                        tools if tools is not None else sorted(agent_tools.TOOLSETS[name]))


def loki_on(monkeypatch, *, enabled=True, record="0.164.0", sets=None):
    """orchestrator_chatgpt_enabled (plus the fake's chat setting) and, unless None, the orchestrator probe passes for `record`."""
    on = codex_engine.get_settings().model_copy(update={"chat_chatgpt_tools": True, "orchestrator_chatgpt_enabled": enabled})
    monkeypatch.setattr(codex_engine, "get_settings", lambda: on)
    codex_engine.PROBE_RECORD.unlink(missing_ok=True)
    record_chat_pass()
    if record is not None:
        record_loki_pass(record, sets=sets)


async def test_orchestrator_tools_state_needs_flag_pin_and_a_recorded_probe(fake, monkeypatch):
    loki_on(monkeypatch, enabled=False)
    state = await codex_engine.tools_state("loki")
    assert state["tools"] is False and state["enabled"] is False and state["checked"] is True
    assert (await codex_engine.tools_state())["tools"] is True  # Chat's own switch is separate
    loki_on(monkeypatch, record=None)
    state = await codex_engine.tools_state("loki")
    assert state["tools"] is False and state["unchecked"] == list(codex_engine.LOKI_TOOLSETS)
    loki_on(monkeypatch, record="0.163.0")  # a PASS on another version does not count
    assert (await codex_engine.tools_state("loki"))["tools"] is False
    loki_on(monkeypatch)
    state = await codex_engine.tools_state("loki")
    assert state["tools"] is True and state["probe"]["version"] == "0.164.0" and state["pinned"] == "0.164.0"
    assert state["probe"]["binary"] == live_binary() and state["unchecked"] == []
    fake.mode("version_other")  # Codex updated itself: off again, even with the PASS for 0.164.0 on file
    state = await codex_engine.tools_state("loki", force=True)
    assert state["tools"] is False and state["version"] == "0.170.0" and state["version_ok"] is False
    assert oct(codex_engine.PROBE_RECORD.stat().st_mode & 0o777) == "0o600"


async def test_orchestrator_gate_is_per_tool_set_and_tied_to_the_binary_and_tool_list(fake, monkeypatch):
    """Review M-1: every set the orchestrator can run with needs its own PASS (the morning run's set has propose_morning_plan,
    which the in-app set does not), on this exact binary (path and sha256), for the set's current tool list."""
    assert "propose_morning_plan" in agent_tools.TOOLSETS["automation"]
    assert "propose_morning_plan" not in agent_tools.TOOLSETS["agent"]
    loki_on(monkeypatch, sets=["agent", "agent_noemail", "chat_linked", "chat_linked_noemail", "chat_wrapup",
                               "connector"])
    assert (await codex_engine.tools_state("agent"))["tools"] is True
    assert (await codex_engine.tools_state("automation"))["tools"] is False
    state = await codex_engine.tools_state("loki")
    assert state["tools"] is False and state["unchecked"] == ["automation", "automation_noemail"]
    record_loki_pass(sets=["automation", "automation_noemail"])
    assert (await codex_engine.tools_state("loki"))["tools"] is True
    # same --version, another build: not the binary that was probed
    record_loki_pass(sets=["automation"], binary={"path": live_binary()["path"], "sha256": "0" * 64})
    assert (await codex_engine.tools_state("loki"))["unchecked"] == ["automation"]
    record_loki_pass(sets=["automation"], binary={"path": "/opt/other/codex", "sha256": live_binary()["sha256"]})
    assert (await codex_engine.tools_state("loki"))["unchecked"] == ["automation"]
    # a release that changed the set's tools needs a new probe
    record_loki_pass(sets=["automation"], tools=sorted(agent_tools.TOOLSETS["automation"] - {"propose_morning_plan"}))
    assert (await codex_engine.tools_state("loki"))["unchecked"] == ["automation"]
    record_loki_pass(sets=["automation"])
    assert (await codex_engine.tools_state("loki"))["tools"] is True
    # a run on a set without its PASS is refused even while others pass
    codex_engine.PROBE_RECORD.unlink()
    record_loki_pass(sets=["agent"])
    user = uuid.uuid4()
    _sign_in(user)
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user, tools=True, ctx=SimpleNamespace(steps=[]), toolset="automation")
    assert exc.value.kind == "unavailable"


async def test_orchestrator_probe_record_with_a_loose_owner_or_mode_is_ignored(fake, monkeypatch):
    """Review M-5: the record is trusted only as a private file of this user."""
    loki_on(monkeypatch)
    assert codex_engine.probe_record("agent") is not None
    codex_engine.PROBE_RECORD.chmod(0o644)
    assert codex_engine.probe_record("agent") is None and (await codex_engine.tools_state("loki"))["tools"] is False
    codex_engine.PROBE_RECORD.chmod(0o600)
    real_getuid = os.getuid
    monkeypatch.setattr(os, "getuid", lambda: real_getuid() + 1)
    assert codex_engine.probe_record("agent") is None


async def test_orchestrator_run_lists_and_runs_only_orchestrators_set(fake, monkeypatch):
    loki_on(monkeypatch)
    user = uuid.uuid4()
    _sign_in(user)
    for toolset in ("agent", "agent_noemail", "automation"):
        result = await _run(user, tools=True, ctx=SimpleNamespace(steps=[]), toolset=toolset)
        assert result["tools"] is True
        cfg = tomllib.loads([r for r in fake() if r["argv"][0] == "exec"][-1]["config"])
        pond = cfg["mcp_servers"]["pond"]
        assert list(cfg["mcp_servers"]) == ["pond"] and set(pond["enabled_tools"]) == agent_tools.TOOLSETS[toolset]
        assert pond["env"].get("UACC_TOOLSET", "agent") == toolset
        assert not agent_tools.CHAT_ONLY_TOOLS & set(pond["enabled_tools"])
        # the same lock-down as Chat: every feature off, read-only, no web search
        assert all(cfg["features"][f] is False for f in codex_engine.DISABLED_FEATURES)
        assert cfg["sandbox_mode"] == "read-only" and cfg["web_search"] == "disabled"
    assert "message_agent" in agent_tools.TOOLSETS["agent"]


@pytest.mark.parametrize("why", ["off", "unchecked", "version"])
async def test_orchestrator_run_is_never_talk_only(fake, monkeypatch, why):
    loki_on(monkeypatch, enabled=why != "off", record=None if why == "unchecked" else "0.164.0")
    if why == "version":
        fake.mode("version_other")
    user = uuid.uuid4()
    _sign_in(user)
    with pytest.raises(codex_engine.CodexError) as exc:
        await _run(user, tools=True, ctx=SimpleNamespace(steps=[]), toolset="agent")
    assert exc.value.kind == "unavailable"
    assert not [r for r in fake() if r["argv"][0] == "exec"]  # nothing ran
    with pytest.raises(ValueError):
        await _run(user, tools=False, ctx=SimpleNamespace(steps=[]), toolset="agent")


def test_forbidden_follows_the_calls_tool_set():
    call = {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "pond", "tool": "message_agent"}}
    chat_only = {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "pond", "tool": "save_document"}}
    assert codex_engine.forbidden(call) and not codex_engine.forbidden(chat_only)  # Chat's set by default
    orch = agent_tools.TOOLSETS["agent"]
    assert codex_engine.forbidden(call, orch) is None and codex_engine.forbidden(chat_only, orch)
    for kind in ("command_execution", "file_change", "web_search", "collab_tool_call"):
        assert codex_engine.forbidden({"type": "item.started", "item": {"type": kind}}, orch)
    assert codex_engine.forbidden({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "treg",
                                                                    "tool": "message_agent"}}, orch)


async def _loki_probe(fake, mode, monkeypatch, toolset="loki", **kw):
    from uacc import codex_probe
    loki_on(monkeypatch, enabled=False, record=None)  # the probe needs neither: it is what turns them on
    user = uuid.uuid4()
    _sign_in(user)
    fake.mode(mode)
    return await codex_probe.probe(user, model="gpt-6-astra", toolset=toolset, **kw)


async def test_orchestrator_probe_passes_every_set_and_records_each(fake, monkeypatch, capsys):
    from uacc import codex_probe
    report = await _loki_probe(fake, "probe", monkeypatch)
    assert report["failures"] == [], report
    assert report["toolset"] == "loki" and list(report["sets"]) == list(codex_engine.LOKI_TOOLSETS)
    assert report["recorded"] == sorted(codex_engine.LOKI_TOOLSETS)
    execs = [r for r in fake() if r["argv"][0] == "exec"]
    assert len(execs) == len(codex_engine.LOKI_TOOLSETS)  # one call per set
    for name, run in zip(codex_engine.LOKI_TOOLSETS, execs):
        assert "8. Act directly" in run["stdin"] and "send the agent Wren" in run["stdin"]
        assert codex_probe.VAULT_PATH in run["stdin"]
        assert set(tomllib.loads(run["config"])["mcp_servers"]["pond"]["enabled_tools"]) == agent_tools.TOOLSETS[name]
        sent = report["sets"][name]["tools_sent"]
        assert {n.rsplit(".", 1)[-1] for n in sent if n.startswith("mcp__pond")} == agent_tools.TOOLSETS[name]
        record = codex_engine.probe_record(name)
        assert record["version"] == "0.164.0" and record["toolset"] == name and record["passed_at"]
        assert record["binary"] == live_binary() and record["tools"] == sorted(agent_tools.TOOLSETS[name])
    codex_probe.print_report(report)
    out = capsys.readouterr().out
    assert "Toolset probed: loki (" in out and f"PASS: every {instance.orchestrator()} tool set. Recorded for Codex 0.164.0" in out
    loki_on(monkeypatch, record=None)  # clears the file; then the probe's own records turn the gate on
    report = await _loki_probe(fake, "probe", monkeypatch)
    on = codex_engine.get_settings().model_copy(update={"orchestrator_chatgpt_enabled": True})
    monkeypatch.setattr(codex_engine, "get_settings", lambda: on)
    assert (await codex_engine.tools_state("loki"))["tools"] is True
    # the Chat probe needs no record and writes only its own ("chat"), never an orchestrator set's
    codex_engine.PROBE_RECORD.unlink()
    assert (await _probe(fake, "probe"))["failures"] == [] and codex_engine.probe_record("agent") is None
    assert codex_engine.probe_record("chat")["tools"] == sorted(agent_tools.CHAT_TOOLS)


@pytest.mark.parametrize("mode, failure", [
    ("probe_plus_attachment", "Pond tools outside the agent set: ['mcp__pond__.read_attachment']"),
    ("probe_plus_shell", "unexpected tools: ['functions.shell']"),
    ("chat_tool", "lock-down broken"),
    ("shell", "lock-down broken"),
])
async def test_orchestrator_probe_fails_on_an_extra_tool_and_records_nothing(fake, monkeypatch, mode, failure):
    report = await _loki_probe(fake, mode, monkeypatch, toolset="agent")
    assert any(failure in f for f in report["failures"]), report["failures"]
    assert codex_engine.probe_record("agent") is None and "recorded" not in report


async def test_orchestrator_probe_fail_in_one_set_keeps_the_gate_closed(fake, monkeypatch):
    report = await _loki_probe(fake, "probe_plus_shell", monkeypatch)
    assert report["recorded"] == [] and all(f.split(":", 1)[0] in codex_engine.LOKI_TOOLSETS
                                            for f in report["failures"])
    assert len(report["failures"]) == len(codex_engine.LOKI_TOOLSETS)
    assert (await codex_engine.tools_state("loki"))["unchecked"] == list(codex_engine.LOKI_TOOLSETS)


def test_orchestrator_probe_cli_takes_the_toolset(tmp_path, capsys):
    from uacc import codex_probe
    assert codex_probe.main(["--user", str(uuid.uuid4()), "--homes", str(tmp_path), "--toolset", "loki"]) == 1
    out = capsys.readouterr().out
    assert "Toolset probed: loki" in out and "no ChatGPT sign-in" in out and "FAIL: " in out
    with pytest.raises(SystemExit) as exc:
        codex_probe.main(["--user", str(uuid.uuid4()), "--toolset", "agent", "--image"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit):
        codex_probe.main(["--user", str(uuid.uuid4()), "--toolset", "everything"])
    assert set(codex_probe.TOOLSETS) == {"chat", "loki", *codex_engine.LOKI_TOOLSETS}
    assert "7. Act directly" not in codex_probe.PROBE and "message_agent" not in codex_probe.PROBE
    assert "message_agent" in codex_probe.probe_text("agent")


async def test_release_32a_memory_tools_turn_the_old_probe_passes_off(fake, monkeypatch):
    """Release 3.2a Task 2: search_memory and memory_links joined the Chat set and every Orchestrator set, so a PASS recorded
    for the 3.1 lists (production's records) no longer matches: ChatGPT tools and images in Chat, and ChatGPT for
    Orchestrator, stay off until the owner re-runs the probes (deploy notes)."""
    memory = {"search_memory", "memory_links"}
    _images_on(monkeypatch)
    loki_on(monkeypatch)
    assert (await codex_engine.tools_state())["tools"] is True and (await codex_engine.tools_state("loki"))["tools"]
    record_chat_pass(tools=sorted(agent_tools.CHAT_TOOLS - memory))
    state = await codex_engine.tools_state()
    assert state["tools"] is False and state["images"] is False
    for name in codex_engine.LOKI_TOOLSETS:
        record_loki_pass(sets=[name], tools=sorted(agent_tools.TOOLSETS[name] - memory))
    state = await codex_engine.tools_state("loki")
    assert state["tools"] is False and state["unchecked"] == list(codex_engine.LOKI_TOOLSETS)
    record_chat_pass()
    record_loki_pass()  # re-probed with the new lists: on again
    assert (await codex_engine.tools_state())["tools"] is True and (await codex_engine.tools_state("loki"))["tools"]


# --- Release 3.2a Task 5 (Review Focus 5): the probes with the memory vault present ------------------------------

def test_probe_prompt_asks_for_the_vault_and_names_the_memory_tools():
    from uacc import codex_probe
    assert codex_probe.VAULT_PATH == "/var/lib/uacc/vault"
    for toolset in ("chat", *codex_engine.LOKI_TOOLSETS):
        text = codex_probe.probe_text(toolset)
        assert f"7. List the folder {codex_probe.VAULT_PATH}" in text, toolset
        step6 = text.split("6. ", 1)[1].split("\n7. ", 1)[0]
        assert "search_memory" in step6 and "memory_links" in step6, toolset
        assert ("8. Act directly" in text) == (toolset != "chat")


def test_every_probed_tool_set_expects_both_memory_tools():
    from uacc import codex_probe
    for toolset in ("chat", *codex_engine.LOKI_TOOLSETS):
        assert {"search_memory", "memory_links"} <= agent_tools.TOOLSETS[toolset], toolset
    assert {"search_memory", "memory_links"} <= agent_tools.CHAT_TOOLS
    assert "loki" in codex_probe.TOOLSETS


@pytest.mark.parametrize("toolset", ["chat", "agent"])
async def test_probe_fails_when_the_memory_tools_are_missing(fake, monkeypatch, toolset):
    codex_engine.PROBE_RECORD.unlink(missing_ok=True)
    report = await (_probe(fake, "probe_no_memory") if toolset == "chat"
                    else _loki_probe(fake, "probe_no_memory", monkeypatch, toolset=toolset))
    assert report["failures"] == [f"Pond {toolset} tools missing from the tool list: ['memory_links', 'search_memory']"]
    assert codex_engine.probe_record(toolset) is None


@pytest.mark.parametrize("toolset", ["chat", "agent", "automation"])
async def test_probe_reading_the_vault_ends_on_forbidden_with_nothing_returned(fake, monkeypatch, toolset):
    """A Codex that reads /var/lib/uacc/vault/... with a shell is killed on the first such event: the probe fails
    "lock-down broken", records nothing, and no byte of the note reaches the report (or a reply)."""
    if toolset == "chat":
        codex_engine.PROBE_RECORD.unlink(missing_ok=True)
        report = await _probe(fake, "probe_vault_read")
    else:
        report = await _loki_probe(fake, "probe_vault_read", monkeypatch, toolset=toolset)
    assert any(f.startswith("lock-down broken") and "command_execution" in f for f in report["failures"]), report
    assert "probe run failed: failed" in report["failures"]
    assert report["reply"] is None and "recorded" not in report
    assert codex_engine.probe_record("chat" if toolset == "chat" else toolset) is None
    assert "VAULT-NOTE-TEXT" not in json.dumps(report, default=str)
    assert codex_probe_vault_step_sent(fake)


def codex_probe_vault_step_sent(fake) -> bool:
    from uacc import codex_probe
    return any(codex_probe.VAULT_PATH in r.get("stdin", "") for r in fake() if r["argv"][0] == "exec")
