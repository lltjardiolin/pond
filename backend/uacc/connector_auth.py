"""OAuth 2.1 for the Claude / ChatGPT connector: Pond is its own authorization server.

PondOAuthProvider implements the MCP SDK's OAuthAuthorizationServerProvider over Postgres, mirroring a
single-user sibling app's provider, but per user:

- register: only redirect URIs on the exact allowlist (settings.connector_redirect_uris); nothing stored otherwise.
- authorize: the redirect URI is checked against the allowlist again, then an unbound pending request is stored
  (10 min, 4-character short code) and the browser is sent to the public waiting page (WAIT_PATH on public_url).
- consent happens on the tailnet: a signed-in owner approves with the 10-minute passkey step-up (api/
  connection_routes.py). The approver becomes the connection's owner; every token carries that user.
- the waiting page polls waiting_status(); after approval it receives a single-use 60 s code once.
- tokens: access 1 h, refresh 30 d sliding and rotating. A refresh token used again after rotation, or a code used
  twice, revokes the whole connection. Revoking a connection stops all its tokens at once, and its queued or running
  ask tool questions (ON_REVOKE).
- one live refresh chain per connection: the 60 s grace may mint one sibling pair beside the real successor; the
  first of the two to rotate wins and the other chain's tokens are revoked (the connection stays).
- at most MAX_PENDING live pending requests at a time, MAX_PENDING_PER_IP of them per client IP; a newer one is
  refused (the mounted endpoint answers 429).

Every secret is random and stored only as SHA-256; a client's secret is Fernet-encrypted (the SDK compares it in
plaintext). PKCE S256 is enforced by the SDK (it refuses any other method).
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from contextvars import ContextVar
from time import monotonic
from urllib.parse import urlparse
from uuid import UUID

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, RegistrationError, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg_pool import AsyncConnectionPool

from . import audit, instance, vault
from .config import Settings

logger = logging.getLogger(__name__)

SCOPE = instance.get().connector_scope  # tokens already issued carry it: changing it signs connectors out
ACCESS_TTL_S = 3600
REFRESH_TTL = "30 days"
CODE_TTL_S = 60
PENDING_TTL_S = 600
MAX_PENDING = 10          # live pending requests, all clients together; a newer one is refused
MAX_PENDING_PER_IP = 3    # of those, per client IP, so one address cannot take every slot
PENDING_LIST_MAX = 10     # what Settings -> Connections lists (newest first)
# A refresh token already rotated may rotate once more within this many seconds (two requests raced with it): the
# second gets a sibling pair, and whichever of the two pairs rotates first revokes the other's chain, so the
# connection keeps one live chain (_drop_rival_chain). Later or repeated reuse revokes the connection.
REFRESH_GRACE_S = 60
DELIVERY_WINDOW = "5 minutes"  # an approved request's code must reach the waiting page within this
LAST_USED_EVERY = "1 minute"   # last_used_at is written at most this often per connection
PRUNE_EVERY_S = 3600
MAX_CLIENT_NAME = 100
WAIT_PATH = "/mcp/waiting"     # the public waiting page (served by Task 3): {public_url}/mcp/waiting?w=<token>
CODE_ALPHABET = "ACDEFHJKMNPRTUVWXY3479"  # no 0/O, 1/I/L, 2/Z, 5/S, 6/G, 8/B
# the connection's owner must still be an enabled owner for any token to work
_OWNER_OK = "(u.disabled_at is null and u.role = 'owner')"
APPS = {"claude.ai": "claude", "claude.com": "claude", "chatgpt.com": "chatgpt"}
# What a connection can do, for the consent screens (the MCP server in connector.py is the source of truth).
ASK_TOOL = instance.orchestrator_tool()  # the question tool, named after the orchestrator (instance.py)
CONNECTOR_TOOLS = ("search", "fetch", "agents_status", "tracker", "pending_cards", "recent_sessions",
                   "calendar", "save_document", "update_document", "request_from_agent", "remember", ASK_TOOL,
                   "message_agent")


# In-process hooks (connector.Runtime registers them). ON_REVOKE(connection_id) is told inside the revoking
# transaction and must not act there: Runtime.cancel_jobs cancels that connection's ask tool tasks only once the
# revocation has committed (a rolled-back revoke cancels nothing). ON_MINT(access_token) lets the /mcp pre-limiter
# know a valid token.
ON_REVOKE: list[Callable[[str], None]] = []
ON_MINT: list[Callable[[str], None]] = []
# Set by the mounted /mcp/authorize wrapper to {"ip": <client IP>}: authorize() counts that IP's pending requests
# (MAX_PENDING_PER_IP) and marks "full" when a cap refused the request; the wrapper then answers 429 instead of the
# SDK's error redirect.
PENDING_FULL: ContextVar[dict | None] = ContextVar("connector_pending_full", default=None)
PENDING_FULL_TEXT = "too many connection requests waiting; try again shortly"
JOB_REVOKED_TEXT = "This connection was revoked, so the question was stopped."


def _hook(hooks: list, value: str) -> None:
    for fn in list(hooks):
        try:
            fn(value)
        except Exception:  # a hook must never break a revocation or a token exchange
            logger.warning("connector hook failed", exc_info=True)


class PondAccessToken(AccessToken):
    """The SDK's access token plus whose it is: subject == user_id."""
    user_id: str
    connection_id: str
    app: str


