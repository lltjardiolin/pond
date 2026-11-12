-- Orchestrator conversations persist as threads; owner-confirmed long-term memory.

create table orchestrator_threads (
    id           uuid primary key default gen_random_uuid(),
    user_id      uuid not null references users(id),
    title        text not null,
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now(),
    archived_at  timestamptz
);
create index orchestrator_threads_recent on orchestrator_threads (user_id, updated_at desc) where archived_at is null;

alter table orchestrator_turns add column thread_id uuid references orchestrator_threads(id);

-- Memory is only 'active' once the owner wrote or confirmed it. Suggestions from the model wait as 'pending'.
create table orchestrator_memory (
    id          uuid primary key default gen_random_uuid(),
    user_id     uuid not null references users(id),
    content     text not null check (length(content) between 1 and 500),
    origin      text not null check (origin in ('owner', 'suggested')),
    status      text not null default 'active' check (status in ('active', 'pending', 'discarded', 'deleted')),
    turn_id     uuid references orchestrator_turns(id),
    created_at  timestamptz not null default now(),
    decided_at  timestamptz
);
create index orchestrator_memory_active on orchestrator_memory (user_id, created_at) where status = 'active';
