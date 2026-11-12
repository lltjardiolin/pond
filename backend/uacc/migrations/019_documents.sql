-- Release 2: the Documents store. A document is a titled markdown body owned by one person, optionally filed in one
-- of their channels. Every saved version is kept in document_versions (append-only, enforced by trigger). A
-- document saved through the connector (claude, chatgpt) is untrusted until the owner marks it "written by me".
-- Deletion is soft (deleted_at); a deleted document is not found anywhere.
create table documents (
    id          uuid primary key default gen_random_uuid(),
    user_id     uuid not null references users(id),
    title       text not null check (length(title) between 1 and 200),
    body        text not null default '' check (octet_length(body) <= 204800),
    source      text not null check (source in ('app', 'loki', 'claude', 'chatgpt')),
    untrusted   boolean not null,
    channel_id  uuid references channels(id),
    version     integer not null default 1 check (version >= 1),
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now(),
    deleted_at  timestamptz,
    search      tsvector generated always as (
                    setweight(to_tsvector('english', title), 'A') || setweight(to_tsvector('english', body), 'B')
                ) stored
);
create index documents_search on documents using gin (search) where deleted_at is null;
create index documents_recent on documents (user_id, updated_at desc) where deleted_at is null;

create table document_versions (
    document_id uuid not null references documents(id),
    version     integer not null check (version >= 1),
    title       text not null,
    body        text not null,
    source      text not null check (source in ('app', 'loki', 'claude', 'chatgpt')),
    created_at  timestamptz not null default now(),
    primary key (document_id, version)
);

create function document_versions_immutable() returns trigger language plpgsql as $$
begin
    raise exception 'document_versions is append-only';
end $$;
create trigger document_versions_no_update before update or delete on document_versions
    for each row execute function document_versions_immutable();
create trigger document_versions_no_truncate before truncate on document_versions
    for each statement execute function document_versions_immutable();

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on documents to uacc_app;
        grant select, insert on document_versions to uacc_app;
        revoke update, delete, truncate on document_versions from uacc_app;
    end if;
end $$;