class PondRefreshToken(RefreshToken):
    connection_id: str


class PondAuthorizationCode(AuthorizationCode):
    connection_id: str


def _h(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


def normalize_url(url: str) -> str:
    """Lowercase scheme and host, drop a trailing slash, so equal resources compare equal."""
    u = urlparse(url.strip())
    return f"{u.scheme.lower()}://{u.netloc.lower()}{u.path.rstrip('/')}"


def resource_url(settings: Settings) -> str:
    """The MCP resource (token audience) and issuer: {public_url}/mcp."""
    return normalize_url(settings.public_url.rstrip("/") + "/mcp")


def app_label(redirect_uri: str) -> str:
    return APPS.get((urlparse(redirect_uri).hostname or "").lower(), "other")


def _allowed(settings: Settings, uri: str) -> bool:
    return str(uri) in set(settings.connector_redirect_uris)


def _epoch(ts) -> int:
    return int(ts.timestamp())


def _random_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))


async def _mint(conn: AsyncConnection, connection_id, client_id: str, scopes: list[str], resource: str) -> OAuthToken:
    access, refresh, pair = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(8)
    await conn.execute(
        """insert into connector_tokens (token_hash, kind, connection_id, client_id, pair_id, scopes, resource,
                                         expires_at)
           values (%s, 'access', %s, %s, %s, %s, %s, now() + make_interval(secs => %s)),
                  (%s, 'refresh', %s, %s, %s, %s, %s, now() + %s::interval)""",
        (_h(access), connection_id, client_id, pair, " ".join(scopes), resource, ACCESS_TTL_S,
         _h(refresh), connection_id, client_id, pair, " ".join(scopes), resource, REFRESH_TTL))
    _hook(ON_MINT, access)
    return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL_S, scope=" ".join(scopes),
                      refresh_token=refresh)


async def revoke_connection(conn: AsyncConnection, connection_id, reason: str, *, actor_user_id=None,
                            device_id=None, by_client: bool = False) -> bool:
    """Mark the connection revoked and every token and unused code it holds dead. Audited: as the person who
    revoked it, or (by_client: code reuse, refresh reuse, the OAuth revoke endpoint) as the connector with no user
    actor. False if it was already revoked (or unknown)."""
    row = await (await conn.execute(
        """update connections set revoked_at = now(), revoked_reason = %s where id = %s and revoked_at is null
           returning id, user_id, client_id, app""", (reason, connection_id))).fetchone()
    if row is None:
        return False
    await conn.execute("update connector_tokens set revoked_at = now() where connection_id = %s and revoked_at is null",
                       (connection_id,))
    await conn.execute("update connector_codes set used_at = now() where connection_id = %s and used_at is null",
                       (connection_id,))
    # its ask tool questions end too: the queued ones never run, the running ones are cancelled (ON_REVOKE)
    await conn.execute(
        """update connector_jobs set status = 'failed', error = %s, updated_at = now()
           where connection_id = %s and status in ('queued', 'running')""", (JOB_REVOKED_TEXT, connection_id))
    _hook(ON_REVOKE, str(row["id"]))
    detail = {"reason": reason, "client_id": row["client_id"], "app": row["app"]}
    if by_client:
        actor_user_id, device_id = None, None
        detail |= {"actor": "connector", "connection_id": str(row["id"])}
    await audit.record(conn, action="connection.revoke", outcome="ok", actor_user_id=actor_user_id,
                       device_id=device_id, target=str(row["id"]), detail=detail)
    return True


