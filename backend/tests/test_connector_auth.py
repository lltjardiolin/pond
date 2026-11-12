"""Release 2 Task 2: the connector's OAuth 2.1 authorization server (connector_auth.PondOAuthProvider over Postgres)
and the tailnet connection routes (/api/v2/connections). The OAuth endpoints are driven through the MCP SDK's own
routes, so PKCE, redirect and expiry checks are the ones Claude and ChatGPT will meet."""
import asyncio
import base64
import hashlib
import secrets as pysecrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from mcp.server.auth.provider import AuthorizationParams, AuthorizeError
from mcp.server.auth.routes import create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from pydantic import AnyHttpUrl
from starlette.applications import Starlette

from uacc import connector_auth, vault

H = {"x-uacc-request": "1"}
API = "/api/v2/connections"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
CHATGPT = "https://chatgpt.com/connector_platform_oauth_redirect"


async def _exec(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else None


async def _one(app, sql, *args):
    rows = await _exec(app, sql, *args)
    return rows[0] if rows else None


@pytest.fixture(autouse=True)
def _master(monkeypatch, tmp_path):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()
    # tests leave requests pending in the shared database; the cap has its own tests
    monkeypatch.setattr(connector_auth, "MAX_PENDING", 10_000)


def _as_app(provider, settings):
    issuer = AnyHttpUrl(connector_auth.resource_url(settings))
    reg = ClientRegistrationOptions(enabled=True, valid_scopes=[connector_auth.SCOPE],
                                    default_scopes=[connector_auth.SCOPE])
    return Starlette(routes=create_auth_routes(provider, issuer, None, reg, RevocationOptions(enabled=True)))


@pytest.fixture
async def oauth(app, settings):
    """The SDK's OAuth endpoints (/register, /authorize, /token, /revoke) over our provider."""
    provider = connector_auth.PondOAuthProvider(app.state.pool, settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_as_app(provider, settings)),
                                 base_url="https://pond.example.com") as c:
        c.provider = provider
        yield c


