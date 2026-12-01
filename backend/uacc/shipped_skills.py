"""Release 3.10 Task 1: skills shipped with Pond, as a set.

Every folder under skills_builtin/ in the repo (BUILTIN_DIR), and under settings.shipped_skills_dir for packs a deploy
step fetches, is a read-only skill shipped with Pond when it holds a SKILL.md and a `.pond.json` sidecar:
`{"source", "license", "version", "attribution", "for"}` plus optional `removed` (files dropped from an imported
pack), `commit` and `blobs` (what the deploy step pinned). `for` says who may have it: "loki" (the orchestrator's, on by
default for every owner) and/or "agents" (a Pond agent attaches it by name).

A broken folder never stops Pond: it is skipped with one ERROR line naming the folder and the rule it broke, never
the text. The rules: the folder name is the SKILL.md's name and a skill name; every file is UTF-8 text and not a
link; at most SKILL_FILES_MAX files (SKILL.md counted, as the sandbox helper counts it; the sidecar is not a file of
the skill), at most SKILL_BYTES_MAX bytes of text; no key, token or password anywhere (memvault.looks_secret).

This module imports nothing of Pond's skills or agents at load (skills imports pond_agents, which imports this).
"""
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import memvault
from .config import get_settings

log = logging.getLogger("uacc.shipped_skills")

BUILTIN_DIR = Path(__file__).parent / "skills_builtin"
BUILTIN = "build-an-agent"  # the orchestrator's own skill: always on for it, never attached to a Pond agent
SKILL_FILES_MAX = 200  # SKILL.md included (the helper's per-skill cap)
SKILL_BYTES_MAX = 3 * 2**20
FOR_VALUES = ("loki", "agents")
LICENSES = ("Pond", "Apache-2.0")
BADGE = "Shipped with Pond"
SIDECAR = ".pond.json"
_REQUIRED = frozenset({"source", "license", "version", "attribution", "for"})
_OPTIONAL = frozenset({"removed", "commit", "blobs"})
_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")  # skills.NAME_RE (that module imports this one)
_NAME_MAX = 64


@dataclass(frozen=True)
class Shipped:
    name: str
    description: str
    body: str
    files: tuple[dict, ...]  # {"path", "text"}, SKILL.md and the sidecar excluded, by path
    source: str
    license: str
    version: str
    attribution: str
    for_: frozenset[str]
    removed: tuple[str, ...]


class _Broken(Exception):
    """The rule a folder broke, in plain words (logged with the folder's name, never its text)."""


