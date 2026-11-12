-- Orchestrator (R1: read-only, evidence-bound Q&A with the owner's own model).

create table llm_providers (
    id                  uuid primary key default gen_random_uuid(),
    user_id             uuid not null references users(id),
    kind                text not null check (kind in ('anthropic', 'openai', 'xai', 'minimax', 'gemini', 'ollama')),
    label               text not null,
    model               text not null,
    base_url            text,
    api_key_ciphertext  bytea,
    key_last4           text,
    is_default          boolean not null default false,
    created_at          timestamptz not null default now(),
    disabled_at         timestamptz
);
create unique index llm_one_default on llm_providers (user_id) where is_default and disabled_at is null;

create table orchestrator_turns (
    id                  uuid primary key default gen_random_uuid(),
    user_id             uuid not null references users(id),
    device_id           uuid references devices(id),
    provider_id         uuid references llm_providers(id),
    model               text not null,
    question            text not null,
    answer              text,
    stop_reason         text,
    citations           jsonb not null default '[]',
    invalid_citations   jsonb not null default '[]',
    evidence_count      integer not null default 0,
    usage               jsonb not null default '{}',
    error               text,
    created_at          timestamptz not null default now()
);
create index orchestrator_turns_recent on orchestrator_turns (user_id, created_at desc);
