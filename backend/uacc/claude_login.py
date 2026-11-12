"""An owner signs in their own Claude subscription from Settings.

The server drives the official `claude setup-token` command under a pseudo-terminal (it is an interactive TUI) with a
fresh, empty HOME: `start` returns the sign-in link it prints, `finish` types the code the owner pasted back and reads
the long-lived token (`sk-ant-oat01-...`) it then prints. The token is returned to the caller only, to be stored
encrypted; it is never logged, and neither is the code or anything the CLI printed.

One live login per user; a login is killed (process group, terminal, HOME) when it finishes, fails, is replaced by a
newer one, or reaches its 10-minute deadline.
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
from dataclasses import dataclass, field
from uuid import UUID

from . import claude_code

log = logging.getLogger("uacc.claude_login")
LOGIN_TTL_S = 600
URL_TIMEOUT_S = 20
TOKEN_TIMEOUT_S = 60
BUF_LIMIT = 256 * 1024
COLUMNS = 1000  # wide enough that the TUI never wraps the link or the token

# Pinned 2026-11-08 against Claude Code v2.1.319: the link is https://claude.com/cai/oauth/authorize?... (printed
# both as an OSC 8 hyperlink and as text) followed by "Paste code here if prompted >". The other hosts are kept in
# case the CLI moves the page back.
_URL_HOSTS = r"(?:claude\.com|claude\.ai|platform\.claude\.com|console\.anthropic\.com)"
_OSC8_URL = re.compile(rb"\x1b\]8;[^;\x07\x1b]*;(https://" + _URL_HOSTS.encode() + rb"/[^\x07\x1b\s]+)(?:\x07|\x1b\\)")
_TEXT_URL = re.compile(r"https://" + _URL_HOSTS + r"/[^\s\x1b\x07]+")
_TOKEN = re.compile(r"(sk-ant-oat01-[A-Za-z0-9_\-]{20,})(?=[^A-Za-z0-9_\-]|$)")
TOKEN_SETTLE_S = 0.5  # a token at the very end of the output may still be arriving: wait this long for more
_CURSOR_MOVE = re.compile(r"\x1b\[[0-9;]*[GC]")  # the TUI draws spaces as cursor moves
_ESCAPE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")


class LoginError(Exception):
    """A user-facing reason the sign-in did not complete."""


CANCELLED = "This sign-in was cancelled or expired. Start again."


@dataclass
class _Login:
    user_id: UUID | None  # None once a finish attempt has begun
    proc: subprocess.Popen
    fd: int
    home: str
    buf: bytearray = field(default_factory=bytearray)
    eof: bool = False
    discarded: bool = False  # killed by a newer login, the deadline or a finish; waiters stop at once
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    expiry: asyncio.TimerHandle | None = None


_logins: dict[str, _Login] = {}


def _text(raw: bytes) -> str:
    return _ESCAPE.sub("", _CURSOR_MOVE.sub(" ", raw.decode("utf-8", "replace")))


def _find_url(raw: bytes) -> str | None:
    if m := _OSC8_URL.search(raw):
        return m.group(1).decode("ascii", "replace")
    m = _TEXT_URL.search(_text(raw))
    return m.group(0) if m else None


def _find_token(raw: bytes) -> str | None:
    m = _TOKEN.search(_text(raw))
    return m.group(1) if m else None


async def _settled_token(login: _Login, token: str) -> str:
    """A token that ends the buffer may be cut by a read boundary: unless the CLI has exited, give it a moment to
    finish printing and read the token again."""
    if login.eof or not _text(bytes(login.buf)).endswith(token):
        return token
    login.changed.clear()
    try:
        await asyncio.wait_for(login.changed.wait(), TOKEN_SETTLE_S)
    except TimeoutError:
        pass
    return _find_token(bytes(login.buf)) or token


def _reap(proc: subprocess.Popen, name: str = "claude setup-token") -> None:
    """Collect a killed CLI without blocking the event loop: poll it in the background for up to 5 s."""
    if proc.poll() is not None:
        return

    async def wait() -> None:
        for _ in range(50):
            await asyncio.sleep(0.1)
            if proc.poll() is not None:
                return
        log.warning("%s (pid %s) did not exit after SIGKILL", name, proc.pid)

    try:
        task = asyncio.get_running_loop().create_task(wait())
    except RuntimeError:  # no event loop (interpreter shutdown): the kill stands, the zombie is the OS's
        return
    _REAPERS.add(task)
    task.add_done_callback(_REAPERS.discard)


_REAPERS: set[asyncio.Task] = set()


def _on_readable(login: _Login) -> None:
    """Always drain the terminal, so a TUI redrawing while the owner signs in never blocks on a full pty."""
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


async def _read_until(login: _Login, find, timeout: float):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if found := find(bytes(login.buf)):
            return found
        remaining = deadline - loop.time()
        if login.eof or remaining <= 0:
            return None
        login.changed.clear()
        try:
            await asyncio.wait_for(login.changed.wait(), remaining)
        except TimeoutError:
            return None


def _discard(login_id: str) -> None:
    login = _logins.pop(login_id, None)
    if login is None:
        return
    login.discarded = login.eof = True
    login.changed.set()  # wake a start or finish waiting on this login so it returns now, not at its timeout
    if login.expiry:
        login.expiry.cancel()
    try:
        os.killpg(login.proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        asyncio.get_running_loop().remove_reader(login.fd)
    except RuntimeError:
        pass
    os.close(login.fd)
    _reap(login.proc)
    shutil.rmtree(login.home, ignore_errors=True)


def _spawn(home: str) -> tuple[subprocess.Popen, int]:
    master, slave = os.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, COLUMNS, 0, 0))
        env = claude_code._base_env() | {"HOME": home, "TERM": "xterm-256color", "BROWSER": "/bin/true"}
        proc = subprocess.Popen([str(claude_code.CLAUDE), "setup-token"], stdin=slave, stdout=slave, stderr=slave,
                                cwd=home, env=env, start_new_session=True, close_fds=True)
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)
    os.set_blocking(master, False)
    return proc, master


async def start(user_id: UUID) -> dict:
    """Start `claude setup-token` for this user (ending any login they already have open); return its sign-in link."""
    for login_id in [k for k, v in _logins.items() if v.user_id == user_id]:
        _discard(login_id)
    home = tempfile.mkdtemp(prefix="uacc-login-")  # 0700
    try:
        proc, fd = _spawn(home)
    except OSError:
        shutil.rmtree(home, ignore_errors=True)
        log.exception("could not start claude setup-token")
        raise LoginError("Claude Code could not be started on the server.") from None
    login_id = secrets.token_urlsafe(24)
    login = _Login(user_id, proc, fd, home)
    _logins[login_id] = login
    loop = asyncio.get_running_loop()
    loop.add_reader(fd, _on_readable, login)
    login.expiry = loop.call_later(LOGIN_TTL_S, _discard, login_id)
    url = await _read_until(login, _find_url, URL_TIMEOUT_S)
    if login.discarded:  # replaced by a newer start, or past its deadline
        raise LoginError(CANCELLED)
    if not url:
        log.warning("claude setup-token showed no sign-in link (%d bytes of output, exited=%s)", len(login.buf),
                    login.eof)
        _discard(login_id)
        raise LoginError("Claude Code did not show a sign-in link. Try again.")
    login.buf.clear()  # finish only looks at what the CLI prints after the code
    return {"login_id": login_id, "url": url}


async def finish(login_id: str, user_id: UUID, code: str) -> str:
    """Type the owner's code into their login and return the token the CLI prints. The login ends either way."""
    login = _logins.get(login_id)
    if login is None or login.user_id != user_id:  # same answer for unknown, expired and someone else's login
        raise LoginError("This sign-in has expired or was replaced. Start again.")
    code = code.strip()
    if not code or len(code) > 1000 or not code.isprintable() or any(c.isspace() for c in code):
        raise LoginError("That does not look like a sign-in code. Copy the whole code and try again.")
    login.user_id = None  # one attempt per login: a concurrent or later finish on it is refused
    try:
        login.buf.clear()
        os.write(login.fd, code.encode())
        await asyncio.sleep(0.3)  # a separate Enter, so the TUI does not take the code and the Enter as one paste
        if login.discarded:  # its fd is closed and its number may already belong to something else
            raise LoginError(CANCELLED)
        os.write(login.fd, b"\r")
        token = await _read_until(login, _find_token, TOKEN_TIMEOUT_S)
        if not token and login.discarded:  # the deadline fired while waiting
            raise LoginError(CANCELLED)
        if token and not login.discarded:
            token = await _settled_token(login, token)
    except OSError:
        token = None
    finally:
        _discard(login_id)
    if not token:
        log.warning("claude setup-token returned no token (exited=%s)", login.eof)
        raise LoginError("Claude did not accept the code. Start again and paste the full code.")
    return token
