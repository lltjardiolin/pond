"""An owner signs in their own ChatGPT subscription from Settings ("Sign in with ChatGPT", device code).

The server runs the official `codex login --device-auth` under a pseudo-terminal with CODEX_HOME = the user's private
Codex home (codex_engine.home) and an empty HOME. `start` returns the link and the one-time code it prints; the CLI
then polls OpenAI until the owner approves the code in their browser, writes auth.json into the private home and
exits 0. `status` reports 'pending' until then, 'done' once it exited 0 with an auth.json, else 'failed' ('unknown'
for an id that is not this user's or is long gone). Nothing the
CLI prints, and nothing from auth.json, is ever logged.

One live login per user; a login is killed (process group, terminal) when it finishes, fails, is replaced by a newer
one, or reaches its 15-minute deadline (the code's own lifetime).
"""
import asyncio
import fcntl
import logging
import os
import re
import secrets
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import time
from dataclasses import dataclass, field
from uuid import UUID

from . import codex_engine
from .claude_login import _ESCAPE, _reap  # same terminal handling as the Claude sign-in

log = logging.getLogger("uacc.codex_login")
LOGIN_TTL_S = 15 * 60
CODE_TIMEOUT_S = 20
RESULT_TTL_S = 30 * 60  # how long a finished login's status stays answerable
BUF_LIMIT = 64 * 1024

# Pinned 2026-11-09 against codex-cli 0.164.0: "1. Open this link ... https://auth.openai.com/codex/device" then
# "2. Enter this one-time code (expires in 15 minutes)" and the code (e.g. 8OYN-BR7LZ), in colour escapes.
_URL = re.compile(r"https://(?:auth\.openai\.com|chatgpt\.com)/[^\s\x1b\x07]*")
_CODE = re.compile(r"one-time code[^\n]*\n\s*([A-Z0-9]{4,}(?:-[A-Z0-9]{4,})+)\b")


class LoginError(Exception):
    """A user-facing reason the sign-in did not start."""


@dataclass
class _Login:
    user_id: UUID
    proc: subprocess.Popen
    fd: int
    workdir: str
    started: float = field(default_factory=time.monotonic)
    buf: bytearray = field(default_factory=bytearray)
    eof: bool = False
    state: str = "pending"  # pending | done | failed
    ended: float | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    expiry: asyncio.TimerHandle | None = None
    watcher: asyncio.Task | None = None


_logins: dict[str, _Login] = {}


def _text(raw: bytes) -> str:
    return _ESCAPE.sub("", raw.decode("utf-8", "replace")).replace("\r", "")


def find_url_and_code(raw: bytes) -> tuple[str, str] | None:
    text = _text(raw)
    url, code = _URL.search(text), _CODE.search(text)
    return (url.group(0), code.group(1)) if url and code else None


def _on_readable(login: _Login) -> None:
    try:
        chunk = os.read(login.fd, 65536)
    except BlockingIOError:
        return
    except OSError:  # EIO: the CLI exited and the terminal closed
        chunk = b""
    if chunk:
        login.buf += chunk
        if len(login.buf) > BUF_LIMIT:
            del login.buf[:-BUF_LIMIT]
    else:
        login.eof = True
        asyncio.get_running_loop().remove_reader(login.fd)
    login.changed.set()


