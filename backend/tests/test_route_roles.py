"""Release 3.4 Task 1: every route carries a role tag from api/deps.py (`allow(...)` or `public`), a member is refused
(403) on every owner route before any 404/422, and the member-readable routes answer a member."""
import hashlib
import secrets as pysecrets
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.routing import APIRoute, iter_route_contexts

from uacc import main as uacc_main, weekly
from uacc.timeutil import to_local
from uacc.api import deps
from uacc.config import Settings
from uacc.db import MIGRATIONS
from .conftest import unlink_ventures

H = {"x-uacc-request": "1"}

# Routes that are not FastAPI API routes and so carry no tag: the static asset mount and the connector's own
# OAuth / MCP endpoints (they authenticate with the connector's bearer tokens, never a web session).
UNTAGGED_OK = {
    "/assets": "static files of the built PWA",
    "/mcp": "connector MCP endpoint and its OAuth sub-app (bearer token auth)",
    "/mcp/waiting": "connector consent waiting page (pending-request id auth)",
    "/.well-known/oauth-authorization-server/mcp": "OAuth metadata document",
    "/.well-known/oauth-authorization-server": "OAuth metadata document",
    "/.well-known/oauth-protected-resource/mcp": "OAuth metadata document",
    "/.well-known/oauth-protected-resource": "OAuth metadata document",
}

S = "/api/v2"
# The routes a member may call (spec 18.0, plan Task 1); every other API route is owner-only.
SIGNED_IN = {
    ("GET", f"{S}/integrations"), ("GET", f"{S}/sessions"), ("GET", f"{S}/sessions/{{session_id}}/messages"),
    ("GET", f"{S}/board"), ("GET", f"{S}/weeks"), ("GET", f"{S}/weeks/{{week_start}}"), ("GET", f"{S}/ventures"),
    ("GET", f"{S}/notifications"), ("POST", f"{S}/notifications/read-all"),
    ("GET", f"{S}/push/key"), ("POST", f"{S}/push/subscription"), ("GET", f"{S}/push/subscription"),
    ("DELETE", f"{S}/push/subscription"), ("POST", f"{S}/push/test"), ("GET", f"{S}/push/prefs"),
    ("PUT", f"{S}/push/prefs"), ("POST", f"{S}/push/mute"),
    ("GET", f"{S}/devices"), ("DELETE", f"{S}/devices/{{device_id}}"),
    ("POST", f"{S}/people/me/name"), ("POST", f"{S}/auth/logout"),
    # Task 2: a person's own ventures (members read only), and Documents (each person's own, plus owners' trusted
    # documents of a member's ventures, read only; "written by me" stays owner-only)
    ("GET", f"{S}/people/me/ventures"), ("PUT", f"{S}/people/me/ventures"),
    ("GET", f"{S}/documents"), ("POST", f"{S}/documents"), ("GET", f"{S}/documents/{{doc_id}}"),
    ("PATCH", f"{S}/documents/{{doc_id}}"), ("DELETE", f"{S}/documents/{{doc_id}}"),
    ("GET", f"{S}/documents/{{doc_id}}/versions"), ("GET", f"{S}/documents/{{doc_id}}/versions/{{version}}"),
    ("POST", f"{S}/auth/stepup/options"), ("POST", f"{S}/auth/stepup/verify"),
    # Task 3: the Leads list (members: their ventures' confirmed leads, read only; outside-hosted: none)
    ("GET", f"{S}/leads"), ("GET", f"{S}/leads/{{lead_id}}"),
    # Task 5: the Ideas list (members: their ventures' confirmed ideas; outside-hosted: those passing the rule)
    ("GET", f"{S}/ideas"),
    # Release 3.6.2 Task 2: the build the server serves ("A new version of Pond is ready.")
    ("GET", f"{S}/version"),
    # Release 3.8 Task 1: each person's own calendar connection (the outside-hosted member is refused in the route)
    ("GET", f"{S}/calendar/status"), ("POST", f"{S}/calendar/google/connect"), ("DELETE", f"{S}/calendar/connection"),
    # Release 3.8 Task 2: each person's own events and calendars (no route takes another person's id)
    ("GET", f"{S}/calendar/events"), ("POST", f"{S}/calendar/events"), ("GET", f"{S}/calendar/calendars"),
    ("PUT", f"{S}/calendar/calendars"),
    # Release 3.9 Task 2: the agents that live in Pond (members: their ventures' agents, the safe fields only)
    ("GET", f"{S}/pond/agents"), ("GET", f"{S}/pond/agents/{{agent_id}}"),
}
PUBLIC = {
    ("GET", f"{S}/auth/status"), ("POST", f"{S}/auth/register/options"), ("POST", f"{S}/auth/register/verify"),
    ("POST", f"{S}/auth/login/options"), ("POST", f"{S}/auth/login/verify"),
    ("POST", "/hooks/agent-reply/{task_id}"), ("GET", "/healthz"), ("GET", "/{path:path}"),
    # Release 3.8 Task 1: Google's redirect back; authenticated by the single-use state (no cookie arrives)
    ("GET", f"{S}/calendar/google/callback"),
}


