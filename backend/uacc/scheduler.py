"""In-process scheduler (spec 14.7: one app process, a loop that checks every 30 seconds).

Two kinds of job:
- `register(name, every_s, fn)`: fn(now) runs on the first tick and then whenever `every_s` seconds have passed
  (in-memory; e.g. push.flush).
- `daily(name, "07:00", "12:00", fn, enabled=...)`: fn(user_id) runs once per person per local date, at or after the
  time and only before the cutoff. A run missed while the server was down runs once on recovery if the server is
  back before the cutoff; after the cutoff it is recorded as 'missed' and skipped. The run key
  (automation, user_id, run_date) is inserted in automation_runs before fn starts, so a restart, a crash or a second
  tick can never run it twice on one day. `enabled(user_id)` (sync or async; Task 5 owns the pause flag) is asked
  each time a run is due; a paused person gets no row (not even 'missed'), so un-pausing before the cutoff still runs
that day.

Interrupted runs (Task 5's ruling on deferred M2): a run cancelled at shutdown is recorded 'interrupted'; a run whose
process died (a 'running' row found by a new process's first check) becomes 'interrupted' too. Before the cutoff, an
interrupted run that never acted (`mark_acted` was not called: no orchestrator turn, nothing sent) is claimed once more
(MAX_ATTEMPTS = 2 in all); one that had acted is never re-run (it may have made a card or sent a status check) and
`on_problem(user_id, "interrupted")` is called once (a failure notice). A run that raised is recorded 'failed' and a
run missed past its cutoff 'missed'; both call `on_problem(user_id, status)` once too (fix round 1, M4). `fn` may return "skipped" (ran, chose not to act);
"failed" (ran, did not do its job, and gave its own notice: recorded 'failed' without on_problem, Release 3.4 Task
14); anything else is 'ok'.

Release 3.3: `weekly(name, weekday, "17:00", until_weekday, "12:00", fn, ...)` is the same kind of run once per person
per local week (Monday-based): due from `weekday at` until `until_weekday until` of that week, its run key the
date of `weekday` in that week; claim, interrupted, missed (past the cutoff, once) and notice rules as `daily`.

Release 3.5 Task 3: `rerun(name, user_id)` tries today's 'failed' run of a daily job once more (the person's "Try
again" in Settings -> Automations): only before the cutoff, only while the job is enabled, and at most once a day
(automation_runs.manual_reruns). One atomic update turns the 'failed' row back into 'running', so two taps start one
run; the run is the same `_run` task a tick starts, and its key is settled, so a tick never claims it again or marks
it missed, even when it finishes after the cutoff.

Every job is wrapped: an exception is logged and recorded, and the loop goes on. Daily runs (the orchestrator turns that may
take minutes) run as their own tasks so they never hold up the interval jobs. `now` is injectable for tests.
"""
import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from psycopg_pool import AsyncConnectionPool

from .timeutil import to_local, parse_hhmm

log = logging.getLogger("uacc.scheduler")
TICK_S = 30
MAX_ATTEMPTS = 2  # a daily run that was interrupted before it acted may be claimed once more that day


@dataclass
class _Interval:
    name: str
    every_s: float
    fn: Callable[[datetime], Awaitable[None]]
    last: datetime | None = None


@dataclass
class _Daily:
    name: str
    at: time
    cutoff: time
    fn: Callable[[UUID], Awaitable[str | None]]
    enabled: Callable[[UUID], bool | Awaitable[bool]]
    on_problem: Callable[[UUID, str], Awaitable[None]] | None = None
    off_reason: Callable[[UUID], Awaitable[str]] | None = None  # why it is not enabled, for a refused re-run
    weekday: int | None = None  # a weekly job (Release 3.3): its day (Monday 0) and the cutoff's day of the same week
    until_weekday: int | None = None

    def run_day(self, today: date) -> date:
        """The run key's date for the day or week that holds `today`."""
        if self.weekday is None:
            return today
        return today - timedelta(days=today.weekday()) + timedelta(days=self.weekday)

    def window(self, local: datetime) -> tuple[date, bool, bool]:
        """(run day, due: at or after the run time, past: at or after the cutoff) for local time `local`."""
        today, wall = local.date(), local.time()
        if self.weekday is None:
            return today, wall >= self.at, wall >= self.cutoff
        run_day = self.run_day(today)
        naive = local.replace(tzinfo=None)
        start = datetime.combine(run_day, self.at)
        end = datetime.combine(run_day + timedelta(days=self.until_weekday - self.weekday), self.cutoff)
        return run_day, naive >= start, naive >= end


