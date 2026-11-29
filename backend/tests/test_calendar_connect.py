"""Release 3.8 Task 1: Pond's own Google OAuth app, connecting a calendar (state + PKCE, the callback authenticated by
the single-use state alone), the sealed refresh token, the access-token refresh, disconnect, and no token, secret or
code anywhere it could leak. No test reaches the real Google: calendar_google.HTTP is a FakeGoogle."""
import hashlib
import json
import logging
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from uacc import calendar_google, vault
from uacc.main import create_app

from .conftest import TEST_CLIENT_ID, TEST_CLIENT_SECRET, connect_user, sign_in_as

H = {"x-uacc-request": "1"}
C = "/api/v2/calendar"
# the binding cookie is Secure, so Google's redirect back is made over https (as on the tailnet)
CB = "https://localhost:9140/api/v2/calendar/google/callback"


async def _one(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def _all(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def _set_app(client):
    r = await client.put(f"{C}/google/app", headers=H,
                         json={"client_id": TEST_CLIENT_ID, "client_secret": TEST_CLIENT_SECRET})
    assert r.status_code == 200, r.text
    return r


async def _start(client) -> dict:
    r = await client.post(f"{C}/google/connect", headers=H)
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    return {"url": url, **q}


async def _connect(app, client, google, code="the-auth-code") -> dict:
    """The whole round trip: Connect, then Google's redirect back (without Pond's cookie, as the browser sends it)."""
    await _set_app(client)
    q = await _start(client)
    session = client.cookies.get("uacc_session")
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "code": code})
    client.cookies.set("uacc_session", session)
    return {"q": q, "callback": r}


def _drop_session(client) -> None:
    """Google's redirect carries no Pond session (SameSite=Strict); the Lax browser-binding cookie stays."""
    client.cookies.delete("uacc_session")


async def test_owner_sets_app_secret_never_returned(app, client, stepped_up, google):
    await _set_app(client)
    r = await client.get(f"{C}/status")
    assert r.status_code == 200
    body = r.json()
    assert body["app_configured"] is True and body["can_configure"] is True and body["connected"] is False
    assert body["client_id_hint"] == TEST_CLIENT_ID[-6:]
    assert body["redirect_uri"] == "http://localhost:9140/api/v2/calendar/google/callback"
    assert "client_secret" not in r.text and TEST_CLIENT_SECRET not in r.text and TEST_CLIENT_ID not in r.text
    row = await _one(app, "select client_id, secret_ciphertext, updated_by from google_oauth_client")
    assert row["client_id"] == TEST_CLIENT_ID and row["updated_by"] == stepped_up["user_id"]
    assert TEST_CLIENT_SECRET.encode() not in bytes(row["secret_ciphertext"])
    assert vault.decrypt(row["secret_ciphertext"]) == TEST_CLIENT_SECRET
    audit = await _one(app, "select detail from audit_log where action = 'calendar.app_set' order by id desc limit 1")
    assert TEST_CLIENT_SECRET not in json.dumps(audit["detail"])
    # a second PUT replaces the single row
    r = await client.put(f"{C}/google/app", headers=H, json={"client_id": "other-id-abcdef", "client_secret": "s2"})
    assert r.status_code == 200
    assert (await _one(app, "select count(*) as n from google_oauth_client"))["n"] == 1
    bad = await client.put(f"{C}/google/app", headers=H, json={"client_id": " ", "client_secret": "x"})
    assert bad.status_code == 422


async def test_set_app_needs_owner_and_passkey(app, client, member_signed_in, signed_in, google):
    sign_in_as(client, member_signed_in)
    r = await client.put(f"{C}/google/app", headers=H, json={"client_id": "a", "client_secret": "b"})
    assert r.status_code == 403
    member_status = (await client.get(f"{C}/status")).json()
    assert member_status["can_configure"] is False and member_status["client_id_hint"] is None
    sign_in_as(client, signed_in)
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where token_hash = %s",
                           (hashlib.sha256(signed_in["token"].encode()).digest(),))
    r = await client.put(f"{C}/google/app", headers=H, json={"client_id": "a", "client_secret": "b"})
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert (await _one(app, "select count(*) as n from google_oauth_client"))["n"] == 0


