-- Release 3.4 Task 7 (spec 18.3, 18.0): outside connectors from the curated catalog (config/connectors.json).
-- connector_keys: who connected which connector, and when. The key itself is never in the database: it lives only
-- in <secrets_dir>/connectors/<connector>-<user_id>.vault (Fernet, 0600; uacc.connect). last4 is what Settings shows
-- ("key ending ...1234"). A disconnect keeps the row with disconnected_at set and deletes the file.
create table if not exists connector_keys (
    user_id          uuid not null references users(id),
    connector        text not null check (connector ~ '^[a-z0-9-]{2,30}$'),
    last4            text not null check (char_length(last4) = 4),
    connected_at     timestamptz not null default now(),
    disconnected_at  timestamptz,
    primary key (user_id, connector)
);

-- connector_calls: calls per person, connector and local day, counted before each call (uacc.connect.take_call);
-- the daily cap is the catalog's daily_cap. usage: the service's own usage or credit figure from its last response,
-- when it sends one (Task 8), at most 40 characters.
create table if not exists connector_calls (
    user_id    uuid not null references users(id),
    connector  text not null,
    day        date not null,
    n          int not null default 0 check (n >= 0),
    usage      text check (char_length(usage) <= 40),
    primary key (user_id, connector, day)
);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on connector_keys, connector_calls to uacc_app;
    end if;
end $$;

-- The Connect card (proposals.kind 'connect', uacc.connect.make_card): it shows the catalog entry; it is approved only
-- by entering a key Apollo accepts (POST /api/v2/connect/{id}/key), never by the generic approve route.
alter table proposals drop constraint if exists proposals_kind_check;
alter table proposals add constraint proposals_kind_check
    check (kind in ('agent_message', 'email_send', 'playbook', 'morning_plan', 'reminder', 'weekly_plan', 'connect'));

-- Release 3.4 Task 8: Apollo results are shown in the orchestrator's answer and not kept. 24 hours after a turn that read Apollo
-- (taint "apollo", or a label derived from it), the hourly job apollo.purge replaces its answer with a notice, empties
-- its citations and its Apollo steps' arguments, and sets this. The turn's tainted_by is left as it is.
alter table orchestrator_turns add column if not exists apollo_purged_at timestamptz;
