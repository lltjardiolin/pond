"""Signing in your own Claude subscription: `claude setup-token` driven under a pseudo-terminal, the token stored
encrypted and handed to the CLI only through its environment. A fake CLI stands in for the real one."""
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

from uacc import claude_code, claude_login, vault
from uacc.api import orchestrator_routes

H = {"x-uacc-request": "1"}
TOKEN = "sk-ant-oat01-" + "Ab3_-" * 9 + "Zq9w"
GOOD_CODE = "good-code#state123"
URL = "https://claude.com/cai/oauth/authorize?code=true&client_id=x&scope=user%3Ainference&state=abc"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """A stand-in for `claude setup-token`: draws like the real TUI (escape codes, an OSC 8 link), reads the pasted
    code from its terminal, prints the token. It records its argv, HOME and whether stdin is a terminal."""
    record = tmp_path / "record.jsonl"
    script = tmp_path / "claude"
    script.write_text(f"""#!{sys.executable}
import json, os, sys
with open({str(record)!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "home": os.environ.get("HOME"), "tty": os.isatty(0),
                        "env": sorted(os.environ)}}) + "\\n")
import time
while os.path.exists({str(tmp_path / "slow")!r}):  # test switch: hold the link back
    time.sleep(0.05)
sys.stdout.write("\\x1b[38;5;174mWelcome\\x1b[9Gto Claude Code\\x1b[39m\\r\\n")
sys.stdout.write("\\x1b]8;id=x;{URL}\\x07\\x1b[38;5;246m{URL}\\x1b[39m\\x1b]8;;\\x07\\r\\n")
sys.stdout.write("\\x1b[2GPaste\\x1b[8Gcode here if prompted >")
sys.stdout.flush()
code = input()
if os.path.exists({str(tmp_path / "hang")!r}):  # test switch: never answer the code
    time.sleep(60)
if code.strip() != {GOOD_CODE!r}:
    print("OAuth error: invalid code")
    sys.exit(1)
print("\\x1b[32mLong-lived authentication token created successfully!\\x1b[39m")
print("Your OAuth token (valid for 1 year):\\r\\n\\x1b[1m{TOKEN}\\x1b[22m\\r\\nStore this token securely.")
""")
    script.chmod(0o755)
    monkeypatch.setattr(claude_code, "CLAUDE", script)

    runs_dir = tmp_path

    def runs():
        return [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []
    runs.dir = runs_dir
    return runs


async def test_login_flow_stores_encrypted_token(app, client, signed_in, fake_cli):
    r = await client.post("/api/v2/orchestrator/claude-login/start", headers=H)
    assert r.status_code == 200, r.text
    started = r.json()
    assert started["url"] == URL and started["login_id"]
    run = fake_cli()[0]
    assert run["argv"] == ["setup-token"] and run["tty"]
    assert run["home"] != str(Path.home()) and os.path.isdir(run["home"])  # a fresh temp HOME, kept until finish
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in run["env"]

    r = await client.post("/api/v2/orchestrator/claude-login/finish", headers=H,
                          json={"login_id": started["login_id"], "code": GOOD_CODE})
    assert r.status_code == 200, r.text
    assert "sk-ant" not in r.text and "ciphertext" not in r.text
    provider = r.json()["provider"]
    assert provider["kind"] == "claude_subscription" and provider["signed_in"] is True
    assert provider["key_last4"] == TOKEN[-4:] and provider["is_default"] is True
    assert not os.path.exists(run["home"])  # the CLI's HOME is removed after finish

    async with app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            "select * from llm_providers where user_id = %s and disabled_at is null", (signed_in["user_id"],))).fetchall()
    assert len(rows) == 1
    assert TOKEN.encode() not in bytes(rows[0]["oauth_token_ciphertext"])
    assert vault.decrypt(rows[0]["oauth_token_ciphertext"]) == TOKEN
    assert orchestrator_routes.provider_secret(rows[0]) == TOKEN
    listing = (await client.get("/api/v2/orchestrator/providers")).text
    assert "sk-ant" not in listing and '"signed_in":true' in listing

    # Signing in again updates the same provider instead of adding another.
    started = (await client.post("/api/v2/orchestrator/claude-login/start", headers=H)).json()
    r = await client.post("/api/v2/orchestrator/claude-login/finish", headers=H,
                          json={"login_id": started["login_id"], "code": GOOD_CODE})
    assert r.status_code == 200 and r.json()["provider"]["id"] == provider["id"]

    # Removing the provider destroys the stored token.
    assert (await client.delete(f"/api/v2/orchestrator/providers/{provider['id']}", headers=H)).status_code == 200
    async with app.state.pool.connection() as conn:
        row = await (await conn.execute("select oauth_token_ciphertext from llm_providers where id = %s",
                                        (provider["id"],))).fetchone()
    assert row["oauth_token_ciphertext"] is None