async def test_connect_without_app_is_409(client, signed_in, google):
    r = await client.post(f"{C}/google/connect", headers=H)
    assert r.status_code == 409
    assert r.json()["detail"] == "Calendar is not set up yet: an owner adds Pond's Google app first."


async def test_connect_url_has_state_pkce_offline_consent(app, client, signed_in, google):
    await _set_app(client)
    q = await _start(client)
    assert q["url"].startswith(calendar_google.AUTH_URL + "?")
    assert q["client_id"] == TEST_CLIENT_ID and q["response_type"] == "code"
    assert q["access_type"] == "offline" and q["prompt"] == "consent" and q["include_granted_scopes"] == "true"
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["scope"] == " ".join(calendar_google.SCOPES)
    assert q["redirect_uri"] == app.state.settings.origin + calendar_google.CALLBACK_PATH
    rows = await _all(app, "select * from calendar_oauth_states")
    assert len(rows) == 1
    row = rows[0]
    assert row["user_id"] == signed_in["user_id"] and row["device_id"] == signed_in["device_id"]
    assert bytes(row["state_hash"]) == hashlib.sha256(q["state"].encode()).digest()
    assert q["state"].encode() not in bytes(row["state_hash"])
    left = row["expires_at"] - datetime.now(UTC)
    assert timedelta(minutes=9) < left <= timedelta(minutes=10)
    verifier = vault.decrypt(row["verifier_ciphertext"])
    assert urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() == q["code_challenge"]
    assert verifier not in q["url"]
    assert google.requests == []  # building the URL calls nobody


async def test_callback_without_cookie_stores_sealed_refresh_token(app, client, signed_in, google):
    got = await _connect(app, client, google)
    r = got["callback"]
    assert r.status_code == 303 and r.headers["location"] == "/#calendar?connected=1"
    row = await _one(app, "select * from calendar_connections where user_id = %s", signed_in["user_id"])
    assert row["status"] == "ok" and row["google_email"] == google.email and row["calendar_ids"] == ["primary"]
    assert google.refresh_token.encode() not in bytes(row["refresh_ciphertext"])
    assert vault.decrypt(row["refresh_ciphertext"]) == google.refresh_token
    token_req = next(r for r in google.requests if r.url.path == "/token")
    form = {k: v[0] for k, v in parse_qs(token_req.content.decode()).items()}
    assert form["grant_type"] == "authorization_code" and form["code"] == "the-auth-code"
    assert form["client_secret"] == TEST_CLIENT_SECRET and form["redirect_uri"].endswith(calendar_google.CALLBACK_PATH)
    assert "code" not in token_req.url.params  # the code travels in the form body only
    audit = await _one(app, "select actor_user_id, detail from audit_log where action = 'calendar.connected' "
                            "order by id desc limit 1")
    assert audit["actor_user_id"] == signed_in["user_id"]
    text = json.dumps(audit["detail"])
    assert google.refresh_token not in text and "the-auth-code" not in text
    assert all(t not in text for t in google.issued)
    status = (await client.get(f"{C}/status")).json()
    assert status["connected"] is True and status["status"] == "ok" and status["google_email"] == google.email
    assert status["calendars"] == ["primary"]


async def test_callback_state_single_use_and_expiry(app, client, signed_in, google):
    got = await _connect(app, client, google)
    assert got["callback"].headers["location"] == "/#calendar?connected=1"
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from calendar_connections")
    _drop_session(client)
    again = await client.get(CB, params={"state": got["q"]["state"], "code": "c2"})
    assert again.status_code == 303 and again.headers["location"] == "/#calendar?calendar_error=state"
    sign_in_as(client, signed_in)
    q = await _start(client)
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_oauth_states set expires_at = now() - interval '1 second'")
    _drop_session(client)
    late = await client.get(CB, params={"state": q["state"], "code": "c3"})
    assert late.headers["location"] == "/#calendar?calendar_error=state"
    unknown = await client.get(CB, params={"state": "nope", "code": "c4"})
    assert unknown.headers["location"] == "/#calendar?calendar_error=state"
    assert (await _one(app, "select count(*) as n from calendar_connections"))["n"] == 0
    assert "c2" not in google.codes and "c3" not in google.codes


