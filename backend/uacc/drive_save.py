"""Release 3.10 Task 9: the automatic save of a delivered file to its owner's Google Drive.

`deliver_file` stores a `pond_deliveries` row and, for an unmarked row while the owner's Drive is connected, calls
`enqueue`: the save runs as a background task (the agent's turn never waits for it). A save reads the row only (path,
kind, size, SHA-256, venture, title) and never the turn's text, so no text can steer where or whether it goes:

- a `marked` row waits for its owner's tap (`POST /api/v2/pond/deliveries/{id}/save`), "Made with outside text: tap
  to save it";
- without Drive the row stays `ready` with "Connect Drive to save" (or 3.8's "Google access ended. Connect again");
  once Drive connects, `catch_up` queues that owner's waiting rows (oldest first; the marked ones still wait);
- otherwise the row becomes `saving` at once and waits for its owner's turn: one save at a time per owner (`_QUEUES`),
  which also keeps two saves from making two Pond folders. Then, within SAVE_LIMIT_S (15 minutes): the file is opened
  again in the agent's sandbox (its SHA-256 must still be the row's), Pond's folder of the kind is found or made, the
  name is made clash-free, and the bytes go up in a resumable upload whose SHA-256 must be the row's too. The row ends
  `saved` (Drive file id, link, time; notice `file_saved` with the link; audit `drive.saved`) or `failed` with plain
  words (notice `file_wait` with the words alone, its button "Save it again"; audit `drive.save_failed`), the failure written on a connection
  of its own so nothing rolls it back.

A row already `saving` is never saved twice at once, and a `saved` row never gets a second Drive file. A Pond restart
leaves no save running: `sweep_interrupted` turns `saving` rows into `failed` "Pond restarted while saving; save it
again." Audit rows hold ids, kinds, sizes and codes: never a title, a path or a Google answer."""
import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator
from uuid import UUID

import psycopg

from . import audit, calendar_google, deliveries, drive_google, sandbox, timeutil, worker
from .calendar_google import GoogleError
from .registry import POND

log = logging.getLogger("uacc.drive_save")

POOL = None  # the app's pool (set by main)
STATE = None  # the app's state (set by main)
_QUEUES: dict[UUID, asyncio.Lock] = {}  # one save at a time per owner; the others wait their turn (FIFO)
_WAITING: dict[UUID, int] = {}  # how many saves hold or wait for each owner's lock (the lock is dropped at 0)
_TASKS: set[asyncio.Task] = set()
SAVE_LIMIT_S = drive_google.SAVE_LIMIT_S  # 15 minutes per save, from the owner's turn on

SAVED = "Saved to your Drive"
WAIT_TAP = deliveries.WAIT_TAP  # "Made with outside text: tap to save it"
CONNECT = deliveries.CONNECT  # "Connect Drive to save"
RECONNECT = deliveries.RECONNECT  # "Google access ended. Connect again"
AGAIN = "Save it again"  # the tap button's label only (never in a failure's words)
CHANGED_BEFORE = deliveries.CHANGED_BEFORE
CHANGED_DURING = deliveries.CHANGED_DURING
GONE = "The file is no longer in the agent's files."
RESTARTED = "Pond restarted while saving."
ALREADY = "Already saved to your Drive."
# deck and pdf -> Decks (a PDF in 3.10 is a deck's PDF), document -> Documents, video -> Videos
FOLDER = {"deck": "decks", "pdf": "decks", "document": "documents", "video": "videos"}
# a failed save whose words say Google access is missing: catch_up saves it again once Drive connects
CONNECTION_WORDS = frozenset({CONNECT, RECONNECT, drive_google.ENDED, calendar_google.DRIVE_NOT_CONNECTED})
# the helper's refusals that mean the file is no longer there (deleted, replaced by a link or a folder; "agent": the
# agent's sandbox itself is gone, wiped)
# Task 12 fix round 1: failures a retry cannot fix (the file changed since it was made, or it is gone): no Save it
# again for them (deliveries.FINAL_CODES)
FINAL_CODES = deliveries.FINAL_CODES
_GONE_CODES = frozenset({"not_found", "not_file", "link", "outside", "agent"})

_COLUMNS = """d.id, d.agent_id, d.owner_user_id, d.path, d.title, d.kind, d.size, d.sha256, d.marked, d.status,
              d.error, d.drive_link, d.created_at, v.title as venture"""


def _link(row: dict, **extra) -> dict:
    return {"screen": "agents", "pond": str(row["agent_id"]), "tab": "files", "delivery": str(row["id"]), **extra}