async def test_wrong_login_id_or_other_user_refused(client, signed_in, fake_cli):
    user = signed_in["user_id"]
    r = await client.post("/api/v2/orchestrator/claude-login/finish", headers=H,
                          json={"login_id": "no-such-login", "code": GOOD_CODE})
    assert r.status_code == 400 and "start again" in r.json()["detail"].lower()

    started = await claude_login.start(user)
    with pytest.raises(claude_login.LoginError):  # another user cannot finish (or end) this login
        await claude_login.finish(started["login_id"], uuid.uuid4(), GOOD_CODE)
    assert await claude_login.finish(started["login_id"], user, GOOD_CODE) == TOKEN
    with pytest.raises(claude_login.LoginError):  # used up
        await claude_login.finish(started["login_id"], user, GOOD_CODE)

    # One live login per user: a second start ends the first.
    first = await claude_login.start(user)
    second = await claude_login.start(user)
    with pytest.raises(claude_login.LoginError):
        await claude_login.finish(first["login_id"], user, GOOD_CODE)
    homes = [run["home"] for run in fake_cli()]
    assert not os.path.exists(homes[-2])  # the first login's process and HOME are gone

    # A wrong code fails cleanly and ends the login.
    with pytest.raises(claude_login.LoginError, match="(?i)start again"):
        await claude_login.finish(second["login_id"], user, "wrong-code")
    assert not os.path.exists(homes[-1])
    with pytest.raises(claude_login.LoginError):  # a code with a line break could submit early: refused unsent
        await claude_login.finish((await claude_login.start(user))["login_id"], user, "a\nb")


