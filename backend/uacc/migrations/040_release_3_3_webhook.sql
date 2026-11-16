-- Release 3.3 Task 9 (spec 17.0a): the `webhook` runtime (an outside bot).
-- webhook_replies: one reply capability per task sent to a webhook agent. The token (32 random bytes, base64url) goes
-- out in the signed POST and is stored only as its SHA-256; it is valid for 7 days and accepted once (used_at, Task 10).
create table webhook_replies (
    task_id         uuid primary key references tasks(id),
    integration_id  text not null,
    token_hash      bytea not null,
    expires_at      timestamptz not null,
    used_at         timestamptz,
    created_at      timestamptz not null default now()
);

-- webhook_contract_sha256: registry.webhook_config_hash of the webhook block when Task 10's Test connection round trip
-- passed; the contract is `ok` only while the configured block still has that hash. webhook_last_ok_at: the last 2xx
-- answer to a POST (an agent without a health_url is online for 24 h after it).
alter table integrations add column webhook_contract_sha256 text, add column webhook_last_ok_at timestamptz;

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on webhook_replies to uacc_app;
    end if;
end $$;
