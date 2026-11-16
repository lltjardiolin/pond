"""Reminders and snooze (Release 3, spec 14.3). Every time is local wall time (the instance's fixed UTC offset).

Snooze presets (cards, reminders, tracker items): '1h', 'evening' (18:00 today, or tomorrow if already past),
'tomorrow' (09:00 on the next local calendar day), 'monday' (09:00 on the first Monday after today: on a Monday
that is a week later), or an ISO time (naive = local) that is in the future and at most 30 days away.

A reminder is due when it is open and coalesce(snoozed_until, due_at) <= now. `fire_due` (a scheduler job) makes one
`reminder` notification per reminder per due time, so it fires once, and again only after a snooze moves its time.
Reminders never expire.
"""
import logging
import re
import unicodedata
from datetime import date, datetime, time, timedelta
from uuid import UUID

from . import timeutil
from .timeutil import LOCAL_TZ, at_local, local_date, parse_hhmm
from .worker import notify

log = logging.getLogger("uacc.reminders")

SNOOZE_PRESETS = ("1h", "evening", "tomorrow", "monday")
MAX_SNOOZE = timedelta(days=30)
MAX_AHEAD = timedelta(days=366)  # a reminder can be set at most a year ahead
DEFAULT_TIME = time(9, 0)
EVENING = time(18, 0)
FIRE_EVERY_S = 30
TEXT_CHARS = 500
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
LIST_LIMIT = 200
_RELATIVE = re.compile(r"in\s+(\d{1,4})\s*(minutes?|mins?|hours?|hrs?|days?)", re.IGNORECASE)
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def now() -> datetime:
    """The clock the routes and the tool use; tests replace it."""
    return timeutil.now_utc()


class NotFound(Exception):
    pass


class NotOpen(Exception):
    pass


def _next_weekday(day: date, weekday: int) -> date:
    """The first date strictly after `day` that falls on `weekday` (0 = Monday)."""
    return day + timedelta(days=(weekday - day.weekday() - 1) % 7 + 1)


def _relative(value: str, now: datetime) -> datetime | None:
    """'in 2 hours' / 'in 30 minutes' / 'in 3 days' -> now + that; None when it is not that form."""
    m = _RELATIVE.fullmatch(value.strip())
    if not m:
        return None
    return now + timedelta(**{_UNITS[m.group(2)[0].lower()]: int(m.group(1))})


def _hhmm(value: str) -> time:
    """'15:00' or '9:00' (one-digit hour accepted here, unlike config times)."""
    value = value.strip()
    return parse_hhmm("0" + value if len(value) == 4 and value[1] == ":" else value)


def _parse_iso_time(value: str) -> datetime:
    """An ISO date-time (a date alone is refused); naive means local."""
    if len(value) <= 10 or ("T" not in value and " " not in value):
        raise ValueError(f"expected a date and time, got {value!r}")
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=LOCAL_TZ) if dt.tzinfo is None else dt


def snooze_until(spec: str, now: datetime) -> datetime:
    """A snooze preset or ISO time -> the aware instant it ends. ValueError when unknown, past, or > 30 days."""
    spec = (spec or "").strip()
    today = local_date(now)
    if spec == "1h":
        return now + timedelta(hours=1)
    if spec == "evening":
        until = at_local(today, EVENING)
        return until if until > now else at_local(today + timedelta(days=1), EVENING)
    if spec == "tomorrow":
        return at_local(today + timedelta(days=1), DEFAULT_TIME)
    if spec == "monday":
        return at_local(_next_weekday(today, 0), DEFAULT_TIME)
    try:
        until = _relative(spec, now) or _parse_iso_time(spec)
    except ValueError:
        raise ValueError(f"until must be one of {', '.join(SNOOZE_PRESETS)}, 'in N minutes|hours|days' or an ISO "
                         "time") from None
    if until <= now:
        raise ValueError("the snooze time must be in the future")
    if until - now > MAX_SNOOZE:
        raise ValueError("snooze at most 30 days ahead")
    return until