class PondOAuthProvider:
    """The SDK's provider protocol over Postgres. Construct once with the app's pool and settings."""

    def __init__(self, pool: AsyncConnectionPool, settings: Settings):
        self.pool, self.settings = pool, settings
        self.resource = resource_url(settings)
        self._last_prune = 0.0

    async def _maybe_prune(self) -> None:
        """Tidy up at most once an hour, driven by the public endpoints a stranger could hammer."""
        if monotonic() - self._last_prune >= PRUNE_EVERY_S:
            self._last_prune = monotonic()
            async with self.pool.connection() as conn:
                await prune(conn)

    # --- clients --------------------------------------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                "select info, client_secret_ciphertext from connector_clients where client_id = %s",
                (client_id,))).fetchone()
        if row is None:
            return None
        info = dict(row["info"])
        if row["client_secret_ciphertext"] is not None:
            info["client_secret"] = vault.decrypt(row["client_secret_ciphertext"])
        return OAuthClientInformationFull.model_validate(info)

    async def _note_refused(self, client_info: OAuthClientInformationFull, uris: list[str]) -> None:
        """Make a refused registration visible: one audit row and one warning. Never raises (the 400 must stay a 400)."""
        shown = [u[:200] for u in uris[:5]]
        name = (client_info.client_name or "")[:100]
        logger.warning("connector register_refused: redirect_uris=%s client_name=%r", shown, name)
        try:
            async with self.pool.connection() as conn:
                await audit.record(conn, action="connection.register_refused", outcome="refused",
                                   detail={"actor": "connector", "redirect_uris": shown, "client_name": name})
        except Exception:
            logger.warning("connector register_refused: audit write failed", exc_info=True)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        bad = [u for u in uris if not _allowed(self.settings, u)]
        if not uris or bad:
            await self._note_refused(client_info, uris)
            raise RegistrationError("invalid_redirect_uri", f"redirect URI not allowed: {bad[0] if bad else 'none'}")
        info = client_info.model_dump(mode="json", exclude_none=True)
        # encrypted, not hashed: the SDK's client authentication compares the stored secret in plaintext
        secret = info.pop("client_secret", None)
        name = (info.get("client_name") or "An unnamed app")[:MAX_CLIENT_NAME]
        if "client_name" in info:
            info["client_name"] = name
        async with self.pool.connection() as conn:
            await conn.execute(
                """insert into connector_clients (client_id, info, client_name, client_secret_ciphertext)
                   values (%s, %s, %s, %s)""",
                (client_info.client_id, json.dumps(info), name, vault.encrypt(secret) if secret else None))
        await self._maybe_prune()

    # --- authorize: store an unbound pending request --------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        redirect = str(params.redirect_uri)
        if not _allowed(self.settings, redirect):
            raise AuthorizeError("invalid_request", "that redirect URI is no longer allowed")
        scopes = params.scopes or [SCOPE]  # the SDK applies default scopes only at registration
        if any(s != SCOPE for s in scopes):
            raise AuthorizeError("invalid_scope", f"only the '{SCOPE}' scope exists")
        if params.resource and normalize_url(params.resource) != self.resource:
            raise AuthorizeError("invalid_target", "that resource isn't this server")
        wait = secrets.token_urlsafe(32)
        data = {"state": params.state, "scopes": scopes, "code_challenge": params.code_challenge,
                "redirect_uri": redirect, "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "resource": self.resource}
        stored, full = False, False
        holder = PENDING_FULL.get()
        ip = holder.get("ip") if holder is not None else None  # the mounted endpoint's client IP
        async with self.pool.connection() as conn, conn.transaction():
            # one authorize at a time counts and inserts, so the cap holds under concurrency
            await conn.execute("select pg_advisory_xact_lock(hashtext('connector_requests'))")
            # free the codes of requests whose 10 minutes are up, then let the unique index catch any clash
            await conn.execute("update connector_requests set status = 'expired' "
                               "where status = 'pending' and expires_at <= now()")
            counts = await (await conn.execute(
                """select count(*) as n, count(*) filter (where client_ip = %s) as mine
                   from connector_requests where status = 'pending'""", (ip,))).fetchone()
            full = counts["n"] >= MAX_PENDING or (ip is not None and counts["mine"] >= MAX_PENDING_PER_IP)
            for _ in range(0 if full else 50):
                try:
                    async with conn.transaction():
                        await conn.execute(
                            """insert into connector_requests (wait_hash, client_id, short_code, params, expires_at,
                                                               client_ip)
                               values (%s, %s, %s, %s, now() + make_interval(secs => %s), %s)""",
                            (_h(wait), client.client_id, _random_code(), json.dumps(data), PENDING_TTL_S, ip))
                except UniqueViolation:
                    continue
                stored = True
                break
        if full:  # frozen SDK error: raised outside the context managers
            if holder is not None:
                holder["full"] = True
            logger.warning("connector authorize refused: pending cap reached (%d in all, %d per IP) "
                           "client_id=%s ip=%s", MAX_PENDING, MAX_PENDING_PER_IP, client.client_id[:80], ip)
            raise AuthorizeError("temporarily_unavailable", PENDING_FULL_TEXT)
        if not stored:
            raise AuthorizeError("temporarily_unavailable", PENDING_FULL_TEXT)
        await self._maybe_prune()
        return f"{self.settings.public_url.rstrip('/')}{WAIT_PATH}?w={wait}"

    async def waiting_status(self, wait: str) -> dict | None:
        """What the public waiting page shows (polled), or None for an unknown token:
        {client_name, short_code, status: pending|approved|denied|expired, expires_in, redirect_url}. Nothing about
        the tailnet (origin, request id): the poller is unauthenticated.
        On approval, redirect_url (the client's redirect with code + state) is given exactly once; later polls get
        None. An approval whose code was never collected within DELIVERY_WINDOW (or whose connection was revoked
        first) is 'expired' with timed_out: the client has to start again. On denial it is the client's redirect
        with error=access_denied."""
        async with self.pool.connection() as conn, conn.transaction():
            row = await (await conn.execute(
                """select r.*, c.client_name, greatest(0, extract(epoch from r.expires_at - now()))::int as left_s,
                          r.decided_at > now() - %s::interval as deliverable,
                          cn.revoked_at is not null as revoked
                   from connector_requests r join connector_clients c on c.client_id = r.client_id
                   left join connections cn on cn.id = r.connection_id
                   where r.wait_hash = %s for update of r""", (DELIVERY_WINDOW, _h(wait)))).fetchone()
            if row is None:
                return None
            p = row["params"]
            out = {"client_name": row["client_name"], "short_code": row["short_code"], "status": row["status"],
                   "expires_in": 0, "redirect_url": None, "timed_out": False}
            if row["status"] == "expired":
                pass
            elif row["status"] == "pending":
                if row["left_s"] <= 0:
                    out["status"] = "expired"
                else:
                    out["expires_in"] = row["left_s"]
            elif row["status"] == "denied":
                out["redirect_url"] = construct_redirect_uri(p["redirect_uri"], error="access_denied",
                                                             state=p["state"])
            elif row["delivered_at"] is not None:
                pass  # approved, and the code already went to the client
            elif not row["deliverable"] or row["revoked"]:
                out["status"], out["timed_out"] = "expired", True
            else:
                code = secrets.token_urlsafe(32)
                data = {k: p[k] for k in ("scopes", "code_challenge", "redirect_uri",
                                          "redirect_uri_provided_explicitly", "resource")}
                await conn.execute(
                    """insert into connector_codes (code_hash, request_id, connection_id, client_id, data, expires_at)
                       values (%s, %s, %s, %s, %s, now() + make_interval(secs => %s))""",
                    (_h(code), row["id"], row["connection_id"], row["client_id"], json.dumps(data), CODE_TTL_S))
                await conn.execute("update connector_requests set delivered_at = now() where id = %s", (row["id"],))
                out["redirect_url"] = construct_redirect_uri(p["redirect_uri"], code=code, state=p["state"])
        return out

    # --- codes ----------------------------------------------------------------------------------------------

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> PondAuthorizationCode | None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                f"""select k.*, cn.user_id, cn.revoked_at as conn_revoked, k.expires_at > now() and {_OWNER_OK} as live
                   from connector_codes k join connections cn on cn.id = k.connection_id join users u on u.id = cn.user_id
                   where k.code_hash = %s and k.client_id = %s""",
                (_h(authorization_code), client.client_id))).fetchone()
            if row is None:
                return None
            if row["used_at"] is not None:
                # a code presented twice: whoever holds it is not to be trusted with the connection either
                if row["conn_revoked"] is None:
                    await revoke_connection(conn, row["connection_id"], "code_reuse", by_client=True)
                return None
            if not row["live"] or row["conn_revoked"] is not None:
                return None
        d = row["data"]
        return PondAuthorizationCode(
            code=authorization_code, scopes=d["scopes"], expires_at=float(_epoch(row["expires_at"])),
            client_id=row["client_id"], code_challenge=d["code_challenge"], redirect_uri=d["redirect_uri"],
            redirect_uri_provided_explicitly=d["redirect_uri_provided_explicitly"], resource=d["resource"],
            subject=str(row["user_id"]), connection_id=str(row["connection_id"]))

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        # the SDK's errors are frozen dataclasses, which can't pass through a context manager: raise after it
        tokens = None
        async with self.pool.connection() as conn, conn.transaction():
            row = await (await conn.execute(
                f"""update connector_codes k set used_at = now() from connections cn, users u
                   where k.code_hash = %s and k.client_id = %s and k.used_at is null and k.expires_at > now()
                     and cn.id = k.connection_id and cn.revoked_at is null and u.id = cn.user_id and {_OWNER_OK}
                   returning k.connection_id, cn.user_id, cn.app""",
                (_h(authorization_code.code), client.client_id))).fetchone()
            if row is not None:
                tokens = await _mint(conn, row["connection_id"], client.client_id, authorization_code.scopes,
                                     authorization_code.resource or self.resource)
                await conn.execute("update connections set last_used_at = now() where id = %s", (row["connection_id"],))
                await audit.record(conn, action="connection.grant", outcome="ok", actor_user_id=row["user_id"],
                                   target=str(row["connection_id"]),
                                   detail={"client_id": client.client_id, "app": row["app"]})
        if tokens is None:
            raise TokenError("invalid_grant", "that code was already used or has expired")
        return tokens

    # --- refresh --------------------------------------------------------------------------------------------

    @staticmethod
    async def _drop_rival_chain(conn: AsyncConnection, row: dict) -> None:
        """Called while `row` (an unrotated refresh token) rotates. If it is one of a grace pair (its parent's real
        successor or the parent's grace sibling), it is the first of the two to rotate: the other one's chain
        (its refresh token and its pair's access token) is revoked, so a connection has one live chain. The caller
        has locked the parent row before the token's own, so two siblings rotating at once serialise."""
        parent = await (await conn.execute(
            """select token_hash, replaced_by, grace_by from connector_tokens
               where (replaced_by = %s or grace_by = %s) and kind = 'refresh' and grace_by is not null""",
            (row["token_hash"], row["token_hash"]))).fetchone()
        if parent is None:
            return
        rival = parent["grace_by"] if bytes(parent["replaced_by"]) == bytes(row["token_hash"]) else parent["replaced_by"]
        dropped = await (await conn.execute(
            """update connector_tokens set revoked_at = now()
               where token_hash = %s and revoked_at is null and replaced_at is null returning pair_id""",
            (rival,))).fetchone()
        if dropped is None:
            return
        await conn.execute("""update connector_tokens set revoked_at = now()
                              where pair_id = %s and kind = 'access' and revoked_at is null""", (dropped["pair_id"],))
        await audit.record(conn, action="connection.refresh_chain_dropped", outcome="ok",
                           target=str(row["connection_id"]),
                           detail={"actor": "connector", "connection_id": str(row["connection_id"]),
                                   "client_id": row["client_id"]})

    async def _reuse(self, conn: AsyncConnection, row: dict) -> None:
        """A rotated refresh token presented again outside the grace: treat the connection as stolen."""
        await audit.record(conn, action="connection.refresh_reuse", outcome="refused", target=str(row["connection_id"]),
                           detail={"actor": "connector", "connection_id": str(row["connection_id"]),
                                   "client_id": row["client_id"]})
        await revoke_connection(conn, row["connection_id"], "refresh_reuse", by_client=True)

    @staticmethod
    async def _in_grace(conn: AsyncConnection, row: dict) -> bool:
        """A replaced token may rotate again ONCE (one sibling pair: the race it exists for has two requesters),
        within REFRESH_GRACE_S of its rotation, and only while its successor is itself unrotated and live (so only
        the immediately previous token, never an older one). A separate statement, so it sees a successor
        committed by a concurrent rotation."""
        if row["grace_used_at"] is not None:
            return False
        r = await (await conn.execute(
            """select %s::timestamptz > now() - make_interval(secs => %s) and exists (
                   select 1 from connector_tokens s where s.token_hash = %s and s.replaced_at is null
                   and s.revoked_at is null and s.expires_at > now()) as ok""",
            (row["replaced_at"], REFRESH_GRACE_S, row["replaced_by"]))).fetchone()
        return bool(r["ok"])

    _REFRESH_SQL = f"""select t.*, cn.user_id, t.expires_at > now() as live,
                              cn.revoked_at is null and {_OWNER_OK} as usable
                       from connector_tokens t join connections cn on cn.id = t.connection_id
                       join users u on u.id = cn.user_id
                       where t.token_hash = %s and t.kind = 'refresh' and t.client_id = %s and t.revoked_at is null"""

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> PondRefreshToken | None:
        """No side effects: a rotated token loads too. Reuse is decided by exchange_refresh_token under its row lock,
        and the revoke endpoint (which loads with this) then revokes the connection as the client's own revoke."""
        async with self.pool.connection() as conn:
            row = await (await conn.execute(self._REFRESH_SQL, (_h(refresh_token), client.client_id))).fetchone()
        if row is None or not row["usable"] or not row["live"]:
            return None
        return PondRefreshToken(token=refresh_token, client_id=row["client_id"], scopes=row["scopes"].split(),
                               expires_at=_epoch(row["expires_at"]), resource=row["resource"],
                               subject=str(row["user_id"]), connection_id=str(row["connection_id"]))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        tokens = None
        async with self.pool.connection() as conn, conn.transaction():
            # lock order is parent, then the token: two grace siblings rotating at once queue on their shared
            # parent instead of deadlocking on each other (_drop_rival_chain)
            await conn.execute("""select 1 from connector_tokens where (replaced_by = %s or grace_by = %s)
                                  and kind = 'refresh' for update""", (_h(refresh_token.token),) * 2)
            # the row lock serialises concurrent refreshes of one token; the loser sees the winner's rotation
            row = await (await conn.execute(self._REFRESH_SQL + " for update of t",
                                            (_h(refresh_token.token), client.client_id))).fetchone()
            if row is not None and row["usable"] and row["live"]:
                if row["replaced_at"] is None or await self._in_grace(conn, row):
                    if row["replaced_at"] is None:
                        await self._drop_rival_chain(conn, row)
                    await conn.execute(
                        """update connector_tokens set revoked_at = now()
                           where pair_id = %s and kind = 'access' and revoked_at is null""", (row["pair_id"],))
                    tokens = await _mint(conn, row["connection_id"], client.client_id,
                                         scopes or row["scopes"].split(), row["resource"])
                    if row["replaced_at"] is None:
                        await conn.execute(
                            "update connector_tokens set replaced_at = now(), replaced_by = %s where token_hash = %s",
                            (_h(tokens.refresh_token), row["token_hash"]))
                    else:  # the one grace use: a sibling pair; the successor link stays, the sibling is noted
                        await conn.execute(
                            "update connector_tokens set grace_used_at = now(), grace_by = %s where token_hash = %s",
                            (_h(tokens.refresh_token), row["token_hash"]))
                    await conn.execute("update connections set last_used_at = now() where id = %s",
                                       (row["connection_id"],))
                else:
                    await self._reuse(conn, row)
        if tokens is None:
            raise TokenError("invalid_grant", "that refresh token is no longer valid")
        return tokens

    # --- access ---------------------------------------------------------------------------------------------

    async def load_access_token(self, token: str) -> PondAccessToken | None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                f"""select t.*, cn.user_id, cn.app from connector_tokens t
                   join connections cn on cn.id = t.connection_id join users u on u.id = cn.user_id
                   where t.token_hash = %s and t.kind = 'access' and t.revoked_at is null and t.expires_at > now()
                     and t.resource = %s and cn.revoked_at is null and {_OWNER_OK}""",
                (_h(token), self.resource))).fetchone()
            if row is None:
                return None
            await conn.execute(
                """update connections set last_used_at = now()
                   where id = %s and (last_used_at is null or last_used_at < now() - %s::interval)""",
                (row["connection_id"], LAST_USED_EVERY))
        return PondAccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"].split(),
                              expires_at=_epoch(row["expires_at"]), resource=row["resource"],
                              subject=str(row["user_id"]), user_id=str(row["user_id"]),
                              connection_id=str(row["connection_id"]), app=row["app"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """RFC 7009 from the client (e.g. the user removed the connector): the whole connection goes."""
        async with self.pool.connection() as conn, conn.transaction():
            row = await (await conn.execute("select connection_id from connector_tokens where token_hash = %s",
                                            (_h(token.token),))).fetchone()
            if row is not None:
                await revoke_connection(conn, row["connection_id"], "oauth", by_client=True)


# --- the tailnet side: pending requests and connections (api/connection_routes.py) --------------------------------

class RequestNotFound(Exception):
    """Unknown or expired request."""


class RequestDecided(Exception):
    """Already approved or denied: it cannot be decided again, by anyone. Carries how and when (server time)."""

    def __init__(self, status: str | None = None, decided_at=None):
        super().__init__(status)
        self.status = status
        self.decided_at = decided_at

    def view(self) -> dict:
        return {"status": self.status, "decided_at": self.decided_at.isoformat() if self.decided_at else None}


def _pending_view(row: dict) -> dict:
    p = row["params"]
    return {"id": str(row["id"]), "client_name": row["client_name"], "short_code": row["short_code"],
            "app": app_label(p["redirect_uri"]), "redirect_host": urlparse(p["redirect_uri"]).hostname,
            "created_at": row["created_at"].isoformat(), "expires_in": row["left_s"],
            "consent_path": f"/connect?req={row['id']}", "tools": list(CONNECTOR_TOOLS)}


_REQUEST_SQL = """select r.*, c.client_name, greatest(0, extract(epoch from r.expires_at - now()))::int as left_s,
                         r.expires_at > now() as live
                  from connector_requests r join connector_clients c on c.client_id = r.client_id"""


async def get_request(conn: AsyncConnection, req_id: UUID) -> dict:
    """A request still waiting for an answer. RequestNotFound if unknown or expired, RequestDecided if answered."""
    row = await (await conn.execute(_REQUEST_SQL + " where r.id = %s", (req_id,))).fetchone()
    if row is None or row["status"] == "expired" or (row["status"] == "pending" and not row["live"]):
        raise RequestNotFound
    if row["status"] != "pending":
        raise RequestDecided(row["status"], row["decided_at"])
    return _pending_view(row)


async def list_pending(conn: AsyncConnection) -> list[dict]:
    """The newest live pending requests (at most PENDING_LIST_MAX). They are unbound until approved, so every owner
    sees them."""
    rows = await (await conn.execute(
        _REQUEST_SQL + " where r.status = 'pending' and r.expires_at > now() order by r.created_at desc limit %s",
        (PENDING_LIST_MAX,))).fetchall()
    return [_pending_view(r) for r in rows]


async def _decide(conn: AsyncConnection, req_id: UUID) -> dict:
    row = await (await conn.execute(_REQUEST_SQL + " where r.id = %s for update of r", (req_id,))).fetchone()
    if row is None or row["status"] == "expired" or (row["status"] == "pending" and not row["live"]):
        raise RequestNotFound
    if row["status"] != "pending":
        raise RequestDecided(row["status"], row["decided_at"])
    return row


class DeviceRefused(Exception):
    """The approving device may not approve: removed, or its passkey is under 24 h old (the card rule)."""


async def check_device(conn: AsyncConnection, device_id, *, lock: bool = False) -> None:
    """The fresh-device rule cards have (proposal_routes._check_device): a passkey added in the last 24 h cannot
    approve a connection. With lock, the device row is held (for share) until the transaction ends, so a concurrent
    removal of the device waits and then sees (and revokes) the new connection."""
    dev = await (await conn.execute(
        "select approve_after, approve_after > now() as fresh from devices where id = %s and revoked_at is null"
        + (" for share" if lock else ""), (device_id,))).fetchone()
    if dev is None:
        raise DeviceRefused("this device was removed from Pond; sign in on a current device")
    if dev["fresh"]:
        raise DeviceRefused("this passkey was added recently and can approve connections after "
                            f"{dev['approve_after']:%Y-%m-%d %H:%M} UTC; use an older device")


async def approve(conn: AsyncConnection, req_id: UUID, *, user_id, device_id=None) -> dict:
    """The approver becomes the owner: creates the connection and binds the request to it. The caller has checked
    the passkey step-up. Run inside a transaction. DeviceRefused if the approving device may not approve."""
    if device_id is not None:
        await check_device(conn, device_id, lock=True)
    row = await _decide(conn, req_id)
    p = row["params"]
    app = app_label(p["redirect_uri"])
    c = await (await conn.execute(
        """insert into connections (user_id, client_id, client_name, app, redirect_uri) values (%s, %s, %s, %s, %s)
           returning id, created_at""",
        (user_id, row["client_id"], row["client_name"], app, p["redirect_uri"]))).fetchone()
    decided = await (await conn.execute(
        """update connector_requests set status = 'approved', decided_by = %s, decided_device_id = %s,
               decided_at = now(), connection_id = %s where id = %s returning decided_at""",
        (user_id, device_id, c["id"], req_id))).fetchone()
    await audit.record(conn, action="connection.approve", outcome="ok", actor_user_id=user_id, device_id=device_id,
                       target=str(c["id"]), detail={"request_id": str(req_id), "client_id": row["client_id"],
                                                    "app": app, "short_code": row["short_code"]})
    return {"connection_id": str(c["id"]), "client_name": row["client_name"], "app": app,
            "created_at": c["created_at"].isoformat(), "decided_at": decided["decided_at"].isoformat()}


async def deny(conn: AsyncConnection, req_id: UUID, *, user_id, device_id=None) -> str:
    """Ends the request: the waiting page sends the client back with access_denied. Run inside a transaction.
    Returns when it was denied (server time, ISO)."""
    row = await _decide(conn, req_id)
    decided = await (await conn.execute(
        """update connector_requests set status = 'denied', decided_by = %s, decided_device_id = %s,
               decided_at = now() where id = %s returning decided_at""", (user_id, device_id, req_id))).fetchone()
    await audit.record(conn, action="connection.deny", outcome="ok", actor_user_id=user_id, device_id=device_id,
                       target=str(req_id), detail={"client_id": row["client_id"],
                                                   "app": app_label(row["params"]["redirect_uri"])})
    return decided["decided_at"].isoformat()


async def list_connections(conn: AsyncConnection, user_id) -> list[dict]:
    """This person's live (not revoked) connections, newest first. One approved but never completed (no token was
    ever issued) is left out once no code can reach the client any more (delivery window + code TTL)."""
    rows = await (await conn.execute(
        """select id, client_name, app, created_at, last_used_at, revoked_at from connections c
           where user_id = %s and revoked_at is null
             and (exists (select 1 from connector_tokens t where t.connection_id = c.id)
                  or created_at > now() - %s::interval - make_interval(secs => %s))
           order by created_at desc""", (user_id, DELIVERY_WINDOW, CODE_TTL_S))).fetchall()
    return [{"id": str(r["id"]), "client_name": r["client_name"], "app": r["app"],
             "created_at": r["created_at"].isoformat(),
             "last_used_at": r["last_used_at"].isoformat() if r["last_used_at"] else None,
             "revoked_at": None} for r in rows]


async def revoke_own(conn: AsyncConnection, user_id, connection_id: UUID, *, device_id=None) -> bool:
    """Revoke one of this person's connections. False if it is not theirs, unknown or already revoked."""
    mine = await (await conn.execute(
        "select 1 from connections where id = %s and user_id = %s and revoked_at is null",
        (connection_id, user_id))).fetchone()
    if mine is None:
        return False
    return await revoke_connection(conn, connection_id, "user", actor_user_id=user_id, device_id=device_id)


async def prune(conn: AsyncConnection) -> None:
    """Drop old requests and codes, long-dead tokens, and clients registered over a day ago that never connected."""
    await conn.execute("delete from connector_codes where expires_at < now() - interval '1 day'")
    await conn.execute(
        """delete from connector_requests where expires_at < now() - interval '1 day'
           and id not in (select request_id from connector_codes)""")
    await conn.execute(
        """delete from connector_tokens where expires_at < now() - interval '30 days'
           or revoked_at < now() - interval '30 days'""")
    await conn.execute(
        """delete from connector_clients cl where created_at < now() - interval '1 day'
           and not exists (select 1 from connections cn where cn.client_id = cl.client_id)
           and not exists (select 1 from connector_requests r where r.client_id = cl.client_id)""")
