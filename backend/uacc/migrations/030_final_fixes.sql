-- Release 3 final fixes.
-- 1. The forward rule's per-message fingerprints, made once when a message is stored (not on every check): for each
--    part of a message (0 = what its sender wrote; 1 = the quoted text and the reply/forward tail after it), the
--    64-bit hashes of its 8-word shingles in order and the length of each normalised word. A check finds the
--    received messages that share a shingle with the outgoing text through the GIN index, then does the rest in a
--    worker thread (mail.forwards_fingerprints).
create table mail_fingerprints (
    message_id  bigint not null references mail_messages(id) on delete cascade,
    part        smallint not null check (part in (0, 1)),
    hashes      bigint[] not null,
    word_lens   integer[] not null,
    primary key (message_id, part)
);
create index mail_fingerprints_hashes on mail_fingerprints using gin (hashes);

-- 2. IMAP UIDVALIDITY per account and mailbox: when it changes, the mailbox's UIDs name other messages, so the
--    cached copies of that mailbox are dropped and fetched again.
create table mail_mailboxes (
    account_id   uuid not null references mail_accounts(id) on delete cascade,
    folder       text not null check (folder in ('inbox', 'sent')),
    mailbox      text not null,
    uidvalidity  bigint not null,
    updated_at   timestamptz not null default now(),
    primary key (account_id, folder)
);

-- 3. A reminder the orchestrator made in a turn that had read untrusted text keeps that label (shown on the reminder like a card's
--    "Suggested after reading").
alter table reminders add column tainted_by text[] not null default '{}';

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on mail_fingerprints, mail_mailboxes to uacc_app;
    end if;
end $$;
