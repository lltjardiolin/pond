-- Release 3.8: Calendar. Each Pond user connects their own Google Calendar through Pond's own Google OAuth app.

-- Pond's Google OAuth app ("Web application" client): one row, set by an owner in Settings -> Calendar. The client
-- secret is sealed with vault.encrypt and never returned by any route.
create table if not exists google_oauth_client (
    id boolean primary key default true check (id),
    client_id text not null,
    secret_ciphertext bytea not null,
    updated_by uuid references users(id),
    updated_at timestamptz not null default now()
);

-- One connection per user: the sealed refresh token (access tokens live in memory only), 'reconnect' once Google
-- answered invalid_grant, the calendars shown (default: primary only), and the sync state (Task 2).
create table if not exists calendar_connections (
    user_id uuid primary key references users(id),
    google_email text,
    refresh_ciphertext bytea not null,
    status text not null default 'ok' check (status in ('ok', 'reconnect')),
    calendar_ids text[] not null default '{primary}',
    sync_tokens jsonb not null default '{}',
    full_synced_on date,
    last_synced_at timestamptz,
    connected_at timestamptz not null default now()
);

-- The OAuth round trip's single-use state (stored as its SHA-256 hash), bound to the user and device that tapped
-- Connect, with the sealed PKCE verifier; 10 minutes. The callback authenticates by this row alone (the session
-- cookie is SameSite=Strict and does not come back on Google's cross-site redirect) plus the browser that tapped
-- Connect: browser_hash is the SHA-256 of a random value set at Connect in a SameSite=Lax cookie scoped to the callback
-- path, so a consent URL sent to someone else's browser cannot connect their calendar to this account.
create table if not exists calendar_oauth_states (
    state_hash bytea primary key,
    user_id uuid not null references users(id),
    device_id uuid not null references devices(id),
    browser_hash bytea not null,
    verifier_ciphertext bytea not null,
    expires_at timestamptz not null,
    used_at timestamptz
);
create index if not exists calendar_oauth_states_user on calendar_oauth_states (user_id);

-- The cache of each user's events (7 days back to 30 days ahead; Task 2 fills it). Event text is outside content.
create table if not exists calendar_events (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references users(id),
    calendar_id text not null,
    google_id text not null,
    etag text,
    title text not null default '',
    starts_at timestamptz,
    ends_at timestamptz,
    all_day boolean not null default false,
    start_date date,
    end_date date,
    location text,
    description text check (length(description) <= 4000),
    attendees jsonb not null default '[]',
    organizer_email text,
    organizer_self boolean not null default false,
    html_link text,
    status text,
    updated timestamptz,
    unique (user_id, calendar_id, google_id)
);
create index if not exists calendar_events_user_start on calendar_events (user_id, starts_at);

-- "This agent can see MY calendar": per user (calendars are per user), per agent. Off unless the owner turned it on.
create table if not exists calendar_agent_access (
    user_id uuid references users(id),
    integration_id text not null,
    profile_key text not null,
    access text not null default 'off' check (access in ('off', 'read')),
    updated_at timestamptz not null default now(),
    primary key (user_id, integration_id, profile_key)
);

-- the orchestrator's calendar cards (approvers come in Task 5)
alter table proposals drop constraint if exists proposals_kind_check;
alter table proposals add constraint proposals_kind_check
    check (kind in ('agent_message', 'email_send', 'playbook', 'morning_plan', 'reminder', 'weekly_plan', 'connect',
                    'calendar_event', 'calendar_share'));

grant select, insert, update, delete on google_oauth_client to uacc_app;
grant select, insert, update, delete on calendar_connections to uacc_app;
grant select, insert, update, delete on calendar_oauth_states to uacc_app;
grant select, insert, update, delete on calendar_events to uacc_app;
grant select, insert, update, delete on calendar_agent_access to uacc_app;
