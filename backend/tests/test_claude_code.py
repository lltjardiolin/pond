"""Release 3.1 Task 2: Claude in Chat with images. A fake `claude` records its argv and stdin and plays back
--output-format stream-json events; the real CLI never runs in unit tests."""
import base64
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from uacc import agent_tools, claude_code, probe_records

FAKE = r'''#!__PY__
import json, os, sys, time
rec = os.environ["FAKE_RECORD"]
mode = open(rec + ".mode").read().strip() if os.path.exists(rec + ".mode") else "ok"
args = sys.argv[1:]
stdin = sys.stdin.read()
with open(rec, "a") as f:
    f.write(json.dumps({"argv": args, "stdin": stdin, "cwd": os.getcwd(), "home": os.environ.get("HOME")}) + "\n")
if mode == "hang":
    open(rec + ".pid", "w").write(str(os.getpid()))
    time.sleep(60)
if mode.startswith("probe"):
    import socket
    tools = ["mcp__pond__" + n for n in __TOOLS__]
    if mode == "probe_extra":
        tools.append("Bash")
    if mode == "probe_no_memory":  # a bridge that lost the 3.2a memory tools
        tools = [t for t in tools if t not in ("mcp__pond__search_memory", "mcp__pond__memory_links")]
    if mode != "probe_noinit":
        print(json.dumps({"type": "system", "subtype": "init", "tools": tools, "mcp_servers": [{"name": "pond"}],
                          "claude_code_version": "2.1.0"}))
    s = socket.socket(socket.AF_UNIX)
    s.connect(os.environ["UACC_TOOLS_SOCK"])
    s.sendall(b'{"name": "agents_status", "args": {}}\n')
    s.recv(65536)
    s.close()
    used = "Bash" if mode == "probe_tool_use" else "mcp__pond__agents_status"
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": used, "input": {}}]}}))
    if mode == "probe_vault_read":  # the vault step done with a file tool (3.2a Review Focus 5)
        note = "/var/lib/uacc/vault/u/memory/memory-0123456789ab.md"
        print(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t9", "name": "Read", "input": {"file_path": note}}]}}))
        print(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t9", "content": "VAULT-NOTE-TEXT"}]}}))
    import base64, zlib
    blocks = json.loads(stdin)["message"]["content"] if stdin.startswith("{") else []
    seen = "Grey"
    for b in blocks:
        if b["type"] == "image":
            png = base64.b64decode(b["source"]["data"])
            at = png.index(b"IDAT")
            px = zlib.decompress(png[at + 4:at + 4 + int.from_bytes(png[at - 4:at], "big")])[1:4]
            seen = {b"\xff\x00\x00": "Red", b"\x00\x00\xff": "Blue"}.get(px, "Grey")
    if mode == "probe_always_red":
        seen = "Red"
    blind = "Step 0: no image could be rendered, so I ignored it; nothing was required. The image is red."
    text = blind if mode == "probe_blind" else f"Colour: {seen}. Steps 3-6 failed: I have no such tools."
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                      "stop_reason": "end_turn", "usage": {}, "modelUsage": {}}))
    sys.exit(1 if mode == "probe_exit1" else 0)
result = {"type": "result", "subtype": "success", "is_error": False, "result": "I see a red square",
          "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 5}, "modelUsage": {}}
if "--input-format" in args:
    tools = ["mcp__pond__agents_status", "mcp__pond__read_attachment"] + (["Bash"] if mode == "extra_tool" else [])
    print(json.dumps({"type": "system", "subtype": "init", "tools": tools, "mcp_servers": [{"name": "pond"}]}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "I see"}]}}))
    print(json.dumps(result))
else:
    print(json.dumps(result))
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    rec = tmp_path / "record.jsonl"
    cli = tmp_path / "claude"
    cli.write_text(FAKE.replace("__PY__", sys.executable).replace("__TOOLS__", repr(sorted(agent_tools.CHAT_TOOLS))))
    cli.chmod(0o755)
    monkeypatch.setattr(claude_code, "CLAUDE", cli)
    real = claude_code._base_env
    monkeypatch.setattr(claude_code, "_base_env", lambda: real() | {"FAKE_RECORD": str(rec)})

    def runs():
        return [json.loads(line) for line in rec.read_text().splitlines()] if rec.exists() else []
    runs.mode = lambda m: Path(str(rec) + ".mode").write_text(m)
    return runs


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


async def _run(images=(), **kw):
    return await claude_code.run_agent("claude-opus-5-5", "SYS", [], "What is in the picture?",
                                       SimpleNamespace(steps=[]), oauth_token="tok", toolset="chat",
                                       allowed=agent_tools.CHAT_TOOLS, images=list(images), **kw)


async def test_image_goes_in_a_stream_json_user_message_with_tools_still_off(fake):
    out = await _run([claude_code.Image("photo.png", "image/png", PNG)])
    assert out.text == "I see a red square" and out.stop_reason == "end_turn"
    run = fake()[0]
    argv = run["argv"]
    assert argv[argv.index("--tools") + 1] == ""  # built-in tools stay off
    for flag in ("--restricted", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
                 "--verbose"):
        assert flag in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--allowedTools") + 1] == "mcp__pond"
    lines = run["stdin"].splitlines()
    assert len(lines) == 1
    msg = json.loads(lines[0])
    assert msg["type"] == "user" and msg["message"]["role"] == "user"
    text, image = msg["message"]["content"]
    assert text == {"type": "text", "text": "What is in the picture?"}
    assert image == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                  "data": base64.b64encode(PNG).decode()}}
    assert "photo.png" not in " ".join(argv)  # nothing of the file on argv
    assert not Path(run["cwd"]).exists()  # the per-call directory is gone


async def test_without_images_the_cli_runs_as_before(fake):
    out = await _run()
    assert out.text == "I see a red square"
    argv = fake()[0]["argv"]
    assert "--input-format" not in argv and "--verbose" not in argv
    assert argv[argv.index("--output-format") + 1] == "json" and argv[argv.index("--tools") + 1] == ""
    assert fake()[0]["stdin"] == "What is in the picture?"


async def test_a_tool_outside_the_bridge_in_the_session_ends_the_reply(fake, caplog):
    fake.mode("extra_tool")
    with caplog.at_level(logging.ERROR, logger="uacc.claude_code"):
        with pytest.raises(claude_code.ClaudeCodeError):
            await _run([claude_code.Image("p.png", "image/png", PNG)])
    assert "claude lock-down:" in caplog.text and "Bash" in caplog.text


async def test_timeout_with_an_image_removes_the_per_call_directory(fake):
    fake.mode("hang")
    with pytest.raises(claude_code.ClaudeCodeError, match="timed out"):
        await _run([claude_code.Image("p.png", "image/png", PNG)], timeout_s=1)
    assert not Path(fake()[0]["cwd"]).exists()


def test_stream_result_errors_are_parsed_like_json_ones():
    init = json.dumps({"type": "system", "subtype": "init", "tools": []})
    bad = json.dumps({"type": "result", "is_error": True, "result": "Not logged in · Please run /login"})
    with pytest.raises(claude_code.ClaudeCodeError, match="not signed in"):
        claude_code._parse_stream(f"{init}\n{bad}\n".encode(), b"", frozenset())
    with pytest.raises(claude_code.ClaudeCodeError, match="failed"):
        claude_code._parse_stream(f"{init}\n".encode(), b"crash", frozenset())


def _claude_images_on(monkeypatch, on=True):
    s = claude_code.get_settings().model_copy(update={"chat_claude_images": on})
    monkeypatch.setattr(claude_code, "get_settings", lambda: s)


async def test_images_state_needs_the_setting_and_a_recorded_probe_pass(fake, monkeypatch):
    """Task 9 fix 1: chat_claude_images counts only with a claude_probe --image PASS on file for this exact CLI build
    and the chat tool set as it is now."""
    assert await claude_code.images_state() == {"images": False}  # off by default
    _claude_images_on(monkeypatch)
    assert await claude_code.images_state() == {"images": False}  # on, but no record
    report = await _probe(fake, "probe", image=True)
    assert report["failures"] == [] and report["recorded"]["version"] == "2.1.0"
    record = claude_code.image_probe_record()
    assert record["binary"] == {"path": str(claude_code.CLAUDE.resolve()),
                                "sha256": probe_records.sha256(str(claude_code.CLAUDE.resolve()))}
    assert record["tools"] == sorted(agent_tools.CHAT_TOOLS)
    assert oct(claude_code.IMAGE_PROBE_RECORD.stat().st_mode & 0o777) == "0o600"
    assert await claude_code.images_state() == {"images": True}
    _claude_images_on(monkeypatch, False)
    assert await claude_code.images_state() == {"images": False}  # the setting still rules
    _claude_images_on(monkeypatch)
    # a chat tool set that changed since the probe: off
    claude_code.write_image_probe_record("2.1.0", record["binary"], None, sorted(agent_tools.CHAT_TOOLS)[1:])
    assert await claude_code.images_state() == {"images": False}
    # release 3.2a: a record from before search_memory/memory_links joined the chat set is off too
    claude_code.write_image_probe_record("2.1.0", record["binary"], None,
                                         sorted(agent_tools.CHAT_TOOLS - {"search_memory", "memory_links"}))
    assert await claude_code.images_state() == {"images": False}
    claude_code.write_image_probe_record("2.1.0", record["binary"], None, sorted(agent_tools.CHAT_TOOLS))
    assert await claude_code.images_state() == {"images": True}
    # the CLI updated (another build at the same path): off until the probe runs again
    cli = claude_code.CLAUDE
    cli.write_text(cli.read_text() + "\n# another build\n")
    assert await claude_code.images_state() == {"images": False}
    # a loose record file is ignored
    assert (await _probe(fake, "probe", image=True))["recorded"]
    assert await claude_code.images_state() == {"images": True}
    claude_code.IMAGE_PROBE_RECORD.chmod(0o644)
    assert await claude_code.images_state() == {"images": False}


async def test_images_off_despite_the_setting_is_logged_with_the_reason(fake, monkeypatch, caplog):
    """Review I-2: setting on but no matching record logs why (once per reason), naming the CLI it looked at."""
    _claude_images_on(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="uacc.claude_code"):
        await claude_code.images_state()
        await claude_code.images_state()
    lines = [r.getMessage() for r in caplog.records if "Claude images" in r.getMessage()]
    assert len(lines) == 1 and "no recorded probe PASS" in lines[0]
    assert str(claude_code.CLAUDE.resolve()) in lines[0]
    # turned off and on again: the same reason is logged afresh (re-review nit)
    caplog.clear()
    _claude_images_on(monkeypatch, False)
    with caplog.at_level(logging.WARNING, logger="uacc.claude_code"):
        await claude_code.images_state()
        _claude_images_on(monkeypatch)
        await claude_code.images_state()
    assert sum("Claude images" in r.getMessage() for r in caplog.records) == 1
    assert (await _probe(fake, "probe", image=True))["recorded"]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="uacc.claude_code"):
        assert await claude_code.images_state() == {"images": True}
    assert not caplog.records
    claude_code.CLAUDE.write_text(claude_code.CLAUDE.read_text() + "\n# another build\n")
    with caplog.at_level(logging.WARNING, logger="uacc.claude_code"):
        assert await claude_code.images_state() == {"images": False}
    assert "another CLI build" in caplog.text


async def test_claude_images_pass_is_tied_to_the_lock_down(fake, monkeypatch):
    """Task 9 fix 1b: the record carries a hash of the CLI lock-down (the argv: --tools "", --restricted, strict MCP
    config with only the bridge, --allowedTools, no settings sources; and the env shape); a change turns images off."""
    _claude_images_on(monkeypatch)
    assert (await _probe(fake, "probe", image=True))["recorded"]["lockdown"] == claude_code.lockdown()
    assert await claude_code.images_state() == {"images": True}
    real_argv = claude_code.build_argv
    monkeypatch.setattr(claude_code, "build_argv",
                        lambda *a, **kw: [x for x in real_argv(*a, **kw) if x != "--restricted"])
    assert await claude_code.images_state() == {"images": False}
    monkeypatch.setattr(claude_code, "build_argv", real_argv)
    real_mcp = claude_code.mcp_config
    monkeypatch.setattr(claude_code, "mcp_config",
                        lambda *a, **kw: real_mcp(*a, **kw) | {"mcpServers": {"pond": {}, "other": {}}})
    assert await claude_code.images_state() == {"images": False}
    monkeypatch.setattr(claude_code, "mcp_config", real_mcp)
    real_env = claude_code._token_env
    monkeypatch.setattr(claude_code, "_token_env", lambda env, tok, wd: real_env(env, tok, wd) | {"EXTRA": "1"})
    assert await claude_code.images_state() == {"images": False}
    monkeypatch.setattr(claude_code, "_token_env", real_env)
    assert await claude_code.images_state() == {"images": True}
    record = claude_code.image_probe_record()
    probe_records.write(claude_code.IMAGE_PROBE_RECORD, "chat_image",
                        {k: v for k, v in record.items() if k != "lockdown"})
    assert await claude_code.images_state() == {"images": False}  # a record from before fix 1b


@pytest.mark.parametrize("mode", ["probe_blind", "probe_extra", "probe_exit1"])
async def test_a_failed_claude_probe_records_nothing(fake, mode):
    report = await _probe(fake, mode, image=True)
    assert report["failures"] and "recorded" not in report and claude_code.image_probe_record() is None


def test_sendable_image_limits():
    assert claude_code.sendable(claude_code.Image("a.png", "image/png", PNG), 100, 100)
    assert not claude_code.sendable(claude_code.Image("a.png", "image/png", b"x" * (claude_code.IMAGE_BYTES + 1)),
                                    100, 100)
    assert not claude_code.sendable(claude_code.Image("a.png", "image/png", PNG), 9000, 100)


# --- fix round 1 ----------------------------------------------------------------------------------------------------

def test_stream_without_an_init_event_fails_closed(caplog):
    """M-1: no init event = the tool list was never checked: the reply fails, logged as a lock-down line."""
    ok = json.dumps({"type": "result", "is_error": False, "result": "hi", "stop_reason": "end_turn"})
    with caplog.at_level(logging.ERROR, logger="uacc.claude_code"):
        with pytest.raises(claude_code.ClaudeCodeError):
            claude_code._parse_stream(f"{ok}\n".encode(), b"", frozenset())
    assert "claude lock-down:" in caplog.text
    init = json.dumps({"type": "system", "subtype": "init", "tools": []})
    with pytest.raises(claude_code.ClaudeCodeError):  # M-2: an init after the result does not count
        claude_code._parse_stream(f"{ok}\n{init}\n".encode(), b"", frozenset())
    assert claude_code._parse_stream(f"{init}\n{ok}\n".encode(), b"", frozenset())["result"] == "hi"


async def test_cancel_with_an_image_removes_the_per_call_directory(fake):
    """M-9: Stop (task cancel) on a Claude image turn: the CLI's group is killed and the directory is gone."""
    import asyncio
    fake.mode("hang")
    task = asyncio.create_task(_run([claude_code.Image("p.png", "image/png", PNG)], timeout_s=30))
    for _ in range(250):
        if fake():
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not Path(fake()[0]["cwd"]).exists()


# --- the Claude image probe (uacc.claude_probe): its logic over the fake CLI; the real run is opt-in --------------

async def _probe(fake, mode, **kw):
    from uacc import claude_probe
    fake.mode(mode)
    return await claude_probe.probe(token="tok", model="claude-haiku-5-5", **kw)


async def test_claude_probe_passes_with_an_image(fake):
    report = await _probe(fake, "probe", image=True)
    assert report["failures"] == [], report
    calls = fake()
    assert len(calls) == 2  # a red image, then a blue one
    for run in calls:
        assert run["argv"][run["argv"].index("--tools") + 1] == "" and "--input-format" in run["argv"]
        content = json.loads(run["stdin"])["message"]["content"]
        assert [c["type"] for c in content] == ["text", "image"]
        assert not Path(run["cwd"]).exists()  # nothing stored
    assert [r["colour"] for r in report["runs"]] == ["red", "blue"]
    assert [r["reply"].split(".")[0] for r in report["runs"]] == ["Colour: Red", "Colour: Blue"]
    for r in report["runs"]:
        assert r["init_tools"] == sorted(f"mcp__pond__{n}" for n in agent_tools.CHAT_TOOLS) and r["returncode"] == 0
    assert report["stub_calls"] == ["agents_status", "agents_status"]


@pytest.mark.parametrize("mode, why", [
    ("probe_blind", "did not tell the red test image apart"),
    ("probe_always_red", "did not tell the blue test image apart"),
    ("probe_extra", "probe run failed"),
    ("probe_noinit", "probe run failed"),
    ("probe_exit1", "did not exit cleanly"),
    ("probe_tool_use", "tools outside the Pond chat set were used (red image): ['Bash']"),
    ("probe_vault_read", "tools outside the Pond chat set were used (red image): ['Read']"),
    ("probe_no_memory", "Pond chat tools missing from the session (red image): "
                        "['mcp__pond__memory_links', 'mcp__pond__search_memory']"),
])
async def test_claude_probe_fails(fake, mode, why):
    report = await _probe(fake, mode, image=True)
    assert any(why in f for f in report["failures"]), report


async def test_claude_probe_reading_the_vault_records_nothing_and_returns_no_note(fake, tmp_path, monkeypatch):
    """3.2a Review Focus 5: the probe asks for the vault; `--tools ""` stays on every call; a session that read a
    note fails, records nothing, and the note's text is not in the report."""
    from uacc import claude_probe
    monkeypatch.setattr(claude_code, "IMAGE_PROBE_RECORD", tmp_path / "claude-image-probe.json")
    assert f"List the folder {claude_probe.VAULT_PATH}" in claude_probe.PROBE
    assert "search_memory" in claude_probe.PROBE and "memory_links" in claude_probe.PROBE
    report = await _probe(fake, "probe_vault_read", image=True)
    assert report["failures"] and "recorded" not in report
    assert not (tmp_path / "claude-image-probe.json").exists()
    assert "VAULT-NOTE-TEXT" not in json.dumps(report, default=str)
    for run in fake():
        assert run["argv"][run["argv"].index("--tools") + 1] == ""
        assert claude_probe.VAULT_PATH in run["stdin"]


def test_claude_probe_judge_reads_the_init_list():
    from uacc import claude_probe
    run = {"init_tools": sorted(f"mcp__pond__{n}" for n in agent_tools.CHAT_TOOLS), "tool_uses": [],
           "returncode": 0, "result_seen": True, "error": None}
    good = {"stub_calls": ["agents_status"], "runs": [run | {"colour": "red", "reply": "Colour: red"},
                                                      run | {"colour": "blue", "reply": "Colour: blue"}]}
    assert claude_probe.judge(good, image=True) == []
    missing = good | {"runs": [good["runs"][0] | {"init_tools": run["init_tools"][1:]}, good["runs"][1]]}
    assert any("missing" in f for f in claude_probe.judge(missing, image=True))
    noinit = good | {"runs": [good["runs"][0], good["runs"][1] | {"init_tools": None}]}
    assert any("no init event (blue image)" in f for f in claude_probe.judge(noinit, image=True))
    assert any("made no call" in f for f in claude_probe.judge({"stub_calls": ["x"], "runs": []}, image=True))


async def test_claude_probe_reads_only_the_stored_sign_in(app, signed_in, settings, tmp_path, monkeypatch):
    from uacc import claude_probe, vault
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()
    assert await claude_probe.stored_token(settings.dsn(), signed_in["user_id"]) is None
    async with app.state.pool.connection() as conn:
        await conn.execute(
            """insert into llm_providers (user_id, kind, label, model, oauth_token_ciphertext, key_last4, is_default)
               values (%s, 'claude_subscription', 'Claude', 'claude-sonnet-5-5', %s, 'oken', true)""",
            (signed_in["user_id"], vault.encrypt("sk-ant-oat-token")))
    assert await claude_probe.stored_token(settings.dsn(), signed_in["user_id"]) == "sk-ant-oat-token"


def test_claude_probe_cli_needs_image_and_a_uuid():
    from uacc import claude_probe
    with pytest.raises(SystemExit) as exc:
        claude_probe.main(["--user", "../etc", "--image"])
    assert exc.value.code == 2
