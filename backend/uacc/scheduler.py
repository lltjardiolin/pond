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
anything else is 'ok'.

Every job is wrapped: an exception is logged and recorded, and the loop goes on. Daily runs (the orchestrator turns that may
take minutes) run as their own tasks so they never hold up the interval jobs. `now` is injectable for tests.
"""
import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time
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
              on_problem: Callable[[UUID, str], Awaitable[None]] | None = None) -> None:
        """`at` and `cutoff` are local HH:MM on the same day; the run window is [at, cutoff)."""
        self._check_name(name)
        at_t, cut_t = parse_hhmm(at), parse_hhmm(cutoff)
        if cut_t <= at_t:
            raise ValueError("cutoff must be later than the run time on the same day")
        self._daily[name] = _Daily(name, at_t, cut_t, fn, enabled, on_problem)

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
        today, wall = local.date(), local.time()
        if not self._swept:
            await self._sweep_dead_runs()
        self._settled = {k for k in self._settled if k[2] >= today}  # past days can never be due again
        due = [j for j in list(self._daily.values()) if wall >= j.at]
        if not due:
            return
        for user_id in await self.users():
            for job in due:
                key = (job.name, user_id, today)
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
                await self._notice_interrupted(job, user_id, today, past_cutoff=wall >= job.cutoff)
                if wall >= job.cutoff:
                    await self._mark_missed(job, user_id, today)
                    continue
                if await self._claim(job, user_id, today):
                    task = asyncio.create_task(self._run(job, user_id, today))
                    self._inflight.add(task)
                    task.add_done_callback(self._inflight.discard)
                self._settled.add(key)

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
        else:
            status = "skipped" if result == "skipped" else "ok"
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