async def test_token_is_passed_to_cli_env(app, client, signed_in, monkeypatch):
    async with app.state.pool.connection() as conn:
        signed = (await (await conn.execute(
            """insert into llm_providers (user_id, kind, label, model, oauth_token_ciphertext, key_last4, is_default)
               values (%s, 'claude_subscription', 'Mine', 'claude-opus-5-5', %s, %s, true) returning id""",
            (signed_in["user_id"], vault.encrypt(TOKEN), TOKEN[-4:]))).fetchone())["id"]
        server = (await (await conn.execute(
            """insert into llm_providers (user_id, kind, label, model) values (%s, 'claude_subscription', 'Server',
               'claude-opus-5-5') returning id""", (signed_in["user_id"],))).fetchone())["id"]
    seen = []

    class FakeProc:
        pid = 0

        async def communicate(self, stdin):
            return json.dumps({"is_error": False, "result": "OK", "stop_reason": "end_turn", "usage": {}}).encode(), b""

    async def fake_exec(*argv, cwd, env, **kw):
        seen.append({"argv": argv, "cwd": cwd, "env": env})
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    r = await client.post(f"/api/v2/orchestrator/providers/{signed}/test", headers=H)
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    r = await client.post(f"/api/v2/orchestrator/providers/{server}/test", headers=H)
    assert r.status_code == 200 and r.json()["ok"] is True, r.text

    mine, theirs = seen
    assert mine["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN and mine["env"]["HOME"] == mine["cwd"]
    assert not any(TOKEN in a for a in mine["argv"])
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in theirs["env"] and theirs["env"]["HOME"] == str(Path.home())

    listing = (await client.get("/api/v2/orchestrator/providers")).json()["data"]
    assert {p["label"]: p["signed_in"] for p in listing} == {"Mine": True, "Server": False}
    assert all("oauth_token_ciphertext" not in p for p in listing)


CANCELLED = "(?i)cancelled or expired.*start again"


async def test_replaced_waiting_start_returns_promptly(fake_cli):
    user = uuid.uuid4()
    (fake_cli.dir / "slow").touch()
    first = asyncio.create_task(claude_login.start(user))
    while len(fake_cli()) < 1:  # the first CLI is up and holding its link back
        await asyncio.sleep(0.05)
    (fake_cli.dir / "slow").unlink()
    t0 = asyncio.get_running_loop().time()
    second = await claude_login.start(user)  # replaces the first
    with pytest.raises(claude_login.LoginError, match=CANCELLED):
        await asyncio.wait_for(first, 3)
    assert asyncio.get_running_loop().time() - t0 < 3
    assert await claude_login.finish(second["login_id"], user, GOOD_CODE) == TOKEN


async def test_deadline_during_finish_returns_promptly(fake_cli, monkeypatch):
    user = uuid.uuid4()
    monkeypatch.setattr(claude_login, "LOGIN_TTL_S", 1.0)
    started = await claude_login.start(user)
    (fake_cli.dir / "hang").touch()
    t0 = asyncio.get_running_loop().time()
    with pytest.raises(claude_login.LoginError, match=CANCELLED):
        await asyncio.wait_for(claude_login.finish(started["login_id"], user, GOOD_CODE), 5)
    assert asyncio.get_running_loop().time() - t0 < 3
    assert not os.path.exists(fake_cli()[-1]["home"])


async def test_finish_does_not_write_to_discarded_login(fake_cli, monkeypatch):
    user = uuid.uuid4()
    started = await claude_login.start(user)
    fd = claude_login._logins[started["login_id"]].fd
    writes = []
    real_write = os.write

    def spy(f, data):
        if f == fd:
            writes.append(data)
        return real_write(f, data)

    monkeypatch.setattr(claude_login.os, "write", spy)
    task = asyncio.create_task(claude_login.finish(started["login_id"], user, GOOD_CODE))
    while not writes:  # the code is typed; finish now waits before Enter
        await asyncio.sleep(0.01)
    claude_login._discard(started["login_id"])  # e.g. the deadline fires
    with pytest.raises(claude_login.LoginError, match=CANCELLED):
        await asyncio.wait_for(task, 3)
    assert writes == [GOOD_CODE.encode()]  # no Enter written to the closed (maybe reused) fd


# --- final fix wave (release 1) ----------------------------------------------------------------------

def test_c3_token_at_end_of_output_is_found():
    assert claude_login._find_token(f"Your OAuth token:\r\n{TOKEN}".encode()) == TOKEN
    assert claude_login._find_token(f"{TOKEN}\r\n".encode()) == TOKEN
    assert claude_login._find_token(b"sk-ant-oat01-short") is None


async def test_c3_discard_never_waits_on_the_event_loop(tmp_path):
    import subprocess
    real = subprocess.Popen(["sleep", "30"], start_new_session=True)

    class Proc:  # the real child, but a blocking wait() fails the test
        pid = real.pid

        def poll(self):
            return real.poll()

        def wait(self, timeout=None):
            raise AssertionError("blocking wait on the event loop")

    master, slave = os.openpty()
    os.close(slave)
    home = tmp_path / "home"
    home.mkdir()
    claude_login._logins["c3"] = claude_login._Login(uuid.uuid4(), Proc(), master, str(home))
    claude_login._discard("c3")
    assert "c3" not in claude_login._logins and not home.exists()
    for _ in range(50):  # reaped in the background
        if real.poll() is not None:
            break
        await asyncio.sleep(0.05)
    assert real.poll() is not None


async def test_c3_token_split_across_reads_is_read_whole():
    login = claude_login._Login(uuid.uuid4(), None, -1, "/nonexistent")
    login.buf += TOKEN[:40].encode()

    async def rest():
        await asyncio.sleep(0.05)
        login.buf += TOKEN[40:].encode() + b"\r\n"
        login.changed.set()

    asyncio.get_running_loop().create_task(rest())
    partial = claude_login._find_token(bytes(login.buf))
    assert partial == TOKEN[:40]
    assert await claude_login._settled_token(login, partial) == TOKEN
