"""Files out of the sandbox (Release 3.10 Task 7).

A Studio turn hands a finished file over with `deliver_file(path, title, kind, venture)`. The helper opens the file
(`sandbox.open_file`: its read-only descriptor, size and SHA-256, never its bytes on the line); Pond checks the kind
by the path's extension and the file's first bytes, then stores a `pond_deliveries` row for the turn's own owner,
audits `pond.deliver` (ids, the path, size, hash, kind, venture and the mark: never the title) and leaves the owner a
`file_ready` notice (the push carries the kind only). The descriptor is closed at once: every later read (a
download, a preview, Task 9's Drive save) opens the file again and checks its SHA-256 against the row's.

A delivery is `marked` when the turn read outside text or another agent's words:
Pond's automatic Drive save then waits for the owner's tap. Only an owner's turn delivers; owners see
every delivery of an agent, and only the delivery's own owner sees its Drive link and may tap Save. The title is
agent text: shown as plain text, and sanitised before it is ever part of a file name."""
import asyncio
import hashlib
import logging
import os
import re
import unicodedata
from collections.abc import AsyncIterator, Callable
from uuid import UUID

from . import audit, brand, memvault, sandbox, timeutil
from .agent_tools import ToolError
from .calendar_google import DRIVE_SCOPE
from .pond_agents import KEY_REFUSED
from .registry import POND

log = logging.getLogger("uacc.deliveries")

# kind -> (the path's extension, the file's first bytes; a video's "ftyp" is at offset 4)
KINDS = {"deck": (".pptx", b"PK\x03\x04"), "document": (".docx", b"PK\x03\x04"), "pdf": (".pdf", b"%PDF-"),
         "video": (".mp4", b"ftyp")}
MAGIC_AT = {"video": 4}
TITLE_MAX = 120
PER_DAY = 20
FILE_STEM_MAX = 80
CHUNK = 1 << 20  # stream() reads 1 MiB at a time
LISTING_MAX = 50
NOT_A_FILE = "That is not a .pptx/.docx/.pdf/.mp4 file"
OWNERS_ONLY = "Only an owner's work makes files."
TOO_MANY = "This agent handed over 20 files today already. Try again tomorrow."
NOT_STUDIO = "Only a Studio agent's turn hands files over."
NO_TITLE = "The file needs a title of 1-120 characters."
READY_TITLE = {"deck": "Your deck is ready: {title}", "document": "Your document is ready: {title}",
               "pdf": "Your PDF is ready: {title}", "video": "Your video is ready: {title}"}
SAVING = "Saving to your Drive…"
WAIT_TAP = "Made with outside text: tap to save it"  # Task 9 reuses this, never a copy
PREVIEW_ONLY = "Only PDFs and videos open here; download the rest."
CHANGED_BEFORE = sandbox.FILE_CHANGED  # "The file changed since it was made; ask the agent to hand it over again."
# fix round 1: a delivery marked because outside text reached the agent's files in an earlier turn
WORKSPACE_WAIT = "Files from this agent wait for your tap until you clear its files."
CHANGED_DURING = "The file changed while it was saved."
# Task 12 fix round 1: a failed save's code (pond_deliveries.error_code) whose cause a retry cannot fix: the file
# changed since it was made, or it is no longer there. Its row offers no Save it again (can_save false).
FINAL_CODES = frozenset({"changed_before", "gone"})
PREVIEW_TYPES = {".pdf": ("application/pdf", "pdf"), ".mp4": ("video/mp4", "video")}
# Task 9: a delivery that waits for Drive; drive_save shows the same words
CONNECT = "Connect Drive to save"
RECONNECT = "Google access ended. Connect again"

# Task 9 sets this to drive_save.enqueue: called with the new row's id after it is stored, for unmarked rows only
# (a marked delivery waits for the tap and gets no automatic save) and only while the owner's Drive is
# connected (otherwise the row waits in `ready` until drive_save.catch_up)
on_delivered: Callable[[UUID], None] | None = None


class FileChanged(Exception):
    """The file's SHA-256 is not the one expected: `when` is "before" (the helper's hash, as the file was opened, is
    not the row's: no byte was sent) or "during" (the bytes read are not the file that was opened)."""

    def __init__(self, when: str):
        super().__init__(CHANGED_BEFORE if when == "before" else CHANGED_DURING)
        self.when = when
        self.words = str(self)


