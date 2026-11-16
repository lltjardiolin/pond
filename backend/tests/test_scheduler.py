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
    return (await _exec(app, "insert into users (display_name, role) values ('Sched owner', 'owner') returning id"))[0]["id"]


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
    owner = (await _exec(app, "insert into users (display_name, role) values ('Active', 'owner') returning id"))[0]["id"]
    reader = (await _exec(app, "insert into users (display_name, role) values ('Reader', 'member') "
                               "returning id"))[0]["id"]
    gone = (await _exec(app, "insert into users (display_name, disabled_at, role) values ('Gone', now(), 'owner') "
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


# --- Release 3.3 Task 6: weekly jobs (the Friday 17:00 weekly review, cutoff Sunday 12:00) ---------------------------

def _weekly(s, job, **kw):
    s.weekly("weekly_review", 4, "17:00", 6, "12:00", job, enabled=kw.pop("enabled", lambda u: True), **kw)


async def test_weekly_due_friday_1700_not_1659(app, uid):
    calls = []

    async def job(user_id):
        calls.append(clock.t)
    clock = Clock(_local(13, 16, 59))  # Friday 13 Nov 2026
    s = _sched(app, clock, uid)
    _weekly(s, job)
    for t in (_local(9, 18, 0), _local(12, 23, 59), _local(13, 16, 59)):  # Mon, Thu, Fri before 17:00
        clock.t = t
        await s.tick(); await s.drain()
    assert calls == [] and await _runs(app, uid) == []
    clock.t = _local(13, 17, 0)
    await s.tick(); await s.drain()
    assert calls == [_local(13, 17, 0)]
    runs = await _runs(app, uid)
    assert [(r["automation"], r["run_date"].isoformat(), r["status"]) for r in runs] == \
        [("weekly_review", "2026-11-13", "ok")]


async def test_weekly_recovered_saturday_runs_once_never_twice_a_week(app, uid):
    calls = []

    async def job(user_id):
        calls.append(clock.t)
    clock = Clock(_local(14, 9, 0))  # down from Friday 16:00, back Saturday 09:00
    s = _sched(app, clock, uid)
    _weekly(s, job)
    await s.tick(); await s.drain()
    assert calls == [_local(14, 9, 0)]
    for t in (_local(14, 9, 5), _local(15, 11, 0), _local(15, 13, 0)):  # a restart each time
        clock.t = t
        fresh = _sched(app, clock, uid)
        _weekly(fresh, job)
        await fresh.tick(); await fresh.drain()
    assert len(calls) == 1
    assert [(r["run_date"].isoformat(), r["status"]) for r in await _runs(app, uid)] == [("2026-11-13", "ok")]
    clock.t = _local(20, 17, 0)  # next Friday runs again
    await s.tick(); await s.drain()
    assert len(calls) == 2


async def test_weekly_missed_after_sunday_noon_one_notice(app, uid):
    calls, notices = [], []

    async def job(user_id):
        calls.append(clock.t)

    async def problem(user_id, status):
        notices.append(status)
    clock = Clock(_local(15, 12, 0))  # Sunday 12:00: the cutoff, too late
    s = _sched(app, clock, uid)
    _weekly(s, job, on_problem=problem)
    await s.tick(); await s.drain()
    for t in (_local(15, 12, 30), _local(15, 23, 0)):
        clock.t = t
        fresh = _sched(app, clock, uid)
        _weekly(fresh, job, on_problem=problem)
        await fresh.tick(); await fresh.drain()
    assert calls == [] and notices == ["missed"]
    assert [(r["run_date"].isoformat(), r["status"]) for r in await _runs(app, uid)] == [("2026-11-13", "missed")]
    clock.t = _local(16, 7, 0)  # Monday: next week's run is not due yet, and last week stays missed
    await s.tick(); await s.drain()
    assert calls == [] and len(await _runs(app, uid)) == 1


async def test_weekly_paused_no_row(app, uid):
    calls = []

    async def job(user_id):
        calls.append(user_id)
    clock = Clock(_local(13, 17, 0))
    s = _sched(app, clock, uid)
    _weekly(s, job, enabled=lambda u: False)
    await s.tick(); await s.drain()
    clock.t = _local(15, 13, 0)
    await s.tick(); await s.drain()
    assert calls == [] and await _runs(app, uid) == []


async def test_weekly_interrupted_before_acting_runs_again_once(app, uid):
    calls = []
    gate = asyncio.Event()

    async def job(user_id):
        calls.append(clock.t)
        if len(calls) == 1:
            await gate.wait()
    clock = Clock(_local(13, 17, 0))
    s = _sched(app, clock, uid)
    _weekly(s, job)
    await s.tick()
    await asyncio.sleep(0)
    for task in list(s._inflight):
        task.cancel()
    await s.drain()
    assert [r["status"] for r in await _runs(app, uid)] == ["interrupted"]
    clock.t = _local(13, 17, 30)
    fresh = _sched(app, clock, uid)
    _weekly(fresh, job)
    await fresh.tick(); await fresh.drain()
    assert len(calls) == 2 and [r["status"] for r in await _runs(app, uid)] == ["ok"]


async def test_weekly_bad_window_refused(app, uid):
    s = _sched(app, Clock(_local(10, 9, 0)), uid)
    for args in ((4, "17:00", 4, "16:00"), (6, "12:00", 4, "17:00"), (7, "17:00", 8, "12:00")):
        with pytest.raises(ValueError):
            s.weekly("w", args[0], args[1], args[2], args[3], lambda u: None, enabled=lambda u: True)
    _weekly(s, lambda u: None)
    with pytest.raises(ValueError):
        _weekly(s, lambda u: None)  # one name once


# --- Release 3.5 Task 3: try a failed morning plan again, once -----------------------------------------------------

async def _failed_morning(app, uid, s, clock, job):
    """A morning run of today that failed (its fn returned "failed")."""
    s.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: True)
    await s.tick(); await s.drain()
    (row,) = await _exec(app, "select status, manual_reruns, attempts from automation_runs where user_id = %s", uid)
    assert (row["status"], row["manual_reruns"]) == ("failed", 0)


async def test_rerun_runs_a_failed_morning_plan_once(app, uid):
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    results = ["failed", "ok"]
    calls = []

    async def job(user_id):
        calls.append(clock.t)
        return results.pop(0)
    await _failed_morning(app, uid, s, clock, job)
    clock.t = _local(10, 9, 0)
    assert await s.rerun("morning_plan", uid) is None
    await s.drain()
    assert calls == [_local(10, 7, 0), _local(10, 9, 0)]
    (row,) = await _exec(app, "select status, manual_reruns, attempts, finished_at from automation_runs "
                              "where user_id = %s", uid)
    assert (row["status"], row["manual_reruns"], row["attempts"]) == ("ok", 1, 2) and row["finished_at"]
    assert await s.rerun("morning_plan", uid) == "The morning plan was already tried again today."
    await s.tick(); await s.drain()
    assert len(calls) == 2


async def test_rerun_twice_starts_one_run(app, uid):
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    calls = []

    async def job(user_id):
        calls.append(clock.t)
        return "failed" if len(calls) == 1 else "ok"
    await _failed_morning(app, uid, s, clock, job)
    clock.t = _local(10, 9, 0)
    got = await asyncio.gather(s.rerun("morning_plan", uid), s.rerun("morning_plan", uid))
    await s.drain()
    assert got.count(None) == 1 and "The morning plan was already tried again today." in got
    assert len(calls) == 2  # the scheduled run and one re-run


async def test_rerun_refusals(app, uid):
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    paused = {"on": False}

    async def job(user_id):
        return "ok"
    s.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: not paused["on"])
    clock.t = _local(10, 9, 0)
    assert await s.rerun("morning_plan", uid) == "Only a failed morning plan from today can be tried again."  # no row
    await s.tick(); await s.drain()
    assert await s.rerun("morning_plan", uid) == "Only a failed morning plan from today can be tried again."  # ok
    await _exec(app, "update automation_runs set status = 'failed' where user_id = %s", uid)
    clock.t = _local(10, 12, 0)
    assert await s.rerun("morning_plan", uid) == "The morning plan can be tried again only before 12:00."
    clock.t = _local(10, 11, 59)
    paused["on"] = True
    assert await s.rerun("morning_plan", uid) == "The morning plan is paused."
    paused["on"] = False
    # yesterday's failed run is not today's
    clock.t = _local(11, 6, 30)
    assert await s.rerun("morning_plan", uid) == "Only a failed morning plan from today can be tried again."
    (row,) = await _exec(app, "select status, manual_reruns from automation_runs where user_id = %s", uid)
    assert (row["status"], row["manual_reruns"]) == ("failed", 0)


