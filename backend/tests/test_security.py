import psycopg
import pytest
import respx

from uacc import secrets


async def test_api_requires_sign_in(client):
    for path in ["/api/v2/integrations", "/api/v2/devices",
                 "/api/v2/sessions?integration_id=hermes-test&profile_key=default"]:
        assert (await client.get(path)).status_code == 401, path


async def test_state_changes_need_custom_header_and_same_origin(client):
    assert (await client.post("/api/v2/auth/logout")).status_code == 403
    no_origin = await client.post("/api/v2/auth/logout", headers={"x-uacc-request": "1", "origin": ""})
    assert no_origin.status_code == 403  # a missing Origin is refused too
    r = await client.post("/api/v2/auth/logout", headers={"x-uacc-request": "1", "origin": "https://evil.example"})
    assert r.status_code == 403
    r = await client.post("/api/v2/auth/logout", headers={"x-uacc-request": "1", "origin": "http://localhost:9140"})
    assert r.status_code == 401  # past the origin check; since Release 3.4 logout is a signed-in route


async def test_first_passkey_needs_bootstrap_token(client):
    """Unauthenticated passkey registration is refused: 401 without a token, 401/403 with a guessed one
    (403 before the owner exists, 401 after - bootstrap is closed once there is an owner)."""
    h = {"x-uacc-request": "1"}
    assert (await client.post("/api/v2/auth/register/options", json={}, headers=h)).status_code == 401
    r = await client.post("/api/v2/auth/register/options", json={"bootstrap_token": "guess"}, headers=h)
    assert r.status_code in (401, 403)


async def test_login_challenge_is_single_use(client):
    h = {"x-uacc-request": "1"}
    challenge = (await client.post("/api/v2/auth/login/options", headers=h)).json()["challenge_id"]
    bogus = {"id": "AAAA", "rawId": "AAAA", "type": "public-key",
             "response": {"clientDataJSON": "e30", "authenticatorData": "AA", "signature": "AA"}}
    first = await client.post("/api/v2/auth/login/verify", json={"challenge_id": challenge, "credential": bogus}, headers=h)
    second = await client.post("/api/v2/auth/login/verify", json={"challenge_id": challenge, "credential": bogus}, headers=h)
    assert first.status_code == 401
    assert second.status_code == 400  # already consumed, even though the first attempt failed


async def test_failed_login_is_audited(app, client):
    h = {"x-uacc-request": "1"}
    challenge = (await client.post("/api/v2/auth/login/options", headers=h)).json()["challenge_id"]
    bogus = {"id": "AAAA", "rawId": "AAAA", "type": "public-key",
             "response": {"clientDataJSON": "e30", "authenticatorData": "AA", "signature": "AA"}}
    await client.post("/api/v2/auth/login/verify", json={"challenge_id": challenge, "credential": bogus}, headers=h)
    async with app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "select outcome from audit_log where action = 'login' order by id desc limit 1")).fetchone()
    assert row["outcome"] == "unknown_or_revoked_device"


async def test_audit_log_is_append_only(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("insert into audit_log (action, outcome) values ('t', 'ok')")
        with pytest.raises(psycopg.errors.RaiseException):
            async with conn.transaction():
                await conn.execute("update audit_log set outcome = 'changed'")
        with pytest.raises(psycopg.errors.RaiseException):
            async with conn.transaction():
                await conn.execute("delete from audit_log")


async def test_revoked_device_loses_access_immediately(app, client, signed_in):
    assert (await client.get("/api/v2/devices")).status_code == 200
    async with app.state.pool.connection() as conn:
        await conn.execute("update devices set revoked_at = now() where id = %s", (signed_in["device_id"],))
    assert (await client.get("/api/v2/devices")).status_code == 401


async def test_security_headers(client):
    r = await client.get("/healthz")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"


def _directives(csp: str) -> dict[str, str]:
    return {d.strip().split(" ", 1)[0]: d.strip().partition(" ")[2] for d in csp.split(";") if d.strip()}


async def test_app_pages_may_frame_only_their_own_blobs(client):
    """Final review I1: the app shows a PDF inside itself in a frame of a blob: address (read with its own sign-in);
    its pages allow frames and objects from 'self' and blob: and nothing else. Every answer still refuses to be
    framed, and API answers keep the strict policy (no frames at all)."""
    page = _directives((await client.get("/healthz")).headers["content-security-policy"])
    assert page["frame-src"] == "'self' blob:" and page["object-src"] == "'self' blob:"
    assert page["default-src"] == "'self'" and page["frame-ancestors"] == "'none'"
    api = await client.get("/api/v2/version")
    strict = _directives(api.headers["content-security-policy"])
    assert "frame-src" not in strict and "object-src" not in strict and strict["frame-ancestors"] == "'none'"
    assert "blob:" not in api.headers["content-security-policy"]
    for r in (api, await client.get("/healthz")):
        assert r.headers["x-frame-options"] == "DENY"


@respx.mock
async def test_only_main_agents_are_readable(client, signed_in):
    respx.get("http://hermes.test/p/wren/api/sessions").respond(json={"data": [
        {"id": "20261008_x", "source": "telegram", "title": "T", "message_count": 3, "started_at": 1.0,
         "last_active": 2.0, "ended_at": None, "parent_session_id": None}], "has_more": False})
    ok = await client.get("/api/v2/sessions?integration_id=hermes-test&profile_key=wren")  # the main agent
    assert ok.status_code == 200 and ok.json()["data"][0]["native_session_id"] == "20261008_x"
    for profile in ("default", "nokey"):  # keyed or not, non-main profiles are never read through UACC
        r = await client.get(f"/api/v2/sessions?integration_id=hermes-test&profile_key={profile}")
        assert r.status_code == 403, profile
    assert (await client.get("/api/v2/sessions?integration_id=other&profile_key=default")).status_code == 403


def test_secret_files_must_be_private(tmp_path):
    f = tmp_path / "k"
    f.write_text("value")
    f.chmod(0o644)
    with pytest.raises(secrets.SecretUnavailable):
        secrets.resolve(f"file:{f}")
    f.chmod(0o600)
    assert secrets.resolve(f"file:{f}") == "value"
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nAPI_SERVER_KEY='abc123'\n")
    env.chmod(0o600)
    assert secrets.resolve(f"hermes-env:{env}") == "abc123"
