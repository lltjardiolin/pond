-- Release 3.2a Task 1 (spec 19.1, 19.2): the per-person memory vault, a rebuildable projection of Postgres.
-- vault_notes is the index behind the Markdown files under <vault dir>/<user id>/ (one row per file); vault_links
-- the link graph (origin 'app' from the writer, 'graphify' from the graph import, Task 3); vault_refusals the rows the
-- writer's filters refused (no file is written for them); vault_state per-person bookkeeping. Only a person with
-- users.vault_enabled has a vault (the first owner at release; an owner toggles it in Settings -> People).

alter table users add column if not exists vault_enabled boolean not null default false;

create table vault_notes (
    id          uuid primary key,  -- deterministic: uuid5 of (user, kind, db_id), so a rebuild is byte-identical
    user_id     uuid not null references users(id),
    kind        text not null check (kind in ('memory', 'document', 'playbook', 'plan', 'report', 'agent_report',
                                              'agent', 'venture', 'person')),
    title       text not null,
    trust       text not null check (trust in ('VERIFIED', 'OWNER-CONFIRMED', 'AGENT-REPORTED', 'UNKNOWN')),
    untrusted   boolean not null default false,
    source      text not null,
    agent       text,
    ventures    text[] not null default '{}',
    channel_id  uuid,
    db_table    text not null,
    db_id       text not null,
    version     int not null default 1,
    body_hash   text not null,  -- sha256 of the whole file as written
    redacted    boolean not null default false,  -- the writer replaced a money figure with [amount]
    path        text not null,  -- relative to the person's folder, e.g. documents/document-0123456789ab.md
    body        text not null,  -- the filtered text as written (no front-matter, no Links section)
    search      tsvector generated always as
                    (setweight(to_tsvector('english', title), 'A') || to_tsvector('english', body)) stored,
    created_at  timestamptz not null,
    updated_at  timestamptz not null,
    unique (user_id, kind, db_id),
    unique (user_id, path)
);
create index vault_notes_search on vault_notes using gin (search);
create index vault_notes_source on vault_notes (db_table, db_id);

create table vault_links (
    user_id    uuid not null references users(id),
    from_id    uuid not null references vault_notes(id) on delete cascade,
    to_id      uuid not null references vault_notes(id) on delete cascade,
    label      text not null check (char_length(label) between 1 and 200),
    origin     text not null check (origin in ('app', 'graphify')),
    community  int,
    primary key (from_id, to_id, label, origin)
);
create index vault_links_to on vault_links (to_id);
create index vault_links_user on vault_links (user_id);

create table vault_refusals (
    user_id   uuid not null references users(id),
    db_table  text not null,
    db_id     text not null,
    reason    text not null,
    at        timestamptz not null default now(),
    primary key (user_id, db_table, db_id)
);

create table vault_state (
    user_id                uuid primary key references users(id),
    last_reconcile         timestamptz,
    last_graph_run         timestamptz,
    last_graph_result      jsonb,
    dirty_count            int not null default 0,
    not_found_count_week   int not null default 0,
    not_found_week         date,  -- the local week (its Monday) not_found_count_week belongs to
    not_found_turns        uuid[] not null default '{}',  -- turns counted this week (each once)
    not_found_matches      jsonb not null default '[]',  -- [{turn, notes: [note ids]}] this week, for audit
    day_date               date,  -- the local day day_runs and day_notes belong to (another day reads as 0)
    day_runs               int not null default 0,
    day_notes              int not null default 0
);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on vault_notes, vault_links, vault_refusals, vault_state to uacc_app;
    end if;
end $$;
