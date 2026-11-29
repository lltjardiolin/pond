"""Release 3.8 Task 2: each person's calendar cache, its sync, and the reads and writes everything else uses.

The cache (calendar_events) holds the calendars a person chose (default: primary only) from 7 days back to 30 days
ahead (local days). `sync_user` reads each chosen calendar:

- a full read (timeMin/timeMax of the window, singleEvents, 250 a page, every page) when there is no sync token for
  it, Google answered 410 to the token, or the connection's `full_synced_on` is not today's local date (the window
  moves each day, so the day's first sync reads it whole); the full read replaces that calendar's rows;
- otherwise an incremental read with the calendar's syncToken: changed events upserted, cancelled ones deleted.

Every Google call is made before the connection row is locked (access_token may write the durable reconnect mark on
its own connection); the writes then happen in one transaction under that lock, so two syncs at once never interleave.
Rows outside the window are deleted. Google errors are caught here: the result is "ok", "reconnect" (Google ended the
grant) or "error"; nothing escapes to roll a caller back.

Event text (title, description, location, attendees) is written by whoever sent the invitation: outside content.
Descriptions are stored HTML-stripped and capped (DESCRIPTION_CHARS), attendees capped (ATTENDEES_MAX). Logs name a
user id and an error code or type, never event text, a token or Google's body.
"""
import asyncio
import contextlib
import logging
import re
import uuid
from base64 import b32hexencode
from datetime import UTC, date, datetime, time, timedelta
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import quote
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from . import audit, calendar_google
from .calendar_google import GoogleError
from . import instance
from .timeutil import LOCAL_TZ, at_local, local_date, local_midnight, to_local

log = logging.getLogger("uacc.calendar")

SYNC_EVERY_S = 600
STALE_S = 120
WINDOW_BACK = timedelta(days=7)
WINDOW_AHEAD = timedelta(days=30)
DESCRIPTION_CHARS = 4000
ATTENDEES_MAX = 50
RANGE_DAYS_MAX = 31  # the orchestrator's calendar_events span
EVENTS_MAX = 100  # the orchestrator's calendar_events answer
SCREEN_DAYS_MAX = 42  # the Calendar screen's six-week month grid
SCREEN_EVENTS_MAX = 1000  # the Calendar screen's answer
PAGE_SIZE = 250
MAX_PAGES = 40  # a runaway pageToken loop stops here (10,000 events)
TITLE_CHARS = 500
LOCATION_CHARS = 1000
LINK_CHARS = 2000
EMAIL_CHARS = 320
GUESTS_MAX = 50
FIELD_TITLE_MAX = 200
FIELD_LOCATION_MAX = 300
FIELD_NOTES_MAX = 4000
EVENT_SPAN_MAX = timedelta(days=14)
DEFAULT_LENGTH = timedelta(minutes=30)  # a timed event without an end
CALENDARS_MAX = 20


def _tz_name(minutes: int) -> str | None:
    """The IANA name of the instance's fixed offset, sent with a timed event: "UTC", "Etc/GMT-8" (UTC+8; the Etc
    zones' sign is inverted); None for an offset that is not whole hours (the dateTime's own offset then says it)."""
    if minutes == 0:
        return "UTC"
    return f"Etc/GMT{-(minutes // 60):+d}" if minutes % 60 == 0 else None


TZ_NAME = _tz_name(instance.get().utc_offset_minutes)
NOT_CONNECTED = "Google Calendar is not connected. Connect it in Settings → Calendar."
_EVENT_ID = re.compile(r"[a-v0-9]{5,1024}")  # Google's rule for a client-chosen event id (base32hex)
_EMAIL = re.compile(r"[^@\s<>,;:\"'()\[\]\\]+@[^@\s<>,;:\"'()\[\]\\]+\.[^@\s<>,;:\"'()\[\]\\]+")
# a "<" starting a complete tag (open, self-closing, close), a comment or a doctype; any other "<" is text
_BARE_LT = re.compile(r"<(?![A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>|/[A-Za-z][A-Za-z0-9-]*\s*>|!)")
_LIVE_NS = uuid.UUID("6f1c2d0e-3b8a-4c55-9e0d-3a8f6b7c2e41")  # ids of events read live (not cached)

COLUMNS = ("calendar_id", "google_id", "etag", "title", "starts_at", "ends_at", "all_day", "start_date", "end_date",
           "location", "description", "attendees", "organizer_email", "organizer_self", "html_link", "status",
           "updated")


# --- text ----------------------------------------------------------------------------------------------------------

