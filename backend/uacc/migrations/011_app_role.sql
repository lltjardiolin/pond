-- Least-privilege runtime role (audit H1 phase 2). The app connects as uacc_app; migrations run as the owner.
do $$ begin
    if not exists (select 1 from pg_roles where rolname = 'uacc_app') then
        create role uacc_app login nosuperuser nocreatedb nocreaterole noinherit;
    end if;
end $$;
grant usage on schema public to uacc_app;
grant select, insert, update on all tables in schema public to uacc_app;
grant delete on webauthn_challenges, web_sessions to uacc_app;  -- periodic purge only
revoke update, delete, truncate on audit_log from uacc_app;      -- audit stays append-only
grant usage, select on all sequences in schema public to uacc_app;
alter default privileges in schema public grant select, insert, update on tables to uacc_app;
alter default privileges in schema public grant usage, select on sequences to uacc_app;