async def test_callback_denied_and_revoked_device(app, client, signed_in, google):
    await _set_app(client)
    q = await _start(client)
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "error": "access_denied"})
    assert r.status_code == 303 and r.headers["location"] == "/#calendar?calendar_error=denied"
    assert (await _one(app, "select used_at from calendar_oauth_states"))["used_at"] is not None
    sign_in_as(client, signed_in)
    q = await _start(client)
    async with app.state.pool.connection() as conn:
        await conn.execute("update devices set revoked_at = now() where id = %s", (signed_in["device_id"],))
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "code": "c5"})
    assert r.headers["location"] == "/#calendar?calendar_error=state"
    assert google.codes == [] and (await _one(app, "select count(*) as n from calendar_connections"))["n"] == 0


async def test_callback_refused_on_public_host(settings):
    application = create_app(settings.model_copy(update={"connector_enabled": True}), start_background=False)
    public = urlparse(settings.public_url).netloc
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application),
                                 base_url=f"https://{public}") as c:
        r = await c.get(f"{C}/google/callback", params={"state": "s", "code": "c"})
        assert r.status_code == 404
        assert (await c.post(f"{C}/google/connect")).status_code == 404


def test_callback_code_not_in_access_log():
    calendar_google.install_log_redaction()
    calendar_google.install_log_redaction()  # once only
    access = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, calendar_google.AccessLogRedaction) for f in access.filters) == 1
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/api/v2/calendar/google/callback?state=s&code=c", "1.1",
                                303), None)
    for f in access.filters:
        assert f.filter(record) is not False
    line = record.getMessage()
    assert "code=" not in line and "state=" not in line and "/api/v2/calendar/google/callback" in line
    other = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                              ("127.0.0.1:5000", "GET", "/api/v2/board?code=keep", "1.1", 200), None)
    calendar_google.AccessLogRedaction().filter(other)
    assert "code=keep" in other.getMessage()


async def test_outside_hosted_member_cannot_connect(app, client, outside_member_signed_in, google):
    await calendar_google_app(app)
    r = await client.post(f"{C}/google/connect", headers=H)
    assert r.status_code == 403
    assert (await _one(app, "select count(*) as n from calendar_oauth_states"))["n"] == 0


async def calendar_google_app(app):
    async with app.state.pool.connection() as conn:
        await calendar_google.set_app(conn, TEST_CLIENT_ID, TEST_CLIENT_SECRET, None)


async def test_member_connects_own_calendar(app, client, member_signed_in, google):
    await calendar_google_app(app)
    q = await _start(client)
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "code": "m1"})
    assert r.headers["location"] == "/#calendar?connected=1"
    row = await _one(app, "select user_id from calendar_connections")
    assert row["user_id"] == member_signed_in["user_id"]


async def test_access_token_cached_and_refreshed(app, connected, google):
    async with app.state.pool.connection() as conn:
        first = await calendar_google.access_token(conn, connected["user_id"])
        again = await calendar_google.access_token(conn, connected["user_id"])
        assert first == again and len(google.paths("POST")) == 1
        form = parse_qs(google.requests[0].content.decode())
        assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == [google.refresh_token]
        listed = await calendar_google.call(conn, connected["user_id"], "GET", "/calendar/v3/users/me/calendarList")
        assert listed["items"][0]["id"] == google.email
        google.expire_access()  # a 401: one retry with a fresh token
        listed = await calendar_google.call(conn, connected["user_id"], "GET", "/calendar/v3/users/me/calendarList")
        assert listed["items"][0]["primary"] is True
        assert len(google.issued) == 2


