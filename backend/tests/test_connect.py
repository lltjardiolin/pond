"""Release 3.4 Task 7: the connector catalog, the per-person key file, the Connect card and the catalog client.

No test reaches the real Apollo API: the catalog client runs over a fake socket layer (FakeBackend) under the real
outbound.GuardedTransport, with name resolution replaced."""
import json
import logging
import stat
import uuid

import httpx
import pytest

from uacc import agent_tools, catalog, connect, outbound, secrets, vault
from uacc.config import ROOT
from uacc.orchestrator import Evidence

from .test_webhook import FakeBackend, _wire

H = {"x-uacc-request": "1"}
KEY = "apollo-TEST-key-0123456789-zz9Q"
APOLLO_IP = "93.184.216.34"
APOLLO = {"id": "apollo", "name": "Apollo", "runs_it": "Apollo.io, a hosted service in the USA",
          "reads": "People and companies", "base_url": "https://api.apollo.io", "hosts": ["api.apollo.io"],
          "auth": "api_key", "key_header": "x-api-key", "daily_cap": 50,
          "actions": [{"name": "apollo_search_people", "effect": "read", "offered": True},
                      {"name": "Sequences and enrolment", "effect": "external", "offered": False}]}


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


def _resolves(monkeypatch, mapping: dict):
    async def resolve(host, port):
        if host not in mapping:
            raise OSError("no such name")
        return list(mapping[host])
    monkeypatch.setattr(outbound, "resolve", resolve)


@pytest.fixture
def apollo_net(app, monkeypatch):
    """The app's catalog client over a fake socket layer; api.apollo.io resolves to a public address."""
    _resolves(monkeypatch, {"api.apollo.io": [APOLLO_IP]})
    fake = {"backend": FakeBackend(200, headers="Content-Type: application/json\r\n", body=b'{"people": []}')}
    real = app.state.outside_http

    def use(status: int):
        fake["backend"] = FakeBackend(status, headers="Content-Type: application/json\r\n", body=b'{"error": "x"}')
        app.state.outside_http = outbound.client(app.state.settings, public_hosts=("api.apollo.io",),
                                                 inner=fake["backend"])
        return fake["backend"]
    fake["use"] = use
    use(200)
    yield fake
    app.state.outside_http = real


@pytest.fixture
async def clean(app, signed_in):
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from connector_keys where user_id = %s", (signed_in["user_id"],))
        await conn.execute("delete from connector_calls where user_id = %s", (signed_in["user_id"],))


# --- the catalog ---------------------------------------------------------------------------------------------------

def test_the_shipped_catalog_is_apollo_with_read_actions_only():
    entries = catalog.load(ROOT / "config" / "connectors.json")
    assert list(entries) == ["apollo"]
    a = entries["apollo"]
    assert a["base_url"] == "https://api.apollo.io" and a["hosts"] == ["api.apollo.io"] and a["daily_cap"] == 50
    assert a["key_header"] == "x-api-key"
    assert [x["name"] for x in a["actions"] if x["offered"]] == ["apollo_search_people", "apollo_search_companies",
                                                                  "apollo_enrich"]
    assert all(x["effect"] == "read" for x in a["actions"] if x["offered"])
    assert catalog.all_hosts(entries) == ("api.apollo.io",)


@pytest.mark.parametrize("change", [
    {"actions": [{"name": "Sequences and enrolment", "effect": "external", "offered": True}]},
    {"actions": [{"name": "x", "effect": "internal", "offered": True}]},
    {"actions": [{"name": "x", "effect": "read", "offered": "yes"}]},
    {"actions": []},
    {"base_url": "http://api.apollo.io"},
    {"base_url": "https://api.apollo.io/api/v1"},
    {"base_url": "https://api.apollo.io:8443"},
    {"base_url": "https://api.apollo.io:443"},
    {"base_url": "https://user@api.apollo.io"},
    {"base_url": "https://api.apollo.io?x=1"},
    {"base_url": "https://evil.example"},          # host not listed
    {"hosts": ["API.apollo.io"], "base_url": "https://API.apollo.io"},
    {"hosts": ["93.184.216.34"], "base_url": "https://93.184.216.34"},
    {"hosts": []},
    {"hosts": ["*.apollo.io"]},
    {"id": "Apollo"}, {"id": "a"}, {"id": "../x"},
    {"auth": "oauth"}, {"key_header": "x api key"}, {"daily_cap": 0}, {"daily_cap": True}, {"name": ""},
])
def test_a_bad_entry_is_refused_and_dropped(tmp_path, caplog, change):
    good = {**APOLLO, "id": "other", "name": "Other"}
    path = tmp_path / "connectors.json"
    path.write_text(json.dumps({"connectors": [{**APOLLO, **change}, good]}))
    with caplog.at_level(logging.ERROR, logger="uacc.catalog"):
        entries = catalog.load(path)
    assert list(entries) == ["other"]
    assert any("refused" in r.getMessage() for r in caplog.records)


