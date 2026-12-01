-- Release 3.10 "Studio": the whole release's schema (Task 1 makes it; later tasks only use it). Additive only.

-- A shipped skill an owner switched off for their orchestrator (every "loki" shipped skill is on by default;
-- build-an-agent can never be switched off).
create table if not exists loki_shipped_off (
    user_id uuid not null references users(id),
    name text not null,
    primary key (user_id, name)
);

-- One brand note per venture: the text (a venture agent's answer or the owner's own), where it came from
-- (outside_sources not empty = an agent wrote it), and the venture's logo sealed with vault.encrypt.
create table if not exists venture_brand_notes (
    venture_id uuid primary key references ventures(id),
    text text not null default '' check (char_length(text) <= 4000),
    outside_sources text[] not null default '{}',
    logo_ciphertext bytea,
    logo_mime text check (logo_mime in ('image/png', 'image/jpeg')),
    logo_sha256 bytea,
    logo_size int check (logo_size <= 2097152),
    updated_by uuid references users(id),
    updated_at timestamptz not null default now()
);

-- A file a Pond agent handed over (deliver_file), and its save to the owner's Google Drive.
create table if not exists pond_deliveries (
    id uuid primary key default gen_random_uuid(),
    agent_id uuid not null references pond_agents(id),
    turn_id uuid references orchestrator_turns(id),
    task_id uuid references tasks(id),
    venture_id uuid references ventures(id),
    owner_user_id uuid not null references users(id),
    path text not null,
    title text not null check (char_length(title) between 1 and 120),
    kind text not null check (kind in ('deck', 'document', 'pdf', 'video')),
    size bigint not null,
    sha256 bytea not null check (length(sha256) = 32),
    marked boolean not null,
    status text not null default 'ready' check (status in ('ready', 'saving', 'saved', 'failed')),
    drive_file_id text,
    drive_link text,
    saved_at timestamptz,
    error text check (char_length(error) <= 300),
    created_at timestamptz not null default now()
);
create index if not exists pond_deliveries_agent on pond_deliveries (agent_id, created_at desc);
create index if not exists pond_deliveries_owner_status on pond_deliveries (owner_user_id, status);

-- What outside text reached a Pond agent's workspace (Task 7 fix round 1): the labels of every turn that was not
-- clean when it wrote there (write_file, edit_file, run_command, a sync of agent-written brand notes). The workspace
-- outlives threads, so a later turn's delivery is marked while any are set; a wipe of the agent's files clears it.
create table if not exists pond_workspace_marks (
    agent_id uuid primary key references pond_agents(id),
    labels text[] not null default '{}',
    marked_at timestamptz not null default now()
);

-- The Drive folders Pond made for a person (its own root and the Decks, Documents and Videos folders in it).
create table if not exists drive_folders (
    user_id uuid not null references users(id),
    kind text not null check (kind in ('root', 'decks', 'documents', 'videos')),
    folder_id text not null,
    primary key (user_id, kind)
);

-- The Google connection now also carries Drive: the scopes granted (3.8's rows had the two calendar scopes).
alter table calendar_connections add column if not exists scopes text[] not null default '{}';
update calendar_connections set scopes =
    '{https://www.googleapis.com/auth/calendar.events,https://www.googleapis.com/auth/calendar.calendarlist.readonly}'
    where scopes = '{}';
comment on table calendar_connections is 'The person''s Google connection (Calendar and, from 3.10, Drive).';
alter table calendar_oauth_states add column if not exists wants_drive boolean not null default false;

-- A brand-request task (ask_for_brand): its reply is the venture's brand answer.
alter table tasks add column if not exists brand_venture_id uuid references ventures(id);

-- Video renders (3.11; unused in 3.10).
create table if not exists pond_renders (
    id uuid primary key default gen_random_uuid(),
    agent_id uuid not null references pond_agents(id),
    turn_id uuid references orchestrator_turns(id),
    project text not null,
    composition text not null,
    output text not null,
    status text not null default 'queued' check (status in ('queued', 'running', 'done', 'failed')),
    exit_code int,
    seconds real,
    output_tail text,
    created_at timestamptz not null default now(),
    finished_at timestamptz
);

-- Notices about a delivered file, and the orchestrator's brand-note card.
alter table notifications drop constraint if exists notifications_kind_check;
alter table notifications add constraint notifications_kind_check
    check (kind in ('completion_reported', 'review_required', 'failure', 'send_uncertain', 'connectivity_lost',
                    'security', 'reminder', 'agent_reply', 'card', 'morning_plan', 'evening_report', 'mail_vip',
                    'weekly_review', 'board_change', 'file_ready', 'file_saved', 'file_wait'));
alter table proposals drop constraint if exists proposals_kind_check;
alter table proposals add constraint proposals_kind_check
    check (kind in ('agent_message', 'email_send', 'playbook', 'morning_plan', 'reminder', 'weekly_plan', 'connect',
                    'calendar_event', 'calendar_share', 'pond_agent', 'pond_skill', 'brand_note'));

grant select, insert, update, delete on loki_shipped_off, venture_brand_notes, pond_deliveries, drive_folders,
    pond_renders, pond_workspace_marks to uacc_app;