async def test_call_maps_statuses(app, connected, google):
    google.add_event("primary", {"id": "e1", "summary": "A"})
    async with app.state.pool.connection() as conn:
        u = connected["user_id"]
        with pytest.raises(calendar_google.GoogleError) as exc:
            await calendar_google.call(conn, u, "GET", "/calendar/v3/calendars/primary/events/missing")
        assert exc.value.code == "not_found"
        with pytest.raises(calendar_google.GoogleError) as exc:
            await calendar_google.call(conn, u, "PATCH", "/calendar/v3/calendars/primary/events/e1",
                                       json={"summary": "B"}, headers={"If-Match": '"stale"'})
        assert exc.value.code == "precondition"
        google.gone = True
        with pytest.raises(calendar_google.GoogleError) as exc:
            await calendar_google.call(conn, u, "GET", "/calendar/v3/calendars/primary/events",
                                       params={"syncToken": "sync-0"})
        assert exc.value.code == "gone"
        with pytest.raises(calendar_google.GoogleError) as exc:
            await calendar_google.call(conn, u, "GET", "https://evil.example/calendar/v3/x")
        assert exc.value.code == "bad_request"

    def boom(request):
        raise httpx.ConnectError(f"cannot reach {request.url} Authorization: Bearer secret")
    calendar_google.HTTP = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    calendar_google.clear_cache()
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as exc:
            await calendar_google.access_token(conn, connected["user_id"])
    err = exc.value
    assert err.code == "unavailable" and err.words == "Google did not answer; try again in a minute."
    assert err.__cause__ is None and err.__suppress_context__ and "secret" not in str(err)


async def test_invalid_grant_marks_reconnect(app, client, connected, google):
    google.invalid_grant = True
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as exc:
            await calendar_google.access_token(conn, connected["user_id"])
    assert exc.value.code == "invalid_grant"
    assert "Connect again" in exc.value.words and "Token has been" not in exc.value.words
    row = await _one(app, "select status from calendar_connections where user_id = %s", connected["user_id"])
    assert row["status"] == "reconnect"
    status = (await client.get(f"{C}/status")).json()
    assert status["connected"] is True and status["status"] == "reconnect"
    # a reconnect-marked connection answers at once, without asking Google again
    before = len(google.requests)
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError):
            await calendar_google.access_token(conn, connected["user_id"])
    assert len(google.requests) == before


async def test_disconnect_revokes_and_deletes(app, client, connected, google):
    u = connected["user_id"]
    async with app.state.pool.connection() as conn:
        await conn.execute("insert into calendar_events (user_id, calendar_id, google_id, title) "
                           "values (%s, 'primary', 'g1', 'Lunch')", (u,))
        await conn.execute("insert into calendar_agent_access (user_id, integration_id, profile_key, access) "
                           "values (%s, 'hermes-test', 'wren', 'read')", (u,))
        await calendar_google.access_token(conn, u)  # cached
    r = await client.delete(f"{C}/connection", headers=H)
    assert r.status_code == 200, r.text
    revoke = next(r for r in google.requests if r.url.path == "/revoke")
    assert google.refresh_token not in str(revoke.url)
    assert parse_qs(revoke.content.decode())["token"] == [google.refresh_token]
    for table in ("calendar_connections", "calendar_events", "calendar_agent_access"):
        assert (await _one(app, f"select count(*) as n from {table} where user_id = %s", u))["n"] == 0, table
    audit = await _one(app, "select detail from audit_log where action = 'calendar.disconnected' "
                            "and actor_user_id = %s order by id desc limit 1", u)
    assert audit is not None and google.refresh_token not in json.dumps(audit["detail"])
    assert u not in calendar_google._TOKENS
    assert (await client.get(f"{C}/status")).json()["connected"] is False
    # a revoke failure still disconnects
    await connect_user(app, google, u)
    google.revoke_fails = True
    r = await client.delete(f"{C}/connection", headers=H)
    assert r.status_code == 200
    assert (await _one(app, "select count(*) as n from calendar_connections where user_id = %s", u))["n"] == 0
    # and so does a Google that does not answer
    await connect_user(app, google, u)

    def boom(request):
        raise httpx.ConnectError("down")
    calendar_google.HTTP = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    assert (await client.delete(f"{C}/connection", headers=H)).status_code == 200
    assert (await _one(app, "select count(*) as n from calendar_connections where user_id = %s", u))["n"] == 0