async def _active_owners(pool: AsyncConnectionPool) -> list[UUID]:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "select id from users where role = 'owner' and disabled_at is null order by created_at")).fetchall()
    return [r["id"] for r in rows]


class Scheduler:
    def __init__(self, pool: AsyncConnectionPool, *, now: Callable[[], datetime] | None = None,
                 users: Callable[[], Awaitable[list[UUID]]] | None = None):
        self.pool = pool
        self.now = now or (lambda: datetime.now(UTC))
        self.users = users or (lambda: _active_owners(pool))
        self._intervals: dict[str, _Interval] = {}
        self._daily: dict[str, _Daily] = {}
        self._inflight: set[asyncio.Task] = set()
        self._settled: set[tuple[str, UUID, object]] = set()  # run keys known to be in automation_runs
        self._swept = False  # 'running' rows left by a dead process are marked interrupted on the first check
        self._sweep_lock = asyncio.Lock()  # one first sweep: rerun() and the first tick never both sweep

    def _check_name(self, name: str) -> None:
        if not name or name in self._intervals or name in self._daily:
            raise ValueError(f"scheduler job name {name!r} is empty or already registered")

    def register(self, name: str, every_s: float, fn: Callable[[datetime], Awaitable[None]]) -> None:
        self._check_name(name)
        if every_s <= 0:
            raise ValueError("every_s must be positive")
        self._intervals[name] = _Interval(name, every_s, fn)

    def daily(self, name: str, at: str, cutoff: str, fn: Callable[[UUID], Awaitable[str | None]], *,
              enabled: Callable[[UUID], bool | Awaitable[bool]],
              on_problem: Callable[[UUID, str], Awaitable[None]] | None = None,
              off_reason: Callable[[UUID], Awaitable[str]] | None = None) -> None:
        """`at` and `cutoff` are local HH:MM on the same day; the run window is [at, cutoff). `off_reason(user_id)`
        (optional) says why enabled() is false, for rerun()'s refusal; without it a re-run says the job is paused."""
        self._check_name(name)
        at_t, cut_t = parse_hhmm(at), parse_hhmm(cutoff)
        if cut_t <= at_t:
            raise ValueError("cutoff must be later than the run time on the same day")
        self._daily[name] = _Daily(name, at_t, cut_t, fn, enabled, on_problem, off_reason)

    def weekly(self, name: str, weekday: int, at: str, until_weekday: int, until: str,
               fn: Callable[[UUID], Awaitable[str | None]], *, enabled: Callable[[UUID], bool | Awaitable[bool]],
               on_problem: Callable[[UUID, str], Awaitable[None]] | None = None) -> None:
        """Once per person per local week (Monday 0 ... Sunday 6): due from `weekday at` to `until_weekday until`
        of the same week, e.g. ("weekly_review", 4, "17:00", 6, "12:00") = Friday 17:00 to Sunday 12:00."""
        self._check_name(name)
        at_t, cut_t = parse_hhmm(at), parse_hhmm(until)
        if not (0 <= weekday <= 6 and 0 <= until_weekday <= 6) or (until_weekday, cut_t) <= (weekday, at_t):
            raise ValueError("a weekly cutoff must come later in the same week than the run time")
        self._daily[name] = _Daily(name, at_t, cut_t, fn, enabled, on_problem, weekday=weekday,
                                   until_weekday=until_weekday)

    async def tick(self, now: datetime | None = None) -> None:
        now = now or self.now()
        for job in list(self._intervals.values()):
            if job.last is not None and (now - job.last).total_seconds() < job.every_s:
                continue
            job.last = now
            try:
                await job.fn(now)
            except Exception:
                log.exception("scheduled job %s failed", job.name)
        if self._daily:
            try:
                await self._tick_daily(now)
            except Exception:
                log.exception("daily scheduler check failed")

    async def _tick_daily(self, now: datetime) -> None:
        local = to_local(now)
        await self._sweep_once()
        # a key from a past day (a weekly job's: a past week) can never be due again
        self._settled = {k for k in self._settled
                         if k[0] not in self._daily or k[2] >= self._daily[k[0]].run_day(local.date())}
        due = [(j, *j.window(local)) for j in list(self._daily.values())]
        due = [(j, day, past) for j, day, ok, past in due if ok]
        if not due:
            return
        for user_id in await self.users():
            for job, day, past in due:
                key = (job.name, user_id, day)
                if key in self._settled:
                    continue
                try:
                    ok = job.enabled(user_id)
                    if inspect.isawaitable(ok):
                        ok = await ok
                except Exception:
                    log.exception("daily job %s: enabled() failed; not run", job.name)
                    continue
                if not ok:
                    continue  # paused: no row at all (not 'missed')
                await self._notice_interrupted(job, user_id, day, past_cutoff=past)
                if past:
                    await self._mark_missed(job, user_id, day)
                    continue
                if await self._claim(job, user_id, day):
                    task = asyncio.create_task(self._run(job, user_id, day))
                    self._inflight.add(task)
                    task.add_done_callback(self._inflight.discard)
                self._settled.add(key)

    async def rerun(self, name: str, user_id: UUID, now: datetime | None = None) -> str | None:
        """Today's 'failed' run of daily job `name` once more (Release 3.5 Task 3). None when the run started, else
        why not (the person reads it). Before the cutoff only, while enabled(user_id), once per run key."""
        job = self._daily[name]
        if job.weekday is not None:
            raise ValueError("only a daily job can be run again")
        label = name.replace("_", " ")
        day, _, past = job.window(to_local(now or self.now()))
        if past:
            return f"The {label} can be tried again only before {job.cutoff:%H:%M}."
        try:
            ok = job.enabled(user_id)
            if inspect.isawaitable(ok):
                ok = await ok
        except Exception:
            log.exception("daily job %s: enabled() failed; not run again", name)
            ok = False
        if not ok:
            return await job.off_reason(user_id) if job.off_reason else f"The {label} is paused."
        await self._sweep_once()  # a 'running' row of a dead process must not look like this run's
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                """update automation_runs set status = 'running', manual_reruns = manual_reruns + 1,
                       attempts = attempts + 1, started_at = now(), finished_at = null
                   where automation = %s and user_id = %s and run_date = %s and status = 'failed'
                     and manual_reruns < 1
                   returning automation""", (name, user_id, day))).fetchone()
            if row is None:
                had = await (await conn.execute(
                    "select manual_reruns from automation_runs where automation = %s and user_id = %s "
                    "and run_date = %s", (name, user_id, day))).fetchone()
        if row is None:
            if had and had["manual_reruns"] >= 1:
                return f"The {label} was already tried again today."
            return f"Only a failed {label} from today can be tried again."
        self._settled.add((name, user_id, day))
        log.info("daily job %s for %s run again on %s", name, user_id, day)
        task = asyncio.create_task(self._run(job, user_id, day))
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        return None

    async def _sweep_once(self) -> None:
        """The first sweep, single-flight: a second caller waits for it, then finds it done and never sweeps a row a
        re-run has just set 'running'."""
        if self._swept:
            return
        async with self._sweep_lock:
            if not self._swept:
                await self._sweep_dead_runs()

    async def _sweep_dead_runs(self) -> None:
        """One app process: a 'running' row this instance did not start belongs to a process that died."""
        async with self.pool.connection() as conn:
            await conn.execute(
                "update automation_runs set status = 'interrupted', finished_at = now() "
                "where status = 'running' and automation = any(%s)", (list(self._daily),))
        self._swept = True

    async def _claim(self, job: _Daily, user_id: UUID, day) -> bool:
        """The run key, or one more attempt of a run that was interrupted before it acted."""
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                """insert into automation_runs (automation, user_id, run_date, status) values (%s, %s, %s, 'running')
                   on conflict (automation, user_id, run_date) do update
                       set status = 'running', attempts = automation_runs.attempts + 1, started_at = now(),
                           finished_at = null
                       where automation_runs.status = 'interrupted' and not automation_runs.acted
                         and automation_runs.attempts < %s
                   returning automation""", (job.name, user_id, day, MAX_ATTEMPTS))).fetchone()
        return row is not None

    async def _notice_interrupted(self, job: _Daily, user_id: UUID, day, *, past_cutoff: bool = False) -> None:
        """An interrupted run that is not run again (it had acted, used its attempts, or the cutoff has passed before
        it could be claimed again) is told to its owner once."""
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                """update automation_runs set notified = true
                   where automation = %s and user_id = %s and run_date = %s and status = 'interrupted'
                     and (acted or attempts >= %s or %s) and not notified returning automation""",
                (job.name, user_id, day, MAX_ATTEMPTS, past_cutoff))).fetchone()
        if row:
            await self._problem(job, user_id, "interrupted")

    async def _problem(self, job: _Daily, user_id: UUID, status: str) -> None:
        if job.on_problem is None:
            return
        try:
            await job.on_problem(user_id, status)
        except Exception:
            log.exception("daily job %s: %s notice failed", job.name, status)

    async def _mark_missed(self, job: _Daily, user_id: UUID, day) -> None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                """insert into automation_runs (automation, user_id, run_date, status, finished_at)
                   values (%s, %s, %s, 'missed', now()) on conflict do nothing returning automation""",
                (job.name, user_id, day))).fetchone()
        if row:
            log.warning("daily job %s for %s missed on %s (not run before the cutoff)", job.name, user_id, day)
            await self._problem(job, user_id, "missed")
        self._settled.add((job.name, user_id, day))

    async def _finish(self, job: _Daily, user_id: UUID, day, status: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "update automation_runs set status = %s, finished_at = now() "
                "where automation = %s and user_id = %s and run_date = %s", (status, job.name, user_id, day))

    async def _run(self, job: _Daily, user_id: UUID, day) -> None:
        try:
            result = await job.fn(user_id)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(self._finish(job, user_id, day, "interrupted"))
            finally:
                raise
        except Exception:
            log.exception("daily job %s for %s failed", job.name, user_id)
            status = "failed"
            await self._problem(job, user_id, "failed")
        else:  # "failed": the run said its own notice and did not do its job (Release 3.4 Task 14)
            status = result if result in ("skipped", "failed") else "ok"
        try:
            await self._finish(job, user_id, day, status)
        except Exception:
            log.exception("daily job %s: could not record its outcome", job.name)

    async def drain(self) -> None:
        """Wait for every daily run started so far (tests; a clean shutdown)."""
        while self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)

    async def loop(self, tick_s: float = TICK_S) -> None:
        try:
            while True:
                try:
                    await self.tick()
                except Exception:
                    log.exception("scheduler tick failed")
                await asyncio.sleep(tick_s)
        finally:
            for task in list(self._inflight):
                task.cancel()
            if self._inflight:
                await asyncio.gather(*list(self._inflight), return_exceptions=True)


async def mark_acted(conn, name: str, user_id: UUID, day) -> None:
    """A daily run has acted (made its orchestrator turn, sent something): if it is interrupted now it is not run again."""
    await conn.execute("update automation_runs set acted = true where automation = %s and user_id = %s and run_date = %s",
                       (name, user_id, day))