async def _session(app, *, role="owner", verified=True):
    """Another signed-in person: returns (user_id, cookie token)."""
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute("insert into users (display_name, role) values ('Other', %s) returning id",
                                          (role,))).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'T', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, %s)""",
            (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1),
             datetime.now(UTC) + timedelta(minutes=10) if verified else None))
    return user, token


def _pkce():
    verifier = pysecrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


async def _register(oauth, redirect=CLAUDE, name="Claude"):
    r = await oauth.post("/register", json={"redirect_uris": [redirect], "client_name": name,
                                            "token_endpoint_auth_method": "client_secret_post",
                                            "grant_types": ["authorization_code", "refresh_token"],
                                            "response_types": ["code"]})
    assert r.status_code == 201, r.text
    return r.json()


async def _authorize(oauth, client, challenge, *, redirect=None, state="st-1", method="S256", resource=None,
                     settings=None):
    params = {"response_type": "code", "client_id": client["client_id"],
              "redirect_uri": redirect or client["redirect_uris"][0], "code_challenge": challenge,
              "code_challenge_method": method, "state": state}
    if resource is not None:
        params["resource"] = resource
    return await oauth.get("/authorize", params=params)


def _wait_token(location: str) -> str:
    u = urlparse(location)
    assert f"{u.scheme}://{u.netloc}" == "https://pond.example.com"
    assert u.path == connector_auth.WAIT_PATH
    return parse_qs(u.query)["w"][0]


async def _start(app, oauth, redirect=CLAUDE, name="Claude"):
    """Register + authorize: returns (client, verifier, wait token, request id)."""
    client = await _register(oauth, redirect, name)
    verifier, challenge = _pkce()
    r = await _authorize(oauth, client, challenge, resource="https://pond.example.com/mcp")
    assert r.status_code == 302, r.text
    wait = _wait_token(r.headers["location"])
    req = (await _one(app, "select id from connector_requests where client_id = %s", client["client_id"]))["id"]
    return client, verifier, wait, req


async def _token(oauth, client, **form):
    return await oauth.post("/token", data={"client_id": client["client_id"],
                                            "client_secret": client["client_secret"], **form})


async def _connect(app, oauth, client_http, redirect=CLAUDE, name="Claude"):
    """The whole happy path for the signed-in owner: returns (client, tokens json, connection id)."""
    client, verifier, wait, req = await _start(app, oauth, redirect, name)
    r = await client_http.post(f"{API}/pending/{req}/approve", headers=H)
    assert r.status_code == 200, r.text
    conn_id = r.json()["connection_id"]
    status = await oauth.provider.waiting_status(wait)
    code = parse_qs(urlparse(status["redirect_url"]).query)["code"][0]
    r = await _token(oauth, client, grant_type="authorization_code", code=code, redirect_uri=redirect,
                     code_verifier=verifier, resource="https://pond.example.com/mcp")
    assert r.status_code == 200, r.text
    return client, r.json(), conn_id


# --- registration ---------------------------------------------------------------------------------------------

async def test_register_allowlisted_redirect_stores_client_with_sealed_secret(app, oauth):
    client = await _register(oauth, CHATGPT, "ChatGPT")
    row = await _one(app, "select * from connector_clients where client_id = %s", client["client_id"])
    assert row["client_name"] == "ChatGPT" and "client_secret" not in row["info"]
    assert client["client_secret"].encode() not in bytes(row["client_secret_ciphertext"])
    got = await oauth.provider.get_client(client["client_id"])
    assert got.client_secret == client["client_secret"] and [str(u) for u in got.redirect_uris] == [CHATGPT]
    assert await oauth.provider.get_client("nope") is None


@pytest.mark.parametrize("uris", [
    ["https://evil.example/api/mcp/auth_callback"],
    ["https://claude.ai/api/mcp/other"],                  # right host, wrong path: exact URIs, not hosts
    ["http://claude.ai/api/mcp/auth_callback"],           # not https
    ["https://claude.ai/api/mcp/auth_callback?x=1"],
    [CLAUDE, "https://evil.example/cb"],                  # one bad URI refuses the whole registration
])
async def test_register_refuses_redirect_not_on_allowlist_and_stores_nothing(app, oauth, uris):
    before = (await _one(app, "select count(*) as n from connector_clients"))["n"]
    r = await oauth.post("/register", json={"redirect_uris": uris, "client_name": "Sneaky",
                                            "grant_types": ["authorization_code", "refresh_token"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    assert (await _one(app, "select count(*) as n from connector_clients"))["n"] == before


@pytest.mark.parametrize("uri", [
    "https://claude.ai/api/mcp/auth_callback/",           # trailing slash
    "https://claude.ai/api/mcp/auth_callback#frag",       # fragment
    "https://user@claude.ai/api/mcp/auth_callback",       # userinfo
    "https://claude.ai:8443/api/mcp/auth_callback",       # port
    "https://claud\u0435.ai/api/mcp/auth_callback",        # IDN homoglyph (Cyrillic e)
    "https://claude.ai./api/mcp/auth_callback",           # trailing dot
])
async def test_register_refuses_lookalike_redirects(app, oauth, uri):
    before = (await _one(app, "select count(*) as n from connector_clients"))["n"]
    r = await oauth.post("/register", json={"redirect_uris": [uri], "client_name": "Sneaky",
                                            "grant_types": ["authorization_code", "refresh_token"]})
    assert r.status_code == 400 and r.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")
    assert (await _one(app, "select count(*) as n from connector_clients"))["n"] == before


async def test_long_client_name_is_capped(app, oauth):
    client = await _register(oauth, name="x" * 500)
    row = await _one(app, "select client_name from connector_clients where client_id = %s", client["client_id"])
    assert len(row["client_name"]) == connector_auth.MAX_CLIENT_NAME


# --- authorize ------------------------------------------------------------------------------------------------

async def test_authorize_refuses_redirect_dropped_from_allowlist_and_stores_nothing(app, oauth, settings):
    client = await _register(oauth, CHATGPT)
    narrowed = settings.model_copy(update={"connector_redirect_uris": [CLAUDE]})
    provider = connector_auth.PondOAuthProvider(app.state.pool, narrowed)
    info = await provider.get_client(client["client_id"])
    _, challenge = _pkce()
    with pytest.raises(AuthorizeError):
        await provider.authorize(info, AuthorizationParams(
            state="s", scopes=None, code_challenge=challenge, redirect_uri=CHATGPT,
            redirect_uri_provided_explicitly=True))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_as_app(provider, narrowed)),
                                 base_url="https://pond.example.com") as c:
        r = await _authorize(c, client, challenge)
    assert connector_auth.WAIT_PATH not in r.headers.get("location", "")
    assert await _one(app, "select 1 from connector_requests where client_id = %s", client["client_id"]) is None


async def test_authorize_refuses_unregistered_redirect(app, oauth):
    client = await _register(oauth, CLAUDE)
    _, challenge = _pkce()
    r = await _authorize(oauth, client, challenge, redirect="https://claude.com/api/mcp/auth_callback")
    assert r.status_code == 400
    assert await _one(app, "select 1 from connector_requests where client_id = %s", client["client_id"]) is None


async def test_pkce_plain_is_refused(app, oauth):
    client = await _register(oauth)
    r = await _authorize(oauth, client, "plain-challenge-" + "a" * 40, method="plain")
    assert r.status_code == 302 and r.headers["location"].startswith(CLAUDE + "?error=invalid_request")
    assert await _one(app, "select 1 from connector_requests where client_id = %s", client["client_id"]) is None


async def test_authorize_refuses_another_resource_and_scope(app, oauth):
    client = await _register(oauth)
    info = await oauth.provider.get_client(client["client_id"])
    _, challenge = _pkce()
    for kw, err in (({"resource": "https://other.example/mcp"}, "invalid_target"), ({"scopes": ["admin"]}, "invalid_scope")):
        args = {"state": "s", "scopes": None, "code_challenge": challenge, "redirect_uri": CLAUDE,
                "redirect_uri_provided_explicitly": True, **kw}
        with pytest.raises(AuthorizeError) as exc:
            await oauth.provider.authorize(info, AuthorizationParams(**args))
        assert exc.value.error == err


async def test_authorize_stores_unbound_pending_request_and_waiting_page_shows_code(app, oauth):
    client, _, wait, req = await _start(app, oauth, CHATGPT, "ChatGPT")
    row = await _one(app, "select * from connector_requests where id = %s", req)
    assert row["status"] == "pending" and row["decided_by"] is None and row["connection_id"] is None
    assert row["wait_hash"] == hashlib.sha256(wait.encode()).digest()
    assert len(row["short_code"]) == 4 and set(row["short_code"]) <= set(connector_auth.CODE_ALPHABET)
    assert not set("01OIL5S2Z8B6G") & set(connector_auth.CODE_ALPHABET)
    assert 590 <= (row["expires_at"] - row["created_at"]).total_seconds() <= 600
    st = await oauth.provider.waiting_status(wait)
    assert st["status"] == "pending" and st["client_name"] == "ChatGPT" and st["short_code"] == row["short_code"]
    assert 0 < st["expires_in"] <= 600 and st["redirect_url"] is None
    # the unauthenticated poller learns nothing about the tailnet: no origin, no request id
    assert set(st) == {"client_name", "short_code", "status", "expires_in", "redirect_url", "timed_out"}
    assert str(req) not in str(st) and "localhost" not in str(st)
    assert await oauth.provider.waiting_status("not-a-token") is None


# --- tailnet consent ------------------------------------------------------------------------------------------

async def test_pending_request_shown_to_owner(app, oauth, client, signed_in):
    _, _, _, req = await _start(app, oauth, CHATGPT, "ChatGPT")
    r = await client.get(f"{API}/pending/{req}")
    assert r.status_code == 200
    body = r.json()
    assert body["client_name"] == "ChatGPT" and body["redirect_host"] == "chatgpt.com" and body["app"] == "chatgpt"
    assert len(body["short_code"]) == 4 and 0 < body["expires_in"] <= 600
    assert "search" in body["tools"] and "message_agent" in body["tools"]
    listing = (await client.get(API)).json()
    assert any(p["id"] == str(req) for p in listing["pending"])
    assert (await client.get(f"{API}/pending/00000000-0000-0000-0000-000000000000")).status_code == 404


async def test_approve_needs_step_up(app, oauth, client, signed_in):
    _, _, wait, req = await _start(app, oauth)
    await _exec(app, "update web_sessions set verified_until = null where user_id = %s", signed_in["user_id"])
    r = await client.post(f"{API}/pending/{req}/approve", headers=H)
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert (await oauth.provider.waiting_status(wait))["status"] == "pending"
    await _exec(app, "update web_sessions set verified_until = now() + interval '10 minutes' where user_id = %s",
                signed_in["user_id"])
    assert (await client.post(f"{API}/pending/{req}/approve", headers=H)).status_code == 200


async def test_approve_binds_request_to_approver_and_flow_completes(app, oauth, client, signed_in):
    oc, verifier, wait, req = await _start(app, oauth)
    r = await client.post(f"{API}/pending/{req}/approve", headers=H)
    assert r.status_code == 200
    conn_id = r.json()["connection_id"]
    c = await _one(app, "select * from connections where id = %s", conn_id)
    assert c["user_id"] == signed_in["user_id"] and c["app"] == "claude" and c["client_name"] == "Claude"
    audit = await _one(app, "select * from audit_log where action = 'connection.approve' and target = %s", conn_id)
    assert audit["actor_user_id"] == signed_in["user_id"] and audit["outcome"] == "ok"

    st = await oauth.provider.waiting_status(wait)
    assert st["status"] == "approved" and set(st) == {"client_name", "short_code", "status", "expires_in",
                                                      "redirect_url", "timed_out"}
    q = parse_qs(urlparse(st["redirect_url"]).query)
    assert st["redirect_url"].startswith(CLAUDE + "?") and q["state"] == ["st-1"]
    again = await oauth.provider.waiting_status(wait)
    assert again["status"] == "approved" and again["redirect_url"] is None  # the code is handed out once

    r = await _token(oauth, oc, grant_type="authorization_code", code=q["code"][0], redirect_uri=CLAUDE,
                     code_verifier=verifier)
    assert r.status_code == 200, r.text
    tok = r.json()
    assert tok["expires_in"] == 3600 and tok["refresh_token"] and tok["token_type"].lower() == "bearer"
    at = await oauth.provider.load_access_token(tok["access_token"])
    assert at.subject == str(signed_in["user_id"]) and at.user_id == str(signed_in["user_id"])
    assert at.connection_id == conn_id and at.app == "claude"
    assert at.resource == "https://pond.example.com/mcp" and at.scopes == [connector_auth.SCOPE]
    assert await _one(app, "select 1 from audit_log where action = 'connection.grant' and target = %s", conn_id)
    used = await _one(app, "select last_used_at from connections where id = %s", conn_id)
    assert used["last_used_at"] is not None

    listing = (await client.get(API)).json()
    mine = [x for x in listing["data"] if x["id"] == conn_id]
    assert mine and mine[0]["app"] == "claude" and mine[0]["last_used_at"] and mine[0]["revoked_at"] is None
    assert not any(p["id"] == str(req) for p in listing["pending"])


async def test_secrets_are_hashed_at_rest(app, oauth, client, signed_in):
    _, tok, conn_id = await _connect(app, oauth, client)
    rows = await _exec(app, "select token_hash from connector_tokens where connection_id = %s", conn_id)
    hashes = {bytes(r["token_hash"]) for r in rows}
    for t in (tok["access_token"], tok["refresh_token"]):
        assert hashlib.sha256(t.encode()).digest() in hashes
    dump = str(await _exec(app, "select * from connector_tokens")) + str(await _exec(app, "select * from connector_codes"))
    assert tok["access_token"] not in dump and tok["refresh_token"] not in dump


async def test_wrong_pkce_verifier_refused(app, oauth, client, signed_in):
    oc, _, wait, req = await _start(app, oauth)
    await client.post(f"{API}/pending/{req}/approve", headers=H)
    code = parse_qs(urlparse((await oauth.provider.waiting_status(wait))["redirect_url"]).query)["code"][0]
    r = await _token(oauth, oc, grant_type="authorization_code", code=code, redirect_uri=CLAUDE,
                     code_verifier=pysecrets.token_urlsafe(48))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_code_reuse_refused_and_revokes_connection(app, oauth, client, signed_in):
    oc, verifier, wait, req = await _start(app, oauth)
    conn_id = (await client.post(f"{API}/pending/{req}/approve", headers=H)).json()["connection_id"]
    code = parse_qs(urlparse((await oauth.provider.waiting_status(wait))["redirect_url"]).query)["code"][0]
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": CLAUDE, "code_verifier": verifier}
    first = await _token(oauth, oc, **form)
    assert first.status_code == 200
    second = await _token(oauth, oc, **form)
    assert second.status_code == 400 and second.json()["error"] == "invalid_grant"
    assert await oauth.provider.load_access_token(first.json()["access_token"]) is None
    c = await _one(app, "select revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_reason"] == "code_reuse"
    assert (await _client_audit(app, "connection.revoke", conn_id))["detail"]["reason"] == "code_reuse"


async def test_expired_code_refused(app, oauth, client, signed_in):
    oc, verifier, wait, req = await _start(app, oauth)
    await client.post(f"{API}/pending/{req}/approve", headers=H)
    code = parse_qs(urlparse((await oauth.provider.waiting_status(wait))["redirect_url"]).query)["code"][0]
    row = await _one(app, "select * from connector_codes where request_id = %s", req)
    assert 55 <= (row["expires_at"] - row["created_at"]).total_seconds() <= 60
    await _exec(app, "update connector_codes set expires_at = now() - interval '1 second' where request_id = %s", req)
    r = await _token(oauth, oc, grant_type="authorization_code", code=code, redirect_uri=CLAUDE,
                     code_verifier=verifier)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_code_from_another_client_refused(app, oauth, client, signed_in):
    _, verifier, wait, req = await _start(app, oauth)
    await client.post(f"{API}/pending/{req}/approve", headers=H)
    code = parse_qs(urlparse((await oauth.provider.waiting_status(wait))["redirect_url"]).query)["code"][0]
    other = await _register(oauth)
    r = await _token(oauth, other, grant_type="authorization_code", code=code, redirect_uri=CLAUDE,
                     code_verifier=verifier)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_expired_access_and_refresh_tokens_refused(app, oauth, client, signed_in):
    oc, tok, conn_id = await _connect(app, oauth, client)
    rows = {r["kind"]: r for r in await _exec(app, "select * from connector_tokens where connection_id = %s", conn_id)}
    assert 3590 <= (rows["access"]["expires_at"] - rows["access"]["created_at"]).total_seconds() <= 3600
    assert (rows["refresh"]["expires_at"] - rows["refresh"]["created_at"]) == timedelta(days=30)
    await _exec(app, "update connector_tokens set expires_at = now() - interval '1 second' where connection_id = %s",
                conn_id)
    assert await oauth.provider.load_access_token(tok["access_token"]) is None
    r = await _token(oauth, oc, grant_type="refresh_token", refresh_token=tok["refresh_token"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_refresh_rotates(app, oauth, client, signed_in):
    oc, tok, conn_id = await _connect(app, oauth, client)
    r = await _token(oauth, oc, grant_type="refresh_token", refresh_token=tok["refresh_token"])
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["refresh_token"] != tok["refresh_token"] and new["access_token"] != tok["access_token"]
    assert await oauth.provider.load_access_token(tok["access_token"]) is None  # the old pair's access stops
    at = await oauth.provider.load_access_token(new["access_token"])
    assert at.connection_id == conn_id and at.subject == str(signed_in["user_id"])


async def _refresh(oauth, oc, rt):
    return await _token(oauth, oc, grant_type="refresh_token", refresh_token=rt)


async def _client_audit(app, action, conn_id):
    """Revocations the client triggered are audited as the connector, never as the owner."""
    a = await _one(app, "select * from audit_log where action = %s and target = %s", action, conn_id)
    assert a is not None and a["actor_user_id"] is None
    assert a["detail"]["actor"] == "connector" and a["detail"]["connection_id"] == conn_id
    return a


async def test_refresh_reuse_after_grace_revokes_connection(app, oauth, client, signed_in):
    """Review Focus 3: a rotated refresh token presented again after the 60 s grace revokes the connection."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    r1 = await _refresh(oauth, oc, tok["refresh_token"])
    assert r1.status_code == 200
    await _exec(app, "update connector_tokens set replaced_at = now() - interval '61 seconds' where token_hash = %s",
                hashlib.sha256(tok["refresh_token"].encode()).digest())
    r2 = await _refresh(oauth, oc, tok["refresh_token"])
    assert r2.status_code == 400 and r2.json()["error"] == "invalid_grant"
    assert await oauth.provider.load_access_token(r1.json()["access_token"]) is None
    assert (await _refresh(oauth, oc, r1.json()["refresh_token"])).status_code == 400
    c = await _one(app, "select revoked_at, revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_at"] is not None and c["revoked_reason"] == "refresh_reuse"
    a = await _client_audit(app, "connection.refresh_reuse", conn_id)
    assert tok["refresh_token"] not in str(a["detail"])
    rv = await _client_audit(app, "connection.revoke", conn_id)
    assert rv["detail"]["reason"] == "refresh_reuse"


