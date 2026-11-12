-- Release 3 Task 5: playbooks (their own versioned store, not Documents), the 07:00 morning plan and 18:00 evening
-- report (spec 14.6, 14.8), and the Automations pause flag.

-- One row per proposed version. Only an approved in-app `playbook` card makes a row 'active' (and the previous active
-- one 'superseded'); the version number is given at approval, so active versions count 1, 2, 3 in approval order.
-- agent_key = '<integration_id>:<profile_key>' of a main agent.
create table playbooks (
    id           uuid primary key default gen_random_uuid(),
    user_id      uuid not null references users(id),
    agent_key    text not null check (char_length(agent_key) between 3 and 200),
    version      int check (version is null or version >= 1),
    text         text not null check (char_length(text) between 1 and 4000),
    status       text not null default 'proposed' check (status in ('proposed', 'active', 'superseded')),
    proposal_id  uuid unique references proposals(id),
    approved_at  timestamptz,
    created_at   timestamptz not null default now(),
    constraint playbooks_version_when_approved check (status = 'proposed' or (version is not null and approved_at is not null)),
    unique (user_id, agent_key, version)
);
create unique index playbooks_one_active on playbooks (user_id, agent_key) where status = 'active';
create index playbooks_agent on playbooks (user_id, agent_key, created_at desc);

-- Settings -> Automations: a row only once someone paused or resumed one; missing = not paused.
create table automations (
    user_id     uuid not null references users(id),
    name        text not null check (name in ('morning_plan', 'evening_report')),
    paused      boolean not null default false,
    updated_at  timestamptz not null default now(),
    primary key (user_id, name)
);

-- The "Daily <date>" the orchestrator conversation both runs of a local day write into.
create table daily_threads (
    user_id    uuid not null references users(id),
    run_date   date not null,
    thread_id  uuid not null references orchestrator_threads(id),
    primary key (user_id, run_date)
);

-- A morning plan task: one combined message per agent; per-item status kept here for the 18:00 report.
-- items = [{"n": 1, "text": "...", "status": "open" | "done" | "in_progress" | "blocked"}]
alter table tasks add column items jsonb check (items is null or jsonb_typeof(items) = 'array');
alter table tasks add column plan_date date;
create index tasks_plan on tasks (owner_user_id, plan_date) where items is not null;

-- Interrupted runs (deferred M2 of Task 1): a run that never acted (no orchestrator turn, nothing sent) may be claimed once
-- more the same day; one that had acted gets a single failure notice instead. 'skipped' = ran and chose not to act
-- (no device, no model, spend cap, nothing to report on).
alter table automation_runs add column acted boolean not null default false;
alter table automation_runs add column attempts int not null default 1;
alter table automation_runs add column notified boolean not null default false;
alter table automation_runs drop constraint automation_runs_status_check;
alter table automation_runs add constraint automation_runs_status_check
    check (status in ('running', 'ok', 'failed', 'missed', 'interrupted', 'skipped'));

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on playbooks, automations, daily_threads to uacc_app;
    end if;
end $$;