def _title(row: dict) -> str:
    return deliveries.READY_TITLE[row["kind"]].format(title=row["title"])


async def _load(conn, delivery_id) -> dict | None:
    return await (await conn.execute(
        f"""select {_COLUMNS} from pond_deliveries d left join ventures v on v.id = d.venture_id
            where d.id = %s""", (delivery_id,))).fetchone()


async def _wait_notice(conn, row: dict, words: str, why: str) -> None:
    """A `file_wait` notice for a row that waits (`why`: tap, connect, reconnect): once per row and reason."""
    async with conn.transaction():
        await worker.notify(conn, row["owner_user_id"], "file_wait", _title(row), words, _link(row),
                            f"file_wait:{row['id']}:{why}")


# --- one save -------------------------------------------------------------------------------------------------------

async def _prepare(delivery_id, *, tapped: bool, expect: tuple | None = None) -> tuple[dict, dict | None]:
    """(the answer, the row when it is now `saving` and this caller saves it). A marked row without the tap, or an
    owner without Drive, stays `ready` with its notice; a `saving` or `saved` row is left alone. `expect` (catch_up's
    queue, final review M7): the row's (status, error) when it was queued; a row no longer so (another save just
    failed it) is left alone, so the queue never tries it a second time."""
    async with POOL.connection() as conn:
        row = await _load(conn, delivery_id)
        if row is None:
            return {"status": "missing"}, None
        if row["status"] in ("saving", "saved"):
            return {"status": row["status"]}, None
        if expect is not None and (row["status"], row["error"]) != tuple(expect):
            return {"status": row["status"]}, None
        if row["marked"] and not tapped:
            await _wait_notice(conn, row, WAIT_TAP, "tap")
            return {"status": row["status"], "waits": WAIT_TAP}, None
        state = await deliveries.drive_state(conn, row["owner_user_id"])
        if state != "ok":
            words = RECONNECT if state == "reconnect" else CONNECT
            await _wait_notice(conn, row, words, state)
            return {"status": row["status"], "waits": words}, None
        async with conn.transaction():
            claimed = await (await conn.execute(
                """update pond_deliveries set status = 'saving', error = null, error_code = null
                   where id = %s and status in ('ready', 'failed')
                       and (%s or (status = %s and error is not distinct from %s)) returning id""",
                (delivery_id, expect is None, *(expect or (None, None))))).fetchone()
        if claimed is None:  # another save took it between the read and now
            return {"status": "saving"}, None
    return {"status": "saving"}, row


@contextlib.asynccontextmanager
async def _owner_turn(owner: UUID):
    """One save at a time per owner (asyncio.Lock is first come, first served)."""
    lock = _QUEUES.get(owner)
    if lock is None:
        lock = _QUEUES[owner] = asyncio.Lock()
    _WAITING[owner] = _WAITING.get(owner, 0) + 1
    try:
        async with lock:
            yield
    finally:
        _WAITING[owner] -= 1
        if _WAITING[owner] == 0:
            _WAITING.pop(owner, None)
            _QUEUES.pop(owner, None)


