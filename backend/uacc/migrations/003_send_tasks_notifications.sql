-- Milestone 3: verified send path, task review, in-app notifications.

-- Sending is enabled per environment only after its H7-F evidence passes.
alter table integrations add column send_verified boolean not null default false;

alter table tasks add column message_command_id uuid references message_commands(id);
alter table tasks add column result_excerpt text;
alter table tasks add column native_run_id text;
alter table tasks add column decided_at timestamptz;
alter table tasks add column decision_reason text;

alter table message_commands add column native_status text;

create table notifications (
    id          bigserial primary key,
    user_id     uuid not null references users(id),
    kind        text not null check (kind in ('completion_reported', 'review_required', 'failure',
                                              'send_uncertain', 'connectivity_lost')),
    title       text not null,
    body        text not null default '',
    link        jsonb not null default '{}',
    dedupe_key  text not null unique,
    created_at  timestamptz not null default now(),
    read_at     timestamptz
);
create index notifications_unread on notifications (user_id, created_at desc) where read_at is null;
