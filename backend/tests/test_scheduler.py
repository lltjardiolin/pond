"""Release 3 Task 1: the in-process scheduler. Interval jobs, daily local-time jobs with the missed-run rule (run on
recovery only before the cutoff), a persisted run key per automation per person per local date (restarts never
double-run), the enabled() callback, and a crashing job that is logged without stopping the loop. A fake clock
drives every test."""
import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest

from uacc import scheduler
from uacc.timeutil import LOCAL_TZ


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def _local(d, h, mi, mo=11):
    return datetime(2026, mo, d, h, mi, tzinfo=LOCAL_TZ)


async def _exec(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else None


@pytest.fixture
async def uid(app):
    return (await _exec(app, "insert into users (display_name) values ('Sched owner') returning id"))[0]["id"]


def _sched(app, clock, uid):
    async def users():
        return [uid]
    return scheduler.Scheduler(app.state.pool, now=clock, users=users)


async def _runs(app, uid):
    return await _exec(app, "select automation, run_date, status, finished_at from automation_runs where user_id = %s "
                            "order by run_date", uid)


async def test_interval_job_runs_every_n_seconds(app, uid):
    clock = Clock(_local(10, 9, 0))
    s = _sched(app, clock, uid)
    seen = []

    async def job(now):
        seen.append(now)
    s.register("flush", 120, job)
    await s.tick()
    clock.t += timedelta(seconds=60)
    await s.tick()
    clock.t += timedelta(seconds=61)
    await s.tick()
    assert seen == [_local(10, 9, 0), _local(10, 9, 2) + timedelta(seconds=1)]


async def test_daily_runs_once_at_time_and_survives_restarts(app, uid):
    clock = Clock(_local(10, 6, 59))
    calls = []

    async def plan(user_id):
        calls.append((user_id, clock.t))
    s = _sched(app, clock, uid)
    s.daily("morning_plan", "07:00", "12:00", plan, enabled=lambda u: True)
    await s.tick(); await s.drain()
    assert calls == []
    clock.t = _local(10, 7, 0)
    await s.tick(); await s.drain()
    assert calls == [(uid, _local(10, 7, 0))]
    clock.t = _local(10, 7, 5)
    await s.tick(); await s.drain()
    # Review focus 2 shape: a restart at 07:05 and again at 07:10 runs nothing more (the run key is in the database)
    for t in (_local(10, 7, 5), _local(10, 7, 10)):
        clock.t = t
        fresh = _sched(app, clock, uid)
        fresh.daily("morning_plan", "07:00", "12:00", plan, enabled=lambda u: True)
        await fresh.tick(); await fresh.drain()
    assert len(calls) == 1
    runs = await _runs(app, uid)
    assert [(r["automation"], r["run_date"].isoformat(), r["status"]) for r in runs] == \
        [("morning_plan", "2026-11-10", "ok")]
    assert runs[0]["finished_at"] is not None
    clock.t = _local(11, 7, 1)  # next local day runs again
    await s.tick(); await s.drain()
    assert len(calls) == 2


async def test_missed_run_rule(app, uid):
    """Down since 06:00. Recovery at 11:59 runs the 07:00 job; recovery at 13:00 skips it, and 18:00 still runs."""
    calls = []

    async def job(user_id):
        calls.append(clock.t)
    clock = Clock(_local(10, 13, 0))
    s = _sched(app, clock, uid)
    s.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: True)
    s.daily("evening_report", "18:00", "23:00", job, enabled=lambda u: True)
    await s.tick(); await s.drain()
    assert calls == []
    status = {(r["automation"], r["run_date"].isoformat()): r["status"] for r in await _runs(app, uid)}
    assert status == {("morning_plan", "2026-11-10"): "missed"}
    clock.t = _local(10, 18, 0)
    await s.tick(); await s.drain()
    assert calls == [_local(10, 18, 0)]
    clock.t = _local(10, 23, 30)  # after the 18:00 cutoff nothing new happens
    await s.tick(); await s.drain()
    assert len(calls) == 1
    # recovery before the cutoff runs it once
    clock.t = _local(11, 11, 59)
    s2 = _sched(app, clock, uid)
    s2.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: True)
    await s2.tick(); await s2.drain()
    assert calls[-1] == _local(11, 11, 59) and len(calls) == 2


async def test_daily_window_edges(app, uid):
    calls = []

    async def job(user_id):
        calls.append(clock.t)
    clock = Clock(_local(10, 12, 0))  # exactly the cutoff: too late
    s = _sched(app, clock, uid)
    s.daily("edge", "07:00", "12:00", job, enabled=lambda u: True)
    await s.tick(); await s.drain()
    assert calls == []