def _route_app():
    """An app built (not started) with the connector on and a stand-in PWA build, so that every route the real
    deployment can have is registered: the connector's and the SPA fallback included."""
    dist = Path(tempfile.mkdtemp(prefix="uacc-dist-"))
    (dist / "assets").mkdir()
    (dist / "index.html").write_text("<!doctype html>")
    real, uacc_main.FRONTEND = uacc_main.FRONTEND, dist
    try:
        return uacc_main.create_app(Settings(database_url="postgresql://unused@127.0.0.1:1/unused",
                                             connector_enabled=True, public_url="https://pond.example"),
                                    start_background=False)
    finally:
        uacc_main.FRONTEND = real


ROUTE_APP = _route_app()
CONTEXTS = list(iter_route_contexts(ROUTE_APP.routes))
API = [c for c in CONTEXTS if isinstance(c.original_route, APIRoute)]


def _pairs(roles: frozenset[str]) -> list[tuple[str, str, object]]:
    found = {(m, c.path): c for c in API if deps.route_roles(c) == roles for m in c.methods}
    return [(m, p, found[(m, p)]) for m, p in sorted(found, key=lambda k: (k[1], k[0]))]


OWNER_ROUTES = [(m, p) for m, p, _ in _pairs(frozenset({"owner"}))]


def test_every_route_tagged():
    assert not [p for p in UNTAGGED_OK if p.startswith("/api") or p.startswith("/hooks")]
    untagged = sorted(f"{m} {c.path}" for c in API if deps.route_roles(c) is None for m in c.methods)
    assert untagged == [], f"routes without a role tag: {untagged}"
    other = sorted(getattr(c, "path", repr(c)) for c in CONTEXTS if not isinstance(c.original_route, APIRoute))
    assert other and all(p in UNTAGGED_OK for p in other), f"non-API routes not listed in UNTAGGED_OK: {other}"
    allowed = {frozenset({"owner"}), frozenset({"owner", "member"}), frozenset({"public"})}
    assert {deps.route_roles(c) for c in API} <= allowed


def test_signed_in_and_public_routes_are_exactly_the_listed_ones():
    signed = {(m, p) for m, p, _ in _pairs(frozenset({"owner", "member"}))}
    assert signed == SIGNED_IN, (sorted(signed - SIGNED_IN), sorted(SIGNED_IN - signed))
    public = {(m, p) for m, p, _ in _pairs(frozenset({"public"}))}
    assert public == PUBLIC, (sorted(public - PUBLIC), sorted(PUBLIC - public))
    assert len(OWNER_ROUTES) > 100  # everything else


def test_brand_routes_are_owner_routes():
    """Release 3.10 Task 4: Settings -> Ventures -> Brand is owners' only (members see no brand note or logo)."""
    base = f"{S}/ventures/{{venture_id}}/brand"
    for pair in (("GET", base), ("PUT", base), ("GET", f"{base}/logo"), ("POST", f"{base}/logo"),
                 ("DELETE", f"{base}/logo")):
        assert pair in OWNER_ROUTES, pair


def test_allow_and_tags():
    assert deps.owner.__uacc_roles__ == frozenset({"owner"})
    assert deps.signed_in.__uacc_roles__ == frozenset({"owner", "member"})
    assert deps.public.__uacc_roles__ == frozenset({"public"})
    assert deps.allow("member").__uacc_roles__ == frozenset({"member"})
    with pytest.raises(ValueError):
        deps.allow("read_only")
    with pytest.raises(ValueError):
        deps.allow()


async def _session_for(app, role: str) -> dict:
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role) values (%s, %s) returning id",
            (role.title(), role))).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'T', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1)))
    return {"user_id": user, "device_id": device, "token": token}


@pytest.fixture
async def member(app, client):
    m = await _session_for(app, "member")
    client.cookies.set("uacc_session", m["token"])
    yield m
    client.cookies.clear()


def _fill(route: APIRoute, path: str) -> str:
    for param in route.dependant.path_params:
        value = uuid.uuid4() if param.field_info.annotation is uuid.UUID else "x"
        path = path.replace("{" + param.name + "}", str(value))
    return path