# --- the title -------------------------------------------------------------------------------------------------------

def clean_title(raw: str) -> str:
    """The title as stored and shown: NFC; every space-like character a plain space; control, format (bidi and
    zero-width included), surrogate, private and unassigned characters removed (NUL too); spaces collapsed; trimmed.
    1-120 characters, else ToolError; one that holds a key is ToolError(KEY_REFUSED)."""
    text = unicodedata.normalize("NFC", raw if isinstance(raw, str) else "")
    text = "".join(" " if ch.isspace() else ch for ch in text)
    text = "".join(ch for ch in text if not unicodedata.category(ch).startswith("C"))
    text = unicodedata.normalize("NFC", re.sub(r" {2,}", " ", text).strip())
    if not 1 <= len(text) <= TITLE_MAX:
        raise ToolError(NO_TITLE)
    if memvault.looks_secret(text) or memvault.looks_secret(raw if isinstance(raw, str) else ""):
        raise ToolError(KEY_REFUSED)
    return text


def file_name(title: str, kind: str) -> str:
    """A file name made from a (cleaned) title: letters, digits, spaces, dashes and dots kept, anything else "_"; no
    leading dot or space; the stem at most FILE_STEM_MAX characters ("file" when nothing is left); the kind's
    extension."""
    stem = "".join(ch if (ch.isalnum() or ch in " .-") else "_" for ch in str(title))
    stem = re.sub(r" {2,}", " ", stem).lstrip(" .")[:FILE_STEM_MAX].rstrip(" .") or "file"
    return stem + KINDS[kind][0]


# --- the mark --------------------------------------------------------------------------

def delivery_marked(tainted_by: list[str], own_name: str, *, venture_note_outside: bool,
                    workspace_marked: bool = False) -> bool:
    """Whether a delivery waits for the owner's tap before it goes to Drive.

    Marked when the delivered venture's brand note came from an agent (rule c), when outside text reached the
    agent's workspace in any earlier turn (`workspace_marked`: pond_workspace_marks, fix round 1), or when the
    turn's taint has any label that is not clean (sandbox.outside_labels): an outside origin (email, Apollo, the
    calendar, brand, also derived: rule a), another agent's reply (`agent:<x>`: rule b), the tracker, an agent
    session, an agent-written document or memory note, or a label the rule does not know (fail
    closed). Clean: the turn's own `agent:<own name>`, `sandbox` and `<carrier>:sandbox` (every Studio turn runs
    commands). The caller adds the turn's synced brand marks (PondTurn.synced_marks)."""
    return venture_note_outside or workspace_marked or bool(sandbox.outside_labels(tainted_by, own_name))


# --- deliver_file ----------------------------------------------------------------------------------------------------

def _refuse_key(*texts) -> None:
    if any(isinstance(t, str) and memvault.looks_secret(t) for t in texts):
        raise ToolError(KEY_REFUSED)


def _head_and_close(fd: int) -> bytes:
    try:
        return os.pread(fd, 16, 0)
    finally:
        os.close(fd)


async def _check_magic(agent_id, path: str, kind: str):
    """The helper's OpenedFile size and hash, after the file's first bytes are checked against the kind's; the
    descriptor is closed before this returns."""
    try:
        opened = await sandbox.open_file(agent_id, path)
    except sandbox.SandboxError as exc:
        raise ToolError(exc.words) from None
    head = await asyncio.to_thread(_head_and_close, opened.fd)  # read and close in one thread: never a reused fd
    magic, at = KINDS[kind][1], MAGIC_AT.get(kind, 0)
    if head[at:at + len(magic)] != magic:
        raise ToolError(NOT_A_FILE)
    return opened