def test_missing_or_broken_catalog_is_empty(tmp_path):
    assert catalog.load(tmp_path / "nope.json") == {}
    (tmp_path / "bad.json").write_text("{not json")
    assert catalog.load(tmp_path / "bad.json") == {}
    (tmp_path / "dup.json").write_text(json.dumps({"connectors": [APOLLO, APOLLO]}))
    assert list(catalog.load(tmp_path / "dup.json")) == ["apollo"]


# --- the catalog client (outbound public_hosts) ---------------------------------------------------------------------

def _catalog_client(settings, inner, hosts=("api.apollo.io",)):
    return outbound.client(settings, public_hosts=hosts, inner=inner)


async def test_catalog_client_reaches_the_listed_host_at_its_checked_public_address(settings, monkeypatch):
    _resolves(monkeypatch, {"api.apollo.io": [APOLLO_IP]})
    inner = FakeBackend(200)
    async with _catalog_client(settings, inner) as c:
        r = await c.get("https://api.apollo.io/x")
    assert r.status_code == 200
    assert inner.connects == [(APOLLO_IP, 443)] and inner.sni == ["api.apollo.io"]


@pytest.mark.parametrize("url,mapping", [
    ("https://127.0.0.1/x", {}),
    ("https://localhost/x", {"localhost": ["127.0.0.1"]}),
    ("https://planner.corp-tailnet.example/x", {"planner.corp-tailnet.example": ["100.101.102.103"]}),
    ("https://hermes.test/x", {"hermes.test": ["127.0.0.1"]}),          # an agent host of these tests
    ("https://api.apollo.io/x", {"api.apollo.io": ["10.0.0.5"]}),
    ("https://api.apollo.io/x", {"api.apollo.io": [APOLLO_IP, "10.0.0.5"]}),  # one bad address refuses the name
    ("https://api.apollo.io/x", {"api.apollo.io": ["100.64.1.1"]}),
    ("https://api.apollo.io/x", {"api.apollo.io": ["::ffff:127.0.0.1"]}),
    ("https://api.apollo.io:8443/x", {"api.apollo.io": [APOLLO_IP]}),
    ("http://api.apollo.io/x", {"api.apollo.io": [APOLLO_IP]}),        # port 80
    ("https://evil.example/x", {"evil.example": [APOLLO_IP]}),
    ("https://api.apollo.io.evil.example/x", {"api.apollo.io.evil.example": [APOLLO_IP]}),
    ("https://93.184.216.34/x", {}),
])
async def test_catalog_client_refuses(settings, monkeypatch, url, mapping):
    _resolves(monkeypatch, mapping)
    inner = FakeBackend(200)
    async with _catalog_client(settings, inner) as c:
        with pytest.raises(httpx.ConnectError) as err:
            await c.get(url)
    assert outbound.refused(err.value) and inner.connects == []