@pytest.mark.parametrize(("method", "path"), OWNER_ROUTES, ids=[f"{m} {p}" for m, p in OWNER_ROUTES])
async def test_member_refused_on_owner_routes(client, member, method, path):
    ctx = next(c for c in API if c.path == path and method in c.methods)
    r = await client.request(method, _fill(ctx.original_route, path), headers=H)
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "not allowed for your role"


# Release 3.10: every new route is an owner route (none is a member route), and the public host refuses them.
R310_OWNER = {("PUT", f"{S}/pond/orchestrator/skills/shipped/{{name}}"),
              # Task 7: an agent's delivered files, their download and the inline preview
              ("GET", f"{S}/pond/agents/{{agent_id}}/deliveries"),
              ("GET", f"{S}/pond/deliveries/{{delivery_id}}/download"),
              ("GET", f"{S}/pond/agents/{{agent_id}}/files/preview"),
              # Task 9: the owner's tap, Save to Google Drive
              ("POST", f"{S}/pond/deliveries/{{delivery_id}}/save"),
              # Task 10: Add Studio
              ("POST", f"{S}/pond/studio")}


def test_release_310_routes_are_owner_routes():
    assert R310_OWNER <= set(OWNER_ROUTES)


async def test_release_310_routes_refused_on_public_host(settings, app):
    from urllib.parse import urlparse
    application = uacc_main.create_app(settings.model_copy(update={"connector_enabled": True}),
                                       start_background=False)
    application.state.pool = app.state.pool
    owner = await _session_for(app, "owner")
    public = urlparse(settings.public_url).netloc
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=f"https://{public}",
                                 headers={"origin": f"https://{public}"}) as c:
        c.cookies.set("uacc_session", owner["token"])
        for method, path in sorted(R310_OWNER):
            filled = path.replace("{name}", "sales-x").replace("{agent_id}", str(uuid.uuid4())) \
                .replace("{delivery_id}", str(uuid.uuid4()))
            r = await c.request(method, filled, headers=H, json={"on": False} if method != "GET" else None,
                                params={"path": "out/a.pdf"} if method == "GET" else None)
            assert r.status_code == 404, (path, r.status_code)


async def test_unsigned_refused_on_every_tagged_route(client):
    for method, path, ctx in _pairs(frozenset({"owner"})) + _pairs(frozenset({"owner", "member"})):
        r = await client.request(method, _fill(ctx.original_route, path), headers=H)
        assert r.status_code == 401, f"{method} {path}: {r.status_code}"


@pytest.fixture
async def member_of_wren(app, member):
    """Task 2: the member's venture maps the test agent (sessions are per venture), and an owner has a review this
    week (a member reads owners' weeks)."""
    async with app.state.pool.connection() as conn:
        venture = (await (await conn.execute(
            """insert into ventures (slug, title, position, agent_keys) values (%s, 'Wren T', 99, '{hermes-test:wren}')
               returning id""", (f"wren-{pysecrets.token_hex(4)}",))).fetchone())["id"]
        await conn.execute("insert into user_ventures (user_id, venture_id) values (%s, %s)",
                           (member["user_id"], venture))
        boss = (await (await conn.execute("insert into users (display_name, role) values ('Boss', 'owner') "
                                          "returning id")).fetchone())["id"]
        await conn.execute("insert into weekly_reviews (user_id, week_start) values (%s, %s)",
                           (boss, weekly.week_start(to_local(datetime.now(UTC)))))
    yield member
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from user_ventures where venture_id = %s", (venture,))
        await conn.execute("delete from weekly_reviews where user_id = %s", (boss,))
        await unlink_ventures(conn, [r["id"] for r in await (await conn.execute(
            "select id from ventures where id <> %s", (venture,))).fetchall()])
        await conn.execute("delete from ventures where id = %s", (venture,))