async def deliver_tool(ctx, args: dict) -> dict:
    """deliver_file {path, title, kind, venture}: a Studio turn hands a finished file over (see the module doc)."""
    from . import worker
    pond = getattr(ctx, "pond", None)
    if pond is None or not getattr(pond, "studio", False):
        raise ToolError(NOT_STUDIO)
    path, kind, venture_ref = args["path"], args["kind"], args["venture"]
    _refuse_key(path, venture_ref)  # the path goes into the audit row: never a key
    title = clean_title(args["title"])
    if kind not in KINDS or not path.strip().lower().endswith(KINDS[kind][0]):
        raise ToolError(NOT_A_FILE)
    async with ctx.pool.connection() as conn:
        if not await brand.is_owner(conn, ctx.user_id):
            raise ToolError(OWNERS_ONLY)
        venture = await brand.find_venture(conn, venture_ref)
        note = await brand.note(conn, venture["id"])
        if await _today(conn, pond.agent_id) >= PER_DAY:
            raise ToolError(TOO_MANY)
    try:
        await sandbox.ensure(pond.agent_id)
    except sandbox.SandboxError as exc:
        raise ToolError(exc.words) from None
    async with ctx.pool.connection() as conn, conn.transaction():
        # one agent's deliveries are counted and added one at a time, so two turns cannot both take the 20th
        await conn.execute("select pg_advisory_xact_lock(hashtext('pond_deliveries:' || %s::text))",
                           (str(pond.agent_id),))
        # Task 9: the file is opened and the workspace marks read under the workspace lock a wipe holds, and the
        # marks only after the file is opened: the row's mark is the one of the files it was made from
        await sandbox.lock_workspace(conn, pond.agent_id)
        if await _today(conn, pond.agent_id) >= PER_DAY:
            raise ToolError(TOO_MANY)
        opened = await _check_magic(pond.agent_id, path, kind)
        workspace = await sandbox.workspace_marks(conn, pond.agent_id)
        marked = delivery_marked([*ctx.tainted_by, *sorted(pond.synced_marks)], pond.name,
                                 venture_note_outside=bool(note and note["outside_sources"]),
                                 workspace_marked=bool(workspace))
        drive = await drive_state(conn, ctx.user_id)
        if marked:
            body = f"{WAIT_TAP}\n{WORKSPACE_WAIT}" if workspace else WAIT_TAP
        else:  # Task 9 (F10): "Saving…" only when a save can start; else the words that say what Drive needs
            body = {"ok": SAVING, "reconnect": RECONNECT}.get(drive, CONNECT)
        row = await (await conn.execute(
            """insert into pond_deliveries (agent_id, turn_id, task_id, venture_id, owner_user_id, path, title, kind,
                   size, sha256, marked)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id, status""",
            (pond.agent_id, ctx.turn_id, pond.task_id, venture["id"], ctx.user_id, path, title, kind, opened.size,
             bytes.fromhex(opened.sha256), marked))).fetchone()
        delivery_id = row["id"]
        await audit.record(conn, action="pond.deliver", outcome="ok", actor_user_id=ctx.user_id,
                           device_id=getattr(ctx, "device_id", None), integration_id=POND,
                           profile_key=str(pond.agent_id), target=str(delivery_id),
                           detail={"agent_id": str(pond.agent_id), "delivery_id": str(delivery_id), "path": path,
                                   "size": opened.size, "sha256": opened.sha256, "kind": kind,
                                   "venture_id": str(venture["id"]), "marked": marked})
        await worker.notify(conn, ctx.user_id, "file_ready", READY_TITLE[kind].format(title=title),
                            body,
                            {"screen": "agents", "pond": str(pond.agent_id), "tab": "files",
                             "delivery": str(delivery_id)},
                            f"file_ready:{delivery_id}")
    if not marked and drive != "ok":
        # fix round 1: Drive may have connected after the state was read and before the row was stored, so
        # catch_up found no row: read it again now, and start the save if it is connected and the row still waits
        async with ctx.pool.connection() as conn:
            if await drive_state(conn, ctx.user_id) == "ok":
                drive = "ok"
    if not marked and drive == "ok" and on_delivered is not None:
        try:
            on_delivered(delivery_id)
        except Exception:
            log.exception("delivery %s: the save could not be started", delivery_id)
    out = {"id": str(delivery_id), "title": title, "kind": kind, "size": opened.size, "status": row["status"],
           "marked": marked}
    if marked:  # what the owner sees: it waits for their tap (and why, when the agent's files carry outside text)
        out["waits"] = body
    return {"delivered": out}


async def drive_state(conn, user_id) -> str:
    """"ok" (a working Google connection that holds Drive), "reconnect" (Google access ended) or "connect" (no
    connection, or one without Drive)."""
    row = await (await conn.execute("select status, scopes from calendar_connections where user_id = %s",
                                    (user_id,))).fetchone()
    if row is None:
        return "connect"
    if row["status"] != "ok":
        return "reconnect"
    return "ok" if DRIVE_SCOPE in (row["scopes"] or []) else "connect"


