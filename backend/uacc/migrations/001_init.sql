-- UACC baseline schema (PRD v2 section 15). Scope keys are NOT NULL text so uniqueness never hinges on SQL NULLs.

create extension if not exists pgcrypto;

-- Identity -----------------------------------------------------------------------------------

create table users (
    id            uuid primary key default gen_random_uuid(),
    display_name  text not null,
    role          text not null default 'owner' check (role in ('owner', 'read_only')),
    created_at    timestamptz not null default now(),
    disabled_at   timestamptz
);

create table devices (
    id             uuid primary key default gen_random_uuid(),
    user_id        uuid not null references users(id),
    label          text not null,
    credential_id  bytea not null unique,
    public_key     bytea not null,
    sign_count     bigint not null default 0,
    transports     text[] not null default '{}',
    created_at     timestamptz not null default now(),
    last_used_at   timestamptz,
    revoked_at     timestamptz
);

-- Session cookies are random tokens; only their SHA-256 is stored.
create table web_sessions (
    token_hash   bytea primary key,
    user_id      uuid not null references users(id),
    device_id    uuid not null references devices(id),
    created_at   timestamptz not null default now(),
    expires_at   timestamptz not null,
    revoked_at   timestamptz,
    user_agent   text
);

create table webauthn_challenges (
    id          uuid primary key default gen_random_uuid(),
    purpose     text not null check (purpose in ('register', 'login')),
    challenge   bytea not null,
    user_id     uuid references users(id),
    created_at  timestamptz not null default now(),
    expires_at  timestamptz not null,
    used_at     timestamptz
);

create table bootstrap_tokens (
    token_hash  bytea primary key,
    created_at  timestamptz not null default now(),
    expires_at  timestamptz not null,
    used_at     timestamptz
);

-- Integrations -------------------------------------------------------------------------------

create table integrations (
    id                  text primary key,
    runtime_kind        text not null,
    display_name        text not null,
    host                text not null,
    operator            text not null,
    base_url            text not null,
    pinned_version      text not null,
    connector_version   text not null,
    observed_version    text,
    connectivity        text not null default 'unknown'
                        check (connectivity in ('unknown', 'online', 'degraded', 'offline', 'auth_error')),
    contract_state      text not null default 'unknown'
                        check (contract_state in ('unknown', 'ok', 'contract_mismatch')),
    last_success_at     timestamptz,
    last_attempt_at     timestamptz,
    last_error_class    text,
    created_at          timestamptz not null default now()
);

create table profiles (
    integration_id         text not null references integrations(id),
    profile_key            text not null,
    display_name           text not null,
    role_summary           text,
    secret_ref             text,
    connectivity           text not null default 'unknown'
                           check (connectivity in ('unknown', 'online', 'degraded', 'offline', 'auth_error')),
    capabilities           jsonb,
    capabilities_checked_at timestamptz,
    primary key (integration_id, profile_key)
);

-- Sessions are a projection of native sessions; native history is never copied wholesale.
create table sessions (
    id                       uuid primary key default gen_random_uuid(),
    integration_id           text not null,
    profile_key              text not null,
    native_session_id        text not null,
    source                   text,
    title                    text,
    parent_native_session_id text,
    message_count            integer,
    started_at               timestamptz,
    last_active_at           timestamptz,
    ended_at                 timestamptz,
    resume_verified          boolean not null default false,
    stale                    boolean not null default false,
    synced_at                timestamptz not null default now(),
    foreign key (integration_id, profile_key) references profiles(integration_id, profile_key),
    unique (integration_id, profile_key, native_session_id)
);
create index sessions_recent on sessions (integration_id, profile_key, last_active_at desc);

-- Writes and durable work (used from milestone 2) ----------------------------------------------

create table message_commands (
    id                 uuid primary key default gen_random_uuid(),
    client_command_id  uuid not null,
    actor_user_id      uuid not null references users(id),
    device_id          uuid not null references devices(id),
    session_id         uuid not null references sessions(id),
    content_digest     bytea not null,
    state              text not null default 'prepared'
                       check (state in ('prepared', 'sent', 'acknowledged', 'uncertain', 'failed')),
    native_run_id      text,
    native_message_id  text,
    reconciliation     text,
    created_at         timestamptz not null default now(),
    updated_at         timestamptz not null default now(),
    unique (actor_user_id, client_command_id)
);

create table tasks (
    id                   uuid primary key default gen_random_uuid(),
    owner_user_id        uuid not null references users(id),
    integration_id       text not null,
    profile_key          text not null,
    session_id           uuid references sessions(id),
    goal                 text not null,
    acceptance           jsonb not null default '[]',
    execution_state      text not null default 'created'
                         check (execution_state in ('created', 'queued', 'dispatching', 'running',
                                'awaiting_approval', 'blocked', 'completed_reported', 'failed', 'cancelled')),
    verification_status  text not null default 'not_requested'
                         check (verification_status in ('not_requested', 'pending_evidence', 'review_required',
                                'verified', 'rejected', 'not_applicable')),
    created_at           timestamptz not null default now(),
    updated_at           timestamptz not null default now(),
    foreign key (integration_id, profile_key) references profiles(integration_id, profile_key)
);

create table run_attempts (
    id                uuid primary key default gen_random_uuid(),
    task_id           uuid references tasks(id),
    message_command_id uuid references message_commands(id),
    attempt_no        integer not null default 1,
    idempotency_key   text not null unique,
    native_run_id     text,
    native_state      text,
    created_at        timestamptz not null default now(),
    updated_at        timestamptz not null default now()
);

create table native_events (
    ingest_sequence   bigserial primary key,
    dedupe_key        text not null unique,
    key_strength      text not null check (key_strength in ('native_id', 'native_seq', 'derived')),
    integration_id    text not null,
    profile_key       text not null,
    native_run_id     text,
    native_seq        bigint,
    event_type        text not null,
    source_time       timestamptz,
    received_at       timestamptz not null default now(),
    gap_before        boolean not null default false,
    payload           jsonb not null
);

create table jobs (
    id           bigserial primary key,
    queue        text not null,
    kind         text not null,
    payload      jsonb not null,
    status       text not null default 'pending'
                 check (status in ('pending', 'claimed', 'done', 'dead')),
    attempts     integer not null default 0,
    lease_until  timestamptz,
    run_after    timestamptz not null default now(),
    last_error   text,
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now()
);
create index jobs_ready on jobs (queue, run_after) where status = 'pending';

create table outbox (
    id            bigserial primary key,
    topic         text not null,
    dedupe_key    text not null unique,
    payload       jsonb not null,
    created_at    timestamptz not null default now(),
    delivered_at  timestamptz
);

-- Audit log: append-only, enforced by trigger.
create table audit_log (
    id              bigserial primary key,
    at              timestamptz not null default now(),
    actor_user_id   uuid,
    device_id       uuid,
    action          text not null,
    integration_id  text,
    profile_key     text,
    target          text,
    outcome         text not null,
    detail          jsonb not null default '{}'
);

create function audit_log_immutable() returns trigger language plpgsql as $$
begin
    raise exception 'audit_log is append-only';
end $$;

create trigger audit_log_no_update before update or delete on audit_log
    for each row execute function audit_log_immutable();
