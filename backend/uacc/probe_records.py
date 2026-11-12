"""Recorded probe passes (release 3.1). A setting that hands an engine more than talk (ChatGPT tools or images in
Chat, Claude images in Chat, ChatGPT for the orchestrator) counts as on only while a `python -m uacc.codex_probe` /
`uacc.claude_probe` PASS is on file for the exact CLI build that runs now (resolved path and sha256) and the tool
list the probe saw is the one the app gives now. So an upgraded CLI, or a release that changes a tool set, turns the
feature off by itself until the probe is run again.

Each record also carries `lockdown`, a hash of everything that shapes what the CLI may do on that run (for Codex:
the disabled features, the generated config.toml, the exec argv and env, the locked model catalog and the watchdog's
lists; for Claude: the argv with --tools "", the MCP config and the env shape), so a release that changes the
lock-down needs the probe again too.

A record file is {"sets": {key: record}}, written 0600 by the service user. It is trusted only as a regular file
(not a symlink) owned by this user and closed to group and other; anything else is ignored whole.
"""
import asyncio
import hashlib
import json
import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("uacc.probe_records")
_hash_cache: dict[tuple, str] = {}  # (resolved path, inode, mtime_ns, size) -> sha256
_warned: dict[str, str] = {}  # feature -> the reason last logged for it (warn_once)
ANY = object()  # mismatch(version=ANY): the version is not checked (sha256 decides)
BACKEND_DIR = str(Path(__file__).resolve().parents[1])  # the release folder's backend: changes on every deploy


def fingerprint(shape) -> str:
    """sha256 of a lock-down's shape (JSON, keys sorted), with the paths that change on every deploy (this release's
    backend folder, the venv's python) replaced by placeholders: a deploy alone must not void a probe pass."""
    text = json.dumps(shape, sort_keys=True, default=str)
    for real, placeholder in sorted(((BACKEND_DIR, "<backend>"), (sys.executable, "<python>")),
                                    key=lambda p: -len(p[0])):
        if real:  # sys.executable may be "": replacing "" would put the placeholder between every character
            text = text.replace(json.dumps(real)[1:-1], placeholder)
    return hashlib.sha256(text.encode()).hexdigest()


def write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)  # never follow or reuse a planted file: create it fresh
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


async def file_identity(path: Path) -> dict:
    """{path, sha256} of the file actually run (symlinks resolved; sha256 None when unreadable), cached per path,
    inode, mtime and size so a large CLI is hashed once per build. A file rewritten in place keeping its inode,
    mtime and size is not noticed until a restart; only uacc or root can do that (the Codex copy is root-owned
    and read-only)."""
    resolved = Path(path).resolve()
    try:
        st = resolved.stat()
    except OSError:
        return {"path": str(resolved), "sha256": None}
    key = (str(resolved), st.st_ino, st.st_mtime_ns, st.st_size)
    if key not in _hash_cache:
        try:
            digest = await asyncio.to_thread(sha256, key[0])
        except OSError:
            return {"path": key[0], "sha256": None}
        _hash_cache.pop(next((k for k in _hash_cache if k[0] == key[0]), None), None)
        _hash_cache[key] = digest
    return {"path": key[0], "sha256": _hash_cache[key]}


def read(path: Path) -> dict:
    """{key: record} from a record file; {} when missing, unreadable, or not a private file of this user."""
    try:
        st = path.lstat()
        if not path.is_file() or path.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
            log.warning("probe record %s ignored (owner uid %s, mode %s, %s): it must be a regular file owned by "
                        "uid %s with mode 0600; fix it or run the probe again", path, st.st_uid,
                        oct(st.st_mode & 0o777), "symlink" if path.is_symlink() else "regular" if path.is_file()
                        else "not a file", os.getuid())
            return {}
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    sets = data.get("sets") if isinstance(data, dict) else None
    return {k: v for k, v in sets.items() if isinstance(v, dict) and isinstance(v.get("version"), str)} \
        if isinstance(sets, dict) else {}


def write(path: Path, key: str, record: dict) -> dict:
    """Store one key's PASS; the other keys' passes are kept."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(path, json.dumps({"sets": read(path) | {key: record}}))
    return record


def mismatch(record: dict | None, *, binary: dict, tools, lockdown: str, version=ANY) -> str | None:
    """Why a PASS does not cover this run (None: it does): it must exist, be for the same version (unless ANY), the
    same build (path and sha256), the same tool list and the same lock-down (a record without one, from before it
    was recorded, never matches)."""
    if not record:
        return "no recorded probe PASS"
    if version is not ANY and (not version or record.get("version") != version):
        return f"the PASS was for version {record.get('version')}, this is {version}"
    if not binary.get("sha256") or record.get("binary") != binary:
        return f"the PASS was for another CLI build ({(record.get('binary') or {}).get('path')})"
    if record.get("tools") != sorted(tools):
        return "the tool set changed since the PASS"
    if not lockdown or record.get("lockdown") != lockdown:
        return "the lock-down changed since the PASS"
    return None


def matches(record: dict | None, **kw) -> bool:
    return mismatch(record, **kw) is None


def warn_once(logger: logging.Logger, feature: str, reason: str | None, detail: str) -> None:
    """Log why a feature whose setting is on stays off, once per reason (None = it is on again: forget the reason,
    so the next time it goes off is logged)."""
    if reason is None:
        _warned.pop(feature, None)
    elif _warned.get(feature) != reason:
        _warned[feature] = reason
        logger.warning("%s off although its setting is on: %s (%s); run its probe again", feature, reason, detail)