async def _today(conn, agent_id) -> int:
    """The agent's deliveries since local midnight."""
    row = await (await conn.execute(
        "select count(*) as n from pond_deliveries where agent_id = %s and created_at >= %s",
        (agent_id, timeutil.local_midnight()))).fetchone()
    return row["n"]


# --- reads -----------------------------------------------------------------------------------------------------------

_COLUMNS = """d.id, d.agent_id, d.turn_id, d.task_id, d.venture_id, v.title as venture, d.owner_user_id, d.path,
              d.title, d.kind, d.size, d.marked, d.status, d.drive_link, d.saved_at, d.error, d.error_code,
              d.created_at"""


def _out(row: dict, viewer_id) -> dict:
    """A row as an owner sees it: the Drive link and Save only for the delivery's own owner."""
    own = str(row["owner_user_id"]) == str(viewer_id)
    return {"id": str(row["id"]), "agent_id": str(row["agent_id"]), "title": row["title"], "kind": row["kind"],
            "size": row["size"], "status": row["status"], "marked": row["marked"], "path": row["path"],
            "venture_id": str(row["venture_id"]) if row["venture_id"] else None, "venture": row["venture"],
            "task_id": str(row["task_id"]) if row["task_id"] else None,
            "turn_id": str(row["turn_id"]) if row["turn_id"] else None,
            "created_at": row["created_at"].isoformat(),
            "saved_at": row["saved_at"].isoformat() if row["saved_at"] else None, "error": row["error"],
            "mine": own, "drive_link": row["drive_link"] if own else None,
            "can_save": own and ((row["status"] == "failed" and row["error_code"] not in FINAL_CODES)
                                 or (row["status"] == "ready" and row["marked"]))}


async def listing(conn, agent_id, viewer_id) -> list[dict]:
    """The agent's newest LISTING_MAX deliveries, as `viewer_id` (an owner) sees them."""
    rows = await (await conn.execute(
        f"""select {_COLUMNS} from pond_deliveries d left join ventures v on v.id = d.venture_id
            where d.agent_id = %s order by d.created_at desc, d.id limit %s""", (agent_id, LISTING_MAX))).fetchall()
    return [_out(r, viewer_id) for r in rows]


async def for_tasks(conn, task_ids, viewer_id) -> dict[str, list[dict]]:
    """Release 3.10 Task 9: the files each task's turns handed over (the Tasks tab rows, owners only), oldest first:
    task id -> [{id, title, kind, status, marked, error, mine, can_save, drive_link?}] (the link only on the
    viewer's own; Task 12 adds marked, error and mine for the row's line)."""
    if not task_ids:
        return {}
    rows = await (await conn.execute(
        f"""select {_COLUMNS} from pond_deliveries d left join ventures v on v.id = d.venture_id
            where d.task_id = any(%s) order by d.created_at, d.id""", (list(task_ids),))).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        full = _out(r, viewer_id)
        item = {k: full[k] for k in ("id", "title", "kind", "status", "marked", "error", "mine", "can_save")}
        if full["drive_link"]:
            item["drive_link"] = full["drive_link"]
        out.setdefault(full["task_id"], []).append(item)
    return out


async def get_owned(conn, delivery_id, viewer_id) -> dict | None:
    """One delivery as an owner sees it (the routes are owner-only: every owner sees every delivery),
    with `sha256` (hex) for a re-open; None when there is no such delivery or the viewer is not an owner."""
    if not await brand.is_owner(conn, viewer_id):
        return None
    row = await (await conn.execute(
        f"""select {_COLUMNS}, d.sha256 from pond_deliveries d left join ventures v on v.id = d.venture_id
            where d.id = %s""", (delivery_id,))).fetchone()
    if row is None:
        return None
    return {**_out(row, viewer_id), "sha256": bytes(row["sha256"]).hex()}


def _read(fd: int, n: int) -> bytes:
    return os.read(fd, n)


# --- Final review I1: one byte range for the video player (iOS Safari asks for bytes=0-1 first) ---------------------

