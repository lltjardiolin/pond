-- Release 2 last fix round: each client IP may hold at most connector_auth.MAX_PENDING_PER_IP of the live pending
-- connection requests, so one address cannot fill every slot. The address is the one Caddy forwarded (uvicorn
-- trusts X-Forwarded-For only from 127.0.0.1); null for requests made before this column or outside HTTP.
alter table connector_requests add column client_ip text;
create index connector_requests_pending_ip on connector_requests (client_ip) where status = 'pending';