class _Text(HTMLParser):
    BREAK_START = frozenset({"br"})
    BREAK_END = frozenset({"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table"})
    SKIP = frozenset({"script", "style"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BREAK_START:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in self.SKIP:  # "<script/>" opens a script like "<script>" does (as browsers read it)
            self.skipping += 1
        elif tag in self.BREAK_START:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skipping = max(0, self.skipping - 1)
        elif tag in self.BREAK_END:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def strip_html(text: str | None) -> str:
    """Plain text from Google's description HTML: tags dropped (script and style with their content), <br> and the
    end of a block (</p>, </div>, </li>, ...) become a newline, entities decoded, at most one empty line in a row."""
    if not text:
        return ""
    parser = _Text()
    parser.feed(_BARE_LT.sub("&lt;", text))  # a "<" that does not open a whole tag is text ("a <b c", "x<5")
    parser.close()
    out = "".join(parser.parts).replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    out = "\n".join(line.rstrip() for line in out.split("\n"))
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


# --- Google's event -> a cache row ---------------------------------------------------------------------------------

def _when(part) -> tuple[datetime | None, date | None]:
    """(instant, date) of a Google start/end: a timed one has the instant only; an all-day one has its date and the
    instant of that date's local midnight (so windows and ordering treat both alike)."""
    if not isinstance(part, dict):
        return None, None
    try:
        if isinstance(part.get("dateTime"), str):
            dt = datetime.fromisoformat(part["dateTime"].replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=LOCAL_TZ)), None
        if isinstance(part.get("date"), str):
            day = date.fromisoformat(part["date"])
            return at_local(day, time(0)), day
    except ValueError:
        return None, None
    return None, None


def _text(value, cap: int) -> str | None:
    return value[:cap] if isinstance(value, str) and value else None


def row_from_google(cal_id: str, ev: dict) -> dict | None:
    """The cache row of one Google event, or None for a cancelled event or one without a usable id, start and end."""
    if not isinstance(ev, dict) or ev.get("status") == "cancelled":
        return None
    google_id = ev.get("id")
    if not isinstance(google_id, str) or not google_id or len(google_id) > 1024:
        return None
    starts_at, start_date = _when(ev.get("start"))
    ends_at, end_date = _when(ev.get("end"))
    if starts_at is None or ends_at is None:
        return None
    all_day = start_date is not None
    if not all_day:
        start_date = end_date = None
    if ends_at < starts_at:
        ends_at = starts_at
    attendees = []
    for a in ev.get("attendees") if isinstance(ev.get("attendees"), list) else []:
        if len(attendees) >= ATTENDEES_MAX:
            break
        if isinstance(a, dict) and isinstance(a.get("email"), str) and a["email"]:
            response = a.get("responseStatus")
            attendees.append({"email": a["email"][:EMAIL_CHARS],
                              "response": response if isinstance(response, str) else None})
    organizer = ev.get("organizer") if isinstance(ev.get("organizer"), dict) else {}
    link = ev.get("htmlLink")
    updated, _ = _when({"dateTime": ev["updated"]}) if isinstance(ev.get("updated"), str) else (None, None)
    description = strip_html(ev.get("description") if isinstance(ev.get("description"), str) else None)
    return {
        "calendar_id": cal_id, "google_id": google_id, "etag": _text(ev.get("etag"), 200),
        "title": (ev.get("summary") if isinstance(ev.get("summary"), str) else "")[:TITLE_CHARS],
        "starts_at": starts_at, "ends_at": ends_at, "all_day": all_day, "start_date": start_date,
        "end_date": end_date, "location": _text(ev.get("location"), LOCATION_CHARS),
        "description": description[:DESCRIPTION_CHARS] or None, "attendees": attendees,
        "organizer_email": _text(organizer.get("email"), EMAIL_CHARS),
        "organizer_self": organizer.get("self") is True,
        "html_link": link[:LINK_CHARS] if isinstance(link, str) and link.startswith("https://") else None,
        "status": _text(ev.get("status"), 40), "updated": updated,
    }


def window(now: datetime) -> tuple[datetime, datetime]:
    """The cached window: from the local midnight 7 days back to the end of the local day 30 days ahead."""
    midnight = local_midnight(now)
    return midnight - WINDOW_BACK, midnight + WINDOW_AHEAD + timedelta(days=1)


def _in_window(row: dict, lo: datetime, hi: datetime) -> bool:
    return row["ends_at"] > lo and row["starts_at"] < hi


def _utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _events_path(cal_id: str, google_id: str | None = None) -> str:
    path = f"/calendar/v3/calendars/{quote(cal_id, safe='@')}/events"
    return path + (f"/{quote(google_id, safe='')}" if google_id is not None else "")


# --- reading Google --------------------------------------------------------------------------------------------------

async def _read(conn, user_id: UUID, cal_id: str, params: dict) -> tuple[list, str | None]:
    """Every page of one events list: (items, nextSyncToken or None). Raises GoogleError."""
    items: list = []
    token = None
    page = None
    for _ in range(MAX_PAGES):
        body = await calendar_google.call(conn, user_id, "GET", _events_path(cal_id),
                                          params={**params, **({"pageToken": page} if page else {})})
        got = body.get("items")
        items.extend(i for i in (got if isinstance(got, list) else []) if isinstance(i, dict))
        page = body.get("nextPageToken") if isinstance(body.get("nextPageToken"), str) else None
        if not page:
            token = body.get("nextSyncToken") if isinstance(body.get("nextSyncToken"), str) else None
            break
    return items, token


def _full_params(lo: datetime, hi: datetime) -> dict:
    return {"timeMin": _utc(lo), "timeMax": _utc(hi), "singleEvents": "true", "maxResults": PAGE_SIZE}


async def _read_calendar(conn, user_id: UUID, cal_id: str, token: str | None, lo: datetime, hi: datetime) -> dict:
    """{"full": bool, "items": [...], "token": str | None} for one calendar. A 410 on the token means a full read."""
    if token:
        try:
            items, new = await _read(conn, user_id, cal_id, {"syncToken": token, "singleEvents": "true",
                                                             "maxResults": PAGE_SIZE})
            return {"full": False, "items": items, "token": new}
        except GoogleError as exc:
            if exc.code != "gone":
                raise
    items, new = await _read(conn, user_id, cal_id, _full_params(lo, hi))
    return {"full": True, "items": items, "token": new}


# --- the cache -----------------------------------------------------------------------------------------------------

async def _upsert(conn, user_id: UUID, row: dict) -> dict:
    values = [row[c] for c in COLUMNS]
    values[COLUMNS.index("attendees")] = Jsonb(row["attendees"])
    cols = ", ".join(COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in COLUMNS if c not in ("calendar_id", "google_id"))
    return await (await conn.execute(
        f"""insert into calendar_events (user_id, {cols}) values (%s, {", ".join(["%s"] * len(COLUMNS))})
            on conflict (user_id, calendar_id, google_id) do update set {updates}
            returning *""", (user_id, *values))).fetchone()


async def _connection(conn, user_id: UUID, *, lock: bool = False) -> dict | None:
    return await (await conn.execute(
        "select status, calendar_ids, sync_tokens, full_synced_on, last_synced_at from calendar_connections "
        "where user_id = %s" + (" for update" if lock else ""), (user_id,))).fetchone()


async def sync_user(conn, user_id: UUID, now: datetime) -> str:
    """Read this person's chosen calendars into the cache: "ok", "reconnect" (not connected, or Google ended the
    grant) or "error" (Google did not answer for at least one calendar; the others are still written).

    One sync per person at a time: a transaction-scoped advisory lock (not the connection row: access_token's
    durable reconnect mark updates that row from its own connection) is taken for the whole sync; a second sync that
    finds it taken answers "ok" at once (the first one is refreshing the same cache)."""
    async with conn.transaction():
        got = await (await conn.execute("select pg_try_advisory_xact_lock(hashtext('calendar.sync'), "
                                        "hashtext(%s::text)) as got", (user_id,))).fetchone()
        if not got["got"]:
            return "ok"
        return await _sync_locked(conn, user_id, now)


async def _sync_locked(conn, user_id: UUID, now: datetime) -> str:
    row = await _connection(conn, user_id)
    if row is None or row["status"] != "ok":
        return "reconnect"
    today = local_date(now)
    lo, hi = window(now)
    forced = row["full_synced_on"] != today
    tokens = dict(row["sync_tokens"] or {})
    reads: dict[str, dict] = {}
    gone: list[str] = []  # secondary calendars Google no longer lets this person read (404 / 403)
    failed = False
    for cal_id in row["calendar_ids"]:  # every Google call before the row is locked
        try:
            token = None if forced else tokens.get(cal_id)
            reads[cal_id] = await _read_calendar(conn, user_id, cal_id, token, lo, hi)
        except GoogleError as exc:
            if exc.code == "invalid_grant":
                return "reconnect"
            if cal_id != "primary" and exc.status in (403, 404):
                gone.append(cal_id)
                continue
            log.info("calendar sync: user %s calendar read failed: %s", user_id, exc.code)
            failed = True
    async with conn.transaction():
        locked = await _connection(conn, user_id, lock=True)
        if locked is None or locked["status"] != "ok":
            return "reconnect"
        chosen = list(locked["calendar_ids"])
        tokens = dict(locked["sync_tokens"] or {})
        dropped = [c for c in gone if c in chosen]
        if dropped:
            # unshared or deleted at Google: its rows, token and place in the chosen list go; not a failure
            chosen = [c for c in chosen if c not in dropped]
            removed = await (await conn.execute(
                "delete from calendar_events where user_id = %s and calendar_id = any(%s) returning 1",
                (user_id, dropped))).fetchall()
            await conn.execute("update calendar_connections set calendar_ids = %s where user_id = %s",
                               (chosen, user_id))
            await audit.record(conn, action="calendar.calendar_dropped", outcome="ok", actor_user_id=user_id,
                               target=str(user_id),
                               detail={"calendars": len(dropped), "events": len(removed)})
            log.info("calendar sync: user %s: %s calendar(s) no longer readable, dropped", user_id, len(dropped))
        for cal_id, read in reads.items():
            if cal_id not in chosen:  # dropped in Settings while Google was being read
                continue
            if read["full"]:
                await conn.execute("delete from calendar_events where user_id = %s and calendar_id = %s",
                                   (user_id, cal_id))
            for item in read["items"]:
                ev = row_from_google(cal_id, item)
                if ev is not None and _in_window(ev, lo, hi):
                    await _upsert(conn, user_id, ev)
                elif not read["full"] and isinstance(item.get("id"), str):
                    await conn.execute("delete from calendar_events where user_id = %s and calendar_id = %s "
                                       "and google_id = %s", (user_id, cal_id, item["id"]))
            if read["token"]:
                tokens[cal_id] = read["token"]
            else:
                tokens.pop(cal_id, None)
        tokens = {k: v for k, v in tokens.items() if k in chosen}
        await conn.execute("delete from calendar_events where user_id = %s and "
                           "(ends_at <= %s or starts_at >= %s or calendar_id <> all(%s))",
                           (user_id, lo, hi, chosen))
        all_full = not failed and all(reads.get(c, {}).get("full") for c in chosen)
        await conn.execute(
            """update calendar_connections set sync_tokens = %s,
                   full_synced_on = case when %s then %s else full_synced_on end,
                   last_synced_at = case when %s then %s else last_synced_at end
               where user_id = %s""",
            (Jsonb(tokens), all_full, today, not failed, now, user_id))
    return "error" if failed else "ok"


USER_SYNC_TIMEOUT_S = 60  # one person's sync in the scheduler's run is abandoned after this
_RUN: asyncio.Task | None = None  # the scheduler's sync_all run in flight, if any


async def _sync_one_bounded(pool, user_id: UUID, now: datetime) -> str:
    async with pool.connection() as conn:
        return await sync_user(conn, user_id, now)


STATES_KEEP = timedelta(days=1)  # an expired Connect state of anyone is deleted this long after it expired


async def sync_all(pool, now: datetime) -> None:
    """Every connected person whose connection is ok, each on their own connection and bounded to
    USER_SYNC_TIMEOUT_S. A failure or a timeout is logged by user id (and the error's type) only and never stops the
    others. First, Connect states that expired more than STATES_KEEP ago are swept, for every person (final fix M-8:
    start_auth sweeps only its own person's)."""
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("delete from calendar_oauth_states where expires_at < %s", (now - STATES_KEEP,))
        users = [r["user_id"] for r in await (await conn.execute(
            "select user_id from calendar_connections where status = 'ok' order by connected_at")).fetchall()]
    for user_id in users:
        try:
            result = await asyncio.wait_for(_sync_one_bounded(pool, user_id, now), USER_SYNC_TIMEOUT_S)
            if result != "ok":
                log.info("calendar sync: user %s answered %s", user_id, result)
        except TimeoutError as exc:
            if _bound_hit(exc):
                log.warning("calendar sync: user %s's sync ran past the %s s bound and was abandoned", user_id,
                            USER_SYNC_TIMEOUT_S)
            else:  # a socket or pool timeout raised inside the sync, not the bound
                log.warning("calendar sync: user %s's sync failed on a timeout inside it (%s)", user_id,
                            type(exc.__cause__ or exc).__name__)
        except Exception as exc:  # noqa: BLE001 - one person's failure must not stop the others
            log.warning("calendar sync failed for user %s: %s", user_id, type(exc).__name__)


def _bound_hit(exc: TimeoutError) -> bool:
    """Whether a TimeoutError out of asyncio.wait_for is the bound itself (it then chains a CancelledError)."""
    return isinstance(exc.__cause__, asyncio.CancelledError) or isinstance(exc.__context__, asyncio.CancelledError)


def _log_run(task: asyncio.Task) -> None:
    """The run's done-callback: an exception that escaped sync_all (the user-list query, the state sweep) is logged
    by type, so it never sits unread in the task."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("calendar sync: the run failed before syncing anyone: %s", type(exc).__name__)


async def schedule_sync(pool, now: datetime) -> asyncio.Task | None:
    """The scheduler's `calendar.sync` job: start sync_all as a background task and return at once, so the
    tick (push, reminders) never waits on Google. At most one run is in flight; a tick that finds one running skips."""
    global _RUN
    if _RUN is not None and not _RUN.done():
        log.info("calendar sync: the previous run is still going; this tick skips")
        return None
    _RUN = asyncio.create_task(sync_all(pool, now), name="calendar.sync")
    _RUN.add_done_callback(_log_run)
    return _RUN


async def stop() -> None:
    """Cancel a run in flight (app shutdown)."""
    global _RUN
    task, _RUN = _RUN, None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def ensure_fresh(pool, user_id: UUID, now: datetime) -> str:
    """Sync when the cache is older than STALE_S. "ok", "reconnect", "error" or "not_connected"."""
    async with pool.connection() as conn:
        row = await _connection(conn, user_id)
        if row is None:
            return "not_connected"
        if row["status"] != "ok":
            return "reconnect"
        if row["last_synced_at"] is not None and now - row["last_synced_at"] < timedelta(seconds=STALE_S):
            return "ok"
        return await sync_user(conn, user_id, now)


async def ensure_fresh_bounded(pool, user_id: UUID, now: datetime) -> str:
    """ensure_fresh within USER_SYNC_TIMEOUT_S (final fix M-4: the Calendar screen and the orchestrator's read never
    wait on a slow Google longer than the scheduler does): "error" on the bound, so the cache still answers."""
    try:
        return await asyncio.wait_for(ensure_fresh(pool, user_id, now), USER_SYNC_TIMEOUT_S)
    except TimeoutError:
        log.info("calendar: user %s's refresh ran past %s s; the cache answers", user_id, USER_SYNC_TIMEOUT_S)
        return "error"


def _like(query: str) -> str:
    return "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def events_between(conn, user_id: UUID, start: datetime, end: datetime, query: str | None = None,
                         limit: int = EVENTS_MAX) -> list[dict]:
    """This person's cached events overlapping [start, end), in their chosen calendars: by local day, all-day first,
    then by start. `query` matches the title, location or description (case-insensitive, literal)."""
    sql = """select e.* from calendar_events e join calendar_connections c on c.user_id = e.user_id
             where e.user_id = %s and e.starts_at < %s and e.ends_at > %s and e.calendar_id = any(c.calendar_ids)"""
    args: list = [user_id, end, start]
    if query:
        sql += " and (e.title ilike %s or e.location ilike %s or e.description ilike %s)"
        args += [_like(query)] * 3
    sql += """ order by (e.starts_at at time zone make_interval(mins => %s))::date, e.all_day desc, e.starts_at,
                        e.ends_at, e.google_id limit %s"""
    args += [instance.get().utc_offset_minutes, max(0, limit)]
    return await (await conn.execute(sql, args)).fetchall()


def sort_key(ev: dict):
    return (to_local(ev["starts_at"]).date(), not ev["all_day"], ev["starts_at"], ev["ends_at"], ev["google_id"])


LIVE_CACHE_MAX = 64  # live reads kept in memory (each for STALE_S)
LIVE_FAILED_S = 30  # a live read that failed is answered with the same failure this long (final fix: no retry storm)
_LIVE: dict[tuple, tuple[float, dict]] = {}
_LIVE_FAILED: dict[tuple, tuple[float, GoogleError]] = {}


def forget_live(user_id: UUID | None = None) -> None:
    """Drop the remembered live reads and live-read failures (of one person, or all): after a write, a disconnect,
    a replaced Google app, or in tests."""
    for store in (_LIVE, _LIVE_FAILED):
        for key in [k for k in store if user_id is None or k[0] == user_id]:
            store.pop(key, None)


def _trim(store: dict) -> None:
    while len(store) > LIVE_CACHE_MAX:
        store.pop(min(store, key=lambda k: store[k][0]))


async def events_live(conn, user_id: UUID, first: date, days: int, *, limit: int = SCREEN_EVENTS_MAX) -> dict:
    """The local days [first, first + days) read from Google now (for a range outside the cached window), with the
    cache's caps and HTML stripping; nothing is stored in the database. Answers {"events", "status", "fetched_at"}:
    status "ok", or "partial" when at least one calendar failed and was skipped (the others are answered). The
    answer is remembered in memory for STALE_S per (person, first, days, chosen calendars). Each event has a stable
    `id` of its own (not a cache id). Sorted by start before the `limit` cut. Raises GoogleError for an ended grant
    (invalid_grant) or when every calendar failed; that failure is remembered for LIVE_FAILED_S, so a failing range
    is not asked of Google again on every render."""
    row = await _connection(conn, user_id)
    if row is None:
        raise GoogleError("invalid_grant", NOT_CONNECTED)
    if row["status"] != "ok":
        raise GoogleError("invalid_grant")
    calendars = list(row["calendar_ids"])
    key = (user_id, first, days, tuple(calendars), limit)
    hit = _LIVE.get(key)
    if hit is not None and monotonic() - hit[0] < STALE_S:
        return hit[1]
    failed = _LIVE_FAILED.get(key)
    if failed is not None and monotonic() - failed[0] < LIVE_FAILED_S:
        raise GoogleError(failed[1].code, failed[1].words, status=failed[1].status)
    start, end = at_local(first, time(0)), at_local(first + timedelta(days=days), time(0))
    out, failures = [], []
    for cal_id in calendars:
        try:
            items, _ = await _read(conn, user_id, cal_id, _full_params(start, end))
        except GoogleError as exc:
            if exc.code == "invalid_grant":
                raise
            log.info("calendar live read: user %s calendar skipped: %s", user_id, exc.code)
            failures.append(exc)
            continue
        for item in items:
            ev = row_from_google(cal_id, item)
            if ev is not None and _in_window(ev, start, end):
                ev["id"] = uuid.uuid5(_LIVE_NS, f"{user_id}/{cal_id}/{ev['google_id']}")
                out.append(ev)
    if failures and len(failures) == len(calendars):
        _LIVE_FAILED[key] = (monotonic(), failures[0])
        _trim(_LIVE_FAILED)
        raise failures[0]
    _LIVE_FAILED.pop(key, None)
    out.sort(key=sort_key)
    result = {"events": out[:limit], "status": "partial" if failures else "ok", "fetched_at": datetime.now(UTC)}
    _LIVE[key] = (monotonic(), result)
    _trim(_LIVE)
    return result


def public_event(ev: dict) -> dict:
    """What the Calendar screen gets for one event (cached or live)."""
    return {"id": str(ev["id"]) if ev.get("id") else None, "title": ev["title"],
            "start": to_local(ev["starts_at"]).isoformat(), "end": to_local(ev["ends_at"]).isoformat(),
            "all_day": ev["all_day"],
            "start_date": ev["start_date"].isoformat() if ev["start_date"] else None,
            "end_date": ev["end_date"].isoformat() if ev["end_date"] else None,
            "location": ev["location"], "description": ev["description"], "attendees": list(ev["attendees"] or []),
            "organizer_email": ev["organizer_email"], "html_link": ev["html_link"]}


async def busy_blocks(conn, user_id: UUID, day: date) -> list[dict]:
    """The local `day`'s busy times, and nothing else: [{"start": "HH:MM", "end": "HH:MM"}, ...] by start, clipped
    to the day ("24:00" when it runs past midnight), overlapping or touching blocks merged into one; then
    {"all_day": True} once when any all-day event covers the day. (Declined and "free" events count as busy: the
    cache does not keep either.)"""
    start = at_local(day, time(0))
    end = start + timedelta(days=1)
    spans, all_day = [], False
    for ev in await events_between(conn, user_id, start, end, limit=SCREEN_EVENTS_MAX):
        if ev["all_day"]:
            all_day = True
        else:
            spans.append((max(ev["starts_at"], start), min(ev["ends_at"], end)))
    merged: list[list[datetime]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    blocks = [{"start": to_local(s).strftime("%H:%M"), "end": "24:00" if e >= end else to_local(e).strftime("%H:%M")}
              for s, e in merged]
    return blocks + ([{"all_day": True}] if all_day else [])


# --- writing -------------------------------------------------------------------------------------------------------

def _parse_when(value, *, all_day: bool, name: str):
    if isinstance(value, datetime | date) and not isinstance(value, bool):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            parsed = date.fromisoformat(text) if all_day and len(text) == 10 else \
                datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"The {name} is not a date and time Pond can read.") from None
    else:
        raise ValueError(f"Give the event {'an' if name[0] in 'aeiou' else 'a'} {name}.")
    if all_day:
        return to_local(parsed).date() if isinstance(parsed, datetime) and parsed.tzinfo else (
            parsed.date() if isinstance(parsed, datetime) else parsed)
    if not isinstance(parsed, datetime):
        parsed = datetime.combine(parsed, time(0))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=LOCAL_TZ)


def check_fields(raw: dict) -> dict:
    """An event to write, checked: {title, start, end, all_day, location, notes, guests}. Timed: start and end are
    aware datetimes (a time without an offset is local). All-day: dates, the end exclusive (default the next day).
    Raises ValueError with plain words."""
    if not isinstance(raw, dict):
        raise ValueError("The event is missing.")
    title = raw.get("title")
    title = title.strip() if isinstance(title, str) else ""
    if not title:
        raise ValueError("Give the event a title.")
    if len(title) > FIELD_TITLE_MAX:
        raise ValueError(f"The title is longer than {FIELD_TITLE_MAX} characters.")
    all_day = raw.get("all_day") is True
    start = _parse_when(raw.get("start"), all_day=all_day, name="start")
    if raw.get("end") in (None, ""):  # Release 3.8 Task 5 fix: a timed event defaults to 30 minutes, as the Add form
        end = start + (timedelta(days=1) if all_day else DEFAULT_LENGTH)
    else:
        end = _parse_when(raw.get("end"), all_day=all_day, name="end")
    if not start < end:
        raise ValueError("The event must end after it starts.")
    if end - start > EVENT_SPAN_MAX:
        raise ValueError("An event can last at most 14 days.")
    location = raw.get("location")
    location = location.strip() if isinstance(location, str) else ""
    if len(location) > FIELD_LOCATION_MAX:
        raise ValueError(f"The location is longer than {FIELD_LOCATION_MAX} characters.")
    notes = raw.get("notes")
    notes = notes.strip() if isinstance(notes, str) else ""
    if len(notes) > FIELD_NOTES_MAX:
        raise ValueError(f"The notes are longer than {FIELD_NOTES_MAX} characters.")
    guests_raw = raw.get("guests") or []
    if not isinstance(guests_raw, list):
        raise ValueError("Guests must be a list of email addresses.")
    guests: list[str] = []
    for g in guests_raw:
        email = g.strip().lower() if isinstance(g, str) else ""
        if len(email) > EMAIL_CHARS or not _EMAIL.fullmatch(email):
            raise ValueError(f"{(g if isinstance(g, str) else '')[:80]!r} is not an email address.")
        if email not in guests:
            guests.append(email)
    if len(guests) > GUESTS_MAX:
        raise ValueError(f"An event can have at most {GUESTS_MAX} guests.")
    return {"title": title, "start": start, "end": end, "all_day": all_day, "location": location, "notes": notes,
            "guests": guests}


def _google_when(value, all_day: bool) -> dict:
    if all_day:
        return {"date": value.isoformat()}
    when = {"dateTime": to_local(value).isoformat()}
    return {**when, "timeZone": TZ_NAME} if TZ_NAME else when


def _google_body(fields: dict) -> dict:
    body: dict = {}
    if "title" in fields:
        body["summary"] = fields["title"]
    all_day = fields.get("all_day") is True
    if "start" in fields:
        body["start"] = _google_when(fields["start"], all_day)
    if "end" in fields:
        body["end"] = _google_when(fields["end"], all_day)
    if "location" in fields:
        body["location"] = fields["location"]
    if "notes" in fields:
        body["description"] = fields["notes"]
    if fields.get("guests"):
        body["attendees"] = [{"email": g} for g in fields["guests"]]
    return body


def event_id_for(request_id: UUID) -> str:
    """The Google event id Pond chooses for a write keyed by `request_id` (a form's request id, a card's id): its 16
    bytes in base32hex, lower case, 26 characters of 0-9 and a-v. The same key always gives the same event id, so a
    second insert answers 409 and is not a second event."""
    return b32hexencode(request_id.bytes).decode().lower().rstrip("=")


async def _cache_written(conn, user_id: UUID, ev: dict) -> dict:
    """The event Google answered, as a row; cached when the primary calendar is shown and the event is in the
    window (it carries the cache `id` then). The event is already written at Google, so a failing cache write is
    logged and the row answered without an `id` (in a savepoint: the caller's transaction stays usable); the next
    sync repairs the cache."""
    row = row_from_google("primary", ev)
    if row is None:
        raise GoogleError("unavailable")
    forget_live(user_id)
    lo, hi = window(datetime.now(UTC))
    try:
        async with conn.transaction():
            conn_row = await _connection(conn, user_id)
            if conn_row is not None and "primary" in conn_row["calendar_ids"] and _in_window(row, lo, hi):
                return dict(await _upsert(conn, user_id, row))
    except psycopg.Error as exc:
        log.warning("calendar: user %s: event written at Google, cache write failed: %s", user_id,
                    type(exc).__name__)
    return {**row, "id": None}


DELETED_TEXT = "The event was deleted in Google."


class EventDeleted(GoogleError):
    """An Add retried with its fixed event id (409) whose event was deleted at Google since: it can never be
    written again under that id."""

    def __init__(self):
        super().__init__("not_found", DELETED_TEXT, status=409)


async def add_event(conn, user_id: UUID, fields: dict, *, event_id: str | None = None,
                    email_guests: bool = False) -> dict:
    """Insert `fields` (from check_fields) into the primary calendar. `email_guests` → Google emails the invitation
    (sendUpdates=all), else nobody is emailed. With `event_id` (base32hex) Google uses it as the event's id, and a
    409 on it means it was written before: that event is answered (with "existing": True), not an error. Raises
    GoogleError."""
    if event_id is not None and not _EVENT_ID.fullmatch(event_id):
        raise ValueError("event_id must be 5-1024 characters of a-v and 0-9")
    body = _google_body(fields)
    if event_id is not None:
        body["id"] = event_id
    params = {"sendUpdates": "all" if email_guests and fields.get("guests") else "none"}
    existing = False
    try:
        ev = await calendar_google.call(conn, user_id, "POST", _events_path("primary"), params=params, json=body)
    except GoogleError as exc:
        if event_id is None or exc.status != 409:
            raise
        try:
            ev = await calendar_google.call(conn, user_id, "GET", _events_path("primary", event_id))
        except GoogleError as again:
            if again.code in ("not_found", "gone"):
                raise EventDeleted() from None
            raise
        if not isinstance(ev, dict) or ev.get("status") == "cancelled":  # written before, deleted at Google since
            raise EventDeleted()
        existing = True
    return {**await _cache_written(conn, user_id, ev), "existing": existing}


async def change_event(conn, user_id: UUID, google_id: str, etag: str, fields: dict) -> dict:
    """Patch an event of the primary calendar with the keys `fields` has (title, start, end, all_day, location,
    notes), only if its etag is still `etag` (else GoogleError "precondition"). Guests are never emailed."""
    if not isinstance(google_id, str) or not google_id or len(google_id) > 1024:
        raise ValueError("google_id is missing")
    ev = await calendar_google.call(conn, user_id, "PATCH", _events_path("primary", google_id),
                                    params={"sendUpdates": "none"}, json=_google_body(fields),
                                    headers={"If-Match": etag})
    return await _cache_written(conn, user_id, ev)


# --- the calendars a person reads ----------------------------------------------------------------------------------

CALENDAR_ID_MAX = 1024  # a Google calendar id longer than this is skipped (none is; ids are never cut)


async def calendar_list(conn, user_id: UUID) -> list[dict]:
    """[{id, name, primary, google_id}] of the person's Google calendars, every page; the primary calendar's id is
    "primary". An id is never shortened: one longer than CALENDAR_ID_MAX is skipped (and logged). Raises
    GoogleError."""
    out, seen, page = [], set(), None
    for _ in range(MAX_PAGES):
        body = await calendar_google.call(conn, user_id, "GET", "/calendar/v3/users/me/calendarList",
                                          params={"maxResults": PAGE_SIZE, **({"pageToken": page} if page else {})})
        for item in body.get("items") if isinstance(body.get("items"), list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                continue
            if len(item["id"]) > CALENDAR_ID_MAX:
                log.info("calendar list: user %s: a calendar id of %s characters skipped", user_id, len(item["id"]))
                continue
            primary = item.get("primary") is True
            cal_id = "primary" if primary else item["id"]
            if cal_id in seen:
                continue
            seen.add(cal_id)
            name = item.get("summaryOverride") or item.get("summary") or item["id"]
            out.append({"id": cal_id, "name": str(name)[:TITLE_CHARS], "primary": primary, "google_id": item["id"]})
        page = body.get("nextPageToken") if isinstance(body.get("nextPageToken"), str) else None
        if not page:
            break
    out.sort(key=lambda c: not c["primary"])
    return out


# --- Release 3.8 Task 3: which agents may see a person's calendar ------------------------------------------------

ACCESS = ("off", "read")


async def agent_can_see(conn, user_id, iid: str, pkey: str) -> bool:
    """Whether `user_id` switched "Can see your calendar" on for the agent (iid, pkey). Off unless a row says
    'read'; no user (None) is never a grant."""
    if user_id is None:
        return False
    row = await (await conn.execute(
        "select access from calendar_agent_access where user_id = %s and integration_id = %s and profile_key = %s",
        (user_id, iid, pkey))).fetchone()
    return bool(row) and row["access"] == "read"


async def set_access(conn, user_id, iid: str, pkey: str, access: str, actor_user_id, device_id) -> dict:
    """Set the agent's access to `user_id`'s calendar ('off' or 'read'), audited agent.calendar_access {agent, from,
    to, by}. Runs in the caller's transaction. Returns {"agent", "access"}."""
    if access not in ACCESS:
        raise ValueError(f"access must be one of {', '.join(ACCESS)}")
    agent = f"{iid}:{pkey}"
    old = await (await conn.execute(
        """select access from calendar_agent_access where user_id = %s and integration_id = %s and profile_key = %s
           for update""", (user_id, iid, pkey))).fetchone()
    await conn.execute(
        """insert into calendar_agent_access (user_id, integration_id, profile_key, access) values (%s, %s, %s, %s)
           on conflict (user_id, integration_id, profile_key)
           do update set access = excluded.access, updated_at = now()""", (user_id, iid, pkey, access))
    await audit.record(conn, action="agent.calendar_access", outcome="ok", actor_user_id=actor_user_id,
                       device_id=device_id, integration_id=iid, profile_key=pkey, target=str(user_id),
                       detail={"agent": agent, "from": old["access"] if old else "off", "to": access,
                               "by": str(actor_user_id) if actor_user_id else None})
    return {"agent": agent, "access": access}


async def grants(conn, user_id) -> dict[str, str]:
    """{"<integration_id>:<profile_key>": access} of every row `user_id` has (an agent with none is off)."""
    rows = await (await conn.execute(
        "select integration_id, profile_key, access from calendar_agent_access where user_id = %s",
        (user_id,))).fetchall()
    return {f"{r['integration_id']}:{r['profile_key']}": r["access"] for r in rows}


# --- Release 3.8 Task 5: the cards the orchestrator makes (calendar_event, calendar_share) and their approvers --------
# The orchestrator never writes to Google: propose_event / propose_event_change / share_calendar_with (agent_tools) make
# a card, and only the card's approver below writes, after the owner's tap, for the card's own person (the calendar's
# owner). An Add's Google event id is event_id_for(card id): a second approve (double tap, a retry after a lost commit)
# answers 409 at Google and is done with the event already there. A change carries the event's etag (If-Match) and never
# emails anyone; when Google answers 412 the event is read back, and if it already is as the card says (Pond's own write
# whose commit was lost) the card is done, else it is refused and stays open. Google errors are caught inside the card's
# transaction and become plain-word refusals; the reconnect mark survives the rollback (calendar_google).

CARD_HOURS = 24
CONFIRM_TEXT = "Written after reading outside text: check the guests, then confirm"
SHARE_CONFIRM_TEXT = "Asked after reading outside text: check that you want {name} to see your calendar, then confirm"
GUESTS_SEE_ADD = "Guests will see this in their calendars."
GUESTS_SEE_CHANGE = "Guests will see this change in their calendars."
CHANGED_TEXT = f"The event changed in Google since this card was made; ask {instance.orchestrator()} again."
NOT_ORGANIZER_TEXT = "Google refused: you do not organize this event."
MALFORMED_TEXT = (f"This calendar card is malformed and cannot be written; ask {instance.orchestrator()} for a new "
                  "one.")
CHANGE_KEYS = ("title", "start", "end", "location", "notes")


def _when_json(value, all_day: bool) -> str:
    return value.isoformat() if all_day else to_local(value).isoformat()


def card_fields(fields: dict) -> dict:
    """check_fields' result as a card payload stores it (JSON): timed start/end as local ISO date-times; all-day
    start/end as dates, the end exclusive (the day after the last day, as Google takes it)."""
    out = dict(fields)
    for key in ("start", "end"):
        if key in out:
            out[key] = _when_json(out[key], out.get("all_day") is True)
    return out


def _day_words(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def when_words(fields: dict) -> str:
    """A card's local day and times, never its title: "Wed 19 Nov 15:00–15:30", "Wed 19 Nov, all day",
    "Wed 19 Nov – Fri 21 Nov, all day", "Wed 19 Nov 22:00 – Thu 20 Nov 01:00"."""
    start, end = fields["start"], fields["end"]
    if fields.get("all_day"):
        last = end - timedelta(days=1)
        days = _day_words(start) if last <= start else f"{_day_words(start)} – {_day_words(last)}"
        return f"{days}, all day"
    s, e = to_local(start), to_local(end)
    if s.date() == e.date():
        return f"{_day_words(s.date())} {s:%H:%M}–{e:%H:%M}"
    return f"{_day_words(s.date())} {s:%H:%M} – {_day_words(e.date())} {e:%H:%M}"


def card_before(row: dict) -> dict:
    """A cached event as a change card shows it before the change (the payload's "before")."""
    all_day = bool(row["all_day"])
    return {"title": row["title"] or "", "all_day": all_day,
            "start": row["start_date"].isoformat() if all_day else to_local(row["starts_at"]).isoformat(),
            "end": row["end_date"].isoformat() if all_day else to_local(row["ends_at"]).isoformat(),
            "location": row["location"] or "", "notes": row["description"] or ""}


def check_change(before: dict, raw: dict) -> dict:
    """The keys of `raw` that change the event `before` (card_before), checked as check_fields checks an event:
    {title?, location?, notes?, start?, end?, all_day?} with real datetimes/dates. A new start without a new end keeps
    the event's length; start and end always come together (with the event's all_day). Raises ValueError."""
    keys = [k for k in CHANGE_KEYS if raw.get(k) is not None]
    if not keys:
        raise ValueError("Say what to change: a title, start, end, location or notes.")
    all_day = before["all_day"] is True
    b_start = _parse_when(before["start"], all_day=all_day, name="start")
    b_end = _parse_when(before["end"], all_day=all_day, name="end")
    start = _parse_when(raw["start"], all_day=all_day, name="start") if "start" in keys else b_start
    end = _parse_when(raw["end"], all_day=all_day, name="end") if "end" in keys else (
        start + (b_end - b_start) if "start" in keys else b_end)
    probe = {"title": raw["title"] if "title" in keys else "x", "start": start, "end": end, "all_day": all_day,
             "location": raw.get("location") or "", "notes": raw.get("notes") or ""}
    checked = check_fields(probe)
    out = {k: checked[k] for k in ("title", "location", "notes") if k in keys}
    if "start" in keys or "end" in keys:
        out |= {"start": checked["start"], "end": checked["end"], "all_day": all_day}
    return out


def _parse_after(before: dict, after: dict) -> dict:
    """A stored change card's "after", parsed back (the same check as when the card was made)."""
    return check_change(before, {k: v for k, v in after.items() if k in CHANGE_KEYS})


def _is_as_changed(ev: dict, fields: dict) -> bool:
    """Whether the Google event `ev` already is as the change `fields` would make it."""
    row = row_from_google("primary", ev)
    if row is None:
        return False
    texts = {"title": ev.get("summary") or "", "location": ev.get("location") or "",
             "notes": ev.get("description") or ""}
    if any(texts[k] != fields[k] for k in ("title", "location", "notes") if k in fields):
        return False
    if "start" in fields:
        if fields["all_day"]:
            return row["all_day"] and (row["start_date"], row["end_date"]) == (fields["start"], fields["end"])
        return not row["all_day"] and (row["starts_at"], row["ends_at"]) == (fields["start"], fields["end"])
    return True


def _refusal(exc: GoogleError):
    from fastapi import HTTPException
    if isinstance(exc, EventDeleted):
        return HTTPException(409, DELETED_TEXT)
    if exc.code == "invalid_grant":
        return HTTPException(409, calendar_google.WORDS["invalid_grant"])
    if exc.code in ("precondition", "gone", "not_found"):
        return HTTPException(409, CHANGED_TEXT)
    if exc.code == "forbidden":
        return HTTPException(409, NOT_ORGANIZER_TEXT)
    return HTTPException(502, exc.words)


async def _card_connection(conn, user_id: UUID) -> None:
    from fastapi import HTTPException
    row = await _connection(conn, user_id)
    if row is None:
        raise HTTPException(409, NOT_CONNECTED)
    if row["status"] != "ok":
        raise HTTPException(409, calendar_google.WORDS["invalid_grant"])


def _own_card(principal, p: dict) -> None:
    """Only the card's person (the calendar's owner) writes with it; the proposal routes already show and open a
    card to its own person only, this holds for any caller."""
    from fastapi import HTTPException
    if p["user_id"] != principal.user_id:
        raise HTTPException(403, "only the owner of this calendar can approve its card")


async def _change(conn, user_id: UUID, payload: dict) -> tuple[dict, dict, bool]:
    from fastapi import HTTPException
    try:
        before = payload["before"]
        fields = _parse_after(before, payload["after"])
        google_id, etag = payload["google_id"], payload["etag"]
        if not isinstance(google_id, str) or not isinstance(etag, str) or not google_id or not etag:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise HTTPException(409, MALFORMED_TEXT) from None
    try:
        return await change_event(conn, user_id, google_id, etag, fields), fields, False
    except GoogleError as exc:
        if exc.code != "precondition":
            raise
        try:
            ev = await calendar_google.call(conn, user_id, "GET", _events_path("primary", google_id))
        except GoogleError:
            raise exc from None
        if not _is_as_changed(ev, fields):
            raise
        return {**await _cache_written(conn, user_id, ev)}, fields, True


def tainted_card(p: dict) -> bool:
    """A calendar card made after reading untrusted text: its payload says so, or says nothing (fail closed), or the
    card keeps marks (taint_source)."""
    return (p.get("payload") or {}).get("tainted") is not False or bool(p.get("taint_source"))


def _second_tap(p: dict, payload: dict, opts: dict, *, seen: bool) -> None:
    """Fix round 1 (I2 ruling): a write other people see (an add with guests, emailed or not; a change of an event
    with attendees) from a tainted card needs opts.confirm (409 confirm_required otherwise)."""
    from fastapi import HTTPException
    if seen and tainted_card(p) and opts.get("confirm") is not True:
        raise HTTPException(409, {"confirm_required": True, "message": CONFIRM_TEXT})


async def approve_event(conn, principal, p: dict, opts: dict) -> dict:
    """The calendar_event card (op "add" or "change"), approved by its own person: writes to Google, then consumes
    the card. Refusals (the card stays open): 409 not connected / Google access ended, 409 confirm_required (a card
    made after reading untrusted text whose write other people see — an add with guests, emailed or not, or a change
    of an event with other attendees — without opts.confirm), 409 the event changed since, 409 Google refused (not
    the organizer), 502 Google did not answer. Returns {"event": {"html_link"}, "existing"}."""
    from fastapi import HTTPException

    from .api import proposal_routes  # the route module imports the worker; keep this import lazy
    _own_card(principal, p)
    uid = p["user_id"]
    payload = p.get("payload") or {}
    await _card_connection(conn, uid)
    op = payload.get("op")
    try:
        if op == "add":
            try:
                fields = check_fields({k: payload.get(k) for k in ("title", "start", "end", "all_day", "location",
                                                                    "notes", "guests")})
            except ValueError:
                raise HTTPException(409, MALFORMED_TEXT) from None
            if payload.get("event_id") != event_id_for(p["id"]):
                raise HTTPException(409, MALFORMED_TEXT)
            emailed = payload.get("email_guests") is True and bool(fields["guests"])
            _second_tap(p, payload, opts, seen=bool(fields["guests"]))
            ev = await add_event(conn, uid, fields, event_id=payload["event_id"], email_guests=emailed)
            existing, guests, action = ev["existing"], len(fields["guests"]), "calendar.event_added"
        elif op == "change":
            _second_tap(p, payload, opts, seen=payload.get("seen_by_guests") is not False)  # missing: seen
            ev, fields, existing = await _change(conn, uid, payload)
            emailed = False
            # a 412 whose read-back already is as the card says: Pond wrote nothing this time
            action = "calendar.event_change_matched" if existing else "calendar.event_changed"
            guests = len(ev.get("attendees") or [])
        else:
            raise HTTPException(409, MALFORMED_TEXT)
    except GoogleError as exc:
        log.info("calendar card %s for user %s: %s", p["id"], uid, exc.code)
        raise _refusal(exc) from None
    await proposal_routes.consume_card(conn, principal, p)
    await audit.record(conn, action=action, outcome="ok", actor_user_id=principal.user_id,
                       device_id=principal.device_id, target=str(uid),
                       detail={"event_id": ev["google_id"], "guests": guests, "emailed": emailed, "via": "card",
                               **({"existing": True} if existing else {})})  # never the title or notes
    return {"event": {"html_link": ev.get("html_link")}, "existing": existing}


async def approve_share(conn, principal, p: dict, opts: dict) -> dict:
    """The calendar_share card: switches the card's agent to "can see your calendar" for the card's person, by the
    grant route's rules: an agent hosted outside Pond (runtime webhook, read now) needs opts.confirm (409 with the
    outside warning) and the passkey step-up (401); audited agent.calendar_access by set_access. Fix round 1: a card
    made after reading untrusted text (tainted_card) needs opts.confirm for any agent."""
    from fastapi import HTTPException

    from .api import proposal_routes  # the route module imports the worker; keep these imports lazy
    from .api.calendar_routes import _outside_words
    from .api.people_routes import _require_verified
    _own_card(principal, p)
    payload = p.get("payload") or {}
    iid, pkey = payload.get("integration_id"), payload.get("profile_key")
    from . import pond_agents  # holds the app's registry
    from .registry import POND
    integ = await (await conn.execute("select runtime_kind, main_profile, display_name from integrations "
                                      "where id = %s", (iid,))).fetchone() if isinstance(iid, str) else None
    registry = pond_agents.REGISTRY
    main = bool(integ) and isinstance(pkey, str) and (registry is not None and registry.is_main(POND, pkey)
                                                      if iid == POND else integ["main_profile"] == pkey)
    if not integ or not main:
        raise HTTPException(409, "this agent is no longer a company's main agent; nothing was changed")
    prof = await (await conn.execute("select display_name from profiles where integration_id = %s and "
                                     "profile_key = %s", (iid, pkey))).fetchone()
    name = prof["display_name"] if prof else integ["display_name"]
    if integ["runtime_kind"] == "webhook":
        if opts.get("confirm") is not True:
            raise HTTPException(409, {"confirm_required": True, "message": _outside_words(name)})
        _require_verified(principal)  # the passkey step-up, as the grant route: the events leave this server
    elif integ["runtime_kind"] == "pond":
        _require_verified(principal)  # Release 3.9: a Pond agent's calendar needs the passkey
    if integ["runtime_kind"] != "webhook" and tainted_card(p) and opts.get("confirm") is not True:
        # fix round 1 (I1): asked after reading untrusted text (an invitation can steer the orchestrator): the second
        # tap
        raise HTTPException(409, {"confirm_required": True, "message": SHARE_CONFIRM_TEXT.format(name=name)})
    out = await set_access(conn, p["user_id"], iid, pkey, "read", principal.user_id, principal.device_id)
    await proposal_routes.consume_card(conn, principal, p)
    return {"access": out["access"], "agent": name}


def _register() -> None:
    from .api import proposal_routes
    proposal_routes.register_approver("calendar_event", approve_event)
    proposal_routes.register_approver("calendar_share", approve_share)


_register()