async def test_daily_disabled_person_is_skipped(app, uid):
    calls = []

    async def job(user_id):
        calls.append(user_id)
    clock = Clock(_local(10, 7, 0))
    paused = {uid}
    s = _sched(app, clock, uid)
    s.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: u not in paused)
    await s.tick(); await s.drain()
    assert calls == [] and await _runs(app, uid) == []
    clock.t = _local(10, 13, 0)  # after the cutoff a paused person is not recorded as 'missed'
    await s.tick(); await s.drain()
    assert await _runs(app, uid) == []


async def test_async_enabled_callback(app, uid):
    calls = []

    async def job(user_id):
        calls.append(user_id)

    async def enabled(user_id):
        return True
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    s.daily("morning_plan", "07:00", "12:00", job, enabled=enabled)
    await s.tick(); await s.drain()
    assert calls == [uid]


async def test_daily_crash_is_logged_recorded_and_not_retried(app, uid, caplog):
    calls = []

    async def boom(user_id):
        calls.append(user_id)
        raise RuntimeError("model down")
    clock = Clock(_local(10, 18, 0))
    s = _sched(app, clock, uid)
    s.daily("evening_report", "18:00", "23:00", boom, enabled=lambda u: True)
    with caplog.at_level(logging.ERROR, logger="uacc.scheduler"):
        await s.tick(); await s.drain()
    assert "evening_report" in caplog.text
    assert [r["status"] for r in await _runs(app, uid)] == ["failed"]
    clock.t = _local(10, 18, 5)
    await s.tick(); await s.drain()
    assert len(calls) == 1  # never twice a day, even after a failure


async def test_interval_crash_does_not_stop_other_jobs_or_the_loop(app, uid, caplog):
    clock = Clock(_local(10, 9, 0))
    s = _sched(app, clock, uid)
    ran = []

    async def bad(now):
        raise ValueError("nope")

    async def good(now):
        ran.append(now)
    s.register("bad", 1, bad)
    s.register("good", 1, good)
    with caplog.at_level(logging.ERROR, logger="uacc.scheduler"):
        task = asyncio.create_task(s.loop(tick_s=0.01))
        for _ in range(100):
            await asyncio.sleep(0.01)
            clock.t += timedelta(seconds=2)
            if len(ran) >= 3:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(ran) >= 3 and "bad" in caplog.text


async def test_two_jobs_cannot_share_a_name(app, uid):
    s = _sched(app, Clock(_local(10, 9, 0)), uid)
    s.register("x", 10, lambda now: None)
    with pytest.raises(ValueError):
        s.daily("x", "07:00", "12:00", lambda u: None, enabled=lambda u: True)
    with pytest.raises(ValueError):
        s.daily("y", "12:00", "07:00", lambda u: None, enabled=lambda u: True)  # cutoff must come after the time


async def test_default_users_are_active_owners(app):
    owner = (await _exec(app, "insert into users (display_name) values ('Active') returning id"))[0]["id"]
    reader = (await _exec(app, "insert into users (display_name, role) values ('Reader', 'read_only') "
                               "returning id"))[0]["id"]
    gone = (await _exec(app, "insert into users (display_name, disabled_at) values ('Gone', now()) "
                             "returning id"))[0]["id"]
    ids = set(await scheduler.Scheduler(app.state.pool).users())
    assert owner in ids and reader not in ids and gone not in ids


async def test_utc_clock_uses_the_local_date(app, uid):
    """23:30 UTC on Nov 10 is 07:30 local on Nov 11: the run key is the local date."""
    calls = []

    async def job(user_id):
        calls.append(user_id)
    clock = Clock(datetime(2026, 11, 10, 23, 30, tzinfo=UTC))
    s = _sched(app, clock, uid)
    s.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: True)
    clock.t = datetime(2026, 11, 10, 22, 59, tzinfo=UTC)  # 06:59 local: not yet
    await s.tick(); await s.drain()
    assert calls == []
    clock.t = datetime(2026, 11, 10, 23, 30, tzinfo=UTC)
    await s.tick(); await s.drain()
    assert calls == [uid]
    assert [r["run_date"].isoformat() for r in await _runs(app, uid)] == ["2026-11-11"]


async def test_settled_keys_from_past_days_are_pruned(app, uid):
    async def job(user_id):
        pass
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    s.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: True)
    await s.tick(); await s.drain()
    clock.t = _local(11, 7, 0)
    await s.tick(); await s.drain()
    assert {k[2].isoformat() for k in s._settled} == {"2026-11-11"}
