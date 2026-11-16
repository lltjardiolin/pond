-- Release 3.3 Task 10 (spec 17.0a): the continuity test of a `webhook` agent (Test connection: 5 round trips, each a
-- fixed `connection_test` request whose reply must carry its round number within 10 minutes). One test runs per
-- integration at a time. 5 passes in a row set integrations.continuity_passed_at and the contract hash (040);
-- send_verified stays a config change by the operator.
create table webhook_tests (
    id              uuid primary key default gen_random_uuid(),
    integration_id  text not null references integrations(id),
    user_id         uuid not null references users(id),
    device_id       uuid not null references devices(id),
    state           text not null default 'running' check (state in ('running', 'passed', 'failed')),
    round           integer not null default 1 check (round between 1 and 5),
    passes          integer not null default 0 check (passes between 0 and 5),
    task_id         uuid references tasks(id),
    round_sent_at   timestamptz not null default now(),
    contract_sha256 text not null,  -- registry.webhook_config_hash at the start: a pass needs the same block
    failure         text,
    started_at      timestamptz not null default now(),
    finished_at     timestamptz
);
create unique index webhook_tests_one_running on webhook_tests (integration_id) where state = 'running';
create index webhook_tests_task on webhook_tests (task_id);

alter table integrations add column continuity_passed_at timestamptz;

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on webhook_tests to uacc_app;
    end if;
end $$;
