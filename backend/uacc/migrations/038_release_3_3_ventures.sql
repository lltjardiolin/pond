-- Release 3.3 Task 2 (spec 17.0): the ventures (businesses) the weekly plan and the Friday scorecard are grouped by.
-- Instance-wide: one business, every owner sees and edits the same list. Each venture maps main agents (registry keys
-- "<integration>:<profile>") and mail addresses (lower-case); an agent key or an address belongs to at most one active
-- venture (checked by ventures.save under a lock). The slug is made from the title once and never changes.
-- A fresh install starts with no ventures: the owner adds them in Settings -> Ventures.

create table ventures (
    id              uuid primary key default gen_random_uuid(),
    slug            text unique not null check (slug ~ '^[a-z0-9][a-z0-9-]{0,28}[a-z0-9]$'),
    title           text not null check (char_length(title) between 2 and 40),
    position        int not null,
    agent_keys      text[] not null default '{}',
    mail_addresses  text[] not null default '{}' check (mail_addresses = lower(mail_addresses::text)::text[]),
    archived_at     timestamptz,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);


-- Final review M2: the explicit grant like every migration since 011 (the default privileges set at isolation cover it
-- today; a database restored without them would not). Ventures are archived, never deleted.
do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on ventures to uacc_app;
    end if;
end $$;
