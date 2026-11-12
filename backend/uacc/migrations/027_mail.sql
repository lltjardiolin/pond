-- Release 3 Task 3: email accounts (IMAP/SMTP with app passwords), synced mail, needs-reply triage, VIPs, contacts.
-- The app password lives only in password_ciphertext (vault.encrypt); no route, log or audit row ever shows it.

create table mail_accounts (
    id                   uuid primary key default gen_random_uuid(),
    user_id              uuid not null references users(id),
    address              text not null check (length(address) between 3 and 320),
    provider             text not null check (provider in
                             ('gmail', 'google_workspace', 'hostinger', 'bluehost', 'microsoft', 'other')),
    imap_host            text not null check (length(imap_host) between 1 and 253),
    imap_port            int not null check (imap_port between 1 and 65535),
    smtp_host            text not null check (length(smtp_host) between 1 and 253),
    smtp_port            int not null check (smtp_port between 1 and 65535),
    smtp_security        text not null default 'ssl' check (smtp_security in ('ssl', 'starttls')),
    username             text not null check (length(username) between 1 and 320),
    password_ciphertext  bytea not null,
    created_at           timestamptz not null default now(),
    last_sync_at         timestamptz,
    last_error           text,
    sent_folder_found    boolean,  -- last sync found a Sent folder (null: never synced)
    unique (user_id, address)
);

create table mail_messages (
    id           bigserial primary key,
    account_id   uuid not null references mail_accounts(id) on delete cascade,
    uid          bigint not null,
    folder       text not null check (folder in ('inbox', 'sent')),
    message_id   text,
    in_reply_to  text,
    refs         text[] not null default '{}',
    thread_key   text not null,
    from_addr    text not null default '',
    from_name    text not null default '',
    to_addrs     text[] not null default '{}',
    cc_addrs     text[] not null default '{}',
    subject      text not null default '',
    sent_at      timestamptz,
    body_text    text not null default '' check (octet_length(body_text) <= 65536),
    attachments  jsonb not null default '[]',
    is_bulk      boolean not null default false,
    created_at   timestamptz not null default now(),
    unique (account_id, folder, uid)
);
create index mail_messages_thread on mail_messages (account_id, thread_key, sent_at);
create index mail_messages_age on mail_messages (sent_at);

create table mail_threads (
    account_id          uuid not null references mail_accounts(id) on delete cascade,
    thread_key          text not null,
    needs_reply         boolean not null default false,
    no_reply_needed     boolean not null default false,
    last_from_other_at  timestamptz,
    last_from_me_at     timestamptz,
    primary key (account_id, thread_key)
);
create index mail_threads_needs on mail_threads (account_id) where needs_reply and not no_reply_needed;

create table mail_vips (
    user_id     uuid not null references users(id),
    address     text not null check (length(address) between 3 and 320),
    created_at  timestamptz not null default now(),
    primary key (user_id, address)
);

-- Addresses an account has written to (from its Sent folder, and from sends in Task 4): anything else is "New address".
create table mail_contacts (
    account_id     uuid not null references mail_accounts(id) on delete cascade,
    address        text not null,
    first_sent_at  timestamptz not null,
    primary key (account_id, address)
);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on mail_accounts, mail_messages, mail_threads, mail_vips, mail_contacts
            to uacc_app;
        grant usage, select on sequence mail_messages_id_seq to uacc_app;
    end if;
end $$;
