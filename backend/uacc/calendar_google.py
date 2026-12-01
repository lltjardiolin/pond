"""Release 3.8: Pond's Google client (OAuth with state + PKCE, the sealed refresh token, the Calendar REST calls).

Pond has its own Google OAuth app ("Web application" client), pasted once by an owner; the secret is sealed with
vault.encrypt. Each user connects their own calendar:

- `start_auth` makes a single-use `state` (random 32 bytes; only its SHA-256 hash is stored, with the user, the
  device and the sealed PKCE verifier, for 10 minutes) and answers Google's consent URL (offline access, consent
  prompt, S256 challenge).
- Google redirects the browser to CALLBACK_PATH. The session cookie is SameSite=Strict and does not come back on that
  cross-site redirect, so `finish_auth` authenticates by the state alone: used once (marked used before Google is
  asked, so a replay never reaches Google), not expired, its user still enabled and not outside-hosted, its device
  not revoked. The code is exchanged at the token endpoint (form body), the refresh token sealed, and the primary
  calendar's id read as the connection's Google email.
- `access_token` keeps access tokens in memory only, refreshing 60 s before expiry; Google's `invalid_grant` (and
  `invalid_client` / `unauthorized_client`: a token Pond's current app cannot use) marks the connection 'reconnect'.
  Any other failed refresh is remembered for REFRESH_BACKOFF_S per person, so a broken app does not hammer Google.
- `call` makes a Calendar call with the bearer token (one retry after a 401, with a fresh token) and maps the status
  to a GoogleError code.

Release 3.10 Task 8: the same connection may also hold Drive (`drive.file` only),
added by incremental consent: `start_auth(drive=True)` asks the calendar's two scopes plus DRIVE_SCOPE and records
`wants_drive` on the state; `finish_auth` checks the calendar scopes always and Drive when it was asked, stores the
scopes granted (`calendar_connections.scopes`), and a reconnect to the same Google account with status ok keeps the
calendar's sync state. The Drive client is drive_google.py.

Every request goes through HTTP (set by main to `outbound.client(settings, public_hosts=GOOGLE_HOSTS)`: those two
hosts only, port 443, public addresses, no redirects); tests replace it with a FakeGoogle. No token, secret or code
is ever logged, audited or returned: errors carry a code and plain words only, never Google's body, and httpx errors
are re-raised `from None` (their message may name the request). uvicorn's access log line for the callback loses its
query string (AccessLogRedaction).
"""
import hashlib
import logging
import re
import secrets as pysecrets
import time
from base64 import urlsafe_b64encode
from urllib.parse import urlencode
from uuid import UUID

import httpx
import psycopg

from . import audit, instance, vault

log = logging.getLogger("uacc.calendar")

HTTP: httpx.AsyncClient | None = None
# The app's pool (set by main): the 'reconnect' mark and a rotated refresh token are written on their own committed
# connection, so a caller's rollback does not undo them.
POOL = None
GOOGLE_HOSTS = ("oauth2.googleapis.com", "www.googleapis.com")
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API_BASE = "https://www.googleapis.com"
SCOPES = ("https://www.googleapis.com/auth/calendar.events",
          "https://www.googleapis.com/auth/calendar.calendarlist.readonly")
CALENDAR_SCOPES = SCOPES
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"  # the least Drive permission: only files Pond made
DRIVE_NOT_GRANTED = "Google did not grant Drive access; tap Connect again and allow Drive"
DRIVE_NOT_CONNECTED = "Drive is not connected. Connect it in Settings → Google."
# Set by the Drive save (Release 3.10 Task 9): called with the user id after a callback that left Drive connected, so
# the deliveries waiting for Drive are saved. Never raises into the callback.
on_drive_connected = None
CALLBACK_PATH = "/api/v2/calendar/google/callback"
TIMEOUT_S = 10
STATE_MINUTES = 10
REFRESH_EARLY_S = 60
REFRESH_BACKOFF_S = 120  # a failed refresh (not a dead grant) is answered from memory this long (calendar.STALE_S)
# the token endpoint's answers that mean this refresh token can never work again with Pond's current app
DEAD_GRANT_ERRORS = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})
FIELD_MAX = 200  # client id and secret lengths accepted from the owner's form
STATE_WORDS = "This Connect link is no longer valid; tap Connect again."
BROWSER_COOKIE = "uacc_calendar_connect"  # SameSite=Lax, Path=CALLBACK_PATH: binds the callback to Connect's browser

