"""Release 3.9 Task 3: the skills library.

A skill is a short how-to: a lowercase name, a description that says when to use it, a body of steps (its SKILL.md)
and up to FILES_MAX small UTF-8 text files. It is written on the screen, imported from a SKILL.md or a .zip (read in
memory, nothing written to disk), or drafted by the orchestrator as a card (Task 8). Every saved change is a new version
(skill_versions); Restore copies an older one; archive hides it and keeps its history. At most MAX_SKILLS are not
archived. No key, token or password is ever stored in a skill (KEY_REFUSED).

Pond's own skill, build-an-agent (BUILTIN), is a file in skills_builtin/: read-only, always the orchestrator's, never
attached to a Pond agent (R9). Attachments are [{"skill_id", "pin"}] (pin None = the latest version): on an agent's
version (pond_agents) or a person's orchestrator (loki_skills). resolve() turns them into the text a turn uses,
read_tool() is the read_skill tool (R10) and skills_block() the prompt's <skills> list (R11).

Writes run inside `conn.transaction()` (a savepoint when the caller already opened one). Audit rows name the skill,
version and fields, never their text.
"""
import io
import re
import stat
import unicodedata
import zipfile
import zlib
from functools import cache
from pathlib import Path, PurePosixPath
from uuid import UUID

from psycopg import errors
from psycopg.types.json import Jsonb

from . import audit, instance, memvault, pond_agents
from .orchestrator import _esc

MAX_SKILLS = 50
NAME_RE = r"^[a-z0-9]+(-[a-z0-9]+)*$"
NAME_MAX = 64
DESCRIPTION_MAX = 1024
BODY_MAX = 20_000
FILES_MAX = 10
FILES_BYTES = 200 * 1024
SKILL_MD_BYTES = 24 * 1024  # the SKILL.md itself: a 20,000-character body plus its front matter (R19)
ZIP_BYTES = 1024 * 1024
FILE_PATH_RE = r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,2}$"
BUILTIN = pond_agents.BUILTIN_SKILL  # "build-an-agent", named once (pond_agents cannot import this module)
BUILTIN_DIR = Path(__file__).parent / "skills_builtin" / BUILTIN
TEXT_ONLY = "Text files only"
KEY_REFUSED = pond_agents.KEY_REFUSED
FIELDS = ("name", "description", "body", "files")
FIELD_LABELS = {"name": "Name", "description": "When to use it", "body": "Steps", "files": "Files"}

NO_FRONT_MATTER = "A SKILL.md starts with --- and a name and description."
OUTSIDE = "Links and paths outside the folder are not allowed."
ONE_FOLDER = "The zip must hold one folder with a SKILL.md in it."
UNREADABLE = "That zip cannot be read."
GONE = "A skill you picked is archived or gone. Pick another."
_NAME = re.compile(NAME_RE)
_PATH = re.compile(FILE_PATH_RE)
_KEY_LINE = re.compile(r"^([A-Za-z][\w-]*)\s*:\s*(.*)$")
# Finder's resource forks and folder settings in a zip made on a Mac: never part of the skill
_MAC_JUNK = ("__MACOSX/",)
_COLUMNS = """s.id, s.name, s.version, s.archived_at, s.created_by, s.created_at, s.updated_at, v.description, v.body,
              v.files, v.outside_sources, v.via, v.change_note, v.proposal_id, v.changed_by, v.changed_at"""


class SkillInvalid(ValueError):
    """A field or an upload breaks a rule; the message says which, in plain words (a 422)."""


class SkillConflict(Exception):
    """The change cannot be made as things stand (the limit, a taken name, a newer version, an archived skill);
    `.words` says why (a 409)."""

    def __init__(self, words: str):
        super().__init__(words)
        self.words = words


class SkillNotFound(LookupError):
    """No skill with that id (a 404)."""


# --- SKILL.md and zip import ---------------------------------------------------------------------------------------

