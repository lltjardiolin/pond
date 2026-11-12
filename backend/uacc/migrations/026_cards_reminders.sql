-- Release 3 Task 2: card kinds and snooze, reminders, tracker snooze, catch me up.
--
-- proposals.kind: what the card does when tapped. 'agent_message' is every card made before this release (a message
-- to a main agent: it keeps its integration, profile and turn, enforced below). 'email_send', 'playbook' and
-- 'morning_plan' get their approve step in later tasks; 'reminder' is never approved (Done or Snooze only).
-- proposals.snoozed_until: the card leaves Decisions until then. Expiry is unchanged (24 h after creation): a card
-- snoozed past it comes back expired ("Expired: ask again") and can never be approved.
-- reminders: the owner's own reminders (internal, no expiry). Due = coalesce(snoozed_until, due_at); fired_for is the
-- due time a notification was last made for, so each due time notifies once and a snooze makes a new one.
-- catchup_seen: when each person last looked at "catch me up".
alter table proposals add column kind text not null default 'agent_message'
    check (kind in ('agent_message', 'email_send', 'playbook', 'morning_plan', 'reminder'));
alter table proposals alter column integration_id drop not null;
alter table proposals alter column profile_key drop not null;
alter table proposals alter column turn_id drop not null;
alter table proposals add constraint proposals_agent_message_target
    check (kind <> 'agent_message' or (integration_id is not null and profile_key is not null and turn_id is not null));
alter table proposals add column snoozed_until timestamptz;
alter table proposals add column payload jsonb not null default '{}';

alter table tasks add column snoozed_until timestamptz;

create table reminders (
    id             uuid primary key default gen_random_uuid(),
    user_id        uuid not null references users(id),
    text           text not null check (length(text) between 1 and 500),
    due_at         timestamptz not null,
    status         text not null default 'open' check (status in ('open', 'done', 'deleted')),
    snoozed_until  timestamptz,
    fired_for      timestamptz,
    created_at     timestamptz not null default now(),
    done_at        timestamptz,
    thread_id      uuid references orchestrator_threads(id) on delete set null  -- a reminder outlives its thread
);
create index reminders_user on reminders (user_id, status, due_at);
create index reminders_open_due on reminders ((coalesce(snoozed_until, due_at))) where status = 'open';

-- catch me up and Decisions
create index tasks_owner_tracker on tasks (owner_user_id, updated_at desc) where origin = 'orchestrator';
create index proposals_ask_again on proposals (user_id, snoozed_until)
    where status = 'expired' and snoozed_until is not null;

create table catchup_seen (
    user_id       uuid primary key references users(id),
    last_seen_at  timestamptz not null
);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on reminders, catchup_seen to uacc_app;
    end if;
end $$;
