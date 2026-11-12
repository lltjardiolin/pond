-- Release 2 Task 3: the MCP server's own state.
--
-- connector_jobs: one ask tool question from a connection, run as a background the orchestrator turn. The tool returns its thread
-- id at once; the answer is read later with fetch("L:<thread id>"). A job queues behind a question already running for
-- the same person instead of failing. Jobs left queued or running by a restart are marked failed at start-up.
create table connector_jobs (
    id             uuid primary key default gen_random_uuid(),
    connection_id  uuid not null references connections(id),
    user_id        uuid not null references users(id),
    thread_id      uuid not null references orchestrator_threads(id),
    turn_id        uuid references orchestrator_turns(id),
    status         text not null default 'queued' check (status in ('queued', 'running', 'answered', 'failed')),
    error          text,
    created_at     timestamptz not null default now(),
    updated_at     timestamptz not null default now()
);
create index connector_jobs_thread on connector_jobs (thread_id, created_at desc);
create index connector_jobs_open on connector_jobs (connection_id) where status in ('queued', 'running');

-- Each connection's own conversation (filed in #general) for tool calls made outside ask tool, and the device that
-- approved the connection: it authorises the connector's fixed requests to agents (message_commands.device_id) the way
-- a signed-in device does for the app. Copied from the approved request by a trigger (requests are pruned later).
alter table connections add column thread_id uuid references orchestrator_threads(id);
alter table connections add column device_id uuid references devices(id);
create index connections_device on connections (device_id) where revoked_at is null;
-- 'device': the device that approved the connection was removed (auth.revoke_device), so the grant goes with it.
alter table connections drop constraint connections_revoked_reason_check;
alter table connections add constraint connections_revoked_reason_check
    check (revoked_reason in ('user', 'oauth', 'refresh_reuse', 'code_reuse', 'device'));

create function connector_request_device() returns trigger language plpgsql as $$
begin
    if new.connection_id is not null and old.connection_id is distinct from new.connection_id then
        update connections set device_id = new.decided_device_id where id = new.connection_id and device_id is null;
    end if;
    return new;
end $$;
create trigger connector_requests_device after update of connection_id on connector_requests
    for each row execute function connector_request_device();

update connections c set device_id = r.decided_device_id
    from connector_requests r where r.connection_id = c.id and c.device_id is null;

-- A connection whose app is neither Claude nor ChatGPT (an allowlisted redirect on another host) saves as 'other'.
alter table documents drop constraint documents_source_check;
alter table documents add constraint documents_source_check
    check (source in ('app', 'loki', 'claude', 'chatgpt', 'other'));
alter table document_versions drop constraint document_versions_source_check;
alter table document_versions add constraint document_versions_source_check
    check (source in ('app', 'loki', 'claude', 'chatgpt', 'other'));

-- The per-connection caps count the connection's audited calls.
create index audit_log_connector_calls on audit_log (target, at) where action = 'connector.call';

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on connector_jobs to uacc_app;
    end if;
end $$;