async def test_no_token_in_any_response_or_audit(app, client, signed_in, google):
    got = await _connect(app, client, google, code="secret-code-xyz")
    async with app.state.pool.connection() as conn:
        await calendar_google.access_token(conn, signed_in["user_id"])
    texts = [(await client.get(f"{C}/status")).text, got["callback"].text, got["callback"].headers["location"]]
    rows = await _all(app, "select detail::text as d from audit_log")
    texts += [r["d"] for r in rows]
    secrets = [google.refresh_token, TEST_CLIENT_SECRET, "secret-code-xyz", *google.issued]
    for text in texts:
        for s in secrets:
            assert s not in text


async def test_member_sees_only_own_status(app, client, signed_in, member_signed_in, google):
    await connect_user(app, google, signed_in["user_id"])
    sign_in_as(client, member_signed_in)
    body = (await client.get(f"{C}/status")).json()
    assert body["connected"] is False and body["google_email"] is None and body["app_configured"] is True
    assert google.email not in json.dumps(body)
    # the member's disconnect touches only the member's (absent) connection
    assert (await client.delete(f"{C}/connection", headers=H)).status_code == 200
    assert (await _one(app, "select count(*) as n from calendar_connections where user_id = %s",
                       signed_in["user_id"]))["n"] == 1
    sign_in_as(client, signed_in)
    assert (await client.get(f"{C}/status")).json()["connected"] is True


async def test_reconnect_other_account_drops_cached_events(app, client, connected, google):
    u = connected["user_id"]
    async with app.state.pool.connection() as conn:
        await conn.execute("insert into calendar_events (user_id, calendar_id, google_id, title) "
                           "values (%s, 'primary', 'g1', 'Old')", (u,))
        await conn.execute("update calendar_connections set calendar_ids = '{primary,team@example.com}', "
                           "sync_tokens = '{\"primary\": \"sync-1\"}' where user_id = %s", (u,))
    google.calendars = [{"id": "other@example.com", "primary": True}]
    q = await _start(client)
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "code": "c9"})
    assert r.headers["location"] == "/#calendar?connected=1"
    row = await _one(app, "select * from calendar_connections where user_id = %s", u)
    assert row["google_email"] == "other@example.com" and row["calendar_ids"] == ["primary"]
    assert row["sync_tokens"] == {} and row["status"] == "ok"
    assert (await _one(app, "select count(*) as n from calendar_events where user_id = %s", u))["n"] == 0


async def test_scope_not_granted_is_refused(app, client, signed_in, google):
    google.granted_scope = calendar_google.SCOPES[0]  # the person unticked the calendar list
    got = await _connect(app, client, google)
    assert got["callback"].headers["location"] == "/#calendar?calendar_error=scope"
    assert (await _one(app, "select count(*) as n from calendar_connections"))["n"] == 0
    assert google.revoked == [google.refresh_token]


# --- Fix round 1 ---------------------------------------------------------------------------------------------------

async def test_connect_sets_lax_browser_cookie_on_callback_path(app, client, signed_in, google):
    await _set_app(client)
    r = await client.post(f"{C}/google/connect", headers=H)
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(calendar_google.BROWSER_COOKIE + "=")
    low = cookie.lower()
    assert "httponly" in low and "samesite=lax" in low and f"path={calendar_google.CALLBACK_PATH}" in low
    assert "max-age=600" in low and "secure" in low
    value = client.cookies.get(calendar_google.BROWSER_COOKIE)
    row = await _one(app, "select browser_hash from calendar_oauth_states")
    assert bytes(row["browser_hash"]) == hashlib.sha256(value.encode()).digest()
    assert value not in r.text
    q = {k: v[0] for k, v in parse_qs(urlparse(r.json()["url"]).query).items()}
    _drop_session(client)
    back = await client.get(CB, params={"state": q["state"], "code": "c"})
    assert back.headers["location"] == "/#calendar?connected=1"
    cleared = back.headers["set-cookie"].lower()
    assert cleared.startswith(calendar_google.BROWSER_COOKIE) and "max-age=0" in cleared
    assert f"path={calendar_google.CALLBACK_PATH}" in cleared