async def _chain(first: bytes, rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    if first:
        yield first
    async for chunk in rest:
        yield chunk


async def _upload(row: dict) -> dict:
    """The file to Drive: opened again first (its SHA-256 checked before anything is asked of Google), then the
    folder, the name and the upload; every Drive request inside this save's deadline."""
    deadline = time.monotonic() + SAVE_LIMIT_S
    gen = deliveries.stream(row["agent_id"], row["path"], bytes(row["sha256"]).hex())
    try:
        try:
            first = await gen.__anext__()
        except StopAsyncIteration:
            first = b""
        async with POOL.connection() as conn:
            # fix round 1: autocommit for the save, so the connection never sits inside a transaction through the
            # upload (a refresh token Google rotates is committed at once, holding no row lock); the pool's own
            # setting is restored before the connection goes back
            was = conn.autocommit
            await conn.set_autocommit(True)
            try:
                return await _upload_on(conn, row, first, gen, deadline)
            finally:
                if conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                    await conn.set_autocommit(was)
                else:  # final review M6: never handed back inside a transaction with autocommit on; the pool
                    await conn.close()  # drops a closed connection and opens a new one
    finally:
        await gen.aclose()


async def _upload_on(conn, row: dict, first: bytes, gen, deadline: float) -> dict:
    owner, kind = row["owner_user_id"], row["kind"]
    ext = deliveries.KINDS[kind][0]
    folder = await drive_google.ensure_folder(conn, owner, FOLDER[kind], deadline=deadline)
    taken = await drive_google.children_names(conn, owner, folder, deadline=deadline)
    name = drive_google.drive_name(timeutil.local_date(row["created_at"]), row["venture"], row["title"], ext, taken)
    return await drive_google.upload(
        conn, owner, folder_id=folder, name=name, mime=drive_google.MIME[ext], size=row["size"],
        chunks=_chain(first, gen), deadline=deadline,
        app_properties={"pond": "file", "agent": str(row["agent_id"]), "delivery_id": str(row["id"])})


def failure_body(words: str) -> str:
    """A failed save's notice body (and its push): the words alone. "Save it again" is only ever the tap button's
    label (the notice, the Files tab, the Tasks row; Task 12), and no failure's words say it, so it is never shown
    twice."""
    return words


def _failure(exc: BaseException) -> tuple[str, str]:
    """(audit code, plain words) of a failed save."""
    if isinstance(exc, TimeoutError):
        return "timeout", drive_google.TOO_LONG
    if isinstance(exc, deliveries.FileChanged):
        return f"changed_{exc.when}", CHANGED_BEFORE if exc.when == "before" else CHANGED_DURING
    if isinstance(exc, sandbox.SandboxError):
        if exc.code == "changed":
            return "changed_before", CHANGED_BEFORE
        if exc.code in _GONE_CODES:
            return "gone", GONE
        return f"sandbox_{exc.code}"[:40], exc.words
    if isinstance(exc, GoogleError):
        return exc.code, exc.words
    return "error", drive_google.BAD


async def _record_saved(row: dict, out: dict, actor) -> None:
    async with POOL.connection() as conn, conn.transaction():
        await conn.execute(
            """update pond_deliveries set status = 'saved', drive_file_id = %s, drive_link = %s, saved_at = now(),
                   error = null, error_code = null where id = %s and status = 'saving'""",
            (out["id"], out["webViewLink"], row["id"]))
        await audit.record(conn, action="drive.saved", outcome="ok", actor_user_id=actor or row["owner_user_id"],
                           integration_id=POND, profile_key=str(row["agent_id"]), target=str(row["id"]),
                           detail={"delivery_id": str(row["id"]), "drive_file_id": out["id"], "size": out["size"],
                                   "kind": row["kind"]})
        await worker.notify(conn, row["owner_user_id"], "file_saved", _title(row), SAVED,
                            _link(row, drive_link=out["webViewLink"]), f"file_saved:{row['id']}")


async def _record_failed(row: dict, code: str, words: str, actor) -> None:
    """On a connection of its own, committed at once: a failure always stays written."""
    try:
        async with POOL.connection() as conn, conn.transaction():
            await conn.execute("update pond_deliveries set status = 'failed', error = %s, error_code = %s "
                               "where id = %s and status = 'saving'", (words[:300], code[:40], row["id"]))
            await audit.record(conn, action="drive.save_failed", outcome="failed",
                               actor_user_id=actor or row["owner_user_id"], integration_id=POND,
                               profile_key=str(row["agent_id"]), target=str(row["id"]),
                               detail={"delivery_id": str(row["id"]), "code": code, "kind": row["kind"]})
            # a failure a retry cannot fix says so on its link: the notice then offers no Save it again
            link = _link(row, final=True) if code in FINAL_CODES else _link(row)
            await worker.notify(conn, row["owner_user_id"], "file_wait", _title(row), failure_body(words),
                                link, f"file_wait:{row['id']}:failed:{uuid.uuid4().hex}")
    except Exception as exc:  # noqa: BLE001 - the sweep at the next start turns a stuck `saving` row into failed
        log.error("delivery %s: the failed save could not be written (%s)", row["id"], type(exc).__name__)


async def _run(row: dict, actor) -> dict:
    """A claimed (`saving`) row, saved in its owner's turn within SAVE_LIMIT_S."""
    async with _owner_turn(row["owner_user_id"]):
        try:
            async with asyncio.timeout(SAVE_LIMIT_S):
                out = await _upload(row)
        except Exception as exc:  # noqa: BLE001 - every failure becomes plain words on the row
            code, words = _failure(exc)
            if code == "error":
                log.warning("delivery %s: the save failed (%s)", row["id"], type(exc).__name__)
            await _record_failed(row, code, words, actor)
            return {"status": "failed", "error": words}
        await _record_saved(row, out, actor)
    return {"status": "saved", "drive_link": out["webViewLink"]}


async def save(delivery_id, *, tapped: bool, actor: UUID | None = None, expect: tuple | None = None) -> dict:
    """Save one delivery to its owner's Drive (see the module doc): {status, waits?, error?, drive_link?}."""
    out, row = await _prepare(delivery_id, tapped=tapped, expect=expect)
    if row is None:
        return out
    return await _run(row, actor)


# --- starting saves -------------------------------------------------------------------------------------------------

def _spawn(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_done)
    return task


def _done(task: asyncio.Task) -> None:
    _TASKS.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("a Drive save stopped (%s)", type(task.exception()).__name__)


def enqueue(delivery_id: UUID) -> None:
    """deliveries.on_delivered: the automatic save of a new unmarked delivery, as a background task."""
    _spawn(save(delivery_id, tapped=False))


async def start(delivery_id: UUID, *, actor: UUID) -> dict:
    """The owner's tap: the row is `saving` before this returns, and saved in the background. {status, waits?}."""
    out, row = await _prepare(delivery_id, tapped=True)
    if row is not None:
        _spawn(_run(row, actor))
    return out


async def catch_up(user_id) -> int:
    """calendar_google.on_drive_connected: queue every `ready` or connection-`failed` unmarked delivery of this owner,
    oldest first; nothing is uploaded here. How many were queued."""
    async with POOL.connection() as conn:
        if await deliveries.drive_state(conn, user_id) != "ok":
            return 0
        rows = await (await conn.execute(
            """select id, status, error from pond_deliveries where owner_user_id = %s and not marked
                   and (status = 'ready' or (status = 'failed' and error = any(%s)))
               order by created_at, id""", (user_id, sorted(CONNECTION_WORDS)))).fetchall()
    if rows:  # one background task saves them in this order (each in the owner's turn)
        _spawn(_in_order([(r["id"], (r["status"], r["error"])) for r in rows]))
    return len(rows)


async def _in_order(queued: list) -> None:
    """Each queued row once, while it is still as it was queued (final review M7)."""
    for delivery_id, expect in queued:
        await save(delivery_id, tapped=False, expect=expect)


async def sweep_interrupted(pool) -> int:
    """At start: a save the last process was running cannot go on; its row becomes `failed` (RESTARTED)."""
    async with pool.connection() as conn, conn.transaction():
        rows = await (await conn.execute(
            """update pond_deliveries set status = 'failed', error = %s, error_code = 'restarted' where status = 'saving'
               returning id, agent_id, owner_user_id, title, kind""", (RESTARTED,))).fetchall()
        for row in rows:
            await audit.record(conn, action="drive.save_failed", outcome="failed", actor_user_id=row["owner_user_id"],
                               integration_id=POND, profile_key=str(row["agent_id"]), target=str(row["id"]),
                               detail={"delivery_id": str(row["id"]), "code": "restarted", "kind": row["kind"]})
            await worker.notify(conn, row["owner_user_id"], "file_wait", _title(row), failure_body(RESTARTED),
                                _link(row), f"file_wait:{row['id']}:failed:{uuid.uuid4().hex}")
    return len(rows)


async def startup(pool) -> dict:
    """Last round (A2), at start: the saves the last process was running are failed (sweep_interrupted: a tap saves
    them again), then every owner whose unmarked rows were waiting in the lost in-memory queue gets catch_up (oldest
    first, one background task per owner, each save in the owner's turn; an owner without Drive is skipped by
    catch_up). {"failed": n, "queued": m}."""
    failed = await sweep_interrupted(pool)
    async with pool.connection() as conn:
        owners = [r["owner_user_id"] for r in await (await conn.execute(
            """select owner_user_id from pond_deliveries where not marked
                   and (status = 'ready' or (status = 'failed' and error = any(%s)))
               group by owner_user_id order by min(created_at)""", (sorted(CONNECTION_WORDS),))).fetchall()]
    queued = 0
    for owner in owners:
        queued += await catch_up(owner)
    return {"failed": failed, "queued": queued}


async def drain(timeout: float = 30) -> None:
    """Wait for the saves running now (tests)."""
    end = time.monotonic() + timeout
    while _TASKS and time.monotonic() < end:
        await asyncio.wait(set(_TASKS), timeout=max(0.01, end - time.monotonic()))


async def stop() -> None:
    """At shutdown: the saves running are cancelled (their rows stay `saving` until the next start's sweep)."""
    tasks = set(_TASKS)
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