def parse_due(value: str | None, now: datetime) -> datetime:
    """A reminder's due time. None = the next 09:00 local. Accepts 'in N minutes|hours|days'; 'today', 'tomorrow'
    or a weekday name, each with an optional ' HH:MM' or ' H:MM' (default 09:00) - a weekday name is today when it
    is today's weekday and that time is still ahead, else the next one; an ISO date (09:00 that day); or an ISO
    date-time (naive = local). It must be in the future and at most a year ahead."""
    today = local_date(now)
    if value is None or not str(value).strip():
        due = at_local(today, DEFAULT_TIME)
        return due if due > now else at_local(today + timedelta(days=1), DEFAULT_TIME)
    text = " ".join(str(value).strip().split())
    word, _, rest = text.partition(" ")
    word = word.lower()
    if (rel := _relative(text, now)) is not None:
        due = rel
    elif word in ("today", "tomorrow") or word in WEEKDAYS:
        hhmm = _hhmm(rest) if rest else DEFAULT_TIME
        if word == "today":
            day = today
        elif word == "tomorrow":
            day = today + timedelta(days=1)
        elif WEEKDAYS.index(word) == today.weekday() and at_local(today, hhmm) > now:
            day = today  # "Friday 15:00" said on Friday morning means this afternoon
        else:
            day = _next_weekday(today, WEEKDAYS.index(word))
        due = at_local(day, hhmm)
    else:
        try:
            if len(text) == 10:
                due = at_local(date.fromisoformat(text), DEFAULT_TIME)
            else:
                due = _parse_iso_time(text)
        except ValueError:
            raise ValueError("due_at must be 'in N minutes|hours|days', today, tomorrow or a weekday (optionally "
                             "with HH:MM), an ISO date, or an ISO date and time (local)") from None
    if due <= now:
        raise ValueError(f"that time ({label(due)}) has already passed")
    if due - now > MAX_AHEAD:
        raise ValueError("a reminder can be at most a year ahead")
    return due


def label(dt: datetime) -> str:
    """'Monday 17 Nov, 09:00' in local time: what the orchestrator repeats back."""
    m = dt.astimezone(LOCAL_TZ)
    return f"{m:%A} {m.day} {m:%b}, {m:%H:%M}"


