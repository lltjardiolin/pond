-- Release 3.7 Task 6 (spec Part 2): agent sessions in Chat. The owner tags two or more agents with a mode (discuss,
-- brainstorm, plan); round 1 is their tag's cards; rounds 2-3 are composed by the app (fixed wording, their topic, the
-- other agents' previous replies quoted as data) and sent to company agents under the new command authority
-- 'session' (the worker re-renders the round from this table and refuses any other text), to an outside agent on a
-- card per round. At most 3 rounds; Stop ends it at once.
create table chat_sessions (
    id               uuid primary key default gen_random_uuid(),
    user_id          uuid not null references users(id),
    device_id        uuid not null references devices(id),  -- the device of the message that started it
    -- the conversation's deletion stops the session (chat_routes) and keeps its row as history
    conversation_id  uuid references chat_conversations(id) on delete set null,
    message_id       uuid references chat_messages(id) on delete set null,  -- the owner's message that started it
    mode             text not null check (mode in ('discuss', 'brainstorm', 'plan')),
    topic            text not null check (char_length(topic) between 1 and 8000),
    venture_id       uuid references ventures(id),  -- the conversation's venture at the start (rounds 2-3 take it)
    agents           jsonb not null,  -- [{integration_id, profile_key, name}] in tag order, names as rendered
    round            smallint not null default 1 check (round between 1 and 3),
    state            text not null default 'running' check (state in ('running', 'stopped', 'ended')),
    end_reason       text,
    -- round 1: set at the first approval of a round-1 card; rounds 2-3: when the app sent the round
    round_started_at timestamptz,
    -- {"2": {"quoted": [task ids], "missing": [agent names]}, "3": ...}: what each later round quotes, so the worker
    -- re-renders exactly what the app sent
    rounds           jsonb not null default '{}',
    created_at       timestamptz not null default now(),
    ended_at         timestamptz,
    -- the wrap-up (Task 7): 'due' when the session ended or stopped
    wrapup_state     text check (wrapup_state in ('due', 'waiting', 'done', 'failed'))
);
create unique index chat_sessions_one_running on chat_sessions (conversation_id) where state = 'running';
create index chat_sessions_running on chat_sessions (round_started_at) where state = 'running';

alter table tasks add column session_id_ref uuid references chat_sessions(id);
alter table tasks add column session_round smallint check (session_round between 1 and 3);
create index tasks_session_ref on tasks (session_id_ref, session_round) where session_id_ref is not null;

-- Rounds 2-3 to company agents: a signed command with authority 'session' (one in flight per agent, like the queued
-- authorities).
alter table message_commands drop constraint message_commands_authority_check;
alter table message_commands add constraint message_commands_authority_check
    check (authority in ('owner', 'card', 'orchestrator', 'session'));
drop index if exists message_commands_agent_busy;
create index message_commands_agent_busy on message_commands (integration_id, profile_key)
    where state = 'sent' and authority in ('orchestrator', 'card', 'session');

-- Round markers and session notes in the conversation, written by the app (never routed).
alter table chat_messages drop constraint chat_messages_role_check;
alter table chat_messages add constraint chat_messages_role_check
    check (role in ('owner', 'claude', 'chatgpt', 'agent', 'loki', 'session'));
alter table chat_messages add column session_id_ref uuid references chat_sessions(id) on delete set null;

grant select, insert, update, delete on chat_sessions to uacc_app;