async def test_rerun_off_reason_is_the_jobs_own(app, uid):
    clock = Clock(_local(10, 9, 0))
    s = _sched(app, clock, uid)

    async def job(user_id):
        return "ok"

    async def why(user_id):
        return "Automations are off on this server."
    s.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: False, off_reason=why)
    assert await s.rerun("morning_plan", uid) == "Automations are off on this server."


async def test_rerun_started_before_cutoff_finishes_after(app, uid):
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    gate = asyncio.Event()
    calls = []

    async def job(user_id):
        calls.append(clock.t)
        if len(calls) == 1:
            return "failed"
        await gate.wait()  # the re-run is still running past 12:00
        return "ok"
    await _failed_morning(app, uid, s, clock, job)
    clock.t = _local(10, 11, 58)
    assert await s.rerun("morning_plan", uid) is None
    await asyncio.sleep(0)
    for t in (_local(10, 11, 59), _local(10, 12, 0), _local(10, 12, 30)):  # ticks while it is in flight
        clock.t = t
        await s.tick()
    (row,) = await _exec(app, "select status from automation_runs where user_id = %s", uid)
    assert row["status"] == "running"
    gate.set()
    await s.drain()
    (row,) = await _exec(app, "select status, finished_at from automation_runs where user_id = %s", uid)
    assert row["status"] == "ok" and row["finished_at"]
    await s.tick(); await s.drain()
    assert len(calls) == 2