class BadRange(Exception):
    """A Range header this route does not serve (several ranges, a malformed one, or one past the end): 416."""


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The one byte range `header` asks for in a file of `size` bytes, as (first, last) inclusive; None when there is
    no Range header or it is not in bytes (the whole file, 200). `bytes=a-b`, `bytes=a-` and `bytes=-n` are served;
    several ranges, a malformed one, or one that starts past the end raise BadRange (416)."""
    if header is None:
        return None
    unit, _, spec = header.strip().partition("=")
    if unit.strip().lower() != "bytes":
        return None
    spec = spec.strip()
    m = re.fullmatch(r"(\d*)-(\d*)", spec)
    if not m or "," in spec or (not m.group(1) and not m.group(2)):
        raise BadRange
    if not m.group(1):  # bytes=-n: the last n bytes
        n = int(m.group(2))
        if n == 0 or size == 0:
            raise BadRange
        return max(0, size - n), size - 1
    first = int(m.group(1))
    last = int(m.group(2)) if m.group(2) else size - 1
    if first >= size or last < first:
        raise BadRange
    return first, min(last, size - 1)


async def open_checked(agent_id, path: str, sha256: str | None) -> sandbox.OpenedFile:
    """The file opened by the helper (which hashes it as it opens it), FileChanged("before") when that hash is not
    `sha256`. The caller closes `fd` (read_range does)."""
    opened = await sandbox.open_file(agent_id, path)
    if sha256 is not None and opened.sha256 != sha256:
        os.close(opened.fd)
        raise FileChanged("before")
    return opened


def _pread(fd: int, n: int, at: int) -> bytes:
    return os.pread(fd, n, at)


async def head(opened: sandbox.OpenedFile, n: int = 16) -> bytes:
    """The file's first `n` bytes (os.pread: the descriptor's offset is not moved)."""
    return await asyncio.to_thread(_pread, opened.fd, n, 0)


async def read_range(opened: sandbox.OpenedFile, first: int, last: int) -> AsyncIterator[bytes]:
    """Bytes first..last (inclusive) of an opened file in CHUNK pieces, read with os.pread; the descriptor is closed
    at the end (on cancellation, once no thread reads it). The file shrinking under the read is FileChanged("during").
    The helper's hash was checked as the file was opened (open_checked); a part of a file cannot be checked against
    the whole file's hash, and a preview is a view, never a save."""
    job = None
    try:
        at = first
        while at <= last:
            job = asyncio.ensure_future(asyncio.to_thread(_pread, opened.fd, min(CHUNK, last - at + 1), at))
            chunk = await asyncio.shield(job)
            job = None
            if not chunk:
                raise FileChanged("during")
            at += len(chunk)
            yield chunk
    finally:
        if job is not None and not job.done():
            fd = opened.fd
            job.add_done_callback(lambda _job: os.close(fd))
        else:
            os.close(opened.fd)


async def stream(agent_id, path: str, sha256: str | None) -> AsyncIterator[bytes]:
    """The file's bytes in CHUNK pieces, read from a descriptor the helper opens again now. With
    `sha256` (hex): FileChanged("before") when the helper's hash is not it (before any byte), and
    FileChanged("during") when the bytes read are not it. The last chunk is held back until the
    end-of-file check passes, so a changed file never arrives whole. More bytes than the helper hashed is
    FileChanged("during") at once. A SandboxError (the file is gone, a link now...) is raised as is. The descriptor
    is closed only once no thread reads it (on cancellation, when that read ends)."""
    opened = await sandbox.open_file(agent_id, path)
    job = None
    try:
        if sha256 is not None and opened.sha256 != sha256:
            raise FileChanged("before")
        digest, read, held = hashlib.sha256(), 0, None
        while True:
            job = asyncio.ensure_future(asyncio.to_thread(_read, opened.fd, CHUNK))
            chunk = await asyncio.shield(job)
            job = None
            if not chunk:
                break
            read += len(chunk)
            if read > opened.size:
                raise FileChanged("during")
            digest.update(chunk)
            if held is not None:
                yield held
            held = chunk
        if sha256 is not None and (read != opened.size or digest.hexdigest() != sha256):
            raise FileChanged("during")
        if held is not None:
            yield held
    finally:
        if job is not None and not job.done():
            fd = opened.fd
            job.add_done_callback(lambda _job: os.close(fd))
        else:
            os.close(opened.fd)
