-- Release 3.1 (attachments part; later 3.1 tasks add their own numbered migrations).
-- Chat attachments: a file the owner attaches in Chat. The original is stored in the database, Fernet-encrypted with the
-- vault master key (original_ciphertext), and kept until the conversation is deleted (owner decision 2026-11-10): no
-- time-based purge. It goes only with Delete conversation (one transaction with the messages), with Remove file on
-- one chip (original_ciphertext nulled, original_deleted_at set, the extracted text and the chip stay) or with the
-- owner's account (cascade). Archiving keeps everything.
-- message_id is null while the file is a chip in the composer (unsent) and set when the message is sent.
-- text: the extracted text, plain (part of the transcript the engines read), at most 60,000 characters; it is
-- untrusted content. pages = PDF pages or XLSX sheets; rows = CSV or XLSX rows; width/height = PNG/JPG.
-- status: read | unreadable (error = the short reason shown as "Couldn't read: <error>") | cut (text was capped).
create table chat_attachments (
    id                   uuid primary key default gen_random_uuid(),
    conversation_id      uuid not null references chat_conversations(id) on delete cascade,
    message_id           uuid references chat_messages(id) on delete cascade,
    user_id              uuid not null references users(id) on delete cascade,
    name                 text not null check (length(name) between 1 and 120),
    kind                 text not null check (kind in ('pdf', 'docx', 'txt', 'md', 'csv', 'xlsx', 'png', 'jpg')),
    mime                 text not null,
    size                 bigint not null check (size >= 0),
    sha256               bytea not null check (length(sha256) = 32),
    pages                integer,
    rows                 integer,
    width                integer,
    height               integer,
    status               text not null check (status in ('read', 'unreadable', 'cut')),
    error                text check (length(error) <= 200),
    original_ciphertext  bytea,
    text                 text not null default '' check (length(text) <= 60000),
    created_at           timestamptz not null default now(),
    original_deleted_at  timestamptz,
    check (original_deleted_at is null or original_ciphertext is null)
);
create index chat_attachments_conversation on chat_attachments (conversation_id, created_at);
create index chat_attachments_message on chat_attachments (message_id) where message_id is not null;
-- the 300 MB per-person cap and the unsent-chip counts (attachments.usage) filter by person
create index chat_attachments_user on chat_attachments (user_id);

-- Delete conversation removes its messages in the same transaction, and removing a person's account removes their
-- conversations (and so their messages and attachments).
alter table chat_messages drop constraint chat_messages_conversation_id_fkey,
    add constraint chat_messages_conversation_id_fkey foreign key (conversation_id)
        references chat_conversations(id) on delete cascade;
alter table chat_conversations drop constraint chat_conversations_user_id_fkey,
    add constraint chat_conversations_user_id_fkey foreign key (user_id) references users(id) on delete cascade;

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on chat_attachments to uacc_app;
        grant delete on chat_conversations, chat_messages to uacc_app;
    end if;
end $$;
