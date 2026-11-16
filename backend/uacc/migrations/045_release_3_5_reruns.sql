-- Release 3.5 Task 3: a failed morning plan can be tried again once, the same local day, before its 12:00 cutoff
-- (Settings -> Automations, POST /api/v2/automations/rerun; scheduler.Scheduler.rerun). manual_reruns counts those
-- re-runs of the day's run (0 or 1); the run's notices carry it in their dedupe keys, so a re-run that fails again
-- notifies again. The table-level grants of 025 cover the new column.
alter table automation_runs add column if not exists manual_reruns int not null default 0;
