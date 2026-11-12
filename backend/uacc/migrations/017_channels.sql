-- Release 1.1: conversations are organised into channels (a venture or subject: #orbit, #northwind, ...), each
-- conversation being one topic inside a channel. A channel may name its main agent; null = none. Threads with no
-- channel belong to the person's #general.
create table channels (
    id              uuid primary key default gen_random_uuid(),
    user_id         uuid not null references users(id),
    slug            text not null check (slug ~ '^[a-z0-9][a-z0-9-]{0,28}[a-z0-9]$'),
    title           text not null check (length(title) between 1 and 80),
    integration_id  text,
    profile_key     text,
    created_by      text not null check (created_by in ('seed', 'loki', 'owner')),
    created_at      timestamptz not null default now(),
    archived_at     timestamptz,
    unique (user_id, slug),
    check ((integration_id is null) = (profile_key is null))
);

alter table orchestrator_threads add column channel_id uuid references channels(id);
alter table orchestrator_threads add column topic text;
create index orchestrator_threads_channel on orchestrator_threads (channel_id) where archived_at is null;

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on channels, orchestrator_threads to uacc_app;
    end if;
end $$;