def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_skill_md(text: str) -> dict:
    """{name, description, body} from a SKILL.md: front matter between a first line `---` and the next `---`, of
    `key: value` lines (quotes stripped) and `>` / `|` block values (the indented lines after, folded with spaces for
    `>`, kept for `|`). Other keys (allowed-tools, ...) are ignored: they never widen anything. A missing name or
    description is "" (check_fields refuses it)."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿").split("\n")
    if not lines or lines[0].strip() != "---":
        raise SkillInvalid(NO_FRONT_MATTER)
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise SkillInvalid(NO_FRONT_MATTER) from None
    meta, i = {}, 1
    while i < end:
        m = _KEY_LINE.match(lines[i])
        i += 1
        if not m:
            continue
        key, value = m.group(1).lower(), m.group(2).strip()
        if value[:1] in (">", "|") and value.rstrip("+-") in (">", "|"):
            block = []
            while i < end and (not lines[i].strip() or lines[i][:1] in " \t"):
                block.append(lines[i])
                i += 1
            if value[0] == ">":
                meta[key] = " ".join(b.strip() for b in block if b.strip())
            else:
                indent = min((len(b) - len(b.lstrip()) for b in block if b.strip()), default=0)
                meta[key] = "\n".join(b[indent:].rstrip() for b in block).strip("\n")
        else:
            meta[key] = _unquote(value)
    return {"name": meta.get("name", ""), "description": meta.get("description", ""),
            "body": "\n".join(lines[end + 1:]).strip()}


def decode_text(data: bytes) -> str:
    """The bytes as UTF-8 text, else SkillInvalid(TEXT_ONLY) (a NUL counts as binary)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SkillInvalid(TEXT_ONLY) from None
    if "\x00" in text:  # a binary file that happens to be valid UTF-8 (and a NUL cannot be stored)
        raise SkillInvalid(TEXT_ONLY)
    return text


def _member_path(info: zipfile.ZipInfo) -> PurePosixPath:
    """The member's path, refused (OUTSIDE) when it is absolute, climbs out (..), uses a backslash or a drive, or is
    a link."""
    name = info.filename
    if (name.startswith("/") or "\\" in name or ":" in name or ".." in name.split("/")
            or stat.S_ISLNK(info.external_attr >> 16)):
        raise SkillInvalid(OUTSIDE)
    return PurePosixPath(name)


def read_zip(data: bytes) -> dict:
    """{name, description, body, files: [{path, text}]} from a skill's zip, read in memory: at most ZIP_BYTES; exactly
    one top folder holding SKILL.md; every member's name checked before anything is read; the declared sizes summed
    (SKILL.md at most SKILL_MD_BYTES, the other files FILES_BYTES) before any read, and each read capped at its size;
    every file UTF-8 text (else TEXT_ONLY). Folders and a Mac's __MACOSX folder are skipped."""
    if len(data) > ZIP_BYTES:
        raise SkillInvalid("The zip can be at most 1 MB.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        raise SkillInvalid("That is not a zip file.") from None
    with zf:
        members = []
        for info in zf.infolist():
            path = _member_path(info)
            if info.filename.startswith(_MAC_JUNK) or info.is_dir():
                continue
            if path.name == ".DS_Store":
                continue
            members.append((path, info))
        tops = {p.parts[0] for p, _ in members}
        if len(tops) != 1 or any(len(p.parts) < 2 for p, _ in members):
            raise SkillInvalid(ONE_FOLDER)
        md = [info for p, info in members if p.parts[1:] == ("SKILL.md",)]
        if not md:
            raise SkillInvalid(ONE_FOLDER)
        extra = [(PurePosixPath(*p.parts[1:]).as_posix(), info) for p, info in members if info is not md[0]]
        if md[0].file_size > SKILL_MD_BYTES:
            raise SkillInvalid("The SKILL.md can be at most 24 KB.")
        if sum(info.file_size for _, info in extra) > FILES_BYTES:
            raise SkillInvalid("The other files can be at most 200 KB together.")
        if len(extra) > FILES_MAX:
            raise SkillInvalid(f"A skill can have at most {FILES_MAX} files besides its SKILL.md.")

        def read(info) -> str:
            try:
                with zf.open(info) as f:
                    raw = f.read(info.file_size + 1)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError, ValueError):
                # a bad CRC, an encrypted member, an unsupported compression or a cut stream
                raise SkillInvalid(UNREADABLE) from None
            if len(raw) > info.file_size:  # the member is bigger than it said
                raise SkillInvalid("The other files can be at most 200 KB together.")
            return decode_text(raw)
        fields = parse_skill_md(read(md[0]))
        files = sorted(({"path": path, "text": read(info)} for path, info in extra), key=lambda f: f["path"])
    return {**fields, "files": files}


# --- fields --------------------------------------------------------------------------------------------------------

