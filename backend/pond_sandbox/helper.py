"""pond-sandbox: the root-run helper that is the only thing in Pond that talks to Docker (Release 3.9).

Installed as /usr/local/lib/pond-sandbox/helper.py and run under socket activation (`Accept=yes`): one process per
connection, the connection on fd 0. Pond (the `uacc` user) sends one JSON object on one line; the helper answers one
JSON line. Only these operations exist: ensure, exec, read, write, list, delete_path, sync_skills, wipe, usage,
open_file (Release 3.10: the answer line carries the file's read-only descriptor, SCM_RIGHTS, never its bytes).
`helper.py --reap` (run by a timer) only removes the containers a killed helper left behind.
A request cannot name an image, a mount, a user, a network or any Docker option: `docker_argv` is fixed. (Release 3.10:
exec's optional `profile`, "default" or "studio", picks one of its two fixed forms; the images come from the config.)

Each agent's files live on their own 500 MB ext4 image, loop-mounted nosuid,nodev at /srv/pond-sandbox/work/<uuid>
and bind-mounted at /workspace in a container with no network, no capabilities and a read-only root. Paths the app
names are resolved one folder at a time from the workspace's own descriptor, never following a link, so no path or
link (also one swapped in by a racing command) reaches outside the workspace.

Standard library only; imports nothing from `uacc`. Every op writes one JSON line to stderr (the journal): op, agent,
outcome, seconds and the command's length, never a command's text or a file's content.
"""
import base64
import binascii
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path("/srv/pond-sandbox")  # work/, images/, skills/, locks/
CONFIG = Path("/etc/pond-sandbox/config.json")  # {"image": "sha256:...", "uacc_uid": 993, "studio_image"?: ...}
RUN = Path("/run/pond-sandbox")  # the exec slots' lock files

WORKSPACE_BYTES = 500 * 2**20
SKILL_FILES_MAX = 200  # files per skill, SKILL.md included (Release 3.10: shipped skills carry more)
# Release 3.10 Task 4: only this skill's files may be binary ({"path", "data_b64"}: a venture's logo), each this big at
# most; every other skill's files are text
BINARY_SKILL = "venture-brand"
SKILL_BINARY_BYTES = 2 * 2**20
LOGO_TOO_BIG = "The logo is at most 2 MB."
# Release 3.10 Task 6: a sync carries at most one logo per venture folder (20), so at most 40 MB of logos; that is
# about 53 MB in base64, over REQUEST_BYTES. So a sync_skills line may be up to LINE_BYTES_MAX; every other op stays
# at REQUEST_BYTES (parse_request).
SKILL_BINARY_FILES_MAX = 20
LOGOS_TOO_MANY = "A sync carries at most 20 logos (one per venture)."
TOTAL_BYTES = 3 * 2**30
FREE_MIN_BYTES = 2 * 2**30
EXEC_TIMEOUT_MAX = 120
OUTPUT_BYTES = 64 * 1024
FILE_BYTES = 25 * 2**20
OPEN_BYTES = 200 * 2**20  # Release 3.10: open_file hands over a file of at most this size (a deck, a PDF, a video)
OPEN_TOO_BIG = "That file is too big (200 MB at most)."
REQUEST_BYTES = 40 * 2**20
LINE_BYTES_MAX = 64 * 2**20  # sync_skills only: 20 logos of 2 MB in base64 (53.4 MB) plus the skills' text
LIST_MAX = 1000
COMMAND_CHARS = 8000
EXEC_SLOTS = 2
SLOT_WAIT_S = 30
SANDBOX_UID = 10001
# Release 3.10 Task 6: the image a command runs in is picked by a profile, never named by a request. "studio" runs the
# Studio image (config `studio_image`) with more memory, CPU and processes; everything else is the default's.
PROFILES = ("default", "studio")
STUDIO_NOT_SET_UP = "The Studio is not set up yet."
STUDIO_ENV = ("PATH=/opt/studio/py/bin:/usr/local/bin:/usr/bin:/bin", "HOME=/workspace", "LANG=C.UTF-8",
              "TMPDIR=/workspace/.tmp", "NODE_PATH=/opt/studio/node_modules",
              "PYTHONPATH=/opt/studio/py/lib/python3.11/site-packages")
STUDIO_PREFIX = "mkdir -p /workspace/.tmp && "  # TMPDIR exists before the agent's command runs

PATH_CHARS = 1024
KILL_TIMEOUT_S = 30  # one `docker rm -f` / `docker inspect` / `docker ps`
REMOVE_TRIES = 10  # rounds of rm -f + inspect before a container is reported left behind
REMOVE_PAUSE_S = 1.0  # between rounds (a container the killed CLI was still creating can appear late)
READ_TIMEOUT_S = 30  # for the whole request line to arrive

WORDS = {
    "agent": "That is not a sandbox Pond made.",
    "outside": "That path is outside the agent's files.",
    "link": "Links are not followed.",
    "not_found": "That file or folder does not exist.",
    "not_file": "That is not a plain file.",
    "too_big": "That file is too big (25 MB at most).",
    "workspace_full": "This agent's files are full (500 MB). Delete some first.",
    "total_full": "All sandboxes together are full (3 GB). Delete files or wipe an agent.",
    "disk_low": "The server is low on disk space, so sandboxes take no new work. Ask the server's admin to clear space.",
    "busy": "The sandbox is busy; try again in a minute.",
    "docker": "The sandbox could not start.",
    "bad_request": "The sandbox does not take that request.",
    "forbidden": "Only Pond may use the sandbox.",
}

