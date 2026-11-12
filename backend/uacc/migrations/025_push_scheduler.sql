-- Release 3 foundation: phone push (Web Push), its outbox and per-person settings, and the daily automation run log.
--
-- push_subscriptions: one row per browser push endpoint, tied to the device that turned push on; removing the
-- device deletes its rows (auth.revoke_device). A 404/410 from the push service deletes the row too.
-- push_outbox: one row per in-app notification, kind only (never title, body or link); push.flush batches a
-- person's unsent rows into one push of counts.
-- push_prefs: quiet hours (local time; start > end crosses midnight), per-kind on/off ({"card": false}) and a
-- temporary mute.
-- automation_runs: one row per daily automation per person per local date. The primary key is the run key:
-- a restart can never run the same automation twice on one day.
create table push_subscriptions (
    id            bigserial primary key,
    user_id       uuid not null references users(id),
    device_id     uuid not null references devices(id),
    endpoint      text not null unique check (length(endpoint) <= 1024),
    p256dh        text not null check (length(p256dh) <= 200),
    auth          text not null check (length(auth) <= 100),
    created_at    timestamptz not null default now(),
    last_ok_at    timestamptz,
    failed_count  integer not null default 0
);
create index push_subscriptions_user on push_subscriptions (user_id);
create index push_subscriptions_device on push_subscriptions (device_id);

create table push_outbox (
    id          bigserial primary key,
    user_id     uuid not null references users(id),
    kind        text not null,
    created_at  timestamptz not null default now(),
    sent_at     timestamptz
);
create index push_outbox_unsent on push_outbox (user_id, created_at) where sent_at is null;

create table push_prefs (
    user_id      uuid primary key references users(id),
    quiet_start  time not null default '21:00',
    quiet_end    time not null default '06:30',
    kinds        jsonb not null default '{}',
    muted_until  timestamptz,  -- "Mute 1 hour" from a notification: pushes wait until then
    updated_at   timestamptz not null default now()
);

create table automation_runs (
    automation   text not null,
    user_id      uuid not null references users(id),
    run_date     date not null,
    started_at   timestamptz not null default now(),
    finished_at  timestamptz,
    status       text not null default 'running'
                 check (status in ('running', 'ok', 'failed', 'missed', 'interrupted')),
    primary key (automation, user_id, run_date)
);

alter table notifications drop constraint notifications_kind_check;
alter table notifications add constraint notifications_kind_check
    check (kind in ('completion_reported', 'review_required', 'failure', 'send_uncertain', 'connectivity_lost',
                    'security', 'reminder', 'agent_reply', 'card', 'morning_plan', 'evening_report', 'mail_vip'));

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on push_subscriptions, push_outbox, push_prefs, automation_runs to uacc_app;
        grant delete on push_subscriptions, push_outbox to uacc_app;
        grant usage, select on push_subscriptions_id_seq, push_outbox_id_seq to uacc_app;
    end if;
end $$;
