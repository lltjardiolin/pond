-- Release 3.1 Task 8 (spec 15.6): the owner tags agents (@atlas, @nova, @juno) and @orchestrator in a Chat message.
-- Only a message with role 'owner' routes. Two new roles are posted by the app, never routed:
--   'agent': an agent's reply (or the tracker's stuck reason) to an instruction the owner sent from Chat, AGENT-REPORTED,
--            untrusted (agent_integration_id, agent_profile_key, task_id, agent_event 'replied' | 'stuck');
--   'loki':  the orchestrator's answer to an @orchestrator question (loki_thread_id, loki_turn_id; meta holds citations and cards).
-- tainted_by: on a 'owner' message, the untrusted sources it carries (Quote, or 80+ verbatim characters from an engine
-- reply, an attachment, an agent reply or an orchestrator answer): 'chat', plus 'agent:<name>' for an agent's reply.
-- meta: on a 'owner' message {"dispatched": [...], "taint_detail": [...]}; on a 'loki' message {"citations", ...}.
alter table chat_messages drop constraint chat_messages_role_check;
alter table chat_messages add constraint chat_messages_role_check
    check (role in ('owner', 'claude', 'chatgpt', 'agent', 'loki'));
alter table chat_messages add column agent_integration_id text;
alter table chat_messages add column agent_profile_key text;
alter table chat_messages add column task_id uuid references tasks(id) on delete set null;
alter table chat_messages add column agent_event text check (agent_event in ('replied', 'stuck'));
alter table chat_messages add column loki_thread_id uuid references orchestrator_threads(id) on delete set null;
alter table chat_messages add column loki_turn_id uuid references orchestrator_turns(id) on delete set null;
alter table chat_messages add column tainted_by text[];
alter table chat_messages add column meta jsonb;
-- The worker posts each agent event once (idempotent on the task), the orchestrator's answer once per turn.
create unique index chat_messages_agent_event on chat_messages (task_id, agent_event) where role = 'agent';
create unique index chat_messages_loki_turn on chat_messages (loki_turn_id) where role = 'loki';
-- The 60 replies/hour cap counts engine replies only: agent and orchestrator messages never count toward it.
drop index if exists chat_messages_replies;
create index chat_messages_replies on chat_messages (created_at) where role in ('claude', 'chatgpt');

-- Quote (the composer's context): what the owner quoted since their last message, [{"kind": "message"|"attachment", "id"}];
-- their next message is tainted by it and clears it.
alter table chat_conversations add column pending_quotes jsonb not null default '[]';

-- An instruction or card that came from a Chat message: the worker posts its reply back into that conversation.
-- Deleting the conversation unlinks them (set null) and keeps them as history; from_chat is their provenance, a
-- plain flag with no reference, so the board still says "from Chat" and the check below still holds afterwards.
alter table tasks add column chat_conversation_id uuid references chat_conversations(id) on delete set null;
alter table proposals add column chat_conversation_id uuid references chat_conversations(id) on delete set null;
alter table tasks add column from_chat boolean not null default false;
alter table proposals add column from_chat boolean not null default false;
create index tasks_chat_conversation on tasks (chat_conversation_id) where chat_conversation_id is not null;
-- A card the owner made by tagging an agent in Chat has no orchestrator turn: it belongs to its Chat conversation instead. Once
-- that conversation is deleted, such a card must be decided (Delete conversation dismisses an open one first).
alter table proposals drop constraint proposals_agent_message_target;
alter table proposals add constraint proposals_agent_message_target
    check (kind <> 'agent_message' or (integration_id is not null and profile_key is not null
                                       and (turn_id is not null or chat_conversation_id is not null
                                            or (from_chat and status <> 'proposed'))));