async def test_refresh_grace_lets_immediate_predecessor_rotate_again(app, oauth, client, signed_in):
    """Like a sibling app's REFRESH_GRACE: two conversations refreshing at once both get a working pair (a sibling pair)."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    r1 = await _refresh(oauth, oc, tok["refresh_token"])
    r2 = await _refresh(oauth, oc, tok["refresh_token"])
    assert r1.status_code == 200 and r2.status_code == 200, r2.text
    assert r2.json()["refresh_token"] != r1.json()["refresh_token"]
    for t in (r1.json(), r2.json()):
        assert await oauth.provider.load_access_token(t["access_token"]) is not None
    c = await _one(app, "select revoked_at from connections where id = %s", conn_id)
    assert c["revoked_at"] is None


@pytest.mark.parametrize("winner", ["successor", "sibling"])
async def test_only_one_refresh_chain_survives_a_grace_sibling(app, oauth, client, signed_in, winner):
    """Ruling: one live refresh chain per connection. Of the successor and the grace sibling, the first to rotate
    wins; the other chain's refresh and access tokens are revoked, the connection stays live, and it is audited."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    successor = (await _refresh(oauth, oc, tok["refresh_token"])).json()
    sibling = (await _refresh(oauth, oc, tok["refresh_token"])).json()
    first, other = (successor, sibling) if winner == "successor" else (sibling, successor)
    r = await _refresh(oauth, oc, first["refresh_token"])
    assert r.status_code == 200, r.text
    assert await oauth.provider.load_access_token(other["access_token"]) is None
    lost = await _refresh(oauth, oc, other["refresh_token"])
    assert lost.status_code == 400 and lost.json()["error"] == "invalid_grant"
    c = await _one(app, "select revoked_at from connections where id = %s", conn_id)
    assert c["revoked_at"] is None  # the connection stays; only the losing chain went
    assert await oauth.provider.load_access_token(r.json()["access_token"]) is not None
    assert (await _refresh(oauth, oc, r.json()["refresh_token"])).status_code == 200
    a = await _client_audit(app, "connection.refresh_chain_dropped", conn_id)
    assert a["outcome"] == "ok" and other["refresh_token"] not in str(a["detail"])
    assert await _one(app, "select 1 from audit_log where action = 'connection.refresh_reuse' and target = %s",
                      conn_id) is None