def clean_text(raw) -> str:
    """Reminder text: control and format characters removed, whitespace collapsed, 1-500 characters."""
    text = "".join(" " if ch in "\r\n\t" else ch for ch in str(raw or ""))
    text = " ".join("".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")).split())
    if not text:
        raise ValueError("the reminder text must not be empty")
    if len(text) > TEXT_CHARS:
        raise ValueError(f"the reminder text must be at most {TEXT_CHARS} characters")
    return text


def next_at(row: dict) -> datetime:
    return row["snoozed_until"] or row["due_at"]


def out(row: dict, now: datetime) -> dict:
    at = next_at(row)
    return {"id": str(row["id"]), "text": row["text"], "due_at": row["due_at"].isoformat(),
            "snoozed_until": row["snoozed_until"].isoformat() if row["snoozed_until"] else None,
            "next_at": at.isoformat(), "due_label": label(at),
            "due": row["status"] == "open" and at <= now, "status": row["status"],
            "created_at": row["created_at"].isoformat(),
            "done_at": row["done_at"].isoformat() if row["done_at"] else None,
            "thread_id": str(row["thread_id"]) if row["thread_id"] else None,
            "taint_source": ", ".join(row.get("tainted_by") or []) or None}


async def create(conn, user_id: UUID, text: str, due_at: datetime, thread_id: UUID | None = None,
                 tainted_by: list[str] | tuple = ()) -> dict:
    """`tainted_by`: the untrusted sources the orchestrator's turn had read when it made the reminder (shown on it)."""
    return await (await conn.execute(
        "insert into reminders (user_id, text, due_at, thread_id, tainted_by) values (%s, %s, %s, %s, %s) returning *",
        (user_id, clean_text(text), due_at, thread_id, list(tainted_by)))).fetchone()


async def get(conn, user_id: UUID, reminder_id: UUID, *, lock: bool = False) -> dict:
    """One of this person's reminders (a deleted one or someone else's is NotFound)."""
    row = await (await conn.execute(
        "select * from reminders where id = %s and user_id = %s and status <> 'deleted'"
        + (" for update" if lock else ""), (reminder_id, user_id))).fetchone()
    if not row:
        raise NotFound()
    return row


async def list_for(conn, user_id: UUID, status: str) -> list[dict]:
    """status 'open' (soonest first), 'done' (latest first) or 'all' (not deleted)."""
    if status == "open":
        sql = "status = 'open' order by coalesce(snoozed_until, due_at), id"
    elif status == "done":
        sql = "status = 'done' order by done_at desc, id"
    else:
        sql = "status <> 'deleted' order by created_at desc, id"
    return await (await conn.execute(f"select * from reminders where user_id = %s and {sql} limit {LIST_LIMIT}",
                                      (user_id,))).fetchall()


async def update(conn, user_id: UUID, reminder_id: UUID, *, text: str | None = None,
                 due_at: datetime | None = None) -> dict:
    """Edit the text and/or the time. A new time clears any snooze (it is the time the owner wants now)."""
    row = await get(conn, user_id, reminder_id, lock=True)
    if row["status"] != "open" and due_at is not None:
        raise NotOpen()
    return await (await conn.execute(
        """update reminders set text = coalesce(%s, text), due_at = coalesce(%s, due_at),
               snoozed_until = case when %s::timestamptz is null then snoozed_until else null end
           where id = %s returning *""",
        (clean_text(text) if text is not None else None, due_at, due_at, row["id"]))).fetchone()


async def snooze(conn, user_id: UUID, reminder_id: UUID, until: datetime) -> dict:
    """Push the reminder later. ValueError if `until` is not later than its current time (snooze never moves a
    reminder earlier; changing the time is an edit)."""
    row = await get(conn, user_id, reminder_id, lock=True)
    if row["status"] != "open":
        raise NotOpen()
    if until <= next_at(row):
        raise ValueError(f"a snooze must be later than the reminder's current time ({label(next_at(row))})")
    return await (await conn.execute("update reminders set snoozed_until = %s where id = %s returning *",
                                      (until, row["id"]))).fetchone()


async def mark_done(conn, user_id: UUID, reminder_id: UUID, now: datetime) -> dict:
    row = await get(conn, user_id, reminder_id, lock=True)
    if row["status"] != "open":
        raise NotOpen()
    return await (await conn.execute("update reminders set status = 'done', done_at = %s where id = %s returning *",
                                      (now, row["id"]))).fetchone()


async def delete(conn, user_id: UUID, reminder_id: UUID) -> None:
    row = await get(conn, user_id, reminder_id, lock=True)
    await conn.execute("update reminders set status = 'deleted' where id = %s", (row["id"],))


async def fire_due(pool, now: datetime) -> int:
    """Scheduler job: each open reminder whose due time has come and has not been notified for that time gets one
    `reminder` notification (and so a push). Returns how many fired."""
    fired = 0
    async with pool.connection() as conn, conn.transaction():
        rows = await (await conn.execute(
            """select id, user_id, text, thread_id, tainted_by, coalesce(snoozed_until, due_at) as at from reminders
               where status = 'open' and coalesce(snoozed_until, due_at) <= %s
                 and fired_for is distinct from coalesce(snoozed_until, due_at)
               order by coalesce(snoozed_until, due_at) limit 200 for update skip locked""", (now,))).fetchall()
        for r in rows:
            link = {"reminder_id": str(r["id"])}
            if r["thread_id"]:
                link["thread_id"] = str(r["thread_id"])
            # Release 3.4 Task 6 fix round 2: a reminder set in a turn that read email or Apollo is text-free here (the
            # notice is in every later turn's starting context); its text opens with the reminder
            from .agent_tools import outside_origins  # agent_tools imports this module
            title = "Reminder" if outside_origins(r["tainted_by"]) else f"Reminder: {r['text']}"
            await notify(conn, r["user_id"], "reminder", title, f"Due {label(r['at'])}", link,
                         f"reminder:{r['id']}:{r['at'].isoformat()}")
            await conn.execute("update reminders set fired_for = %s where id = %s", (r["at"], r["id"]))
            fired += 1
    if fired:
        log.info("fired %d reminder(s)", fired)
    return fired