CODES = frozenset({"invalid_grant", "not_found", "precondition", "forbidden", "gone", "unavailable", "bad_request"})
WORDS = {
    "invalid_grant": "Google access ended. Connect again in Settings → Google.",
    "not_found": "Google has no such event or calendar.",
    "precondition": f"The event changed in Google since this card was made; ask {instance.orchestrator()} again.",
    "forbidden": "Google refused this: Pond may only change events you organize.",
    "gone": "Google asked Pond to read the calendar again from the start.",
    "unavailable": "Google did not answer; try again in a minute.",
    "bad_request": "Google could not do this request.",
}
_API_PATH = re.compile(r"/calendar/v3/[A-Za-z0-9._~%@/+-]+")

# user_id -> (access token, monotonic expiry). Memory only: a restart asks Google again.
_TOKENS: dict[UUID, tuple[str, float]] = {}
# user_id -> (monotonic time, the GoogleError) of the last failed refresh that was not a dead grant (final fix R-2)
_REFRESH_FAILED: dict[UUID, tuple[float, "GoogleError"]] = {}


class GoogleError(Exception):
    """`code` is one of CODES; `words` is plain English for a person (never Google's body). `status` is Google's HTTP
    status when there was one (a 409 "already exists" is code bad_request, status 409)."""

    def __init__(self, code: str, words: str | None = None, *, status: int | None = None):
        if code not in CODES:
            raise ValueError(f"unknown Google error code {code!r}")
        self.code, self.words, self.status = code, words or WORDS[code], status
        super().__init__(f"{code}: {self.words}")


class DriveNotGranted(GoogleError):
    """Release 3.10 Task 12: finish_auth's refusal when the calendar was granted and Drive, asked for, was not. The
    callback tells it apart by its class (never by matching its words)."""

    def __init__(self):
        super().__init__("forbidden", DRIVE_NOT_GRANTED)


class StateError(GoogleError):
    """The callback's state is unknown, used or expired, or its browser, user or device no longer stands."""

    def __init__(self):
        super().__init__("bad_request", STATE_WORDS)


def clear_cache(user_id: UUID | None = None) -> None:
    """Forget the access tokens (of one person, or all) and any remembered refresh failure."""
    if user_id is None:
        _TOKENS.clear()
        _REFRESH_FAILED.clear()
    else:
        _TOKENS.pop(user_id, None)
        _REFRESH_FAILED.pop(user_id, None)


def redirect_uri(settings) -> str:
    return settings.origin.rstrip("/") + CALLBACK_PATH