def _clean(raw, what: str) -> str:
    """Trimmed text with control and format characters removed, except newline and tab."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise SkillInvalid(f"{what} must be text.")
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in text
                   if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")).strip()


def _check_files(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SkillInvalid("Files must be a list.")
    if len(raw) > FILES_MAX:
        raise SkillInvalid(f"A skill can have at most {FILES_MAX} files besides its SKILL.md.")
    out, seen = [], set()
    for item in raw:
        path, text = (item.get("path"), item.get("text")) if isinstance(item, dict) else (None, None)
        if not isinstance(path, str) or not isinstance(text, str):
            raise SkillInvalid("Each file needs a path and its text.")
        if not _PATH.match(path) or {".", ".."} & set(path.split("/")) or path == "SKILL.md":
            raise SkillInvalid("A file path is up to three parts of letters, numbers, dots, dashes and underscores "
                               "(scripts/run.sh), and not SKILL.md.")
        if path in seen:
            raise SkillInvalid("Two files have the same path.")
        if "\x00" in text:
            raise SkillInvalid(TEXT_ONLY)
        seen.add(path)
        out.append({"path": path, "text": text})
    if sum(len(f["text"].encode()) for f in out) > FILES_BYTES:
        raise SkillInvalid("The other files can be at most 200 KB together.")
    return sorted(out, key=lambda f: f["path"])


def check_fields(raw: dict) -> dict:
    """The skill's fields, cleaned and checked: {name, description, body, files ([{path, text}] by path)}. Raises
    SkillInvalid, with KEY_REFUSED when a key is in any of them; the built-in's name is never taken."""
    name = _clean(raw.get("name"), "The name")
    description = _clean(raw.get("description"), "When to use it")
    body = _clean(raw.get("body"), "The steps")
    files = _check_files(raw.get("files"))
    if any(memvault.looks_secret(t) for t in (name, description, body, *(f["text"] for f in files))):
        raise SkillInvalid(KEY_REFUSED)
    if not _NAME.match(name) or len(name) > NAME_MAX:
        raise SkillInvalid(f"A skill name is lowercase letters, numbers and dashes (follow-up), at most {NAME_MAX} "
                           "characters.")
    if name == BUILTIN:
        raise SkillInvalid(f"{BUILTIN} is Pond's own skill. Pick another name.")
    if not 1 <= len(description) <= DESCRIPTION_MAX:
        raise SkillInvalid(f"Say when to use it in 1 to {DESCRIPTION_MAX:,} characters.")
    if not 1 <= len(body) <= BODY_MAX:
        raise SkillInvalid(f"The steps are 1 to {BODY_MAX:,} characters.")
    return {"name": name, "description": description, "body": body, "files": files}


# --- the built-in --------------------------------------------------------------------------------------------------

@cache
def _builtin_fields() -> dict:
    return parse_skill_md((BUILTIN_DIR / "SKILL.md").read_text(encoding="utf-8"))


def builtin() -> dict:
    """Pond's own build-an-agent skill (read once from skills_builtin/), shaped as a listed and a resolved skill."""
    f = _builtin_fields()
    return {"id": BUILTIN, "skill_id": BUILTIN, "name": f["name"], "version": 1, "pin": None,
            "description": f["description"], "body": f["body"], "files": [], "outside_sources": [],
            "archived_at": None, "builtin": True, "missing": False}


# --- reads ---------------------------------------------------------------------------------------------------------

def _out(row: dict) -> dict:
    return {**row, "files": list(row["files"]), "outside_sources": list(row["outside_sources"]), "builtin": False}


async def current(conn, skill_id) -> dict | None:
    """The skill with its current version's fields, or None."""
    row = await (await conn.execute(
        f"""select {_COLUMNS} from skills s join skill_versions v on v.skill_id = s.id and v.version = s.version
            where s.id = %s""", (skill_id,))).fetchone()
    return _out(row) if row else None


async def listing(conn) -> list[dict]:
    """The built-in first (builtin: True, read-only), then every skill (live by name, then archived), without their
    steps or file texts (files: paths)."""
    rows = await (await conn.execute(
        f"""select {_COLUMNS} from skills s join skill_versions v on v.skill_id = s.id and v.version = s.version
            order by s.archived_at is not null, s.name""")).fetchall()
    b = builtin()
    out = [{k: b[k] for k in ("id", "name", "version", "description", "outside_sources", "archived_at", "builtin")}
           | {"files": [], "changed_at": None}]
    for r in rows:
        out.append({"id": r["id"], "name": r["name"], "version": r["version"], "description": r["description"],
                    "files": [f["path"] for f in r["files"]], "outside_sources": list(r["outside_sources"]),
                    "archived_at": r["archived_at"], "changed_at": r["changed_at"], "builtin": False})
    return out


async def live_count(conn) -> int:
    row = await (await conn.execute("select count(*) as n from skills where archived_at is null")).fetchone()
    return row["n"]