async def test_catalog_client_refuses_webhook_and_agent_hosts_the_agent_client_allows(settings, monkeypatch):
    _resolves(monkeypatch, {"hooks.example": [APOLLO_IP]})
    s = settings.model_copy(update={"webhook_hosts": ["hooks.example"]})
    inner = FakeBackend(200)
    async with outbound.client(s, inner=inner) as agents:
        assert (await agents.get("https://hooks.example/x")).status_code == 200
    inner = FakeBackend(200)
    async with outbound.client(s, public_hosts=("api.apollo.io",), inner=inner) as c:
        with pytest.raises(httpx.ConnectError) as err:
            await c.get("https://hooks.example/x")
    assert outbound.refused(err.value) and inner.connects == []
    async with outbound.client(s, public_hosts=(), inner=inner) as nothing:  # an empty catalog reaches nothing
        with pytest.raises(httpx.ConnectError):
            await nothing.get("https://api.apollo.io/x")
    with pytest.raises(TypeError):
        outbound.client(s, public_hosts="api.apollo.io")


async def test_catalog_client_never_follows_a_redirect(settings, monkeypatch):
    _resolves(monkeypatch, {"api.apollo.io": [APOLLO_IP]})
    inner = FakeBackend(302, headers="Location: https://api.apollo.io/elsewhere\r\n")
    async with _catalog_client(settings, inner) as c:
        r = await c.get("https://api.apollo.io/x")
    assert r.status_code == 302 and len(inner.connects) == 1


# --- the key file --------------------------------------------------------------------------------------------------

async def test_save_key_writes_a_0600_fernet_file_and_only_last4_in_the_database(app, signed_in, clean):
    settings, uid = app.state.settings, signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        last4 = await connect.save_key(conn, settings, uid, "apollo", KEY)
        row = await (await conn.execute("select * from connector_keys where user_id = %s", (uid,))).fetchone()
        assert await connect.load_key(conn, settings, uid, "apollo") == KEY
    assert last4 == KEY[-4:] == row["last4"] and row["disconnected_at"] is None
    assert KEY not in json.dumps(row, default=str)
    path = connect.key_path(settings, "apollo", uid)
    assert path == settings.secrets_dir / "connectors" / f"apollo-{uid}.vault"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert KEY.encode() not in path.read_bytes()
    assert vault.decrypt(path.read_bytes()) == KEY and secrets.resolve(f"vault:{path}") == KEY
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.parametrize("bad", ["short", "has a space in it", "x" * 201, "tab\there-0123", "ünïcode-key-123", None, 12])
async def test_save_key_refuses_a_bad_key(app, signed_in, clean, bad):
    async with app.state.pool.connection() as conn:
        with pytest.raises(ValueError) as err:
            await connect.save_key(conn, app.state.settings, signed_in["user_id"], "apollo", bad)
        assert await connect.active(conn, signed_in["user_id"], "apollo") is None
    assert not isinstance(bad, str) or bad not in str(err.value)


async def test_load_key_fails_closed(app, signed_in, clean):
    settings, uid = app.state.settings, signed_in["user_id"]
    path = connect.key_path(settings, "apollo", uid)
    async with app.state.pool.connection() as conn:
        with pytest.raises(connect.NotConnected):  # no row
            await connect.load_key(conn, settings, uid, "apollo")
        await connect.save_key(conn, settings, uid, "apollo", KEY)
        path.chmod(0o644)
        with pytest.raises(connect.NotConnected):  # too open
            await connect.load_key(conn, settings, uid, "apollo")
        path.chmod(0o600)
        path.write_bytes(b"not a fernet token")
        with pytest.raises(connect.NotConnected):  # undecryptable
            await connect.load_key(conn, settings, uid, "apollo")
        path.unlink()
        with pytest.raises(connect.NotConnected):  # missing
            await connect.load_key(conn, settings, uid, "apollo")


async def test_disconnect_overwrites_and_removes_the_file(app, signed_in, clean):
    settings, uid = app.state.settings, signed_in["user_id"]
    path = connect.key_path(settings, "apollo", uid)
    async with app.state.pool.connection() as conn:
        await connect.save_key(conn, settings, uid, "apollo", KEY)
        assert await connect.disconnect(conn, settings, uid, "apollo") is True
        assert not path.exists()
        with pytest.raises(connect.NotConnected):
            await connect.load_key(conn, settings, uid, "apollo")
        row = await (await conn.execute("select disconnected_at from connector_keys where user_id = %s",
                                        (uid,))).fetchone()
        assert row["disconnected_at"] is not None
        assert await connect.disconnect(conn, settings, uid, "apollo") is False


