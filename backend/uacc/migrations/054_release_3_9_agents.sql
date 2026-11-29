-- Release 3.9: agents that live in Pond. A Pond agent is a main agent of the synthetic integration `pond`; every
-- saved change is a new row in pond_agent_versions (append-only); archive hides it and keeps its history.

create table if not exists pond_agents (
    id uuid primary key default gen_random_uuid(),
    -- one word (letters, digits, dashes), 2-40 characters: people tag it as @name in Chat
    name text not null check (name ~ '^[A-Za-z][A-Za-z0-9-]{1,39}$'),
    status text not null default 'active' check (status in ('active', 'paused', 'archived')),
    version int not null default 1 check (version >= 1),  -- the current version
    created_by uuid not null references users(id),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    archived_at timestamptz
);
create unique index if not exists pond_agents_name on pond_agents (lower(name)) where status <> 'archived';

-- Each version is a whole copy of the agent's fields. tools: tool group ids; skills: [{"skill_id", "pin"}] (pin null =
-- the skill's latest version); outside_sources: the mark origins (email, apollo, ...) of text drafted from outside.
create table if not exists pond_agent_versions (
    agent_id uuid not null references pond_agents(id),
    version int not null,
    name text not null,
    description text not null check (char_length(description) between 1 and 200),
    instructions text not null check (char_length(instructions) <= 8000),
    model text not null,
    tools text[] not null default '{}',
    skills jsonb not null default '[]',
    outside_sources text[] not null default '{}',
    via text not null check (via in ('screen', 'card', 'restore', 'undo')),
    change_note text not null default '',
    proposal_id uuid references proposals(id),
    changed_by uuid not null references users(id),
    changed_at timestamptz not null default now(),
    primary key (agent_id, version)
);

-- The skills library (Task 3 fills it): a skill's current version lives in skills.version.
create table if not exists skills (
    id uuid primary key default gen_random_uuid(),
    name text not null check (name ~ '^[a-z0-9]+(-[a-z0-9]+)*$' and char_length(name) <= 64),
    version int not null default 1,
    archived_at timestamptz,
    created_by uuid not null references users(id),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
create unique index if not exists skills_name on skills (name) where archived_at is null;

create table if not exists skill_versions (
    skill_id uuid not null references skills(id),
    version int not null,
    description text not null check (char_length(description) between 1 and 1024),
    body text not null check (char_length(body) between 1 and 20000),
    files jsonb not null default '[]',
    outside_sources text[] not null default '{}',
    via text not null check (via in ('screen', 'card', 'restore', 'import')),
    change_note text not null default '',
    proposal_id uuid references proposals(id),
    changed_by uuid not null references users(id),
    changed_at timestamptz not null default now(),
    primary key (skill_id, version)
);

-- the orchestrator's own skills, per person (outside any agent version); pin null = latest.
create table if not exists loki_skills (
    user_id uuid not null references users(id),
    skill_id uuid not null references skills(id),
    pin int,
    added_by uuid not null references users(id),
    added_at timestamptz not null default now(),
    primary key (user_id, skill_id)
);

-- A Pond agent's conversations are orchestrator-style threads and turns marked with the agent; a task's session key
-- (agent:main:uacc-<task id>) maps to the agent's thread for that task: that person's, while it is not archived.
alter table orchestrator_threads add column if not exists pond_agent_id uuid references pond_agents(id);
alter table orchestrator_threads add column if not exists pond_session_key text;
create unique index if not exists orchestrator_threads_pond_session
    on orchestrator_threads (pond_agent_id, user_id, pond_session_key)
    where pond_session_key is not null and archived_at is null;
alter table orchestrator_turns add column if not exists pond_agent_id uuid references pond_agents(id);
alter table orchestrator_turns add column if not exists pond_version int;
create index if not exists orchestrator_turns_pond_agent
    on orchestrator_turns (pond_agent_id, created_at desc) where pond_agent_id is not null;

-- Work for a Pond agent is the dispatch mode 'pond' (run in-process, as OpenClaw's)
alter table message_commands drop constraint if exists message_commands_mode_check;
alter table message_commands add constraint message_commands_mode_check
    check (mode in ('session', 'new_session', 'openclaw_cli', 'pond'));

-- A document a Pond agent saved: source 'pond' (always untrusted)
alter table documents drop constraint if exists documents_source_check;
alter table documents add constraint documents_source_check
    check (source in ('app', 'loki', 'claude', 'chatgpt', 'other', 'chat', 'pond'));
alter table document_versions drop constraint if exists document_versions_source_check;
alter table document_versions add constraint document_versions_source_check
    check (source in ('app', 'loki', 'claude', 'chatgpt', 'other', 'chat', 'pond'));

-- the orchestrator's agent and skill cards (approvers come in Task 8)
alter table proposals drop constraint if exists proposals_kind_check;
alter table proposals add constraint proposals_kind_check
    check (kind in ('agent_message', 'email_send', 'playbook', 'morning_plan', 'reminder', 'weekly_plan', 'connect',
                    'calendar_event', 'calendar_share', 'pond_agent', 'pond_skill'));

grant select, insert, update, delete on pond_agents, pond_agent_versions, skills, skill_versions, loki_skills to uacc_app;
