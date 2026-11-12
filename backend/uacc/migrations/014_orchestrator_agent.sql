-- Acting orchestrator (release 1). Every dispatch now records, and signs, who authorised it and its effect class:
-- 'owner' (a Sessions-screen send), 'card' (an approved proposal) or 'orchestrator' (sent by the orchestrator
-- itself, internal effect only). Null = a row from before this migration, signed the old way.
alter table message_commands add column authority text check (authority in ('owner', 'card', 'orchestrator'));
alter table message_commands add column effect text
    check (effect in ('read', 'internal', 'external', 'spend', 'destructive', 'connect'));
create index message_commands_agent_busy on message_commands (integration_id, profile_key)
    where state = 'sent' and authority in ('orchestrator', 'card');

-- Tasks the orchestrator started are tracked to an outcome it can follow up on.
alter table tasks add column origin text not null default 'proposal' check (origin in ('proposal', 'orchestrator'));
alter table tasks add column thread_id uuid references orchestrator_threads(id);
alter table tasks add column tracker_state text
    check (tracker_state in ('sent', 'replied', 'done', 'stuck', 'failed', 'declined'));
alter table tasks add column nudge_count int not null default 0;

alter table proposals add column effect text
    check (effect in ('read', 'internal', 'external', 'spend', 'destructive', 'connect'));
alter table proposals add column reason text;
alter table proposals add column taint_source text;
alter table proposals add column batch_id uuid;
alter table proposals add column thread_id uuid;

alter table orchestrator_turns add column steps jsonb not null default '[]';
alter table llm_providers add column oauth_token_ciphertext bytea;
alter table users add column personal_terms_ciphertext bytea;

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on message_commands, tasks, proposals, orchestrator_turns, llm_providers, users
            to uacc_app;
    end if;
end $$;