async def test_concurrent_refresh_loser_succeeds_in_grace(app, oauth, client, signed_in):
    """Both requests load the refresh token before either rotates it: the second exchange gets its own pair."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    info = await oauth.provider.get_client(oc["client_id"])
    rt1 = await oauth.provider.load_refresh_token(info, tok["refresh_token"])
    rt2 = await oauth.provider.load_refresh_token(info, tok["refresh_token"])
    first, second = await asyncio.gather(oauth.provider.exchange_refresh_token(info, rt1, rt1.scopes),
                                         oauth.provider.exchange_refresh_token(info, rt2, rt2.scopes))
    assert first.refresh_token != second.refresh_token
    assert await oauth.provider.load_access_token(first.access_token) is not None
    assert await oauth.provider.load_access_token(second.access_token) is not None


async def test_grand_predecessor_in_grace_revokes(app, oauth, client, signed_in):
    """Only the immediately previous token has the grace: once its successor rotated too, it is reuse."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    r1 = await _refresh(oauth, oc, tok["refresh_token"])
    r2 = await _refresh(oauth, oc, r1.json()["refresh_token"])
    assert r2.status_code == 200
    r3 = await _refresh(oauth, oc, tok["refresh_token"])  # within 60 s, but two rotations old
    assert r3.status_code == 400
    assert await oauth.provider.load_access_token(r2.json()["access_token"]) is None
    c = await _one(app, "select revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_reason"] == "refresh_reuse"