@pytest.mark.parametrize("binding", [None, "someone-elses-browser"])
async def test_callback_refused_in_another_browser(app, client, signed_in, google, binding):
    """The consent URL opened in another browser (no binding cookie, or another one) connects nothing."""
    await _set_app(client)
    q = await _start(client)
    client.cookies.clear()
    if binding:
        client.cookies.set(calendar_google.BROWSER_COOKIE, binding, path=calendar_google.CALLBACK_PATH)
    r = await client.get(CB, params={"state": q["state"], "code": "elsewhere"})
    assert r.status_code == 303 and r.headers["location"] == "/#calendar?calendar_error=state"
    assert google.codes == [] and (await _one(app, "select count(*) as n from calendar_connections"))["n"] == 0
    assert (await _one(app, "select used_at from calendar_oauth_states"))["used_at"] is not None  # spent


async def test_reconnect_mark_survives_the_callers_rollback(app, connected, google):
    """Production's pool is not autocommit: the GoogleError leaving the caller's block rolls its transaction back,
    and the 'reconnect' mark stays."""
    import psycopg
    from psycopg.rows import dict_row
    google.invalid_grant = True
    async with await psycopg.AsyncConnection.connect(app.state.settings.dsn(), row_factory=dict_row) as raw:
        assert raw.autocommit is False
        with pytest.raises(calendar_google.GoogleError) as exc:
            async with raw:  # the pool's own pattern: commit on a clean exit, rollback when an error leaves
                await raw.execute("select 1")
                await calendar_google.access_token(raw, connected["user_id"])
        assert exc.value.code == "invalid_grant"
    row = await _one(app, "select status from calendar_connections where user_id = %s", connected["user_id"])
    assert row["status"] == "reconnect"


async def test_calendar_list_failure_keeps_the_old_connection(app, client, connected, google):
    u = connected["user_id"]
    async with app.state.pool.connection() as conn:
        await conn.execute("insert into calendar_events (user_id, calendar_id, google_id, title) "
                           "values (%s, 'primary', 'g1', 'Keep')", (u,))
        await conn.execute("update calendar_connections set calendar_ids = '{primary,team@example.com}' "
                           "where user_id = %s", (u,))
    before = await _one(app, "select * from calendar_connections where user_id = %s", u)
    google.calendar_list_fails = True
    google.refresh_token = "fake-refresh-new-grant"
    q = await _start(client)
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "code": "c10"})
    assert r.headers["location"] == "/#calendar?calendar_error=unavailable"
    after = await _one(app, "select * from calendar_connections where user_id = %s", u)
    assert after == before  # nothing new stored: same sealed token, email, calendars
    # not revoked: Google would end the whole user+app grant, and with it the connection that still works
    assert google.revoked == []
    assert (await _one(app, "select count(*) as n from calendar_events where user_id = %s", u))["n"] == 1


async def test_calendar_list_failure_on_first_connect_revokes_the_new_grant(app, client, signed_in, google):
    google.calendar_list_fails = True
    google.refresh_token = "fake-refresh-first-grant"
    await _set_app(client)
    q = await _start(client)
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "code": "c11"})
    assert r.headers["location"] == "/#calendar?calendar_error=unavailable"
    assert google.revoked == ["fake-refresh-first-grant"]  # M-3: nobody holds it, so it is ended at Google


async def test_rotated_refresh_token_is_sealed_and_stored(app, connected, google):
    old = google.refresh_token
    google.rotate_refresh = True
    async with app.state.pool.connection() as conn:
        await calendar_google.access_token(conn, connected["user_id"])
    assert google.refresh_token != old
    row = await _one(app, "select refresh_ciphertext from calendar_connections where user_id = %s",
                     connected["user_id"])
    assert vault.decrypt(row["refresh_ciphertext"]) == google.refresh_token
    assert google.refresh_token.encode() not in bytes(row["refresh_ciphertext"])
    calendar_google.clear_cache()
    google.rotate_refresh = False
    async with app.state.pool.connection() as conn:  # the stored (new) token refreshes; the old one would not
        await calendar_google.access_token(conn, connected["user_id"])