@respx.mock
async def test_member_allowed_routes(app, client, member_of_wren):
    member = member_of_wren
    respx.get("http://hermes.test/p/wren/api/sessions").respond(json={"data": [
        {"id": "member_s1", "source": "telegram", "title": "T", "message_count": 1, "started_at": 1.0,
         "last_active": 2.0, "ended_at": None, "parent_session_id": None}], "has_more": False})
    respx.get("http://hermes.test/p/wren/api/sessions/member_s1/messages").respond(
        json={"session_id": "member_s1", "data": []})
    sessions = await client.get(f"{S}/sessions?integration_id=hermes-test&profile_key=wren")
    assert sessions.status_code == 200, sessions.text
    sid = sessions.json()["data"][0]["id"]
    weeks = await client.get(f"{S}/weeks")
    assert weeks.status_code == 200, weeks.text
    for path in [f"{S}/integrations", f"{S}/sessions/{sid}/messages", f"{S}/board",
                 f"{S}/weeks/{weeks.json()['current']}", f"{S}/ventures", f"{S}/notifications", f"{S}/devices",
                 f"{S}/push/key", f"{S}/push/prefs", f"{S}/push/subscription?endpoint=https://push.example/x",
                 f"{S}/leads", f"{S}/ideas", f"{S}/pond/agents"]:
        r = await client.get(path)
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text}"
    assert (await client.post(f"{S}/notifications/read-all", headers=H)).status_code == 200
    assert (await client.post(f"{S}/people/me/name", headers=H, json={"display_name": "Echo"})).status_code == 200
    stepup = await client.post(f"{S}/auth/stepup/options", headers=H)
    assert stepup.status_code == 200
    # signed_in writes reach the member's own handlers (not a role 403): push prefs, mute, unsubscribe; stepup/verify
    # with a bad credential fails on the passkey, not the role; push test/subscribe stop at "push is off" (409)
    assert (await client.put(f"{S}/push/prefs", headers=H, json={"quiet_start": "22:00"})).status_code == 200
    assert (await client.post(f"{S}/push/mute", headers=H, json={"minutes": 0})).status_code == 200
    assert (await client.request("DELETE", f"{S}/push/subscription", headers=H, json={})).status_code == 200
    bad = await client.post(f"{S}/auth/stepup/verify", headers=H,
                            json={"challenge_id": stepup.json()["challenge_id"], "credential": {}})
    assert bad.status_code in (400, 401) and bad.json()["detail"] != "not allowed for your role"
    for path, body in [(f"{S}/push/test", None),
                       (f"{S}/push/subscription", {"endpoint": "https://push.example/x",
                                                   "keys": {"p256dh": "k", "auth": "a"}})]:
        r = await client.post(path, headers=H, json=body)
        assert r.status_code == 409 and r.json()["detail"] != "not allowed for your role", path
    me = (await client.get(f"{S}/auth/status")).json()
    assert me["role"] == "member" and me["display_name"] == "Echo"
    assert (await client.post(f"{S}/auth/logout", headers=H)).status_code == 200
    assert (await client.get(f"{S}/devices")).status_code == 401


async def test_member_removes_only_own_device(app, client, member):
    other = await _session_for(app, "owner")
    assert (await client.delete(f"{S}/devices/{other['device_id']}", headers=H)).status_code == 404
    assert (await client.delete(f"{S}/devices/{member['device_id']}", headers=H)).status_code == 200


async def test_read_only_migrated(app):
    """A `read_only` user or invite from before 042 reads `member` after it, owners stay owners, and 042 can run
    again (idempotent). Run inside a transaction that is rolled back, against the pre-042 role checks."""
    sql = (MIGRATIONS / "042_release_3_4_roles.sql").read_text()
    async with app.state.pool.connection() as conn:
        checks = await (await conn.execute(
            """select conrelid::regclass::text as tbl, conname, pg_get_constraintdef(oid) as def from pg_constraint
               where contype = 'c' and conrelid in ('users'::regclass, 'invites'::regclass)
                 and conname like '%%role_check'""")).fetchall()
    # the migrated test schema: exactly one role check per table, the one 042 made (001/013's inline checks were
    # named <table>_role_check, so 042's `drop constraint if exists` removed them); Task 2's
    # users_outside_hosted_check mentions the role too, but is not a role check
    assert sorted((c["tbl"], c["conname"]) for c in checks) == [("invites", "invites_role_check"),
                                                                 ("users", "users_role_check")]
    assert all("member" in c["def"] and "read_only" not in c["def"] for c in checks)

    class Rollback(Exception):
        pass

    with pytest.raises(Rollback):
        async with app.state.pool.connection() as conn, conn.transaction():
            for table in ("users", "invites"):
                await conn.execute(f"alter table {table} drop constraint {table}_role_check")
                # the pre-042 check, widened by 'member' only because other tests' member rows already exist
                await conn.execute(f"alter table {table} add constraint {table}_role_check "
                                   "check (role in ('owner', 'read_only', 'member'))")
            await conn.execute("alter table invites alter column role set default 'owner'")
            ro = (await (await conn.execute("insert into users (display_name, role) values ('Old RO', 'read_only') "
                                            "returning id")).fetchone())["id"]
            boss = (await (await conn.execute("insert into users (display_name, role) values ('Old Owner', 'owner') "
                                              "returning id")).fetchone())["id"]
            inv = (await (await conn.execute(
                """insert into invites (token_hash, display_name, role, created_by, expires_at)
                   values (%s, 'Old invite', 'read_only', %s, now() + interval '1 hour') returning id""",
                (pysecrets.token_bytes(32), boss))).fetchone())["id"]
            owners_before = (await (await conn.execute(
                "select count(*) as n from users where role = 'owner'")).fetchone())["n"]
            await conn.execute(sql)
            await conn.execute(sql)  # idempotent
            roles = {r["id"]: r["role"] for r in await (await conn.execute(
                "select id, role from users where id = any(%s)", ([ro, boss],))).fetchall()}
            assert roles == {ro: "member", boss: "owner"}
            assert (await (await conn.execute("select role from invites where id = %s", (inv,))).fetchone())["role"] \
                == "member"
            assert (await (await conn.execute(
                "select count(*) as n from users where role = 'owner'")).fetchone())["n"] == owners_before
            assert not (await (await conn.execute(
                "select 1 from users where role not in ('owner', 'member')")).fetchone())
            for table in ("users", "invites"):
                with pytest.raises(Exception, match="check constraint"):
                    async with conn.transaction():
                        await conn.execute(f"update {table} set role = 'read_only' where id = %s",
                                           (ro if table == "users" else inv,))
            for table in ("users", "invites"):
                default = await (await conn.execute(
                    """select column_default from information_schema.columns
                       where table_name = %s and column_name = 'role'""", (table,))).fetchone()
                assert "member" in default["column_default"], table
            raise Rollback