# op -> (required keys, optional keys), besides "op" itself. Any other key is refused.
OPS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "ensure": (frozenset({"agent"}), frozenset()),
    "exec": (frozenset({"agent", "command", "timeout"}), frozenset({"profile"})),
    "read": (frozenset({"agent", "path"}), frozenset()),
    "write": (frozenset({"agent", "path", "data_b64"}), frozenset()),
    "list": (frozenset({"agent"}), frozenset({"path"})),
    "delete_path": (frozenset({"agent", "path"}), frozenset()),
    "sync_skills": (frozenset({"agent", "skills"}), frozenset()),
    "wipe": (frozenset({"agent"}), frozenset()),
    "usage": (frozenset(), frozenset({"agent"})),
    "open_file": (frozenset({"agent", "path"}), frozenset()),
}

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)
_SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)


class Refused(Exception):
    """A refusal with one of the fixed codes; `words` is the plain English shown to people."""

    def __init__(self, code: str, words: str | None = None):
        super().__init__(code)
        self.code = code
        self.words = words or WORDS[code]


def words(code: str) -> str:
    return WORDS[code]


def refusal(code: str, text: str | None = None) -> dict:
    return {"ok": False, "error": code, "words": text or WORDS[code]}


@dataclass
class Env:
    root: Path
    image: str
    uacc_uid: int
    system: Callable[[list[str]], None]  # mkfs, mount, umount; raises on failure
    docker: Callable[[list[str], float], tuple[int, bytes, bool]]  # argv, timeout -> exit, output (capped), timed out
    free_bytes: Callable[[], int]
    mount: bool = True  # False in tests: plain folders, no image
    run: Path = RUN
    studio_image: str | None = None  # Release 3.10: the Studio image's local id; None: the Studio is not set up


# --- agents and their folders ----------------------------------------------------------------------------------------

def check_agent(raw) -> str:
    """The canonical lower-case UUID, or Refused("agent")."""
    if not isinstance(raw, str) or not _UUID.fullmatch(raw.lower()):
        raise Refused("agent")
    return raw.lower()


def work_dir(env: Env, agent: str) -> Path:
    return env.root / "work" / agent


def skills_dir(env: Env, agent: str) -> Path:
    return env.root / "skills" / agent


def image_path(env: Env, agent: str) -> Path:
    return env.root / "images" / f"{agent}.img"


def is_mounted(path: Path) -> bool:
    return os.path.ismount(path)


def known(env: Env, agent: str) -> bool:
    """Pond made this sandbox (ensure ran): its workspace folder exists (and, with mount, its image)."""
    w = work_dir(env, agent)
    if not (w.is_dir() and not w.is_symlink()):
        return False
    return not env.mount or image_path(env, agent).is_file()


def _mount(env: Env, agent: str) -> None:
    w = work_dir(env, agent)
    try:
        env.system(["mount", "-o", "loop,nosuid,nodev,discard", str(image_path(env, agent)), str(w)])
    except Exception as e:
        raise Refused("docker") from e
    if not is_mounted(w):  # never work on the bare folder under /srv: it has no size limit
        raise Refused("docker")


def _ready(env: Env, agent: str) -> None:
    """Re-mount a known image that is not mounted (after a reboot)."""
    if env.mount and not is_mounted(work_dir(env, agent)):
        with _agent_lock(env, agent, exclusive=True):
            if not is_mounted(work_dir(env, agent)):
                _mount(env, agent)


# --- locks -----------------------------------------------------------------------------------------------------------

