-- Environments that are shown for health only (no key, no session access), e.g. NORTHWIND before R2.
alter table integrations add column status_only boolean not null default false;