async def test_rerun_in_a_fresh_process_sweeps_first(app, uid):
    """A fresh scheduler that is asked to re-run before its first tick marks a dead process's 'running' rows
    interrupted first, and never its own run."""
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    results = ["failed", "ok"]

    async def job(user_id):
        return results.pop(0)
    await _failed_morning(app, uid, s, clock, job)
    clock.t = _local(10, 9, 0)
    fresh = _sched(app, clock, uid)
    fresh.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: True)
    assert await fresh.rerun("morning_plan", uid) is None
    await fresh.tick()  # the first tick does not sweep the re-run's 'running' row
    await fresh.drain()
    (row,) = await _exec(app, "select status from automation_runs where user_id = %s", uid)
    assert row["status"] == "ok"


async def test_rerun_and_first_tick_sweep_once(app, uid):
    """Final review Minor 2: right after a restart, rerun() and the first tick start the sweep together. One sweep
    runs; the tick never marks the re-run's live row 'interrupted', and the re-run ends 'ok'."""
    clock = Clock(_local(10, 7, 0))
    s = _sched(app, clock, uid)
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def job(user_id):
        calls.append(clock.t)
        if len(calls) == 1:
            return "failed"
        started.set()
        await finish.wait()
        return "ok"
    await _failed_morning(app, uid, s, clock, job)
    clock.t = _local(10, 9, 0)
    fresh = _sched(app, clock, uid)
    fresh.daily("morning_plan", "07:00", "12:00", job, enabled=lambda u: True)
    real, sweeps = fresh._sweep_dead_runs, []

    async def sweep():
        sweeps.append(len(sweeps))
        if len(sweeps) > 1:  # a second sweep would land only after the re-run has set its row 'running'
            await started.wait()
        await real()
    fresh._sweep_dead_runs = sweep
    got = await asyncio.wait_for(asyncio.gather(fresh.rerun("morning_plan", uid), fresh.tick(), started.wait()), 5)
    assert got[0] is None and sweeps == [0]
    (row,) = await _exec(app, "select status from automation_runs where user_id = %s", uid)
    assert row["status"] == "running"
    finish.set()
    await fresh.drain()
    (row,) = await _exec(app, "select status, notified from automation_runs where user_id = %s", uid)
    assert (row["status"], row["notified"]) == ("ok", False)
    assert len(calls) == 2


async def test_rerun_of_a_weekly_job_is_refused(app, uid):
    s = _sched(app, Clock(_local(13, 18, 0)), uid)

    async def job(user_id):
        return "ok"
    s.weekly("weekly_review", 4, "17:00", 6, "12:00", job, enabled=lambda u: True)
    with pytest.raises(ValueError):
        await s.rerun("weekly_review", uid)