async def test_predecessor_whose_successor_was_revoked_has_no_grace(app, oauth, client, signed_in):
    oc, tok, conn_id = await _connect(app, oauth, client)
    r1 = await _refresh(oauth, oc, tok["refresh_token"])
    await _exec(app, "update connector_tokens set revoked_at = now() where token_hash = %s",
                hashlib.sha256(r1.json()["refresh_token"].encode()).digest())
    assert (await _refresh(oauth, oc, tok["refresh_token"])).status_code == 400
    c = await _one(app, "select revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_reason"] == "refresh_reuse"


async def test_revoke_kills_tokens_immediately(app, oauth, client, signed_in):
    oc, tok, conn_id = await _connect(app, oauth, client)
    r = await client.delete(f"{API}/{conn_id}", headers=H)
    assert r.status_code == 200
    assert await oauth.provider.load_access_token(tok["access_token"]) is None
    r = await _token(oauth, oc, grant_type="refresh_token", refresh_token=tok["refresh_token"])
    assert r.status_code == 400
    a = await _one(app, "select * from audit_log where action = 'connection.revoke' and target = %s", conn_id)
    assert a["actor_user_id"] == signed_in["user_id"] and a["detail"]["reason"] == "user"
    assert (await client.delete(f"{API}/{conn_id}", headers=H)).status_code == 404  # already revoked
    listing = (await client.get(API)).json()["data"]
    assert not any(x["id"] == conn_id for x in listing)


async def test_oauth_revocation_endpoint_revokes_connection(app, oauth, client, signed_in):
    oc, tok, conn_id = await _connect(app, oauth, client)
    r = await oauth.post("/revoke", data={"token": tok["refresh_token"], "client_id": oc["client_id"],
                                          "client_secret": oc["client_secret"]})
    assert r.status_code == 200
    assert await oauth.provider.load_access_token(tok["access_token"]) is None
    c = await _one(app, "select revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_reason"] == "oauth"
    assert (await _client_audit(app, "connection.revoke", conn_id))["detail"]["reason"] == "oauth"


async def test_oauth_revoke_with_an_already_rotated_refresh_token_is_a_client_revoke(app, oauth, client, signed_in):
    """A client cleaning up with its previous refresh token: the connection goes as an oauth revoke, never as a
    stolen-token event."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    assert (await _refresh(oauth, oc, tok["refresh_token"])).status_code == 200
    await _exec(app, "update connector_tokens set replaced_at = now() - interval '61 seconds' where token_hash = %s",
                hashlib.sha256(tok["refresh_token"].encode()).digest())
    r = await oauth.post("/revoke", data={"token": tok["refresh_token"], "client_id": oc["client_id"],
                                          "client_secret": oc["client_secret"]})
    assert r.status_code == 200
    c = await _one(app, "select revoked_at, revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_at"] is not None and c["revoked_reason"] == "oauth"
    assert (await _client_audit(app, "connection.revoke", conn_id))["detail"]["reason"] == "oauth"
    assert await _one(app, "select 1 from audit_log where action = 'connection.refresh_reuse' and target = %s",
                      conn_id) is None


async def test_loading_a_rotated_refresh_token_has_no_side_effect(app, oauth, client, signed_in):
    """Reuse is decided by the exchange under its row lock, not by the loader (the revoke endpoint loads too)."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    assert (await _refresh(oauth, oc, tok["refresh_token"])).status_code == 200
    await _exec(app, "update connector_tokens set replaced_at = now() - interval '61 seconds' where token_hash = %s",
                hashlib.sha256(tok["refresh_token"].encode()).digest())
    info = await oauth.provider.get_client(oc["client_id"])
    assert await oauth.provider.load_refresh_token(info, tok["refresh_token"]) is not None
    assert (await _one(app, "select revoked_at from connections where id = %s", conn_id))["revoked_at"] is None


# --- fresh device, device lock, pending cap -----------------------------------------------------------------------

async def test_fresh_device_cannot_approve_a_connection(app, oauth, client, signed_in):
    """Same rule as cards: a passkey added in the last 24 h cannot approve; same 403 shape (a plain message)."""
    _, _, wait, req = await _start(app, oauth)
    await _exec(app, "update devices set approve_after = now() + interval '1 day' where id = %s",
                signed_in["device_id"])
    try:
        r = await client.post(f"{API}/pending/{req}/approve", headers=H)
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert isinstance(detail, str) and "added recently" in detail and "use an older device" in detail
        assert (await oauth.provider.waiting_status(wait))["status"] == "pending"
        assert await _one(app, "select 1 from connections where id in (select connection_id from connector_requests "
                               "where id = %s)", req) is None
        # before the step-up question too: no Face ID prompt for an approval that would be refused
        await _exec(app, "update web_sessions set verified_until = null where user_id = %s", signed_in["user_id"])
        assert (await client.post(f"{API}/pending/{req}/approve", headers=H)).status_code == 403
    finally:
        await _exec(app, "update devices set approve_after = null where id = %s", signed_in["device_id"])
        await _exec(app, "update web_sessions set verified_until = now() + interval '10 minutes' where user_id = %s",
                    signed_in["user_id"])
    assert (await client.post(f"{API}/pending/{req}/approve", headers=H)).status_code == 200


