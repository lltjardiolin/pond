-- Smart memory: no small storage cap; each question gets pinned notes plus the notes relevant to it.
alter table orchestrator_memory add column pinned boolean not null default false;
alter table orchestrator_memory add column search tsvector
    generated always as (to_tsvector('english', content)) stored;
create index orchestrator_memory_search on orchestrator_memory using gin (search) where status = 'active';

-- Which notes were sent with each answer, so the owner can see what the orchestrator was told.
alter table orchestrator_turns add column memory_ids uuid[] not null default '{}';