class _Lock:
    def __init__(self, path: Path, exclusive: bool, wait_s: float):
        self.path, self.exclusive, self.wait_s = path, exclusive, wait_s
        self.fd: int | None = None

    def try_take(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def __enter__(self):
        deadline = time.monotonic() + self.wait_s
        while not self.try_take():
            if time.monotonic() >= deadline:
                raise Refused("busy")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _agent_lock(env: Env, agent: str, *, exclusive: bool) -> _Lock:
    return _Lock(env.root / "locks" / f"{agent}.lock", exclusive, SLOT_WAIT_S)


class _Slot:
    """One of EXEC_SLOTS commands at once, server-wide; waits at most SLOT_WAIT_S. While held, the slot's
    `slot-<i>.name` file names the container it runs, so a reaper can tell a live container from a stale one."""

    def __init__(self, env: Env):
        self.env = env
        self.lock: _Lock | None = None
        self.index: int | None = None

    def __enter__(self):
        self.env.run.mkdir(mode=0o700, parents=True, exist_ok=True)
        deadline = time.monotonic() + SLOT_WAIT_S
        while True:
            for i in range(EXEC_SLOTS):
                lock = _Lock(self.env.run / f"slot-{i}.lock", True, 0)
                if lock.try_take():
                    self.lock, self.index = lock, i
                    return self
            if time.monotonic() >= deadline:
                raise Refused("busy")
            time.sleep(0.1)

    def name_container(self, name: str) -> None:
        """Written before `docker run`, so every container a held slot may have started is named in its file."""
        tmp = self.env.run / f".slot-{self.index}.name.tmp"
        tmp.write_text(name)
        os.replace(tmp, self.env.run / f"slot-{self.index}.name")

    def __exit__(self, *exc):
        if self.lock:
            self.lock.__exit__()


# --- sizes and caps --------------------------------------------------------------------------------------------------

def _tree_bytes(path: Path) -> int:
    """Bytes of every plain file under `path`, never following a link."""
    total = 0
    stack = [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_size
        except FileNotFoundError:
            pass
    return total


def _agents(env: Env) -> list[str]:
    out = []
    for p in (env.root / "work").iterdir():
        try:
            a = check_agent(p.name)
        except Refused:
            continue
        if a == p.name and known(env, a):
            out.append(a)
    return sorted(out)


def workspace_used(env: Env, agent: str) -> int:
    if not env.mount:
        return _tree_bytes(work_dir(env, agent))
    w = work_dir(env, agent)
    if is_mounted(w):
        st = os.statvfs(w)
        return (st.f_blocks - st.f_bfree) * st.f_frsize
    try:
        return image_path(env, agent).lstat().st_blocks * 512
    except FileNotFoundError:
        return 0


def _workspace_full(env: Env, agent: str, adding: int) -> bool:
    """Full when nothing more fits (adding 0, as for a command) or when `adding` bytes would not fit."""
    used = workspace_used(env, agent)
    if (used + adding > WORKSPACE_BYTES) if adding else (used >= WORKSPACE_BYTES):
        return True
    w = work_dir(env, agent)
    if env.mount and is_mounted(w):  # the image's own filesystem is the real limit
        st = os.statvfs(w)
        return st.f_bavail * st.f_frsize <= adding
    return False


def total_used(env: Env) -> int:
    """All images' real blocks (plain folders without mount) plus every skills folder."""
    if env.mount:
        images = 0
        for p in (env.root / "images").iterdir():
            if p.is_file() and not p.is_symlink():
                images += p.lstat().st_blocks * 512
    else:
        images = sum(_tree_bytes(work_dir(env, a)) for a in _agents(env))
    return images + _tree_bytes(env.root / "skills")


def _check_caps(env: Env, agent: str | None, adding: int = 0) -> None:
    """In order: free disk, all sandboxes together, this workspace."""
    if env.free_bytes() < FREE_MIN_BYTES:
        raise Refused("disk_low")
    if total_used(env) + adding >= TOTAL_BYTES:
        raise Refused("total_full")
    if agent is not None and _workspace_full(env, agent, adding):
        raise Refused("workspace_full")


# --- paths -----------------------------------------------------------------------------------------------------------

def _is_link(dir_fd: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode)
    except OSError:
        return False


def resolve(env: Env, agent: str, rel: str, *, make_dirs: bool = False) -> tuple[int, str]:
    """A directory fd (O_PATH; the caller closes it) and the final name, for a path inside the agent's workspace.

    `rel` is relative to the workspace or starts with /workspace. Every folder on the way is opened relative to the
    one before it with O_NOFOLLOW, so a link (also one swapped in meanwhile) is never followed. With `make_dirs`,
    missing folders on the way are made (for a write)."""
    if not isinstance(rel, str) or len(rel) > PATH_CHARS or "\x00" in rel:
        raise Refused("outside")
    rel = rel.strip()
    if rel == "/workspace" or rel.startswith("/workspace/"):
        rel = rel[len("/workspace"):]
    elif rel.startswith("/"):
        raise Refused("outside")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise Refused("outside")
    try:
        fd = os.open(work_dir(env, agent), os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        raise Refused("agent") from e
    try:
        for p in parts[:-1]:
            try:
                nxt = os.open(p, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                if not make_dirs:
                    raise Refused("not_found") from None
                try:
                    os.mkdir(p, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
                if os.geteuid() == 0:
                    os.chown(p, SANDBOX_UID, SANDBOX_UID, dir_fd=fd, follow_symlinks=False)
                try:
                    nxt = os.open(p, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except OSError as e:
                    raise Refused("link" if e.errno in (errno.ELOOP, errno.ENOTDIR) else "not_found") from None
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise Refused("link" if _is_link(fd, p) else "not_found") from None
                if e.errno == errno.ENAMETOOLONG:
                    raise Refused("outside") from None
                raise
            os.close(fd)
            fd = nxt
        return fd, (parts[-1] if parts else ".")
    except BaseException:
        os.close(fd)
        raise


def _lstat(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno == errno.ENAMETOOLONG:
            raise Refused("outside") from None
        raise


# --- operations ------------------------------------------------------------------------------------------------------

def op_ensure(env: Env, agent: str) -> dict:
    if known(env, agent):
        _ready(env, agent)
        return {"created": False}
    _check_caps(env, None)
    with _agent_lock(env, agent, exclusive=True):
        if known(env, agent):
            created = False
        else:
            created = True
            w, s = work_dir(env, agent), skills_dir(env, agent)
            w.mkdir(mode=0o755, exist_ok=True)
            s.mkdir(mode=0o755, exist_ok=True)
            if env.mount:
                img = image_path(env, agent)
                fd = os.open(img, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                try:
                    os.truncate(fd, WORKSPACE_BYTES)  # sparse: blocks are used as files are written
                finally:
                    os.close(fd)
                try:
                    env.system(["mkfs.ext4", "-q", "-F", "-m", "0", "-E", f"root_owner={SANDBOX_UID}:{SANDBOX_UID}",
                                str(img)])
                except Exception as e:
                    img.unlink()
                    raise Refused("docker") from e
        if env.mount and not is_mounted(work_dir(env, agent)):
            _mount(env, agent)
    return {"created": created}


def check_profile(env: Env, profile) -> str:
    """"default" or "studio"; anything else is bad_request, and "studio" without a Studio image says so."""
    if not isinstance(profile, str) or profile not in PROFILES:
        raise Refused("bad_request")
    if profile == "studio" and env.studio_image is None:
        raise Refused("bad_request", STUDIO_NOT_SET_UP)
    return profile


def docker_argv(env: Env, agent: str, name: str, command: str, profile: str = "default") -> list[str]:
    """The one `docker run` per profile. The studio one differs from the default only in its memory, CPU, process
    and /tmp limits, an added --shm-size, its image, its environment and the TMPDIR mkdir before the command."""
    root = env.root
    studio = check_profile(env, profile) == "studio"
    tmp = "512m" if studio else "64m"
    pids, memory, cpus = ("1024", "3g", "2") if studio else ("256", "1g", "1")
    shm = ["--shm-size", "256m"] if studio else []
    environment = STUDIO_ENV if studio else ("PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/workspace", "LANG=C.UTF-8")
    image = env.studio_image if studio else env.image
    return ["docker", "run", "--rm", "--name", name, "--pull", "never", "--network", "none", "--read-only",
            "--tmpfs", f"/tmp:rw,nosuid,nodev,size={tmp}",
            "--mount", f"type=bind,source={root}/work/{agent},target=/workspace",
            "--mount", f"type=bind,source={root}/skills/{agent},target=/skills,readonly",
            "--workdir", "/workspace", "--user", f"{SANDBOX_UID}:{SANDBOX_UID}", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", pids, "--memory", memory, "--memory-swap", memory,
            *shm, "--cpus", cpus, "--ulimit", "nofile=1024:1024", "--init", "--log-driver", "none",
            "--hostname", "pond-sandbox", *(a for e in environment for a in ("--env", e)),
            image, "/bin/sh", "-c", (STUDIO_PREFIX + command) if studio else command]


def _docker(env: Env, argv: list[str], timeout: float = KILL_TIMEOUT_S) -> tuple[int, bytes]:
    try:
        code, out, _ = env.docker(argv, timeout)
    except Exception:
        return -1, b""
    return code, out


def remove_container(env: Env, name: str) -> bool:
    """`docker rm -f` until `docker inspect` twice in a row says there is no such container. The docker CLI being
    killed does not stop a container, and one it was still creating can appear after the first look."""
    gone = 0
    for _ in range(REMOVE_TRIES):
        _docker(env, ["docker", "rm", "-f", name])
        code, out = _docker(env, ["docker", "inspect", "--type", "container", "--format", "{{.Id}}", name])
        if code not in (0, -1) and b"No such" in out:
            gone += 1
            if gone >= 2:
                return True
        else:
            gone = 0
        time.sleep(REMOVE_PAUSE_S)
    return False


def _live_containers(env: Env, own_slot: int | None) -> set[str]:
    """Containers named by exec slots that another process holds right now."""
    live = set()
    for i in range(EXEC_SLOTS):
        if i == own_slot:
            continue
        lock = _Lock(env.run / f"slot-{i}.lock", True, 0)
        if lock.try_take():  # nobody holds it: whatever it last ran is stale
            lock.__exit__()
            continue
        try:
            live.add((env.run / f"slot-{i}.name").read_text().strip())
        except FileNotFoundError:
            pass
    return live


def reap_stale(env: Env, own_slot: int | None = None) -> bool:
    """Remove every pond-sbx- container no running exec owns (one that outlived its timeout, or whose helper died).
    False when Docker cannot list them or one could not be confirmed gone: no new work then."""
    env.run.mkdir(mode=0o700, parents=True, exist_ok=True)
    code, out = _docker(env, ["docker", "ps", "-a", "--filter", "name=pond-sbx-", "--format", "{{.Names}}"])
    if code != 0:
        _alarm("reap", None, "docker ps failed")
        return False
    names = [n for n in out.decode("utf-8", errors="replace").split() if n.startswith("pond-sbx-")]
    if not names:
        return True
    live = _live_containers(env, own_slot)
    ok = True
    for n in names:
        if n not in live and not remove_container(env, n):
            _alarm("reap", None, "container_left")
            ok = False
    return ok


def op_exec(env: Env, agent: str, command, timeout, profile="default") -> dict:
    if not isinstance(command, str) or not 1 <= len(command) <= COMMAND_CHARS or "\x00" in command:
        raise Refused("bad_request")
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not 1 <= timeout <= EXEC_TIMEOUT_MAX:
        raise Refused("bad_request")
    profile = check_profile(env, profile)  # studio commands share the same two slots and the same 120 s
    _check_caps(env, agent)  # refuse at once, before waiting for a slot
    with _Slot(env) as slot, _agent_lock(env, agent, exclusive=False):
        if not known(env, agent):  # wiped while waiting
            raise Refused("agent")
        _check_caps(env, agent)  # again: up to SLOT_WAIT_S went by
        if env.mount and not is_mounted(work_dir(env, agent)):
            raise Refused("docker")
        if not reap_stale(env, slot.index):
            raise Refused("busy")
        name = f"pond-sbx-{agent[:8]}-{secrets.token_hex(4)}"
        slot.name_container(name)
        started = time.monotonic()
        try:
            code, out, timed_out = env.docker(docker_argv(env, agent, name, command, profile), float(timeout))
        except Exception:
            if not remove_container(env, name):
                _alarm("exec", agent, "container_left")
            raise Refused("docker") from None
        if timed_out and not remove_container(env, name):
            # Still holding the slot and the agent's lock: the next exec or wipe reaps it first and is refused
            # "busy" until Docker confirms it gone.
            _alarm("exec", agent, "container_left")
        seconds = round(time.monotonic() - started, 3)
    if code == 125 and not timed_out:  # Docker's own failure (the image, the daemon, a mount), not the command's
        raise Refused("docker")
    return {"exit_code": code, "output": out[:OUTPUT_BYTES].decode("utf-8", errors="replace"),
            "truncated": len(out) > OUTPUT_BYTES, "timed_out": bool(timed_out), "seconds": float(seconds)}


def op_read(env: Env, agent: str, path) -> dict:
    dfd, name = resolve(env, agent, path)
    try:
        if name == ".":
            raise Refused("not_file")
        st = _lstat(dfd, name)
        if st is None:
            raise Refused("not_found")
        if stat.S_ISLNK(st.st_mode):
            raise Refused("link")
        if not stat.S_ISREG(st.st_mode):  # a folder, FIFO, socket or device: never opened
            raise Refused("not_file")
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY | os.O_CLOEXEC, dir_fd=dfd)
        except FileNotFoundError:
            raise Refused("not_found") from None
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise Refused("link") from None
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Refused("not_file")
            if st.st_size > FILE_BYTES:
                raise Refused("too_big")
            chunks, size = [], 0
            while chunk := os.read(fd, 1 << 20):
                size += len(chunk)
                if size > FILE_BYTES:
                    raise Refused("too_big")
                chunks.append(chunk)
        finally:
            os.close(fd)
    finally:
        os.close(dfd)
    data = b"".join(chunks)
    return {"data_b64": base64.b64encode(data).decode("ascii"), "size": len(data)}


def op_open_file(env: Env, agent: str, path) -> dict:
    """Release 3.10: the file resolved as op_read does (one folder at a time, O_NOFOLLOW; a link,
    a folder, a FIFO or a device refused), opened read-only and hashed through that descriptor, which is then
    rewound and handed over: {"size", "sha256", "_fd"}. serve_connection sends `_fd` with the answer line and closes
    its copy; it is never written to the journal or the line. Refused beyond OPEN_BYTES (also a file that grows past
    it while it is hashed)."""
    dfd, name = resolve(env, agent, path)
    try:
        if name == ".":
            raise Refused("not_file")
        st = _lstat(dfd, name)
        if st is None:
            raise Refused("not_found")
        if stat.S_ISLNK(st.st_mode):
            raise Refused("link")
        if not stat.S_ISREG(st.st_mode):  # never opened: a FIFO would block, a device would read the host
            raise Refused("not_file")
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY | os.O_CLOEXEC, dir_fd=dfd)
        except FileNotFoundError:
            raise Refused("not_found") from None
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise Refused("link") from None
            raise
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)  # what was opened, not what the name was a moment ago
        if not stat.S_ISREG(st.st_mode):
            raise Refused("not_file")
        if st.st_size > OPEN_BYTES:
            raise Refused("too_big", OPEN_TOO_BIG)
        digest, size = hashlib.sha256(), 0
        while chunk := os.read(fd, 1 << 20):
            size += len(chunk)
            if size > OPEN_BYTES:
                raise Refused("too_big", OPEN_TOO_BIG)
            digest.update(chunk)
        os.lseek(fd, 0, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return {"size": size, "sha256": digest.hexdigest(), "_fd": fd}


def op_write(env: Env, agent: str, path, data_b64) -> dict:
    if not isinstance(data_b64, str):
        raise Refused("bad_request")
    if len(data_b64) > (FILE_BYTES + 2) // 3 * 4:
        raise Refused("too_big")
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise Refused("bad_request") from None
    if len(data) > FILE_BYTES:
        raise Refused("too_big")
    _check_caps(env, agent, len(data))
    with _agent_lock(env, agent, exclusive=False):
        if not known(env, agent):
            raise Refused("agent")
        dfd, name = resolve(env, agent, path, make_dirs=True)
        try:
            if name == ".":
                raise Refused("not_file")
            st = _lstat(dfd, name)
            if st is not None and stat.S_ISLNK(st.st_mode):
                raise Refused("link")
            if st is not None and not stat.S_ISREG(st.st_mode):
                raise Refused("not_file")
            tmp = f".pond-{secrets.token_hex(8)}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644, dir_fd=dfd)
            try:
                try:
                    view = memoryview(data)
                    while view:
                        view = view[os.write(fd, view):]
                    if os.geteuid() == 0:
                        os.fchown(fd, SANDBOX_UID, SANDBOX_UID)
                finally:
                    os.close(fd)
                os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)  # replaces a name; never follows one
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
                raise
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                raise Refused("workspace_full") from None
            if e.errno == errno.EISDIR:
                raise Refused("not_file") from None
            raise
        finally:
            os.close(dfd)
    return {"size": len(data)}


def _modified(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def op_list(env: Env, agent: str, path="") -> dict:
    dfd, name = resolve(env, agent, path)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
        except FileNotFoundError:
            raise Refused("not_found") from None
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                if _is_link(dfd, name):
                    raise Refused("link") from None
                raise Refused("not_found", "That is not a folder.") from None
            raise
    finally:
        os.close(dfd)
    try:
        names = sorted(os.listdir(fd))
        cut = len(names) > LIST_MAX
        entries = []
        for n in names[:LIST_MAX]:
            try:
                st = os.lstat(n, dir_fd=fd)
            except FileNotFoundError:
                continue
            m = st.st_mode
            kind = ("link" if stat.S_ISLNK(m) else "dir" if stat.S_ISDIR(m) else "file" if stat.S_ISREG(m)
                    else "other")
            entries.append({"name": n, "type": kind, "size": st.st_size if kind == "file" else 0,
                            "modified": _modified(st.st_mtime)})
    finally:
        os.close(fd)
    return {"entries": entries, "cut": cut}


def _open_subdir(dir_fd: int, name: str) -> int | None:
    """An fd of folder `name` under dir_fd, never following a link; None when it is not a folder (then the entry
    itself is removed: a link, a file, a FIFO or a device is unlinked, never opened)."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                       dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    return None


def _remove_entry(dir_fd: int, name: str) -> None:
    try:
        os.rmdir(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except NotADirectoryError:  # swapped for a link or a file meanwhile: remove that name only
        os.unlink(name, dir_fd=dir_fd)


def rmtree_at(dir_fd: int, name: str) -> None:
    """Remove `name` under dir_fd and everything in it. Each folder is opened relative to its parent's fd with
    O_NOFOLLOW, so a link (also one a racing command swaps in) is removed, never followed. (shutil.rmtree's own
    fd walk opens folders without O_NOFOLLOW.)"""
    fd = _open_subdir(dir_fd, name)
    if fd is None:
        return
    stack = [(dir_fd, name, fd, iter(os.listdir(fd)))]
    try:
        while stack:
            parent, pname, fd, children = stack[-1]
            child = next(children, None)
            if child is None:
                stack.pop()
                os.close(fd)
                _remove_entry(parent, pname)
                continue
            cfd = _open_subdir(fd, child)
            if cfd is not None:
                stack.append((fd, child, cfd, iter(os.listdir(cfd))))
    finally:
        for _, _, fd, _ in stack:
            os.close(fd)


def rmtree_path(path: Path) -> None:
    """rmtree_at for a path the helper itself owns (its parent folder is trusted, the tree below is not)."""
    try:
        parent = os.open(path.parent, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    try:
        rmtree_at(parent, path.name)
    finally:
        os.close(parent)


def op_delete_path(env: Env, agent: str, path) -> dict:
    with _agent_lock(env, agent, exclusive=False):
        dfd, name = resolve(env, agent, path)
        try:
            if name == ".":
                raise Refused("bad_request", "Pick a file or folder inside; to empty everything, wipe the agent.")
            st = _lstat(dfd, name)
            if st is None:
                raise Refused("not_found")
            rmtree_at(dfd, name)  # a link is removed itself; links inside a folder are never followed
        except FileNotFoundError:
            raise Refused("not_found") from None
        finally:
            os.close(dfd)
    return {}


def _check_skill_path(raw) -> list[str]:
    if not isinstance(raw, str) or not raw or len(raw) > PATH_CHARS or "\x00" in raw or raw.startswith("/"):
        raise Refused("outside")
    parts = raw.split("/")
    if any(p in ("", ".", "..") or len(p) > 255 for p in parts):
        raise Refused("outside")
    return parts


def _skill_binary(data_b64) -> bytes:
    """Release 3.10 Task 4: a venture's logo under the venture-brand skill, decoded; at most SKILL_BINARY_BYTES."""
    if not isinstance(data_b64, str):
        raise Refused("bad_request")
    if len(data_b64) > (SKILL_BINARY_BYTES + 2) // 3 * 4:
        raise Refused("too_big", LOGO_TOO_BIG)
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise Refused("bad_request") from None
    if len(data) > SKILL_BINARY_BYTES:
        raise Refused("too_big", LOGO_TOO_BIG)
    return data


def _check_skills(skills) -> list[tuple[str, list[tuple[list[str], bytes]]]]:
    if not isinstance(skills, list) or len(skills) > 100:
        raise Refused("bad_request")
    out, names, binaries = [], set(), 0
    for sk in skills:
        if not isinstance(sk, dict) or set(sk) != {"name", "files"}:
            raise Refused("bad_request")
        name, files = sk["name"], sk["files"]
        if not isinstance(name, str) or len(name) > 64 or not _SKILL_NAME.fullmatch(name) or name in names:
            raise Refused("bad_request")
        names.add(name)
        if not isinstance(files, list) or len(files) > SKILL_FILES_MAX:
            raise Refused("bad_request")
        checked, paths = [], set()
        for f in files:
            binary = name == BINARY_SKILL and isinstance(f, dict) and set(f) == {"path", "data_b64"}
            if not binary and (not isinstance(f, dict) or set(f) != {"path", "text"} or not isinstance(f["text"], str)):
                raise Refused("bad_request")
            parts = _check_skill_path(f["path"])
            if f["path"] in paths:
                raise Refused("bad_request")
            paths.add(f["path"])
            if binary:
                binaries += 1
                if binaries > SKILL_BINARY_FILES_MAX:  # so a sync's logos are at most 20 x 2 MB
                    raise Refused("too_big", LOGOS_TOO_MANY)
                checked.append((parts, _skill_binary(f["data_b64"])))
                continue
            try:
                checked.append((parts, f["text"].encode("utf-8")))
            except UnicodeEncodeError:
                raise Refused("bad_request") from None
        out.append((name, checked))
    return out


def _skill_leftovers(env: Env, agent: str) -> list[Path]:
    return [p for p in (env.root / "skills").iterdir() if p.name.startswith(f".{agent}.")]


def op_sync_skills(env: Env, agent: str, skills) -> dict:
    checked = _check_skills(skills)
    adding = sum(len(data) for _, files in checked for _, data in files)
    if env.free_bytes() < FREE_MIN_BYTES:
        raise Refused("disk_low")
    base = env.root / "skills"
    tag = secrets.token_hex(6)
    new, old = base / f".{agent}.new-{tag}", base / f".{agent}.old-{tag}"
    target = skills_dir(env, agent)
    count = 0
    # Exclusive: waits for running commands (their /skills is this folder) and for any other sync.
    with _agent_lock(env, agent, exclusive=True):
        if not known(env, agent):
            raise Refused("agent")
        for p in _skill_leftovers(env, agent):  # from a sync that died: nothing else writes them under this lock
            rmtree_path(p)
        if total_used(env) - _tree_bytes(target) + adding >= TOTAL_BYTES:
            raise Refused("total_full")
        try:
            new.mkdir(mode=0o755)
            for name, files in checked:  # a fresh tree only the helper writes: nothing in it can be a link
                (new / name).mkdir(mode=0o755)
                for parts, data in files:
                    folder = new / name
                    for p in parts[:-1]:
                        folder = folder / p
                        if not folder.is_dir():
                            try:
                                folder.mkdir(mode=0o755)
                            except (FileExistsError, NotADirectoryError):
                                raise Refused("bad_request") from None
                    try:
                        fd = os.open(folder / parts[-1],
                                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
                    except (FileExistsError, IsADirectoryError, NotADirectoryError):
                        raise Refused("bad_request") from None
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                    count += 1
            moved = False
            if target.is_dir():
                os.rename(target, old)
                moved = True
            try:
                os.rename(new, target)
            except BaseException:
                if moved:
                    os.rename(old, target)  # put the previous skills back
                raise
        finally:
            rmtree_path(new)
            rmtree_path(old)
    return {"skills": len(checked), "files": count}


def op_wipe(env: Env, agent: str) -> dict:
    with _agent_lock(env, agent, exclusive=True):
        if not known(env, agent):
            raise Refused("agent")
        if not reap_stale(env):  # a container left running on this workspace would keep it busy
            raise Refused("busy")
        w = work_dir(env, agent)
        if env.mount:
            if is_mounted(w):
                try:
                    env.system(["umount", str(w)])
                except Exception as e:
                    raise Refused("busy") from e
                if is_mounted(w):
                    raise Refused("busy")
            image_path(env, agent).unlink(missing_ok=True)  # the files lived in the image
        rmtree_path(w)
        rmtree_path(skills_dir(env, agent))
        for p in _skill_leftovers(env, agent):
            rmtree_path(p)
    return {}


def op_usage(env: Env, agent: str | None = None) -> dict:
    agents = {a: workspace_used(env, a) for a in _agents(env)}
    out = {"total_bytes": total_used(env), "free_bytes": env.free_bytes(), "agents": agents,
           "studio": env.studio_image is not None,
           "caps": {"workspace_bytes": WORKSPACE_BYTES, "total_bytes": TOTAL_BYTES, "free_min_bytes": FREE_MIN_BYTES,
                    "exec_timeout_max": EXEC_TIMEOUT_MAX, "output_bytes": OUTPUT_BYTES, "file_bytes": FILE_BYTES}}
    if agent is not None:
        out["workspace_bytes"] = agents.get(agent, workspace_used(env, agent))
    return out


_HANDLERS = {"ensure": op_ensure, "exec": op_exec, "read": op_read, "write": op_write, "list": op_list,
             "delete_path": op_delete_path, "sync_skills": op_sync_skills, "wipe": op_wipe, "usage": op_usage,
             "open_file": op_open_file}
_REMOUNT = frozenset({"exec", "read", "write", "list", "delete_path", "sync_skills", "open_file"})


def _log(op, agent, outcome: str, seconds: float, command_chars) -> None:
    line = {"op": op if isinstance(op, str) and op in OPS else None, "agent": agent, "outcome": outcome, "seconds": round(seconds, 3),
            "command_chars": command_chars}
    sys.stderr.write(json.dumps(line) + "\n")
    sys.stderr.flush()


def _alarm(op: str, agent: str | None, what: str) -> None:
    """A loud journal line for something the admin must look at (a container Docker would not confirm removed)."""
    sys.stderr.write(json.dumps({"op": op, "agent": agent, "alarm": what}) + "\n")
    sys.stderr.flush()


def handle(req: dict, env: Env) -> dict:
    """One request -> one answer. Never raises. An open_file answer holds the open descriptor under "_fd": the
    caller (serve_connection, or the tests' fake) sends and closes it; it is never logged."""
    started = time.monotonic()
    op = req.get("op") if isinstance(req, dict) else None
    agent = None
    command_chars = None
    try:
        if not isinstance(op, str) or op not in OPS:
            raise Refused("bad_request")
        required, optional = OPS[op]
        keys = set(req) - {"op"}
        if not required <= keys or keys - required - optional:
            raise Refused("bad_request")
        if op == "exec" and isinstance(req["command"], str):
            command_chars = len(req["command"])
        args = {k: v for k, v in req.items() if k != "op"}
        if "agent" in args:
            agent = check_agent(args["agent"])
            args["agent"] = agent
            if op != "ensure" and not known(env, agent):
                raise Refused("agent")
            if op in _REMOUNT:
                _ready(env, agent)
        resp = {"ok": True, **_HANDLERS[op](env, **args)}
        outcome = "ok"
    except Refused as e:
        resp, outcome = refusal(e.code, e.words), e.code
    except OSError as e:
        code = "workspace_full" if e.errno in (errno.ENOSPC, errno.EDQUOT) else "docker"
        resp, outcome = refusal(code), f"{code}:{type(e).__name__}"
    except Exception as e:
        resp, outcome = refusal("docker"), f"docker:{type(e).__name__}"
    _log(op, agent, outcome, time.monotonic() - started, command_chars)
    return resp


# --- the real world: Docker, mount, the socket -----------------------------------------------------------------------

def run_system(argv: list[str]) -> None:
    subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=60)


def run_docker(argv: list[str], timeout: float) -> tuple[int, bytes, bool]:
    """Run `argv`, stdout and stderr merged, keeping at most OUTPUT_BYTES + 1 bytes (the rest is read and dropped)."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            close_fds=True)
    buf = bytearray()

    def drain():
        while chunk := proc.stdout.read1(65536):
            if len(buf) <= OUTPUT_BYTES:
                buf.extend(chunk[:OUTPUT_BYTES + 1 - len(buf)])

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        code = proc.wait(timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        code = proc.wait()
    reader.join()  # the CLI is gone, so its pipe ends; only then is buf read
    proc.stdout.close()
    return code, bytes(buf), timed_out


def load_env() -> Env:
    cfg = json.loads(CONFIG.read_text())
    image, uid = cfg["image"], cfg["uacc_uid"]
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("config image must be a local image id sha256:<64 hex>")
    if isinstance(uid, bool) or not isinstance(uid, int):
        raise ValueError("config uacc_uid must be an integer")
    studio = cfg.get("studio_image")  # optional: install.sh writes it only when pond-studio:3.10.0 was built
    if "studio_image" in cfg and (not isinstance(studio, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", studio)):
        raise ValueError("config studio_image must be a local image id sha256:<64 hex>")
    return Env(root=ROOT, image=image, uacc_uid=uid, system=run_system, docker=run_docker,
               free_bytes=lambda: shutil.disk_usage(ROOT).free, studio_image=studio)


def _read_line(conn: socket.socket) -> bytes | None:
    """The request line, or None when it is longer than LINE_BYTES_MAX or not all there within READ_TIMEOUT_S
    (parse_request then holds every op but sync_skills to REQUEST_BYTES)."""
    deadline = time.monotonic() + READ_TIMEOUT_S
    buf = bytearray()
    while b"\n" not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        conn.settimeout(left)
        try:
            chunk = conn.recv(1 << 20)
        except TimeoutError:
            return None
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > LINE_BYTES_MAX + 1:
            return None
    line, sep, _ = bytes(buf).partition(b"\n")
    if not sep or len(line) > LINE_BYTES_MAX:
        return None
    return line


def parse_request(line: bytes | None) -> dict | None:
    """The request object, or None for anything that is not one JSON object (also one nested too deep to parse), and
    for a line over REQUEST_BYTES that is not a sync_skills (only a brand sync's logos need more, up to
    LINE_BYTES_MAX)."""
    if line is None or len(line) > LINE_BYTES_MAX:
        return None
    try:
        req = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(req, dict):
        return None
    if len(line) > REQUEST_BYTES and req.get("op") != "sync_skills":
        return None
    return req


def serve_connection(conn: socket.socket, env: Env) -> None:
    """One connection: the peer check, one request line, one answer line."""
    started = time.monotonic()
    cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", cred)
    if uid not in (env.uacc_uid, 0):
        resp = refusal("forbidden")
        _log(None, None, "forbidden", time.monotonic() - started, None)
    else:
        req = parse_request(_read_line(conn))
        if req is None:
            resp = refusal("bad_request")
            _log(None, None, "bad_request", time.monotonic() - started, None)
        else:
            conn.settimeout(None)
            resp = handle(req, env)
    fd = resp.pop("_fd", None)  # open_file: the descriptor goes with the line (SCM_RIGHTS), never in it
    try:
        conn.settimeout(READ_TIMEOUT_S)
        line = json.dumps(resp).encode() + b"\n"
        if fd is None:
            conn.sendall(line)
        else:
            sent = socket.send_fds(conn, [line], [fd])
            if sent < len(line):
                conn.sendall(line[sent:])
    finally:
        if fd is not None:
            os.close(fd)


def reap_only(env: Env) -> int:
    """`helper.py --reap`, run by pond-sandbox-reap.timer: remove every pond-sbx- container no running exec owns, so
    one left by a helper that was killed (RuntimeMaxSec, a crash, a reboot) does not wait for the next exec or wipe.
    Exit 1 (the unit fails) when Docker cannot list them or one is not confirmed gone; the alarm line says which."""
    started = time.monotonic()
    ok = reap_stale(env)
    sys.stderr.write(json.dumps({"op": "reap", "outcome": "ok" if ok else "failed",
                                 "seconds": round(time.monotonic() - started, 3)}) + "\n")
    sys.stderr.flush()
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv not in ([], ["--reap"]):
        sys.stderr.write("usage: helper.py [--reap]\n")
        return 2
    os.umask(0o022)
    env = load_env()
    if argv == ["--reap"]:
        return reap_only(env)
    conn = socket.socket(fileno=os.dup(0))
    try:
        serve_connection(conn, env)
    finally:
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
