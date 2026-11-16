-- Release 3.4 Task 3 (spec 18.1, 18.0): the Leads list. Instance-wide like ventures: both owners see and edit the same
-- list; a member reads the leads of their ventures only (uacc.leads.listing). No money: a lead has no amount, value,
-- price or currency column, and an amount in any of its text is refused by the app (policy._MONEY).
-- name: the {lead} slot rule (policy.lead_problem), so any saved name is also a valid draft-request lead.
-- pending: saved from a tainted turn (mail, Apollo); the owner confirms or discards it, and the hourly job deletes one older
-- than 7 days. A lead is never deleted otherwise: it is set to lost or parked.
-- last_mail_at: the latest mail to or from the lead's address (VERIFIED); last_agent_at: the latest agent reply to a
-- draft request linked to the lead (AGENT-REPORTED).

create table if not exists leads (
    id              uuid primary key default gen_random_uuid(),
    name            text not null,
    company         text not null default '',
    venture_id      uuid references ventures(id),
    source          text not null check (source in ('mail', 'apollo', 'owner')),
    next_step       text not null default '' check (char_length(next_step) <= 200),
    email           text check (email = lower(email)),
    apollo_id       text check (char_length(apollo_id) <= 64),
    status          text not null default 'active' check (status in ('active', 'won', 'lost', 'parked')),
    pending         boolean not null default false,
    turn_id         uuid,
    last_mail_at    timestamptz,
    last_agent_at   timestamptz,
    created_by      uuid not null references users(id),
    confirmed_by    uuid references users(id),
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);
create unique index if not exists leads_name_company on leads (lower(name), lower(company));

-- A draft request for a saved lead (agent_tools.send_fixed_request) links its task; a discarded pending lead was never
-- linked (match_name skips pending ones), and the link is cleared rather than blocking a delete.
alter table tasks add column if not exists lead_id uuid references leads(id) on delete set null;
create index if not exists tasks_lead on tasks (lead_id) where lead_id is not null;

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on leads to uacc_app;
    end if;
end $$;

-- Release 3.4 Task 5 (spec 18.2, 18.0): the Ideas list. Instance-wide like leads; a member reads the confirmed ideas
-- of their ventures only, and an idea with no venture is owner-only (uacc.ideas.listing). No money: "money" is a kind
-- of idea (a way to earn), never a figure; there is no amount column, and an amount in the title or the next step is
-- refused by the app (policy._MONEY).
-- document_id: a write-up in the saving owner's own Documents (checked by the app).
-- touched_at: the last change; an active, confirmed idea untouched for 30 days is parked by the hourly job
-- (parked_by 'app'; no model, no notification). The owner parking it themselves is parked_by 'owner'.
-- pending: saved by the orchestrator from a tainted turn; the owner confirms or discards it, and the hourly job deletes one older than
-- 7 days.
create table if not exists ideas (
    id           uuid primary key default gen_random_uuid(),
    title        text not null check (char_length(title) between 2 and 120),
    kind         text not null check (kind in ('money', 'webapp')),
    next_step    text not null default '' check (char_length(next_step) <= 200),
    venture_id   uuid references ventures(id),
    document_id  uuid references documents(id),
    status       text not null default 'active' check (status in ('active', 'parked', 'done')),
    parked_by    text check (parked_by in ('app', 'owner')),
    pending      boolean not null default false,
    turn_id      uuid,
    created_by   uuid not null references users(id),
    touched_at   timestamptz not null default now(),
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now()
);
create index if not exists ideas_park on ideas (touched_at) where status = 'active' and not pending;

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on ideas to uacc_app;
    end if;
end $$;

-- Task 6 fix round 1 (spec 18.0 (3)): the durable "derived from email or Apollo" mark. A record the orchestrator (or a Chat
-- engine) saved from a turn that read email or Apollo keeps the origins ('email', 'apollo') here; a turn that reads
-- it again carries "<kind>:email" / "<kind>:apollo", and nothing such a turn writes reaches an agent hosted outside
-- the company. topic_outside: the same for a conversation's filed topic. Existing grants cover the new columns.
alter table orchestrator_threads add column if not exists topic_outside text[] not null default '{}';
alter table documents add column if not exists outside_sources text[] not null default '{}';
alter table orchestrator_memory add column if not exists outside_sources text[] not null default '{}';
alter table playbooks add column if not exists outside_sources text[] not null default '{}';
alter table weekly_plans add column if not exists outside_sources text[] not null default '{}';
-- Task 6 fix round 2 (N-1, N-2): the same mark on what else a marked turn makes (instructions sent to agents, leads,
-- ideas; cards keep theirs in proposals.taint_source, reminders in reminders.tainted_by) and on a connector
-- connection that read marked content (its later writes inherit it). The owner confirming a lead or idea keeps the mark.
alter table tasks add column if not exists outside_sources text[] not null default '{}';
alter table leads add column if not exists outside_sources text[] not null default '{}';
alter table ideas add column if not exists outside_sources text[] not null default '{}';
alter table connections add column if not exists outside_sources text[] not null default '{}';
-- Task 6 fix round 3 (M-b): a conversation's turns are read by thread on every turn (initial_taint); a session's marks
-- by its tasks.
create index if not exists orchestrator_turns_thread on orchestrator_turns (thread_id);
create index if not exists tasks_session on tasks (session_id) where session_id is not null;
