-- Release 2: the connector's OAuth 2.1 authorization server (Claude and ChatGPT). Every secret (consent wait token,
-- authorization code, access and refresh token) is stored only as its SHA-256 digest; a registered client's secret is
-- Fernet-encrypted with the vault master key (the SDK compares it in plaintext).
--
-- Flow: a client registers (exact redirect allowlist), its authorize call stores a connector_request (unbound, 10 min,
-- 4-character short code) and sends the browser to the public waiting page. A signed-in owner approves it on the
-- tailnet (passkey step-up): that creates the connection, owned by the approver. The waiting page then receives a
-- single-use 60 s code, exchanged for a 1 h access token and a 30 d rotating refresh token. Revoking a connection
-- stops every token it holds; a refresh token used twice revokes the connection.
create table connector_clients (
    client_id                 text primary key,
    info                      jsonb not null,  -- the registration metadata, without the client secret
    client_name               text not null,
    client_secret_ciphertext  bytea,
    created_at                timestamptz not null default now()
);

create table connections (
    id             uuid primary key default gen_random_uuid(),
    user_id        uuid not null references users(id),
    client_id      text not null references connector_clients(client_id),
    client_name    text not null,
    app            text not null check (app in ('claude', 'chatgpt', 'other')),
    redirect_uri   text not null,
    created_at     timestamptz not null default now(),
    last_used_at   timestamptz,
    revoked_at     timestamptz,
    revoked_reason text check (revoked_reason in ('user', 'oauth', 'refresh_reuse', 'code_reuse')),
    check ((revoked_at is null) = (revoked_reason is null))
);
create index connections_user on connections (user_id, created_at desc);

create table connector_requests (
    id            uuid primary key default gen_random_uuid(),  -- the tailnet consent id (/connect?req=<id>)
    wait_hash     bytea not null unique,                       -- the public waiting page's token, hashed
    client_id     text not null references connector_clients(client_id) on delete cascade,
    short_code    text not null check (short_code ~ '^[ACDEFHJKMNPRTUVWXY3479]{4}$'),
    params        jsonb not null,  -- state, scopes, code_challenge, redirect_uri, redirect_uri_provided_explicitly, resource
    -- 'expired': a pending request swept after its 10 minutes, so its short code is free again
    status        text not null default 'pending' check (status in ('pending', 'approved', 'denied', 'expired')),
    decided_by    uuid references users(id),
    decided_device_id uuid,
    decided_at    timestamptz,
    connection_id uuid references connections(id),
    delivered_at  timestamptz,  -- when the waiting page received the code (once)
    created_at    timestamptz not null default now(),
    expires_at    timestamptz not null,
    check ((status in ('approved', 'denied')) = (decided_at is not null)),
    check ((status = 'approved') = (connection_id is not null))
);
create index connector_requests_pending on connector_requests (expires_at) where status = 'pending';
-- no two waiting requests share a short code (the code is what the owner matches before approving); expired ones
-- are moved to 'expired' before each new request, and a clash is retried with another code
create unique index connector_requests_code on connector_requests (short_code) where status = 'pending';

create table connector_codes (
    code_hash     bytea primary key,
    request_id    uuid not null unique references connector_requests(id) on delete cascade,
    connection_id uuid not null references connections(id),
    client_id     text not null,
    data          jsonb not null,  -- scopes, code_challenge, redirect_uri, redirect_uri_provided_explicitly, resource
    created_at    timestamptz not null default now(),
    expires_at    timestamptz not null,
    used_at       timestamptz
);

create table connector_tokens (
    token_hash    bytea primary key,
    kind          text not null check (kind in ('access', 'refresh')),
    connection_id uuid not null references connections(id),
    client_id     text not null,
    pair_id       text not null,  -- an access token and the refresh token minted with it
    scopes        text not null,
    resource      text not null,
    created_at    timestamptz not null default now(),
    expires_at    timestamptz not null,
    replaced_at   timestamptz,    -- refresh only: when it was rotated
    replaced_by   bytea,          -- refresh only: the successor's hash. Within 60 s of replaced_at, and while that
                                  -- successor is itself unrotated and live, the token may rotate again (grace);
                                  -- any other later use is reuse and revokes the connection
    grace_used_at timestamptz,    -- refresh only: the one grace rotation (one sibling pair); a second is reuse
    revoked_at    timestamptz
);
create index connector_tokens_connection on connector_tokens (connection_id);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on connector_clients, connections, connector_requests, connector_codes,
            connector_tokens to uacc_app;
    end if;
end $$;
