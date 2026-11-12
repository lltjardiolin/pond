-- More than one person: an owner invites someone by name; the invite is a one-time code that lets that person
-- create their own account with their own passkey. Only the code's SHA-256 is stored.
create table invites (
    id           uuid primary key default gen_random_uuid(),
    token_hash   bytea not null unique,
    display_name text not null check (length(display_name) between 1 and 60),
    role         text not null default 'owner' check (role in ('owner', 'read_only')),
    created_by   uuid not null references users(id),
    created_at   timestamptz not null default now(),
    expires_at   timestamptz not null,
    used_at      timestamptz,
    used_by      uuid references users(id),
    revoked_at   timestamptz
);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on invites to uacc_app;
    end if;
end $$;