async def test_approve_refuses_a_removed_device(app, oauth, signed_in):
    _, _, wait, req = await _start(app, oauth)
    await _exec(app, "update devices set revoked_at = now() where id = %s", signed_in["device_id"])
    try:
        async with app.state.pool.connection() as conn:
            with pytest.raises(connector_auth.DeviceRefused):
                async with conn.transaction():
                    await connector_auth.approve(conn, req, user_id=signed_in["user_id"],
                                                 device_id=signed_in["device_id"])
        assert (await oauth.provider.waiting_status(wait))["status"] == "pending"
    finally:
        await _exec(app, "update devices set revoked_at = null where id = %s", signed_in["device_id"])


async def test_approve_and_device_removal_serialise(app, oauth, signed_in):
    """approve holds the device row (for share): a removal that starts meanwhile waits, then revokes the new
    connection with the device."""
    from uacc import auth
    _, _, _, req = await _start(app, oauth)
    remover = auth.Principal(signed_in["user_id"], signed_in["device_id"], "owner", True)
    async with app.state.pool.connection() as conn:
        async with conn.transaction():
            approved = await connector_auth.approve(conn, req, user_id=signed_in["user_id"],
                                                    device_id=signed_in["device_id"])
            removal = asyncio.create_task(auth.revoke_device(app.state.pool, remover, signed_in["device_id"]))
            await asyncio.sleep(0.3)
            assert not removal.done()  # waits for the approval's lock on the device row
    try:
        await asyncio.wait_for(removal, 5)
        c = await _one(app, "select revoked_reason from connections where id = %s", approved["connection_id"])
        assert c["revoked_reason"] == "device"
    finally:
        await _exec(app, "update devices set revoked_at = null where id = %s", signed_in["device_id"])
        await _exec(app, "update web_sessions set revoked_at = null where device_id = %s", signed_in["device_id"])


async def test_at_most_ten_live_pending_requests(app, oauth, monkeypatch):
    """The eleventh live request is refused (the provider says temporarily_unavailable; the mounted endpoint
    answers 429, see test_mcp_connector); the ten already waiting stay. Expired ones don't count."""
    monkeypatch.setattr(connector_auth, "MAX_PENDING", 10)
    await _exec(app, "update connector_requests set status = 'expired' where status = 'pending'")
    reqs = [(await _start(app, oauth))[3] for _ in range(10)]
    client = await _register(oauth)
    _, challenge = _pkce()
    r = await _authorize(oauth, client, challenge)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["temporarily_unavailable"]
    assert (await _one(app, "select count(*) as n from connector_requests where client_id = %s",
                       client["client_id"]))["n"] == 0
    assert (await _one(app, "select count(*) as n from connector_requests where status = 'pending' "
                            "and expires_at > now()"))["n"] == 10
    await _exec(app, "update connector_requests set expires_at = now() - interval '1 second' where id = %s", reqs[0])
    assert (await _authorize(oauth, client, challenge)).headers["location"].startswith(
        "https://pond.example.com/mcp/waiting?")


async def test_pending_list_is_capped_newest_first(app, oauth, client, signed_in):
    await _exec(app, "update connector_requests set status = 'expired' where status = 'pending'")
    reqs = [(await _start(app, oauth))[3] for _ in range(12)]
    listing = (await client.get(API)).json()["pending"]
    assert len(listing) == connector_auth.PENDING_LIST_MAX == 10
    assert [p["id"] for p in listing] == [str(r) for r in reversed(reqs)][:10]


@pytest.mark.parametrize("change", ["update users set disabled_at = now() where id = %s",
                                    "update users set role = 'read_only' where id = %s"])
async def test_disabled_or_demoted_user_tokens_stop(app, oauth, client, signed_in, change):
    oc, tok, _ = await _connect(app, oauth, client)
    await _exec(app, change, signed_in["user_id"])
    try:
        assert await oauth.provider.load_access_token(tok["access_token"]) is None
        r = await _refresh(oauth, oc, tok["refresh_token"])
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
        info = await oauth.provider.get_client(oc["client_id"])
        rt = await _one(app, "select 1 from connector_tokens where token_hash = %s and replaced_at is null",
                        hashlib.sha256(tok["refresh_token"].encode()).digest())
        assert rt is not None  # nothing rotated
        assert await oauth.provider.load_refresh_token(info, tok["refresh_token"]) is None
    finally:
        await _exec(app, "update users set disabled_at = null, role = 'owner' where id = %s", signed_in["user_id"])


async def test_access_token_for_another_audience_refused(app, oauth, client, signed_in):
    _, tok, _ = await _connect(app, oauth, client)
    await _exec(app, "update connector_tokens set resource = 'https://old-host.example/mcp' where token_hash = %s",
                hashlib.sha256(tok["access_token"].encode()).digest())
    assert await oauth.provider.load_access_token(tok["access_token"]) is None


async def test_uncompleted_connection_not_listed(app, oauth, client, signed_in):
    """Approved, but the code was never exchanged: once no code can arrive any more, it is not listed."""
    _, _, _, req = await _start(app, oauth)
    conn_id = (await client.post(f"{API}/pending/{req}/approve", headers=H)).json()["connection_id"]
    assert any(x["id"] == conn_id for x in (await client.get(API)).json()["data"])  # still completing
    await _exec(app, "update connections set created_at = now() - interval '7 minutes' where id = %s", conn_id)
    assert not any(x["id"] == conn_id for x in (await client.get(API)).json()["data"])


async def test_completed_old_connection_still_listed(app, oauth, client, signed_in):
    _, _, conn_id = await _connect(app, oauth, client)
    await _exec(app, "update connections set created_at = now() - interval '7 days' where id = %s", conn_id)
    assert any(x["id"] == conn_id for x in (await client.get(API)).json()["data"])


async def test_short_code_unique_among_pending_by_constraint(app, oauth, monkeypatch):
    _, _, _, req = await _start(app, oauth)
    taken = (await _one(app, "select short_code from connector_requests where id = %s", req))["short_code"]
    other = next(c * 4 for c in connector_auth.CODE_ALPHABET if c * 4 != taken)
    codes = iter([taken, taken, other])
    monkeypatch.setattr(connector_auth, "_random_code", lambda: next(codes))
    _, _, _, req2 = await _start(app, oauth)
    assert (await _one(app, "select short_code from connector_requests where id = %s", req2))["short_code"] == other
    import psycopg
    with pytest.raises(psycopg.errors.UniqueViolation):
        await _exec(app, "update connector_requests set short_code = %s where id = %s", taken, req2)