async def versions(conn, skill_id) -> list[dict]:
    """The skill's versions, newest first, each with the changer's display name (changed_by_name)."""
    rows = await (await conn.execute(
        """select v.*, u.display_name as changed_by_name from skill_versions v
           left join users u on u.id = v.changed_by where v.skill_id = %s order by v.version desc""",
        (skill_id,))).fetchall()
    return [{**r, "files": list(r["files"]), "outside_sources": list(r["outside_sources"])} for r in rows]


def _missing(ref: dict, name: str | None = None) -> dict:
    return {"skill_id": ref["skill_id"], "name": name, "version": None, "pin": ref.get("pin"), "description": "",
            "body": "", "files": [], "outside_sources": [], "missing": True}


async def resolve(conn, refs: list[dict]) -> list[dict]:
    """Attachments ([{skill_id, pin}]) -> [{skill_id, name, version, pin, description, body, files, outside_sources,
    missing}] in the same order: the pinned version when it exists, else the latest; an archived or unknown skill is
    `missing` (its name kept when known)."""
    ids = []
    for ref in refs:
        try:
            ids.append(str(UUID(str(ref["skill_id"]))))
        except ValueError:
            ids.append(None)
    known = {i for i in ids if i}
    heads = {str(r["id"]): r for r in await (await conn.execute(
        "select id, name, version, archived_at from skills where id = any(%s::uuid[])",
        (sorted(known),))).fetchall()} if known else {}
    out = []
    for ref, sid in zip(refs, ids):
        head = heads.get(sid) if sid else None
        if head is None or head["archived_at"] is not None:
            out.append(_missing(ref, head["name"] if head else None))
            continue
        pin = ref.get("pin")
        v = None
        if pin is not None:
            v = await (await conn.execute("select * from skill_versions where skill_id = %s and version = %s",
                                          (sid, pin))).fetchone()
        if v is None:
            v = await (await conn.execute("select * from skill_versions where skill_id = %s and version = %s",
                                          (sid, head["version"]))).fetchone()
        out.append({"skill_id": sid, "name": head["name"], "version": v["version"], "pin": pin,
                    "description": v["description"], "body": v["body"], "files": list(v["files"]),
                    "outside_sources": list(v["outside_sources"]), "missing": False})
    return out


async def check_attachable(conn, refs: list[dict], *, already: list[dict] = ()) -> None:
    """R9: every skill attached anew, or kept with a changed pin (not in `already`, the attachments saved before, as
    the same skill and pin), exists and is not archived (SkillConflict GONE), and its pin names one of its versions
    (SkillInvalid). A skill kept as it was stays even when archived since (it reads as missing). The built-in is
    never attached: refs are skill uuids (pond_agents.check_fields refuses BUILTIN)."""
    before = {(str(r["skill_id"]), r.get("pin")) for r in already}
    new = [r for r in refs if (str(r["skill_id"]), r.get("pin")) not in before]
    if not new:
        return
    rows = {str(r["id"]): r for r in await (await conn.execute(
        "select id, name, version from skills where id = any(%s::uuid[]) and archived_at is null",
        ([str(r["skill_id"]) for r in new],))).fetchall()}
    for r in new:
        head = rows.get(str(r["skill_id"]))
        if head is None:
            raise SkillConflict(GONE)
        if r.get("pin") is not None and r["pin"] > head["version"]:
            raise SkillInvalid(f"The skill {head['name']} has no version {r['pin']}.")


# --- writes --------------------------------------------------------------------------------------------------------

async def _audit(conn, action: str, actor, skill_id, version: int, via: str, **extra) -> None:
    await audit.record(conn, action=action, outcome="ok", actor_user_id=actor, target=str(skill_id),
                       detail={"skill_id": str(skill_id), "version": version, "via": via, **extra})


async def _limit_lock(conn) -> None:
    """One writer at a time counts the live skills and checks names (released when the transaction ends)."""
    await conn.execute("select pg_advisory_xact_lock(hashtext('pond:skills'))")


async def _name_clash(conn, name: str, skill_id) -> None:
    row = await (await conn.execute(
        "select 1 from skills where name = %s and archived_at is null and id is distinct from %s",
        (name, skill_id))).fetchone()
    if row:
        raise SkillConflict(f"A skill is already called {name}. Pick another name.")