def _sha(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _client() -> httpx.AsyncClient:
    if HTTP is None:
        raise GoogleError("unavailable")
    return HTTP


async def _send(method: str, url: str, *, timeout: float = TIMEOUT_S, **kw) -> httpx.Response:
    """One request to Google. Any httpx error (a timeout, a dropped connection) becomes `unavailable` with no request
    text attached."""
    try:
        return await _client().request(method, url, timeout=timeout, **kw)
    except httpx.HTTPError:
        raise GoogleError("unavailable") from None


def _json(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        raise GoogleError("unavailable") from None
    if not isinstance(body, dict):
        raise GoogleError("unavailable")
    return body


def _status_error(status: int) -> GoogleError:
    if status == 401:  # still refused with a fresh token
        return GoogleError("forbidden", "Google refused Pond's access; connect again in Settings → Google.",
                           status=status)
    if status == 403:
        return GoogleError("forbidden", status=status)
    if status == 404:
        return GoogleError("not_found", status=status)
    if status == 410:
        return GoogleError("gone", status=status)
    if status == 412:
        return GoogleError("precondition", status=status)
    if status == 429 or status >= 500:
        return GoogleError("unavailable", status=status)
    return GoogleError("bad_request", status=status)


# --- Pond's Google app ---------------------------------------------------------------------------------------------

async def get_app(conn) -> dict | None:
    """{client_id, secret} (the secret decrypted), or None when no owner set the app yet."""
    row = await (await conn.execute("select client_id, secret_ciphertext from google_oauth_client")).fetchone()
    if row is None:
        return None
    return {"client_id": row["client_id"], "secret": vault.decrypt(row["secret_ciphertext"])}


async def app_client_id(conn) -> str | None:
    """The client id alone (no decryption): whether the app is configured, and its hint."""
    row = await (await conn.execute("select client_id from google_oauth_client")).fetchone()
    return row["client_id"] if row else None


async def set_app(conn, client_id: str, secret: str, actor) -> None:
    await conn.execute(
        """insert into google_oauth_client (id, client_id, secret_ciphertext, updated_by, updated_at)
           values (true, %s, %s, %s, now())
           on conflict (id) do update set client_id = excluded.client_id, secret_ciphertext = excluded.secret_ciphertext,
               updated_by = excluded.updated_by, updated_at = now()""",
        (client_id, vault.encrypt(secret), actor))


# --- OAuth ---------------------------------------------------------------------------------------------------------

async def start_auth(conn, settings, user_id: UUID, device_id: UUID, *, browser: str = "",
                     drive: bool = False) -> str:
    """Google's consent URL for this user and device; stores the state's hash, the hash of `browser` (the random value
    the route sets in BROWSER_COOKIE), the sealed PKCE verifier and whether Drive was asked (`drive`: the calendar's
    scopes plus DRIVE_SCOPE; include_granted_scopes adds it to the grant the person already has)."""
    if not browser:
        raise ValueError("start_auth needs the browser binding value")
    app = await app_client_id(conn)
    if app is None:
        raise GoogleError("bad_request", "Calendar is not set up yet: an owner adds Pond's Google app first.")
    state = pysecrets.token_urlsafe(32)
    verifier = pysecrets.token_urlsafe(64)  # 86 characters (RFC 7636: 43-128)
    challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    await conn.execute("delete from calendar_oauth_states where user_id = %s and (used_at is not null or "
                       "expires_at < now())", (user_id,))
    await conn.execute(
        """insert into calendar_oauth_states (state_hash, user_id, device_id, browser_hash, verifier_ciphertext,
                                              expires_at, wants_drive)
           values (%s, %s, %s, %s, %s, now() + make_interval(mins => %s), %s)""",
        (_sha(state), user_id, device_id, _sha(browser), vault.encrypt(verifier), STATE_MINUTES, bool(drive)))
    params = {"client_id": app, "redirect_uri": redirect_uri(settings), "response_type": "code",
              "scope": " ".join((*CALENDAR_SCOPES, DRIVE_SCOPE) if drive else CALENDAR_SCOPES),
              "access_type": "offline", "prompt": "consent",
              "include_granted_scopes": "true", "code_challenge": challenge, "code_challenge_method": "S256",
              "state": state}
    return AUTH_URL + "?" + urlencode(params)


async def use_state(conn, state: str, browser: str | None = "") -> dict | None:
    """Mark the state used and answer its row ({user_id, device_id, verifier_ciphertext}) when it was unused, unexpired,
    came back to the browser that tapped Connect (`browser`, the BROWSER_COOKIE value, hashes to its browser_hash), and
    its user (enabled, not outside-hosted) and device (not revoked) still stand; otherwise None. Runs (and commits)
    before Google is asked, so a state is spent even when the exchange then fails or the browser does not match."""
    if not state or len(state) > 200:
        return None
    async with conn.transaction():  # its own committed transaction when none is open (the callback's first statement)
        row = await (await conn.execute(
            """update calendar_oauth_states set used_at = now()
               where state_hash = %s and used_at is null and expires_at > now()
               returning user_id, device_id, browser_hash, verifier_ciphertext, wants_drive""",
            (_sha(state),))).fetchone()
        if row is None or not browser or not pysecrets.compare_digest(bytes(row["browser_hash"]), _sha(browser)):
            return None
        ok = await (await conn.execute(
            """select 1 from users u join devices d on d.user_id = u.id
               where u.id = %s and d.id = %s and u.disabled_at is null and not u.outside_hosted
                 and d.revoked_at is null""", (row["user_id"], row["device_id"]))).fetchone()
    return row if ok else None


async def finish_auth(conn, settings, state: str, code: str, *, browser: str | None = "") -> UUID:
    """The callback's work: spend the state, exchange the code, seal the refresh token, read the primary calendar's
    id. Returns the user id. StateError (a GoogleError "bad_request") for an unknown, used or expired state, or one
    that came back to another browser (`browser` is the BROWSER_COOKIE value; none never matches)."""
    row = await use_state(conn, state, browser)
    if row is None:
        raise StateError()
    if not code or len(code) > 2048:
        raise GoogleError("bad_request")
    app = await get_app(conn)
    if app is None:
        raise GoogleError("bad_request", "Calendar is not set up yet: an owner adds Pond's Google app first.")
    user_id = row["user_id"]
    resp = await _send("POST", TOKEN_URL, data={
        "code": code, "client_id": app["client_id"], "client_secret": app["secret"],
        "redirect_uri": redirect_uri(settings), "grant_type": "authorization_code",
        "code_verifier": vault.decrypt(row["verifier_ciphertext"])})
    if resp.status_code != 200:
        raise _status_error(resp.status_code) if resp.status_code >= 500 else GoogleError(
            "bad_request", "Google did not accept the sign-in; tap Connect again.", status=resp.status_code)
    body = _json(resp)
    refresh, access = body.get("refresh_token"), body.get("access_token")
    if not isinstance(access, str) or not access:
        raise GoogleError("unavailable")
    if not isinstance(refresh, str) or not refresh:
        raise GoogleError("bad_request", "Google did not give Pond offline access; tap Connect again.")
    granted = set(str(body.get("scope") or "").split())
    if not set(CALENDAR_SCOPES) <= granted:
        await _revoke_unheld(conn, user_id, refresh)
        raise GoogleError("forbidden", "Google did not grant calendar access; tap Connect again and allow both "
                                       "permissions.")
    if row["wants_drive"] and DRIVE_SCOPE not in granted:
        await _revoke_unheld(conn, user_id, refresh)
        raise DriveNotGranted()
    scopes = sorted(granted & {*CALENDAR_SCOPES, DRIVE_SCOPE})
    try:
        email = await _primary_id(access)  # GoogleError("unavailable") when Google does not answer: nothing is stored
    except GoogleError:
        await _revoke_unheld(conn, user_id, refresh)  # M-3: a grant nobody will hold is ended at Google
        raise
    async with conn.transaction():
        prev = await (await conn.execute(
            "select google_email, status from calendar_connections where user_id = %s for update",
            (user_id,))).fetchone()
        # The same Google account, still working, keeps its sync state (only token and scopes change)
        keep_sync = prev is not None and prev["status"] == "ok" and email is not None \
            and prev["google_email"] == email
        if prev is not None and email is not None and prev["google_email"] is not None \
                and prev["google_email"] != email:
            # another Google account: the old account's cache, chosen calendars and sync state go
            await conn.execute("delete from calendar_events where user_id = %s", (user_id,))
            await conn.execute("update calendar_connections set calendar_ids = '{primary}' where user_id = %s",
                               (user_id,))
        await conn.execute(
            """insert into calendar_connections (user_id, google_email, refresh_ciphertext, scopes)
               values (%s, %s, %s, %s)
               on conflict (user_id) do update
                   set google_email = coalesce(excluded.google_email, calendar_connections.google_email),
                   refresh_ciphertext = excluded.refresh_ciphertext, status = 'ok', scopes = excluded.scopes,
                   sync_tokens = case when %s then calendar_connections.sync_tokens else '{}' end,
                   full_synced_on = case when %s then calendar_connections.full_synced_on end,
                   last_synced_at = case when %s then calendar_connections.last_synced_at end,
                   connected_at = now()""",
            (user_id, email, vault.encrypt(refresh), scopes, keep_sync, keep_sync, keep_sync))
        await audit.record(conn, action="calendar.connected", outcome="ok", actor_user_id=user_id,
                           device_id=row["device_id"], target=str(user_id),
                           detail={"google_email": email, "reconnect": prev is not None})
        await audit.record(conn, action="google.scopes", outcome="ok", actor_user_id=user_id,
                           device_id=row["device_id"], target=str(user_id), detail={"scopes": scopes})
    _REFRESH_FAILED.pop(user_id, None)
    _TOKENS[user_id] = (access, time.monotonic() + _expires_in(body))
    return user_id


async def drive_connected(conn, user_id: UUID) -> bool:
    """Whether this person's Google connection works and holds Drive."""
    row = await (await conn.execute("select status, scopes from calendar_connections where user_id = %s",
                                    (user_id,))).fetchone()
    return row is not None and row["status"] == "ok" and DRIVE_SCOPE in (row["scopes"] or [])


async def _revoke_unheld(conn, user_id, refresh: str) -> None:
    """Revoke a fresh refresh token that will not be stored, unless the person already holds a connection: Google
    ends the whole user+app grant on revoke, so revoking then would end the connection that still works."""
    held = await (await conn.execute("select 1 from calendar_connections where user_id = %s",
                                     (user_id,))).fetchone()
    if held is None:
        await revoke(refresh)


def _expires_in(body: dict) -> float:
    value = body.get("expires_in")
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) and value > 0 else 3600.0


async def _primary_id(access: str) -> str | None:
    """The primary calendar's id (the account's address), or None when the list has no primary calendar. A failed
    call raises GoogleError("unavailable"): an unanswered list must never read as "another Google account"."""
    resp = await _send("GET", API_BASE + "/calendar/v3/users/me/calendarList",
                       headers={"Authorization": f"Bearer {access}"}, params={"maxResults": 250})
    if resp.status_code != 200:
        raise GoogleError("unavailable", status=resp.status_code)
    items = _json(resp).get("items")
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get("primary") is True and isinstance(item.get("id"), str):
            return item["id"][:320]
    return None


async def _write_durable(conn, sql: str, args: tuple) -> None:
    """Write `sql` so that it stays even when the caller's transaction is rolled back: on `conn` in its own transaction
    when `conn` has none open; otherwise on a connection of its own from POOL (committed at once; a 2 s lock timeout,
    so a row the caller holds locked cannot hang it) and on `conn` as well, so the caller reads the same."""
    if POOL is None or conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
        async with conn.transaction():
            await conn.execute(sql, args)
        return
    try:
        async with POOL.connection() as own, own.transaction():
            await own.execute("set local lock_timeout = '2s'")
            await own.execute(sql, args)
    except psycopg.Error as exc:
        log.warning("calendar: durable write failed: %s", type(exc).__name__)
    await conn.execute(sql, args)


async def _mark_reconnect(conn, user_id: UUID) -> None:
    clear_cache(user_id)
    await _write_durable(conn, "update calendar_connections set status = 'reconnect' where user_id = %s", (user_id,))


async def access_token(conn, user_id: UUID) -> str:
    """A live access token for this user's connection (cached; refreshed 60 s before it expires). A dead grant
    (invalid_grant, invalid_client, unauthorized_client) marks the connection 'reconnect' and raises invalid_grant; so
    does a connection already marked, without asking Google. Any other failed refresh raises, and for
    REFRESH_BACKOFF_S the same error is raised again without asking Google (final fix R-2). The mark, and a refresh
    token Google rotated, are committed on their own (_write_durable): a caller's rollback keeps them."""
    cached = _TOKENS.get(user_id)
    if cached and cached[1] - REFRESH_EARLY_S > time.monotonic():
        return cached[0]
    failed = _REFRESH_FAILED.get(user_id)
    _TOKENS.pop(user_id, None)
    row = await (await conn.execute("select refresh_ciphertext, status from calendar_connections where user_id = %s",
                                    (user_id,))).fetchone()
    if row is None:
        raise GoogleError("invalid_grant", "Google Calendar is not connected. Connect it in Settings → Google.")
    if row["status"] != "ok":
        raise GoogleError("invalid_grant")
    if failed is not None and time.monotonic() - failed[0] < REFRESH_BACKOFF_S:
        raise GoogleError(failed[1].code, failed[1].words, status=failed[1].status)
    _REFRESH_FAILED.pop(user_id, None)
    try:
        return await _refresh(conn, user_id, row)
    except GoogleError as exc:
        if exc.code != "invalid_grant":
            _REFRESH_FAILED[user_id] = (time.monotonic(), exc)
        raise


async def _refresh(conn, user_id: UUID, row: dict) -> str:
    app = await get_app(conn)
    if app is None:
        raise GoogleError("bad_request", "Calendar is not set up yet: an owner adds Pond's Google app first.")
    resp = await _send("POST", TOKEN_URL, data={
        "client_id": app["client_id"], "client_secret": app["secret"], "grant_type": "refresh_token",
        "refresh_token": vault.decrypt(row["refresh_ciphertext"])})
    if resp.status_code != 200:
        try:
            error = resp.json().get("error")
        except (ValueError, AttributeError):
            error = None
        # final fix I-2: a token of a replaced app (invalid_client, unauthorized_client) is as dead as an ended grant
        if isinstance(error, str) and error in DEAD_GRANT_ERRORS:
            await _mark_reconnect(conn, user_id)
            raise GoogleError("invalid_grant", status=resp.status_code)
        raise _status_error(resp.status_code) if resp.status_code >= 500 else GoogleError(
            "bad_request", "Google refused Pond's sign-in; an owner may check Pond's Google app.",
            status=resp.status_code)
    body = _json(resp)
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise GoogleError("unavailable")
    rotated = body.get("refresh_token")
    if isinstance(rotated, str) and rotated:
        await _write_durable(conn, "update calendar_connections set refresh_ciphertext = %s where user_id = %s",
                             (vault.encrypt(rotated), user_id))
    _TOKENS[user_id] = (token, time.monotonic() + _expires_in(body))
    return token


async def call(conn, user_id: UUID, method: str, path: str, *, params=None, json=None, headers=None) -> dict:
    """One Calendar API call as this user. `path` is a /calendar/v3/... path on www.googleapis.com (never a full URL).
    A 401 gets one retry with a fresh token; any other non-2xx raises GoogleError (412 precondition, 410 gone)."""
    if not isinstance(path, str) or not _API_PATH.fullmatch(path) or ".." in path:
        raise GoogleError("bad_request")
    for attempt in (1, 2):
        token = await access_token(conn, user_id)
        resp = await _send(method, API_BASE + path, params=params, json=json,
                           headers={**(headers or {}), "Authorization": f"Bearer {token}"})
        if resp.status_code == 401 and attempt == 1:
            clear_cache(user_id)
            continue
        break
    if resp.status_code == 204:
        return {}
    if 200 <= resp.status_code < 300:
        return _json(resp)
    if resp.status_code == 401:
        clear_cache(user_id)
    raise _status_error(resp.status_code)


async def revoke(refresh_token: str) -> None:
    """Revoke the grant at Google (the token in the form body, never the URL). Best effort: never raises."""
    try:
        resp = await _client().post(REVOKE_URL, data={"token": refresh_token}, timeout=TIMEOUT_S)
        if resp.status_code != 200:
            log.info("google revoke answered %s", resp.status_code)
    except Exception as exc:  # noqa: BLE001 - best effort by design; the error text is not logged
        log.info("google revoke failed: %s", type(exc).__name__)


# --- uvicorn's access log ------------------------------------------------------------------------------------------

class AccessLogRedaction(logging.Filter):
    """uvicorn's access line for the OAuth callback keeps the path and drops the query string (state and code)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) \
                and CALLBACK_PATH in args[2].split("?", 1)[0]:  # also under a root path or with a trailing "/"
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        elif isinstance(record.msg, str) and CALLBACK_PATH + "?" in record.msg:
            record.msg = re.sub(re.escape(CALLBACK_PATH) + r"\?\S*", CALLBACK_PATH, record.msg)
        return True


def install_log_redaction() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogRedaction) for f in access.filters):
        access.addFilter(AccessLogRedaction())