async def test_expired_pending_request_frees_its_short_code(app, oauth, monkeypatch):
    _, _, wait, req = await _start(app, oauth)
    code = (await _one(app, "select short_code from connector_requests where id = %s", req))["short_code"]
    await _exec(app, "update connector_requests set expires_at = now() - interval '1 second' where id = %s", req)
    monkeypatch.setattr(connector_auth, "_random_code", lambda: code)
    _, _, _, req2 = await _start(app, oauth)
    assert (await _one(app, "select short_code from connector_requests where id = %s", req2))["short_code"] == code
    assert (await oauth.provider.waiting_status(wait))["status"] == "expired"


async def test_two_concurrent_code_exchanges_one_wins(app, oauth, client, signed_in):
    from mcp.server.auth.provider import TokenError
    oc, _, wait, req = await _start(app, oauth)
    await client.post(f"{API}/pending/{req}/approve", headers=H)
    code = parse_qs(urlparse((await oauth.provider.waiting_status(wait))["redirect_url"]).query)["code"][0]
    info = await oauth.provider.get_client(oc["client_id"])
    ac = await oauth.provider.load_authorization_code(info, code)
    results = await asyncio.gather(oauth.provider.exchange_authorization_code(info, ac),
                                   oauth.provider.exchange_authorization_code(info, ac), return_exceptions=True)
    assert sum(isinstance(r, TokenError) for r in results) == 1
    assert sum(not isinstance(r, Exception) for r in results) == 1


async def test_approve_and_deny_race_one_wins(app, oauth, client, signed_in):
    _, _, wait, req = await _start(app, oauth)
    a, d = await asyncio.gather(client.post(f"{API}/pending/{req}/approve", headers=H),
                                client.post(f"{API}/pending/{req}/deny", headers=H))
    assert sorted([a.status_code, d.status_code]) == [200, 409]
    st = (await oauth.provider.waiting_status(wait))["status"]
    assert st == ("approved" if a.status_code == 200 else "denied")
    assert (await _one(app, "select count(*) as n from connections where id in "
                            "(select connection_id from connector_requests where id = %s)", req))["n"] == \
        (1 if a.status_code == 200 else 0)


