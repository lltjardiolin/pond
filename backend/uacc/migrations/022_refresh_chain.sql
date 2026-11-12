-- Release 2 final review: one live refresh chain per connection. A grace rotation (connector_auth REFRESH_GRACE_S)
-- mints a sibling pair beside the real successor; grace_by records the sibling so that whichever of the two rotates
-- first can revoke the other's chain. Both look-ups (a token's parent, by replaced_by or grace_by) are indexed.
alter table connector_tokens add column grace_by bytea;
create index connector_tokens_replaced_by on connector_tokens (replaced_by) where replaced_by is not null;
create index connector_tokens_grace_by on connector_tokens (grace_by) where grace_by is not null;