def test_key_path_refuses_a_path_like_connector_id(settings):
    with pytest.raises(ValueError):
        connect.key_path(settings, "../etc", uuid.uuid4())


async def test_daily_cap_counts_before_the_call(app, signed_in, clean):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        counts = [await connect.take_call(conn, uid, "apollo", 50) for _ in range(50)]
        assert counts == list(range(1, 51))
        with pytest.raises(connect.CapReached):
            await connect.take_call(conn, uid, "apollo", 50)
        n = (await (await conn.execute("select n from connector_calls where user_id = %s", (uid,))).fetchone())["n"]
    assert n == 50


# --- the routes ----------------------------------------------------------------------------------------------------

async def _card(client) -> dict:
    r = await client.post("/api/v2/connect/apollo/card", headers=H)
    assert r.status_code == 200, r.text
    return r.json()["card"]


async def _unverify(app, signed_in):
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where user_id = %s",
                           (signed_in["user_id"],))


async def _status(app, card_id) -> str:
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute("select status from proposals where id = %s",
                                          (card_id,))).fetchone())["status"]


async def _key_anywhere(app, key: str) -> list[str]:
    """Every public table column (text, json, arrays, bytea) that holds `key`."""
    found = []
    async with app.state.pool.connection() as conn:
        cols = await (await conn.execute(
            """select table_name, column_name, data_type from information_schema.columns c
               where table_schema = 'public' and data_type in ('text', 'character varying', 'json', 'jsonb', 'bytea',
                                                               'ARRAY', 'USER-DEFINED')
               and exists (select 1 from information_schema.tables t where t.table_schema = 'public'
                           and t.table_name = c.table_name and t.table_type = 'BASE TABLE')""")).fetchall()
        for c in cols:
            t, col = c["table_name"], c["column_name"]
            if c["data_type"] == "bytea":
                sql = f'select count(*) as n from "{t}" where position(%s::bytea in "{col}") > 0'
                arg = key.encode()
            else:
                sql = f'select count(*) as n from "{t}" where "{col}"::text like %s'
                arg = f"%{key}%"
            if (await (await conn.execute(sql, (arg,))).fetchone())["n"]:
                found.append(f"{t}.{col}")
    return found


async def test_list_shows_the_catalog_disconnected(client, signed_in, clean):
    r = await client.get("/api/v2/connect")
    assert r.status_code == 200
    (a,) = r.json()["data"]
    assert a["id"] == "apollo" and a["connected"] is False and a["last4"] is None
    assert a["calls_today"] == 0 and a["cap"] == 50 and a["usage"] is None
    assert a["hosts"] == ["api.apollo.io"]  # Task 12: the Connect card's "Runs at"
    assert any(x["name"] == "Sequences and enrolment" and not x["offered"] for x in a["actions"])


async def test_connect_card_is_never_approved_by_the_generic_route(app, client, signed_in, clean):
    card = await _card(client)
    assert card["kind"] == "connect" and card["payload"] == {"connector": "apollo"} and card["status"] == "proposed"
    assert "Apollo.io, a hosted service in the USA" in card["instructions"]
    r = await client.post(f"/api/v2/proposals/{card['id']}/approve", headers=H, json={"nonce": card["nonce"]})
    assert r.status_code == 409 and "API key" in r.json()["detail"]
    assert await _status(app, card["id"]) == "proposed"
    async with app.state.pool.connection() as conn:
        row = await (await conn.execute("select expires_at - created_at as ttl, effect from proposals where id = %s",
                                        (card["id"],))).fetchone()
    assert row["ttl"].total_seconds() == 24 * 3600 and row["effect"] == "connect"


async def test_unknown_connector_is_404(client, signed_in):
    assert (await client.post("/api/v2/connect/hubspot/card", headers=H)).status_code == 404
    assert (await client.delete("/api/v2/connect/hubspot", headers=H)).status_code == 404


