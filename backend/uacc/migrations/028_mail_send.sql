-- Release 3 Task 4: the orchestrator's email drafts and the Send card pipeline.
-- A draft is internal (nothing leaves); a Send card (proposals.kind = 'email_send') carries the exact email in
-- proposals.payload; approving it creates one mail_sends row and a signed `send_email` job. The worker sends it
-- once over SMTP and never retries a send that may have gone out.

create table mail_drafts (
    id           uuid primary key default gen_random_uuid(),
    user_id      uuid not null references users(id),
    account_id   uuid not null references mail_accounts(id) on delete cascade,
    to_addrs     text[] not null,
    cc_addrs     text[] not null default '{}',
    bcc_addrs    text[] not null default '{}',
    subject      text not null check (length(subject) between 1 and 200),
    body         text not null check (length(body) between 1 and 20000),
    in_reply_to  text,
    refs         text[] not null default '{}',
    thread_key   text,
    -- untrusted sources the turn had read when the orchestrator wrote it: a Send card made from it later is still tainted
    tainted_by   text[] not null default '{}',
    turn_id      uuid references orchestrator_turns(id) on delete set null,
    created_at   timestamptz not null default now()
);
create index mail_drafts_user on mail_drafts (user_id, created_at desc);

create table mail_sends (
    id              uuid primary key default gen_random_uuid(),
    proposal_id     uuid not null unique references proposals(id),
    user_id         uuid not null references users(id),
    account_id      uuid not null references mail_accounts(id) on delete cascade,
    device_id       uuid not null,  -- the device that tapped Send (signed; no FK so a revoked device keeps history)
    content_digest  bytea not null, -- sha256 of the card payload as approved (mail.send_digest)
    state           text not null default 'queued'
                        check (state in ('queued', 'sending', 'sent', 'failed', 'uncertain', 'refused')),
    message_id      text,
    error           text,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    sent_at         timestamptz
);
create index mail_sends_user on mail_sends (user_id, created_at desc);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on mail_drafts, mail_sends to uacc_app;
    end if;
end $$;