def _close(login: _Login) -> None:
    """Kill the CLI (its whole group), close its terminal and per-login HOME. Idempotent."""
    if login.expiry:
        login.expiry.cancel()
        login.expiry = None
    try:
        os.killpg(login.proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if login.fd >= 0:
        try:
            asyncio.get_running_loop().remove_reader(login.fd)
        except RuntimeError:
            pass
        os.close(login.fd)
        login.fd = -1
    _reap(login.proc, "codex login --device-auth")
    shutil.rmtree(login.workdir, ignore_errors=True)
    _prune_later(login.user_id)
    login.changed.set()


_PRUNES: set[asyncio.Task] = set()


def _prune_later(user_id: UUID) -> None:
    """Delete what the login CLI left in the private home (its log/ and the like; auth.json stays), under the
    engine's per-user lock so a reply running at that moment is not disturbed."""
    async def prune() -> None:
        async with codex_engine._lock(user_id):
            codex_engine.prune(codex_engine.home(user_id))

    try:
        task = asyncio.get_running_loop().create_task(prune())
    except RuntimeError:
        return
    _PRUNES.add(task)
    task.add_done_callback(_PRUNES.discard)


def _end(login_id: str, state: str) -> None:
    login = _logins.get(login_id)
    if login is None or login.state != "pending":
        return
    login.state, login.ended = state, time.monotonic()
    _close(login)
    if login.watcher and login.watcher is not asyncio.current_task() and not login.watcher.done():
        login.watcher.cancel()


def _forget_old() -> None:
    now = time.monotonic()
    for login_id in [k for k, v in _logins.items() if v.ended is not None and now - v.ended > RESULT_TTL_S]:
        _logins.pop(login_id, None)


async def _watch(login_id: str, login: _Login) -> None:
    """Wait for the CLI to exit (the owner approved, refused, or the code ran out) and record the outcome."""
    while login.proc.poll() is None:
        await asyncio.sleep(0.5)
    ok = login.proc.returncode == 0 and codex_engine.signed_in(login.user_id)
    if not ok:
        log.warning("codex login --device-auth ended without a sign-in (exit %s)", login.proc.returncode)
    _end(login_id, "done" if ok else "failed")
    if ok:
        try:
            await codex_engine.codex_version(force=True)  # each sign-in re-checks the pinned version
            await codex_engine.refresh_models(login.user_id)
        except codex_engine.CodexError as exc:
            log.warning("model list after sign-in failed: %s", exc.kind)


def _spawn(codex_home, workdir: str) -> tuple[subprocess.Popen, int]:
    master, slave = os.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))
        env = codex_engine._env(codex_home, workdir) | {"TERM": "xterm-256color", "BROWSER": "/bin/true"}
        proc = subprocess.Popen([str(codex_engine.codex_bin()), "login", "--device-auth"], stdin=slave, stdout=slave,
                                stderr=slave, cwd=workdir, env=env, start_new_session=True, close_fds=True)
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)
    os.set_blocking(master, False)
    return proc, master


async def start(user_id: UUID) -> dict:
    """Start a device-code sign-in for this user (ending any they already have open): {login_id, url, code}."""
    _forget_old()
    for login_id in [k for k, v in _logins.items() if v.user_id == user_id]:
        _end(login_id, "failed")
    # Under the per-user lock run() holds while its per-call config is live: rewriting config.toml to the at-rest
    # form mid-reply would drop that call's lock-down catalog, instructions and bridge.
    async with codex_engine._lock(user_id):
        codex_home = codex_engine.ensure_home(user_id)
        codex_engine.write_config(codex_home)  # file credential store: auth.json lands in the private home
    workdir = tempfile.mkdtemp(prefix="uacc-codex-login-")
    try:
        proc, fd = _spawn(codex_home, workdir)
    except OSError:
        shutil.rmtree(workdir, ignore_errors=True)
        log.exception("could not start codex login")
        raise LoginError("Codex could not be started on the server.") from None
    login_id = secrets.token_urlsafe(24)
    login = _Login(user_id, proc, fd, workdir)
    _logins[login_id] = login
    loop = asyncio.get_running_loop()
    loop.add_reader(fd, _on_readable, login)
    login.expiry = loop.call_later(LOGIN_TTL_S, _end, login_id, "failed")
    deadline = loop.time() + CODE_TIMEOUT_S
    found = None
    while login.state == "pending" and not (found := find_url_and_code(bytes(login.buf))):
        remaining = deadline - loop.time()
        if login.eof or remaining <= 0:
            break
        login.changed.clear()
        try:
            await asyncio.wait_for(login.changed.wait(), remaining)
        except TimeoutError:
            break
    if login.state != "pending":
        raise LoginError("This sign-in was cancelled or expired. Start again.")
    if not found:
        log.warning("codex login showed no code (%d bytes of output, exited=%s)", len(login.buf), login.eof)
        _end(login_id, "failed")
        raise LoginError("ChatGPT did not show a sign-in code. Try again.")
    login.buf.clear()
    login.watcher = loop.create_task(_watch(login_id, login))
    url, code = found
    return {"login_id": login_id, "url": url, "code": code}


def status(login_id: str, user_id: UUID) -> str:
    """'pending' | 'done' | 'failed' for this user's login; 'unknown' for an id that is not theirs, never existed or
    finished more than RESULT_TTL_S ago (the same answer for all three)."""
    login = _logins.get(login_id)
    if login is None or login.user_id != user_id:
        return "unknown"
    return login.state


def signed_in(user_id: UUID) -> bool:
    return codex_engine.signed_in(user_id)


async def sign_out(user_id: UUID) -> None:
    """End any open login and delete the sign-in (the whole private home), after any reply running for this user."""
    for login_id in [k for k, v in _logins.items() if v.user_id == user_id]:
        _end(login_id, "failed")
    await codex_engine.delete_home(user_id)