async def _register(client, key, label):
    opts = await client.post(f"{S}/auth/register/options", headers=H, json={})
    if opts.status_code != 200:
        return opts, None
    body = opts.json()
    r = await client.post(f"{S}/auth/register/verify", headers=H, json={
        "challenge_id": body["challenge_id"], "credential": key.register(body["options"]), "label": label})
    return r, body


async def test_member_adds_a_passkey_to_their_own_account(app, client, member):
    """Spec 18.4: a member keeps their own passkeys in Settings: they add one to THEIR account (in the verified
    window, like an owner); the new device belongs to them and nobody else."""
    from .softkey import SoftKey
    r, _ = await _register(client, SoftKey("localhost", "http://localhost:9140"), "Member phone 2")
    assert r.status_code == 200, r.text
    async with app.state.pool.connection() as conn:
        dev = await (await conn.execute("select user_id, label from devices where id = %s",
                                        (r.json()["device_id"],))).fetchone()
        users = (await (await conn.execute("select count(*) as n from users")).fetchone())["n"]
    assert dev == {"user_id": member["user_id"], "label": "Member phone 2"}
    labels = [d["label"] for d in (await client.get(f"{S}/devices")).json()["data"]]
    assert "Member phone 2" in labels
    # outside the verified window the member steps up first, as an owner does
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where token_hash = %s",
                           (hashlib.sha256(member["token"].encode()).digest(),))
        assert (await (await conn.execute("select count(*) as n from users")).fetchone())["n"] == users
    r, _ = await _register(client, SoftKey("localhost", "http://localhost:9140"), "Member phone 3")
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True


async def test_member_cannot_put_a_passkey_on_another_account(app, client, member):
    """A register challenge is bound to the session's own user: another person's challenge (an owner's) cannot be
    completed from a member's session, and no device is added to either account."""
    from .softkey import SoftKey
    owner = await _session_for(app, "owner")
    client.cookies.set("uacc_session", owner["token"])
    opts = (await client.post(f"{S}/auth/register/options", headers=H, json={})).json()
    client.cookies.set("uacc_session", member["token"])
    key = SoftKey("localhost", "http://localhost:9140")
    r = await client.post(f"{S}/auth/register/verify", headers=H, json={
        "challenge_id": opts["challenge_id"], "credential": key.register(opts["options"]), "label": "Sneaky"})
    assert r.status_code == 403
    async with app.state.pool.connection() as conn:
        assert not await (await conn.execute("select 1 from devices where label = 'Sneaky'")).fetchone()


async def test_owner_adds_own_passkey_unchanged(app, client):
    from .softkey import SoftKey
    owner = await _session_for(app, "owner")
    client.cookies.set("uacc_session", owner["token"])
    try:
        r, _ = await _register(client, SoftKey("localhost", "http://localhost:9140"), "Owner phone 2")
        assert r.status_code == 200, r.text
        async with app.state.pool.connection() as conn:
            dev = await (await conn.execute("select user_id from devices where id = %s",
                                            (r.json()["device_id"],))).fetchone()
        assert dev["user_id"] == owner["user_id"]
    finally:
        client.cookies.clear()