async def _insert_version(conn, skill_id, version: int, fields: dict, *, actor, via: str, note: str, proposal_id,
                          outside_sources) -> None:
    await conn.execute(
        """insert into skill_versions (skill_id, version, description, body, files, outside_sources, via,
                                       change_note, proposal_id, changed_by)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (skill_id, version, fields["description"], fields["body"], Jsonb(list(fields["files"])),
         sorted(set(outside_sources)), via, note, proposal_id, actor))


async def create(conn, actor, fields: dict, *, via: str, proposal_id=None, outside_sources=()) -> dict:
    """A new skill at version 1 ("Created") from check_fields' output. SkillConflict at MAX_SKILLS live skills or
    when a live skill has the name."""
    try:
        async with conn.transaction():
            await _limit_lock(conn)
            if await live_count(conn) >= MAX_SKILLS:
                raise SkillConflict(f"Pond has {MAX_SKILLS} skills already. Archive one first.")
            await _name_clash(conn, fields["name"], None)
            skill_id = (await (await conn.execute(
                "insert into skills (name, created_by) values (%s, %s) returning id",
                (fields["name"], actor))).fetchone())["id"]
            await _insert_version(conn, skill_id, 1, fields, actor=actor, via=via, note="Created",
                                  proposal_id=proposal_id, outside_sources=outside_sources)
            await _audit(conn, "pond.skill_created", actor, skill_id, 1, via)
    except errors.UniqueViolation:
        raise SkillConflict(f"A skill is already called {fields['name']}. Pick another name.") from None
    return await current(conn, skill_id)


async def _locked(conn, skill_id) -> dict:
    """The skill's current row, locked for update; SkillNotFound if none; an archived skill cannot be changed."""
    await conn.execute("select 1 from skills where id = %s for update", (skill_id,))
    cur = await current(conn, skill_id)
    if cur is None:
        raise SkillNotFound("no such skill")
    if cur["archived_at"] is not None:
        raise SkillConflict(f"{cur['name']} is archived. Bring it back first.")
    return cur


async def _write_version(conn, cur: dict, actor, fields: dict, *, via: str, note: str, proposal_id, outside_sources,
                         changed: list[str]) -> dict:
    version = cur["version"] + 1
    if fields["name"] != cur["name"]:
        await _name_clash(conn, fields["name"], cur["id"])
    await _insert_version(conn, cur["id"], version, fields, actor=actor, via=via, note=note, proposal_id=proposal_id,
                          outside_sources=outside_sources)
    await conn.execute("update skills set version = %s, name = %s, updated_at = now() where id = %s",
                       (version, fields["name"], cur["id"]))
    await _audit(conn, "pond.skill_changed", actor, cur["id"], version, via, fields=changed)
    return await current(conn, cur["id"])


def _changed(cur: dict, fields: dict) -> list[str]:
    return [f for f in FIELDS if fields[f] != cur[f]]


async def save_version(conn, skill_id, actor, fields: dict, *, base_version: int, via: str, proposal_id=None,
                       outside_sources=(), note: str | None = None) -> dict:
    """A new version with check_fields' output, made against `base_version` (SkillConflict when the skill moved on).
    The change note is the changed fields' labels or `note`; the version keeps the earlier marks plus
    `outside_sources`. Nothing changed and no note: no new version, the skill as it is."""
    try:
        async with conn.transaction():
            cur = await _locked(conn, skill_id)
            if base_version != cur["version"]:
                raise SkillConflict(f"The skill changed since you opened it (now version {cur['version']}). "
                                    "Reload and try again.")
            changed = _changed(cur, fields)
            if not changed and note is None:
                return cur
            return await _write_version(
                conn, cur, actor, fields, via=via, proposal_id=proposal_id,
                note=note if note is not None else ", ".join(FIELD_LABELS[f] for f in changed),
                outside_sources=[*cur["outside_sources"], *outside_sources], changed=changed)
    except errors.UniqueViolation:
        raise SkillConflict(f"A skill is already called {fields['name']}. Pick another name.") from None


async def restore(conn, skill_id, actor, version: int) -> dict:
    """A new version copying `version` ("Restored version N", with that version's marks), checked again. The name is
    the skill's, not the version's (versions do not keep one)."""
    async with conn.transaction():
        cur = await _locked(conn, skill_id)
        old = await (await conn.execute("select * from skill_versions where skill_id = %s and version = %s",
                                        (skill_id, version))).fetchone()
        if old is None:
            raise SkillInvalid(f"There is no version {version}.")
        fields = check_fields({"name": cur["name"], "description": old["description"], "body": old["body"],
                               "files": list(old["files"])})
        return await _write_version(conn, cur, actor, fields, via="restore", note=f"Restored version {version}",
                                    proposal_id=None, outside_sources=old["outside_sources"],
                                    changed=_changed(cur, fields))


async def set_archived(conn, skill_id, actor, archived: bool, *, via: str = "screen") -> dict:
    """Archive a skill (hidden, history kept; an agent it is attached to then reads it as missing) or bring it back
    (its name and MAX_SKILLS checked again: SkillConflict)."""
    try:
        async with conn.transaction():
            await _limit_lock(conn)
            await conn.execute("select 1 from skills where id = %s for update", (skill_id,))
            cur = await current(conn, skill_id)
            if cur is None:
                raise SkillNotFound("no such skill")
            if (cur["archived_at"] is not None) == archived:
                return cur
            if not archived:
                await _name_clash(conn, cur["name"], skill_id)
                if await live_count(conn) >= MAX_SKILLS:
                    raise SkillConflict(f"Pond has {MAX_SKILLS} skills already. Archive one first.")
            await conn.execute(
                "update skills set archived_at = case when %s then now() end, updated_at = now() where id = %s",
                (archived, skill_id))
            await _audit(conn, "pond.skill_archived", actor, skill_id, cur["version"], via, archived=archived)
    except errors.UniqueViolation:
        raise SkillConflict(f"A skill is already called {cur['name']}. Pick another name.") from None
    return await current(conn, skill_id)


# --- the orchestrator's own skills ------------------------------------------------------------------------------------

async def _loki_refs(conn, user_id) -> list[dict]:
    rows = await (await conn.execute(
        """select l.skill_id, l.pin from loki_skills l join skills s on s.id = l.skill_id
           where l.user_id = %s order by s.name""", (user_id,))).fetchall()
    return [{"skill_id": str(r["skill_id"]), "pin": r["pin"]} for r in rows]


async def loki_skills(conn, user_id) -> list[dict]:
    """The person's orchestrator skills, resolved: the built-in first, then the ones they attached (by name)."""
    return [builtin(), *await resolve(conn, await _loki_refs(conn, user_id))]


async def set_loki_skills(conn, user_id, refs, actor, *, via: str = "screen") -> None:
    """Replace the person's orchestrator skills with `refs` ([{skill_id, pin}]; the built-in is always on, so it is left
    out if sent). Each new one is checked (check_attachable); audited as pond.loki_skills with the ids only and `via`
    ("screen", or "card" for an approved attach_skill card)."""
    refs = [r for r in (refs or []) if not (isinstance(r, dict) and r.get("skill_id") == BUILTIN)]
    try:
        refs = pond_agents.check_skill_refs(refs)
    except pond_agents.AgentInvalid as exc:
        raise SkillInvalid(str(exc).replace("An agent", instance.orchestrator())) from None
    async with conn.transaction():
        await check_attachable(conn, refs, already=await _loki_refs(conn, user_id))
        await conn.execute("delete from loki_skills where user_id = %s", (user_id,))
        for r in refs:
            await conn.execute("insert into loki_skills (user_id, skill_id, pin, added_by) values (%s, %s, %s, %s)",
                               (user_id, r["skill_id"], r["pin"], actor))
        await audit.record(conn, action="pond.loki_skills", outcome="ok", actor_user_id=actor, target=str(user_id),
                           detail={"skills": [r["skill_id"] for r in refs], "via": via})


# --- what turns use ------------------------------------------------------------------------------------------------

def _skill_md(s: dict) -> str:
    description = "\n".join(f"  {line}" for line in s["description"].split("\n"))
    return f"---\nname: {s['name']}\ndescription: |\n{description}\n---\n\n{s['body']}\n"


def files_for_sandbox(resolved: list[dict]) -> list[dict]:
    """The resolved skills as the sandbox's /skills folders: [{"name", "files": [{"path": "SKILL.md", "text"}, ...]}]
    (SKILL.md rebuilt from the name, description and steps); missing ones left out."""
    return [{"name": s["name"], "files": [{"path": "SKILL.md", "text": _skill_md(s)}, *s["files"]]}
            for s in resolved if not s.get("missing")]


MARKED_LINE = "drafted from outside text; read it with read_skill before using it"


def skills_block(skills: list[dict]) -> str:
    """The prompt's <skills> list (R11): each skill's name and description, escaped; "" when none (missing ones are
    left out). The same block for a Pond turn and for the orchestrator. A skill drafted from outside text (marks) is
    listed by name only, with MARKED_LINE: no outside text reaches the prompt, so the turn is not marked until
    read_skill reads it."""
    shown = [s for s in skills if not s.get("missing")]
    if not shown:
        return ""
    lines = [f'<skill name="{_esc(s["name"])}">{MARKED_LINE}</skill>' if s.get("outside_sources")
             else f'<skill name="{_esc(s["name"])}">{_esc(s["description"])}</skill>' for s in shown]
    return "<skills>\n" + "\n".join(lines) + "\n</skills>"


async def _for_turn(conn, ctx, name: str) -> dict:
    """The skill `name` as this turn may read it: a Pond turn only an attached one at its pin; the orchestrator any live
    skill (at the person's pin when they attached it) and the built-in."""
    from .agent_tools import ToolError  # agent_tools imports this module lazily (its read_skill wrapper)
    pond = getattr(ctx, "pond", None)
    if pond is not None:
        for s in await resolve(conn, list(pond.skills)):
            if not s["missing"] and s["name"] == name:
                return s
        raise ToolError(f"That skill is not attached to {pond.name}.")
    if name == BUILTIN:
        return builtin()
    row = await (await conn.execute("select id from skills where name = %s and archived_at is null",
                                    (name,))).fetchone()
    if row is None:
        raise ToolError(f"There is no skill called {name[:NAME_MAX]}.")
    pins = {r["skill_id"]: r["pin"] for r in await _loki_refs(conn, ctx.user_id)}
    (s,) = await resolve(conn, [{"skill_id": str(row["id"]), "pin": pins.get(str(row["id"]))}])
    return s


async def read_tool(ctx, args: dict) -> dict:
    """read_skill {name, file?} (R10): {"skill": {name, version, description, body, files: [paths]}}, or one file
    {"skill", "file", "text"}. A skill drafted from outside text (marks) comes as untrusted content and taints the
    turn "skill:<origin>"."""
    from .agent_tools import ToolError, _untrusted, taint_derived
    async with ctx.pool.connection() as conn:
        s = await _for_turn(conn, ctx, args["name"])
    marks = s["outside_sources"]
    wrap = _untrusted if marks else (lambda text: text)
    taint_derived(ctx, "skill", marks)
    file = args.get("file")
    if file and file != "SKILL.md":
        found = next((f for f in s["files"] if f["path"] == file), None)
        if found is None:
            raise ToolError(f"The skill {s['name']} has no file {file[:200]}.")
        return {"skill": s["name"], "file": file, "text": wrap(found["text"])}
    return {"skill": {"name": s["name"], "version": s["version"], "description": s["description"],
                      "body": wrap(s["body"]), "files": [f["path"] for f in s["files"]]}}


# --- the orchestrator's skill tools and the pond_skill card (Task 8) --------------------------------------------------
# the orchestrator drafts a new skill or a change of one as
# a card (pond_agents.make_card); nothing is saved until the owner approves it (approve_card checks it again against the
# skill as it is then).

CARD_KIND = "pond_skill"
CHANGED_SINCE = f"The skill changed since this card was made; ask {instance.orchestrator()} again."
GONE_SINCE = f"That skill no longer exists; ask {instance.orchestrator()} again."


def _file_sizes(files) -> list[dict]:
    """Skill files as a card's `before` shows them: paths and sizes, never their text."""
    return [{"path": f["path"], "size": len(f["text"].encode())} for f in files]


async def list_tool(ctx, args: dict) -> dict:
    """list_skills: the built-in and every live skill (name, description, version). A description drafted after
    reading outside text comes as untrusted content and marks the turn (skill:<origin>)."""
    from .agent_tools import _untrusted, taint_derived
    async with ctx.pool.connection() as conn:
        rows = [r for r in await listing(conn) if r["archived_at"] is None]
    taint_derived(ctx, "skill", {o for r in rows for o in r["outside_sources"]})
    return {"skills": [{"name": r["name"],
                        "description": _untrusted(r["description"]) if r["outside_sources"] else r["description"],
                        "version": r["version"], "builtin": r["builtin"]} for r in rows]}


def _tool_error(exc: Exception):
    from .agent_tools import ToolError
    return ToolError(getattr(exc, "words", None) or str(exc))


async def propose_tool(ctx, args: dict) -> dict:
    """propose_skill: a new skill drafted as a card (op create), its fields checked now (check_fields, the name, the
    limit); the card's approval checks them again."""
    from .agent_tools import ToolError
    pond_agents.no_keys(args)
    async with ctx.pool.connection() as conn, conn.transaction():
        try:
            fields = check_fields({k: args.get(k) for k in FIELDS})
        except SkillInvalid as exc:
            raise _tool_error(exc) from None
        if await (await conn.execute("select 1 from skills where name = %s and archived_at is null",
                                     (fields["name"],))).fetchone():
            raise ToolError(f"A skill is already called {fields['name']}: use propose_skill_change for it, or pick "
                            "another name.")
        if await live_count(conn) >= MAX_SKILLS:
            raise ToolError(f"Pond has {MAX_SKILLS} skills already. The owner archives one first.")
        payload = {"op": "create", "skill_id": None, "name": fields["name"], "base_version": None, "fields": fields,
                   "before": None}
        return await pond_agents.make_card(conn, ctx, kind=CARD_KIND, title=f"New skill · {fields['name']}",
                                           payload=payload, op="create", what=fields["name"])


async def propose_change_tool(ctx, args: dict) -> dict:
    """propose_skill_change {name, description?, body?, files?}: a change of one live skill as a card (op change)
    against its version now; `files` replaces all its files. The card holds the changed fields and their values
    before (files as paths and sizes)."""
    from .agent_tools import ToolError
    pond_agents.no_keys(args)
    name = str(args.get("name") or "").strip()
    if name == BUILTIN:
        raise ToolError(f"{BUILTIN} is Pond's own skill; it cannot be changed.")
    async with ctx.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute("select id from skills where name = %s and archived_at is null",
                                        (name,))).fetchone()
        if row is None:
            raise ToolError(f"There is no skill called {name[:NAME_MAX]}. list_skills shows them.")
        cur = await current(conn, row["id"])
        raw = {f: cur[f] for f in FIELDS}
        raw.update({k: args[k] for k in ("description", "body", "files") if args.get(k) is not None})
        try:
            fields = check_fields(raw)
        except SkillInvalid as exc:
            raise _tool_error(exc) from None
        changed = _changed(cur, fields)
        if not changed:
            raise ToolError(f"That is how {name} is already: there is nothing to change.")
        before = {f: (_file_sizes(cur[f]) if f == "files" else cur[f]) for f in changed}
        payload = {"op": "change", "skill_id": str(cur["id"]), "name": cur["name"], "base_version": cur["version"],
                   "fields": {f: fields[f] for f in changed}, "before": before}
        return await pond_agents.make_card(conn, ctx, kind=CARD_KIND, title=f"Change skill · {cur['name']}",
                                           payload=payload, op="change", what=cur["name"])


