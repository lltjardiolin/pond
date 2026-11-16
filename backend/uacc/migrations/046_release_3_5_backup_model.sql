-- Release 3.5 Task 5: one backup model per owner, which answers an orchestrator turn when the main model fails and the failed
-- attempt changed nothing. The default provider is never the backup (the API refuses it and clears the flag when a
-- backup becomes the default); a removed provider no longer counts, so the index covers only rows still in use.
-- The table-level grants on llm_providers (011, 014) cover the new column.
alter table llm_providers add column is_backup boolean not null default false;
create unique index llm_one_backup on llm_providers (user_id) where is_backup and disabled_at is null;