async def test_deny_ends_request(app, oauth, client, signed_in):
    _, _, wait, req = await _start(app, oauth)
    r = await client.post(f"{API}/pending/{req}/deny", headers=H)
    assert r.status_code == 200
    st = await oauth.provider.waiting_status(wait)
    assert st["status"] == "denied"
    q = parse_qs(urlparse(st["redirect_url"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["st-1"] and "code" not in q
    assert (await client.post(f"{API}/pending/{req}/approve", headers=H)).status_code == 409
    assert (await client.post(f"{API}/pending/{req}/deny", headers=H)).status_code == 409
    assert await _one(app, "select 1 from audit_log where action = 'connection.deny' and target = %s", str(req))
    assert await _one(app, "select 1 from connector_codes where request_id = %s", req) is None


async def test_decided_request_reports_status_and_server_time(app, oauth, client, signed_in):
    _, _, _, req = await _start(app, oauth)
    r = await client.post(f"{API}/pending/{req}/deny", headers=H)
    assert r.status_code == 200
    row = await _one(app, "select decided_at from connector_requests where id = %s", req)
    assert r.json() == {"ok": True, "decided_at": row["decided_at"].isoformat()}
    g = await client.get(f"{API}/pending/{req}")
    assert g.status_code == 409
    assert g.json()["detail"] == {"message": "this connection request was already answered", "status": "denied",
                                  "decided_at": row["decided_at"].isoformat()}
    again = await client.post(f"{API}/pending/{req}/approve", headers=H)
    assert again.status_code == 409 and again.json()["detail"]["status"] == "denied"

    _, _, _, req2 = await _start(app, oauth)
    a = await client.post(f"{API}/pending/{req2}/approve", headers=H)
    assert a.status_code == 200
    row2 = await _one(app, "select decided_at from connector_requests where id = %s", req2)
    assert a.json()["decided_at"] == row2["decided_at"].isoformat()
    g2 = (await client.get(f"{API}/pending/{req2}")).json()["detail"]
    assert g2["status"] == "approved" and g2["decided_at"] == row2["decided_at"].isoformat()


async def test_expired_request_cannot_be_approved(app, oauth, client, signed_in):
    _, _, wait, req = await _start(app, oauth)
    await _exec(app, "update connector_requests set expires_at = now() - interval '1 second' where id = %s", req)
    assert (await oauth.provider.waiting_status(wait))["status"] == "expired"
    assert (await client.get(f"{API}/pending/{req}")).status_code == 404
    assert (await client.post(f"{API}/pending/{req}/approve", headers=H)).status_code == 404
    assert not any(p["id"] == str(req) for p in (await client.get(API)).json()["pending"])


async def test_foreign_user_cannot_reapprove_see_or_revoke(app, oauth, client, signed_in):
    _, tok, conn_id = await _connect(app, oauth, client)
    req = (await _one(app, "select id from connector_requests where connection_id = %s", conn_id))["id"]
    _, other_token = await _session(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:9140",
                                 headers={"origin": "http://localhost:9140"}) as other:
        other.cookies.set("uacc_session", other_token)
        assert (await other.post(f"{API}/pending/{req}/approve", headers=H)).status_code == 409
        assert (await other.post(f"{API}/pending/{req}/deny", headers=H)).status_code == 409
        assert not any(x["id"] == conn_id for x in (await other.get(API)).json()["data"])
        assert (await other.delete(f"{API}/{conn_id}", headers=H)).status_code == 404
    assert await oauth.provider.load_access_token(tok["access_token"]) is not None
    c = await _one(app, "select user_id, revoked_at from connections where id = %s", conn_id)
    assert c["user_id"] == signed_in["user_id"] and c["revoked_at"] is None


async def test_read_only_user_cannot_approve(app, oauth):
    _, _, wait, req = await _start(app, oauth)
    _, token = await _session(app, role="read_only")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:9140",
                                 headers={"origin": "http://localhost:9140"}) as ro:
        ro.cookies.set("uacc_session", token)
        assert (await ro.post(f"{API}/pending/{req}/approve", headers=H)).status_code == 403
    assert (await oauth.provider.waiting_status(wait))["status"] == "pending"


async def test_routes_need_sign_in(client):
    assert (await client.get(API)).status_code == 401


async def test_app_label():
    assert connector_auth.app_label("https://claude.ai/api/mcp/auth_callback") == "claude"
    assert connector_auth.app_label("https://claude.com/api/mcp/auth_callback") == "claude"
    assert connector_auth.app_label("https://chatgpt.com/connector_platform_oauth_redirect") == "chatgpt"
    assert connector_auth.app_label("https://example.com/cb") == "other"


def test_lock_has_mcp_with_hashes():
    lock = (Path(__file__).resolve().parents[1] / "requirements.lock.txt").read_text()
    block = lock.split("\nmcp==2.3.0 \\\n", 1)[1].split("\n    # via", 1)[0]
    assert "--hash=sha256:" in block


async def test_refresh_grace_is_usable_once_per_rotated_token(app, oauth, client, signed_in):
    """The grace exists for two racing requesters: one sibling pair. A second grace use of the same token is reuse."""
    oc, tok, conn_id = await _connect(app, oauth, client)
    r1 = await _refresh(oauth, oc, tok["refresh_token"])
    r2 = await _refresh(oauth, oc, tok["refresh_token"])  # the grace use
    assert r1.status_code == 200 and r2.status_code == 200
    r3 = await _refresh(oauth, oc, tok["refresh_token"])  # within 60 s again: reuse
    assert r3.status_code == 400 and r3.json()["error"] == "invalid_grant"
    for t in (r1.json(), r2.json()):
        assert await oauth.provider.load_access_token(t["access_token"]) is None
    c = await _one(app, "select revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_reason"] == "refresh_reuse"


async def test_concurrent_grace_uses_only_one_succeeds(app, oauth, client, signed_in):
    from mcp.server.auth.provider import TokenError
    oc, tok, conn_id = await _connect(app, oauth, client)
    info = await oauth.provider.get_client(oc["client_id"])
    assert (await _refresh(oauth, oc, tok["refresh_token"])).status_code == 200
    rt = await oauth.provider.load_refresh_token(info, tok["refresh_token"])
    results = await asyncio.gather(oauth.provider.exchange_refresh_token(info, rt, rt.scopes),
                                   oauth.provider.exchange_refresh_token(info, rt, rt.scopes), return_exceptions=True)
    assert sum(isinstance(r, TokenError) for r in results) == 1
    c = await _one(app, "select revoked_reason from connections where id = %s", conn_id)
    assert c["revoked_reason"] == "refresh_reuse"


@pytest.mark.parametrize("change", ["update users set disabled_at = now() where id = %s",
                                    "update users set role = 'read_only' where id = %s"])
async def test_code_exchange_refuses_disabled_or_demoted_owner(app, oauth, client, signed_in, change):
    from mcp.server.auth.provider import TokenError
    oc, _, wait, req = await _start(app, oauth)
    conn_id = (await client.post(f"{API}/pending/{req}/approve", headers=H)).json()["connection_id"]
    code = parse_qs(urlparse((await oauth.provider.waiting_status(wait))["redirect_url"]).query)["code"][0]
    info = await oauth.provider.get_client(oc["client_id"])
    ac = await oauth.provider.load_authorization_code(info, code)
    await _exec(app, change, signed_in["user_id"])
    try:
        with pytest.raises(TokenError):
            await oauth.provider.exchange_authorization_code(info, ac)
        assert await _one(app, "select 1 from connector_tokens where connection_id = %s", conn_id) is None
        assert await _one(app, "select 1 from audit_log where action = 'connection.grant' and target = %s",
                          conn_id) is None
    finally:
        await _exec(app, "update users set disabled_at = null, role = 'owner' where id = %s", signed_in["user_id"])


async def test_refused_registration_is_audited_with_the_address_and_error_unchanged(app, oauth):
    evil = "https://evil.example/cb"
    r = await oauth.post("/register", json={"redirect_uris": [evil, "https://evil.example/" + "a" * 500], "client_name": "N" * 300,
                                            "grant_types": ["authorization_code", "refresh_token"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    assert r.json()["error_description"] == f"redirect URI not allowed: {evil}"
    row = await _one(app, "select * from audit_log where action = 'connection.register_refused' "
                          "order by id desc limit 1")
    assert row["actor_user_id"] is None
    d = row["detail"]
    assert d["actor"] == "connector" and d["redirect_uris"][0] == evil
    assert len(d["redirect_uris"][1]) == 200 and len(d["client_name"]) == 100
    assert "client_secret" not in str(d)


async def test_refused_registration_audit_failure_still_returns_400(app, oauth, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("audit down")
    monkeypatch.setattr(connector_auth.audit, "record", boom)
    r = await oauth.post("/register", json={"redirect_uris": ["https://evil.example/cb"], "client_name": "Sneaky",
                                            "grant_types": ["authorization_code", "refresh_token"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"


async def test_refused_registration_logs_a_warning_with_the_address(app, oauth, caplog):
    with caplog.at_level("WARNING", logger="uacc.connector_auth"):
        await oauth.post("/register", json={"redirect_uris": ["https://evil.example/cb"], "client_name": "Sneaky",
                                            "grant_types": ["authorization_code", "refresh_token"]})
    assert any("register_refused" in m and "https://evil.example/cb" in m for m in caplog.messages)


async def test_allowed_registration_writes_no_refused_row(app, oauth):
    before = (await _one(app, "select count(*) as n from audit_log where action = 'connection.register_refused'"))["n"]
    await _register(oauth, CLAUDE)
    after = (await _one(app, "select count(*) as n from audit_log where action = 'connection.register_refused'"))["n"]
    assert after == before
