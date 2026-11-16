-- Release 2.1: the Chat tab. The owner talks with Claude and ChatGPT (on their own subscriptions) in conversations; each
-- reply is one row in chat_messages. A reply that tags the other engine hands off to it (at most 4 per message from
-- The owner). Replies are text only and never acted on; "Send to the orchestrator" copies one into an orchestrator question tainted "chat".
--
-- notice: the chain's end note shown under the last reply ("Your turn" after 4 hand-offs, or the hourly reply cap);
-- cleared by the owner's next message. error_kind: why a reply failed (signed_out | limit | timeout | failed), so the UI
-- can offer "Sign in again"; error holds the short message shown.
create table chat_conversations (
    id             uuid primary key default gen_random_uuid(),
    user_id        uuid not null references users(id),
    title          text not null default '' check (length(title) <= 120),
    model_claude   text check (length(model_claude) <= 120),
    model_chatgpt  text check (length(model_chatgpt) <= 120),
    last_engine    text check (last_engine in ('claude', 'chatgpt')),
    notice         text,
    archived_at    timestamptz,
    created_at     timestamptz not null default now(),
    updated_at     timestamptz not null default now()
);
create index chat_conversations_recent on chat_conversations (user_id, updated_at desc);

create table chat_messages (
    id               uuid primary key default gen_random_uuid(),
    conversation_id  uuid not null references chat_conversations(id),
    role             text not null check (role in ('owner', 'claude', 'chatgpt')),
    model            text,
    text             text not null default '',
    status           text not null default 'done' check (status in ('done', 'generating', 'stopped', 'error')),
    error            text,
    error_kind       text check (error_kind in ('signed_out', 'limit', 'timeout', 'failed')),
    handoff_depth    integer not null default 0 check (handoff_depth between 0 and 4),
    created_at       timestamptz not null default now()
);
create index chat_messages_conversation on chat_messages (conversation_id, created_at);
-- The 60 replies/hour cap counts a person's engine replies across conversations.
create index chat_messages_replies on chat_messages (created_at) where role <> 'owner';

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on chat_conversations, chat_messages to uacc_app;
    end if;
end $$;