async def test_key_route_needs_the_passkey_window(app, client, signed_in, clean, apollo_net):
    card = await _card(client)
    await _unverify(app, signed_in)
    r = await client.post("/api/v2/connect/apollo/key", headers=H, json={"card_id": card["id"], "key": KEY})
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert KEY not in r.text and apollo_net["backend"].connects == []
    assert not connect.key_path(app.state.settings, "apollo", signed_in["user_id"]).exists()
    r = await client.delete("/api/v2/connect/apollo", headers=H)
    assert r.status_code == 401


async def test_accepted_key_is_stored_and_never_echoed(app, client, signed_in, clean, apollo_net, caplog):
    card = await _card(client)
    with caplog.at_level(logging.DEBUG):
        r = await client.post("/api/v2/connect/apollo/key", headers=H, json={"card_id": card["id"], "key": KEY})
        listing = await client.get("/api/v2/connect")
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "connector": "apollo", "connected": True, "last4": KEY[-4:]}
    assert KEY not in r.text and KEY not in listing.text
    a = listing.json()["data"][0]
    assert a["connected"] is True and a["last4"] == KEY[-4:] and a["calls_today"] == 0  # the check is not counted
    # one free check, to the checked public address of api.apollo.io only, the key in its header and nowhere else
    backend = apollo_net["backend"]
    assert backend.connects == [(APOLLO_IP, 443)] and backend.sni == ["api.apollo.io"]
    head, body = _wire(backend.streams[0])
    assert head["request_line"] == "POST /api/v1/mixed_people/api_search HTTP/1.1" and head["x-api-key"] == KEY
    assert json.loads(body) == {"per_page": 1, "page": 1} and KEY.encode() not in body
    assert await _status(app, card["id"]) == "approved"
    path = connect.key_path(app.state.settings, "apollo", signed_in["user_id"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and vault.decrypt(path.read_bytes()) == KEY
    assert await _key_anywhere(app, KEY) == []
    assert not [r for r in caplog.records if KEY in r.getMessage() or KEY in str(r.args)]
    async with app.state.pool.connection() as conn:
        audits = await (await conn.execute(
            "select action, outcome, detail from audit_log where action like 'connect.%%' and actor_user_id = %s",
            (signed_in["user_id"],))).fetchall()
    assert {(x["action"], x["outcome"]) for x in audits} == {("connect.card", "card"), ("connect.key", "connected")}
    assert all(x["detail"] == {"connector": "apollo"} or x["detail"] == {"connector": "apollo", "via": "app"}
               for x in audits)
    # the card is used: the same key cannot be entered on it again
    r = await client.post("/api/v2/connect/apollo/key", headers=H, json={"card_id": card["id"], "key": KEY})
    assert r.status_code == 409


@pytest.mark.parametrize("status,code,text", [(401, 422, "Apollo refused this key"),
                                              (403, 422, "Apollo refused this key"),
                                              (500, 502, "could not be reached"), (429, 502, "could not be reached")])
async def test_a_refused_key_stores_nothing(app, client, signed_in, clean, apollo_net, status, code, text):
    card = await _card(client)
    apollo_net["use"](status)
    r = await client.post("/api/v2/connect/apollo/key", headers=H, json={"card_id": card["id"], "key": KEY})
    assert r.status_code == code and text in r.json()["detail"] and KEY not in r.text
    assert not connect.key_path(app.state.settings, "apollo", signed_in["user_id"]).exists()
    async with app.state.pool.connection() as conn:
        assert await connect.active(conn, signed_in["user_id"], "apollo") is None
        audit = await (await conn.execute(
            "select outcome, detail from audit_log where action = 'connect.key' and target = %s",
            (card["id"],))).fetchone()
    assert audit["outcome"] == ("refused" if code == 422 else "check_failed") and audit["detail"] == {"connector": "apollo"}
    assert await _status(app, card["id"]) == "proposed"  # the owner can try another key on the same card
    assert await _key_anywhere(app, KEY) == []


async def test_unreachable_address_stores_nothing(app, client, signed_in, clean, apollo_net, monkeypatch):
    card = await _card(client)
    _resolves(monkeypatch, {"api.apollo.io": ["10.0.0.5"]})
    r = await client.post("/api/v2/connect/apollo/key", headers=H, json={"card_id": card["id"], "key": KEY})
    assert r.status_code == 502 and apollo_net["backend"].connects == []
    assert not connect.key_path(app.state.settings, "apollo", signed_in["user_id"]).exists()


@pytest.mark.parametrize("body", [{"key": KEY}, {"card_id": "nope", "key": KEY}, {"card_id": None, "key": KEY},
                                  [KEY], {"card_id": str(uuid.uuid4()), "key": KEY, "extra": KEY},
                                  {"card_id": str(uuid.uuid4()), "key": KEY + " x"}])
async def test_malformed_key_body_never_echoes_the_key(client, signed_in, clean, apollo_net, body):
    r = await client.post("/api/v2/connect/apollo/key", headers=H, json=body)
    assert r.status_code == 422 and KEY not in r.text and apollo_net["backend"].connects == []


async def test_key_needs_this_owners_open_card_for_that_connector(app, client, signed_in, clean, apollo_net):
    card = await _card(client)
    async with app.state.pool.connection() as conn:
        other = (await (await conn.execute(
            "insert into users (display_name, role) values ('Other', 'owner') returning id")).fetchone())["id"]
        theirs = await connect.make_card(conn, catalog.CURRENT["apollo"], other)
        await conn.execute("update proposals set payload = '{\"connector\": \"other\"}' where id = %s",
                           (card["id"],))
    for cid in (theirs["id"], card["id"], uuid.uuid4()):
        r = await client.post("/api/v2/connect/apollo/key", headers=H, json={"card_id": str(cid), "key": KEY})
        assert r.status_code == 409
    expired = await _card(client)
    async with app.state.pool.connection() as conn:
        await conn.execute("update proposals set expires_at = now() - interval '1 minute' where id = %s",
                           (expired["id"],))
    r = await client.post("/api/v2/connect/apollo/key", headers=H, json={"card_id": expired["id"], "key": KEY})
    assert r.status_code == 409 and apollo_net["backend"].connects == []


async def test_disconnect_route_removes_the_file(app, client, signed_in, clean, apollo_net):
    card = await _card(client)
    assert (await client.post("/api/v2/connect/apollo/key", headers=H,
                              json={"card_id": card["id"], "key": KEY})).status_code == 200
    path = connect.key_path(app.state.settings, "apollo", signed_in["user_id"])
    assert path.exists()
    r = await client.delete("/api/v2/connect/apollo", headers=H)
    assert r.status_code == 200 and r.json()["was_connected"] is True and not path.exists()
    assert (await client.get("/api/v2/connect")).json()["data"][0]["connected"] is False
    assert await _key_anywhere(app, KEY) == []


# --- the orchestrator's connect_service ----------------------------------------------------------------------------------------

@pytest.fixture
async def ctx(app, signed_in):
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Connect test') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'connect apollo', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(), tainted_by=[],
        steps=[], cards=[], instructions=[], batch_id=uuid.uuid4())


async def test_connect_service_makes_the_same_card(app, ctx, clean):
    out = await agent_tools.call_tool(ctx, "connect_service", {"connector": "Apollo"})
    assert out["card"] is True and out["connector"] == "apollo"
    async with app.state.pool.connection() as conn:
        card = await (await conn.execute("select * from proposals where id = %s", (out["card_id"],))).fetchone()
        notice = await (await conn.execute("select body from notifications where dedupe_key = %s",
                                           (f"card:{card['id']}",))).fetchone()
    assert card["kind"] == "connect" and card["payload"] == {"connector": "apollo"}
    assert card["turn_id"] == ctx.turn_id and card["thread_id"] == ctx.thread_id
    assert "connecting a service" in notice["body"]
    assert (await agent_tools.call_tool(ctx, "connect_service", {"connector": "hubspot"}))["error"]


def test_connect_service_is_in_app_orchestrator_only():
    assert "connect_service" in agent_tools.TOOLSETS["agent"] and "connect_service" in agent_tools.TOOLSETS["agent_noemail"]
    for name in ("connector", "automation", "automation_noemail", "chat"):
        assert "connect_service" not in agent_tools.TOOLSETS[name], name
    assert agent_tools.TOOLS["connect_service"].effect == "internal"