def _sidecar(folder: Path) -> dict:
    path = folder / SIDECAR
    if path.is_symlink() or not path.is_file():
        raise _Broken("no .pond.json sidecar")
    try:
        meta = json.loads(path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _Broken(".pond.json is not JSON") from None
    if not isinstance(meta, dict):
        raise _Broken(".pond.json is not an object")
    keys = set(meta)
    if not _REQUIRED <= keys or not keys <= _REQUIRED | _OPTIONAL:
        raise _Broken(".pond.json keys are not source, license, version, attribution, for (+ removed, commit, blobs)")
    if not all(isinstance(meta[k], str) for k in ("source", "license", "version", "attribution")) \
            or not meta["source"] or not meta["version"]:
        raise _Broken(".pond.json source, license, version and attribution must be text")
    if meta["license"] not in LICENSES:
        raise _Broken(".pond.json license is not one Pond ships")
    who = meta["for"]
    if not isinstance(who, list) or not who or len(set(who)) != len(who) \
            or not all(isinstance(w, str) and w in FOR_VALUES for w in who):
        raise _Broken('.pond.json "for" must list "loki" and/or "agents"')
    removed = meta.get("removed", [])
    if not isinstance(removed, list) or not all(isinstance(r, str) for r in removed):
        raise _Broken('.pond.json "removed" must be a list of paths')
    if not isinstance(meta.get("commit", ""), str) or not isinstance(meta.get("blobs", []), (list, dict)):
        raise _Broken('.pond.json "commit" must be text and "blobs" a list or an object')
    if any(memvault.looks_secret(v) for v in (meta["source"], meta["version"], meta["attribution"], *removed)):
        raise _Broken("a key or password is in .pond.json")
    return meta


def _text(data: bytes, rel: str) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _Broken(f"{rel} is not UTF-8 text") from None
    if "\x00" in text:
        raise _Broken(f"{rel} is not UTF-8 text")
    return text


def _walk(folder: Path) -> list[tuple[str, Path]]:
    """(relative posix path, path) of every file in the folder, links refused, before anything is read."""
    out = []
    for top, dirs, names in os.walk(folder, followlinks=False):
        for name in [*dirs, *names]:
            path = Path(top) / name
            if path.is_symlink():
                raise _Broken(f"{path.relative_to(folder).as_posix()} is a link")
        for name in names:
            path = Path(top) / name
            if not path.is_file():
                raise _Broken(f"{path.relative_to(folder).as_posix()} is not a file")
            out.append((path.relative_to(folder).as_posix(), path))
    return out


# Release 3.10 Task 5: a loaded folder of the repo's own skills_builtin/, by its path, with the SHA-256 of every
# file it held. The imported pptx and docx packs are ~3 MB of text to check (memvault.looks_secret is the slow part;
# hashing the bytes is not), so a re-read (reset_cache, once per test) reuses a repo folder whose files are all
# byte-for-byte unchanged instead of checking them again. Hashing, not size and mtime, so a same-size edit within one
# clock tick is still seen. Only the repo's folders are kept; a broken folder is never kept.
_REPO_DIR = Path(__file__).parent / "skills_builtin"
_loaded: dict[Path, tuple[tuple, Shipped]] = {}


def _signature(walked: list[tuple[str, Path]]) -> tuple:
    return tuple(sorted((rel, hashlib.sha256(p.read_bytes()).hexdigest()) for rel, p in walked))


def _load_one(folder: Path) -> Shipped:
    if not _NAME.match(folder.name) or len(folder.name) > _NAME_MAX:
        raise _Broken("the folder name is not a skill name (lowercase letters, numbers and dashes)")
    walked = _walk(folder)
    if folder.parent != _REPO_DIR:
        return _read_one(folder, walked)
    sig = _signature(walked)
    kept = _loaded.get(folder)
    if kept is not None and kept[0] == sig:
        return kept[1]
    shipped = _read_one(folder, walked)
    _loaded[folder] = (sig, shipped)
    return shipped


def _read_one(folder: Path, walked: list[tuple[str, Path]]) -> Shipped:
    from .skills import SkillInvalid, parse_skill_md  # lazily: skills imports this module through pond_agents
    meta = _sidecar(folder)
    entries = [(rel, p) for rel, p in walked if rel != SIDECAR]
    if len(entries) > SKILL_FILES_MAX:  # SKILL.md is among them
        raise _Broken(f"more than {SKILL_FILES_MAX} files")
    if sum(p.stat().st_size for _, p in entries) > SKILL_BYTES_MAX:
        raise _Broken(f"more than {SKILL_BYTES_MAX} bytes")
    texts = {rel: _text(p.read_bytes(), rel) for rel, p in entries}
    if any(memvault.looks_secret(t) for t in texts.values()):
        raise _Broken("a key or password is in its text")
    if "SKILL.md" not in texts:
        raise _Broken("no SKILL.md")
    try:
        fields = parse_skill_md(texts["SKILL.md"])
    except SkillInvalid:
        raise _Broken("SKILL.md has no front matter") from None
    if fields["name"] != folder.name:
        raise _Broken("the SKILL.md name is not the folder name")
    if not fields["description"] or not fields["body"]:
        raise _Broken("SKILL.md needs a description and steps")
    files = tuple({"path": rel, "text": texts[rel]} for rel in sorted(texts) if rel != "SKILL.md")
    return Shipped(name=folder.name, description=fields["description"], body=fields["body"], files=files,
                   source=meta["source"], license=meta["license"], version=meta["version"],
                   attribution=meta["attribution"], for_=frozenset(meta["for"]),
                   removed=tuple(meta.get("removed", [])))


def load_dir(path: Path) -> dict[str, Shipped]:
    """{name: Shipped} of every skill folder in `path` (by name); a missing `path` is none. A folder without a SKILL.md
    is not a skill (ignored); a broken one is skipped with one log.error naming it and the rule."""
    out: dict[str, Shipped] = {}
    if not path.is_dir():
        return out
    for folder in sorted(path.iterdir(), key=lambda p: p.name):
        if folder.is_symlink():
            log.error("Shipped skill folder %s skipped: it is a link", folder.name)
            continue
        if not folder.is_dir() or not (folder / "SKILL.md").exists() and not (folder / SIDECAR).exists():
            continue
        try:
            out[folder.name] = _load_one(folder)
        except (_Broken, OSError) as exc:
            rule = str(exc) if isinstance(exc, _Broken) else "it cannot be read"
            log.error("Shipped skill folder %s skipped: %s", folder.name, rule)
    return out


def deploy_dir() -> Path:
    """settings.shipped_skills_dir: the packs a deploy step fetched (tests point it elsewhere)."""
    return get_settings().shipped_skills_dir


_cache: dict[str, Shipped] | None = None


def all_shipped() -> dict[str, Shipped]:
    """Every shipped skill: skills_builtin/, then the deploy folder when it exists; a name in both keeps the repo's.
    Read once (reset_cache reads again)."""
    global _cache
    if _cache is None:
        found = load_dir(BUILTIN_DIR)
        for name, s in load_dir(deploy_dir()).items():
            if name in found:
                log.error("Shipped skill folder %s in the deploy folder skipped: Pond ships one of that name", name)
                continue
            found[name] = s
        _cache = found
    return _cache


def reset_cache() -> None:
    global _cache
    _cache = None


def for_loki() -> list[Shipped]:
    """The shipped skills the orchestrator may have: build-an-agent first, then by name."""
    return sorted((s for s in all_shipped().values() if "loki" in s.for_), key=lambda s: (s.name != BUILTIN, s.name))


def for_agents(name: str) -> Shipped | None:
    """The shipped skill `name` when a Pond agent may have it, else None."""
    s = all_shipped().get(name) if isinstance(name, str) else None
    return s if s is not None and "agents" in s.for_ else None