# --- final fix round ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client"])
async def test_a_token_the_app_cannot_use_marks_reconnect(app, connected, google, error):
    """I-2: a refresh token of a replaced app is as dead as an ended grant: 'reconnect', not a silent error."""
    google.refresh_error = error
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as exc:
            await calendar_google.access_token(conn, connected["user_id"])
    assert exc.value.code == "invalid_grant" and "Connect again" in exc.value.words
    row = await _one(app, "select status from calendar_connections where user_id = %s", connected["user_id"])
    assert row["status"] == "reconnect"


async def test_replacing_the_app_asks_everyone_to_connect_again(app, client, stepped_up, google, member_signed_in):
    """I-2: replacing Pond's Google app sets every connection to 'reconnect', drops the in-memory tokens and live
    reads, says so in the answer and the audit row; the orchestrator's read then says the reconnect words."""
    from uacc import agent_tools, calendar
    me, member = stepped_up["user_id"], member_signed_in["user_id"]
    await connect_user(app, google, me)
    await connect_user(app, google, member, email="member@example.com")
    async with app.state.pool.connection() as conn:
        await calendar_google.access_token(conn, me)
    calendar._LIVE[(me, None, 1, (), 1)] = (0.0, {"events": []})
    assert me in calendar_google._TOKENS
    sign_in_as(client, stepped_up)
    r = await client.put(f"{C}/google/app", headers=H, json={"client_id": "new-app-id-abcdef", "client_secret": "s2"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reconnect_all"] == 2 and "Connect again" in body["message"]
    rows = await _all(app, "select status from calendar_connections where user_id = any(%s)", [me, member])
    assert [x["status"] for x in rows] == ["reconnect", "reconnect"]
    assert me not in calendar_google._TOKENS and not calendar._LIVE
    audit = await _one(app, "select detail from audit_log where action = 'calendar.app_set' order by id desc limit 1")
    assert audit["detail"]["reconnect_all"] == 2
    assert (await client.get(f"{C}/status")).json()["status"] == "reconnect"
    assert (await client.get(f"{C}/events")).json()["status"] == "reconnect"
    from uacc.orchestrator import Evidence
    ctx = agent_tools.TurnContext(  # the orchestrator's read, as the member
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=member,
        device_id=member_signed_in["device_id"], thread_id=None, turn_id=None, evidence=Evidence(), tainted_by=[],
        steps=[], cards=[], instructions=[], batch_id=None)
    assert await agent_tools.call_tool(ctx, "calendar_events", {}) == {"error": agent_tools.CALENDAR_RECONNECT}


async def test_a_failed_refresh_is_backed_off(app, connected, google):
    """R-2: a refresh Google refused (not a dead grant) is answered from memory for REFRESH_BACKOFF_S, so a broken app
    or a down token endpoint is not asked again on every screen open, the orchestrator read and tick."""
    u = connected["user_id"]
    google.refresh_status = 503
    async with app.state.pool.connection() as conn:
        for _ in range(3):
            with pytest.raises(calendar_google.GoogleError) as exc:
                await calendar_google.access_token(conn, u)
            assert exc.value.code == "unavailable"
        assert len(google.paths("POST")) == 1  # one token request, the others answered from memory
        row = await _one(app, "select status from calendar_connections where user_id = %s", u)
        assert row["status"] == "ok"  # not a dead grant
        google.refresh_status = None
        when, err = calendar_google._REFRESH_FAILED[u]
        calendar_google._REFRESH_FAILED[u] = (when - calendar_google.REFRESH_BACKOFF_S, err)  # the backoff is over
        assert await calendar_google.access_token(conn, u)
        assert len(google.paths("POST")) == 2 and u not in calendar_google._REFRESH_FAILED
