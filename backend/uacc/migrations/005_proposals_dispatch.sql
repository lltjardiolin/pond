-- Orchestrator proposals, owner approval with passkey step-up, dispatch of a task to a company's main agent.
-- Decisions: Fable 2026-10-14 (new session per task, per-approval Face ID, 24 h expiry, caps).

alter table integrations add column main_profile text;

-- A command may now open a NEW native session (dispatch) instead of continuing an existing one.
alter table message_commands alter column session_id drop not null;
alter table message_commands add column integration_id text;
alter table message_commands add column profile_key text;
alter table message_commands add column mode text not null default 'session'
    check (mode in ('session', 'new_session', 'openclaw_cli'));
alter table message_commands add column session_key text;
alter table message_commands add column raw_result jsonb;
update message_commands c set integration_id = s.integration_id, profile_key = s.profile_key
    from sessions s where s.id = c.session_id;

create table proposals (
    id                 uuid primary key default gen_random_uuid(),
    user_id            uuid not null references users(id),
    turn_id            uuid not null references orchestrator_turns(id),
    integration_id     text not null,
    profile_key        text not null,
    title              text not null,
    instructions       text not null,
    rationale          text not null default '',
    evidence_ids       jsonb not null default '[]',
    nonce_hash         bytea not null,
    nonce_ciphertext   bytea not null,
    status             text not null default 'proposed'
                       check (status in ('proposed', 'approved', 'dismissed', 'expired', 'refused')),
    refusal_reason     text,
    expires_at         timestamptz not null,
    decided_at         timestamptz,
    decided_device_id  uuid references devices(id),
    task_id            uuid references tasks(id),
    created_at         timestamptz not null default now()
);
create index proposals_open on proposals (user_id, created_at desc) where status = 'proposed';

alter table tasks add column proposal_id uuid references proposals(id);
alter table tasks add column title text;

alter table webauthn_challenges drop constraint webauthn_challenges_purpose_check;
alter table webauthn_challenges add constraint webauthn_challenges_purpose_check
    check (purpose in ('register', 'login', 'approve'));
alter table webauthn_challenges add column proposal_id uuid references proposals(id);