async def approve_card(conn, principal, p: dict, opts: dict) -> dict:
    """Approver for pond_skill cards (inside the card's transaction): a change needs the skill still live at the
    version the card was drafted on (409 CHANGED_SINCE; archived: 409 in the store's words); the fields, the name and
    the limit are checked again (409 in their words). Saved via "card", marked with the card's taint origins. Any
    refusal rolls the whole card back and leaves it open."""
    from fastapi import HTTPException

    from .agent_tools import outside_origins
    from .api import proposal_routes

    payload = p.get("payload") or {}
    op, fields = payload.get("op"), payload.get("fields")
    if op not in ("create", "change") or not isinstance(fields, dict):
        raise HTTPException(409, pond_agents.MALFORMED)
    marks = outside_origins((p.get("taint_source") or "").split(", "))
    try:
        if op == "create":
            s = await create(conn, principal.user_id, check_fields(fields), via="card", proposal_id=p["id"],
                             outside_sources=marks)
        else:
            try:
                skill_id = UUID(str(payload.get("skill_id")))
            except ValueError:
                raise HTTPException(409, pond_agents.MALFORMED) from None
            await conn.execute("select 1 from skills where id = %s for update", (skill_id,))
            cur = await current(conn, skill_id)
            if cur is None:
                raise HTTPException(409, GONE_SINCE)
            if cur["archived_at"] is not None:
                raise SkillConflict(f"{cur['name']} is archived. Bring it back first.")
            if cur["version"] != payload.get("base_version"):
                raise HTTPException(409, CHANGED_SINCE)
            raw = {f: cur[f] for f in FIELDS}
            raw.update({k: v for k, v in fields.items() if k in FIELDS})
            s = await save_version(conn, skill_id, principal.user_id, check_fields(raw), base_version=cur["version"],
                                   via="card", proposal_id=p["id"], outside_sources=marks)
    except (SkillInvalid, SkillConflict) as exc:
        raise HTTPException(409, getattr(exc, "words", None) or str(exc)) from None
    except SkillNotFound:
        raise HTTPException(409, GONE_SINCE) from None
    await proposal_routes.consume_card(conn, principal, p)
    await audit.record(conn, action="proposal.approve", outcome="ok", actor_user_id=principal.user_id,
                       device_id=principal.device_id, target=str(p["id"]),
                       detail={"kind": CARD_KIND, "op": op, "skill_id": str(s["id"]), "version": s["version"]})
    return {"skill_id": str(s["id"]), "version": s["version"]}


def _register() -> None:
    from .api import proposal_routes
    proposal_routes.register_approver(CARD_KIND, approve_card)


_register()
