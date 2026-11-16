"""Release 3.3 Task 2: the instance-wide ventures table and Settings -> Ventures (spec 17.0)."""
import hashlib
import secrets as pysecrets
from datetime import UTC, datetime, timedelta

import json

import pytest

from uacc import policy, ventures
from uacc.auth import Principal
from uacc.registry import Registry

from .conftest import VENTURE_SEED, unlink_ventures

H = {"x-uacc-request": "1"}
WREN = "hermes-test:wren"
SEED = VENTURE_SEED


@pytest.fixture(autouse=True)
async def clean_ventures(app):
    """Ventures are instance-wide and the test schema is shared by the session: put the table back as it was."""
    async with app.state.pool.connection() as conn:
        before = await (await conn.execute("select * from ventures")).fetchall()
    yield
    async with app.state.pool.connection() as conn, conn.transaction():
        await unlink_ventures(conn, [r["id"] for r in before])
        await conn.execute("delete from ventures where not (id = any(%s))", ([r["id"] for r in before],))
        for r in before:
            await conn.execute(
                """update ventures set title = %s, position = %s, agent_keys = %s, mail_addresses = %s,
                       archived_at = %s where id = %s""",
                (r["title"], r["position"], r["agent_keys"], r["mail_addresses"], r["archived_at"], r["id"]))


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def _add_account(app, user_id, address):
    async with app.state.pool.connection() as conn:
        await conn.execute("""insert into mail_accounts (user_id, address, provider, imap_host, imap_port, smtp_host,
                                   smtp_port, username, password_ciphertext)
                               values (%s, %s, 'other', 'imap.test', 993, 'smtp.test', 465, %s, %s)""",
                           (user_id, address, address, b"x"))


def _principal(signed_in) -> Principal:
    return Principal(user_id=signed_in["user_id"], device_id=signed_in["device_id"], role="owner")


async def test_seed_rows_and_order(app):
    async with app.state.pool.connection() as conn:
        rows = await ventures.listing(conn)
    assert [(r["slug"], r["title"], r["agent_keys"], r["mail_addresses"]) for r in rows] == SEED
    assert [r["position"] for r in rows] == sorted(r["position"] for r in rows)


async def test_lookups(app):
    async with app.state.pool.connection() as conn:
        assert (await ventures.for_agent(conn, "hermes-orbit-linux:default"))["slug"] == "orbit"
        assert (await ventures.for_address(conn, "OWNER@Initech.Example"))["slug"] == "initech"
        assert await ventures.for_agent(conn, WREN) is None
        assert await ventures.for_address(conn, "nobody@example.com") is None


async def test_agent_in_two_ventures_accepted(app, client, signed_in):
    """Release 3.7 (spec Part 1): an agent may be in several ventures; adding it to a second one just adds it."""
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Alpha Works", "agent_keys": [WREN]})
    assert r.status_code == 200, r.text
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Beta Works", "agent_keys": [WREN]})
    assert r.status_code == 200, r.text
    orbit = next(v for v in (await client.get("/api/v2/ventures")).json()["ventures"] if v["slug"] == "orbit")
    r = await client.patch(f"/api/v2/ventures/{orbit['id']}", headers=H,
                           json={"agent_keys": orbit["agent_keys"] + [WREN]})
    assert r.status_code == 200, r.text
    async with app.state.pool.connection() as conn:
        assert [v["title"] for v in await ventures.ventures_for_agent(conn, WREN)] == \
            ["ORBIT", "Alpha Works", "Beta Works"]
        assert await ventures.for_agent(conn, WREN) is None  # shared: no single venture


async def test_agent_key_must_be_a_main_agent(app, client, signed_in):
    for key in ("hermes-test:default", "nope:main"):
        r = await client.post("/api/v2/ventures", headers=H, json={"title": "Gamma Works", "agent_keys": [key]})
        assert r.status_code == 422, key
        assert r.json()["detail"] == f"{key} is not a main agent"


async def test_title_taken_refused_on_create_and_rename(app, client, signed_in):
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "orbit"})
    assert r.status_code == 422 and r.json()["detail"] == "a venture named ORBIT already exists"
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Orbit Ventures"})
    assert r.status_code == 200, r.text
    vid = r.json()["venture"]["id"]
    for title in ("ORBIT", "northwind", "Brand  WATCH"):
        r = await client.patch(f"/api/v2/ventures/{vid}", headers=H, json={"title": title})
        assert r.status_code == 422, title
        assert r.json()["detail"].endswith("already exists") and r.json()["detail"].startswith("a venture named ")
    # renaming to its own title in another case is fine
    r = await client.patch(f"/api/v2/ventures/{vid}", headers=H, json={"title": "ORBIT VENTURES"})
    assert r.status_code == 200 and r.json()["venture"]["title"] == "ORBIT VENTURES"
    # an archived venture's title is free again for the title rule (the slug of a create stays taken)
    await client.post(f"/api/v2/ventures/{vid}/archive", headers=H)
    other = (await client.post("/api/v2/ventures", headers=H, json={"title": "November Works"})).json()["venture"]
    r = await client.patch(f"/api/v2/ventures/{other['id']}", headers=H, json={"title": "Orbit Ventures"})
    assert r.status_code == 200, r.text


async def test_module_rejects_a_bare_string_list(app, signed_in):
    async with app.state.pool.connection() as conn:
        for field in ("agent_keys", "mail_addresses"):
            with pytest.raises(ventures.VentureInvalid):
                await ventures.save(conn, _principal(signed_in), None, {"title": "Oscar Works", field: WREN},
                                    registry=app.state.registry)


async def test_address_in_two_ventures_refused(app, client, signed_in):
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Delta Works",
                                                              "mail_addresses": ["OWNER@initech.example"]})
    assert r.status_code == 422
    assert r.json()["detail"] == "owner@initech.example is already mapped to Initech"
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Delta Works",
                                                              "mail_addresses": ["Ops@Delta.example"]})
    assert r.status_code == 200 and r.json()["venture"]["mail_addresses"] == ["ops@delta.example"]
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Echo Works",
                                                              "mail_addresses": ["ops@DELTA.example"]})
    assert r.status_code == 422 and r.json()["detail"] == "ops@delta.example is already mapped to Delta Works"
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Echo Works", "mail_addresses": ["not mail"]})
    assert r.status_code == 422


def test_title_rule():
    assert policy.venture_title_problem("Email Mark")
    assert policy.venture_title_problem("x")
    assert policy.venture_title_problem("One Two Three Four Five")
    assert policy.venture_title_problem("A" * 41)
    assert policy.venture_title_problem("Brand Watch") is None
    for money in ("PHP 5000", "USD 100", "100 Pesos", "5000 pesos", "Php5000 Ventures", "20 Dollars Shop"):
        assert policy._MONEY.search(money), money
        assert policy.venture_title_problem(money) == "a venture title must not contain an amount", money
    for contact in ("site.com", "Shop www.x.io", "0900 000 0001", "Call 09000000001"):
        assert policy.venture_title_problem(contact), contact
    for _, title, _, _ in SEED:
        assert policy.venture_title_problem(title) is None, title


async def test_bad_title_is_422_with_the_rule(app, client, signed_in):
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Email Mark"})
    assert r.status_code == 422 and r.json()["detail"] == policy.venture_title_problem("Email Mark")
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "x"})
    assert r.status_code == 422 and r.json()["detail"] == policy.venture_title_problem("x")


async def test_unmapped_listed(app, client, signed_in):
    await _add_account(app, signed_in["user_id"], "Kim@Unmapped.example")
    body = (await client.get("/api/v2/ventures")).json()
    assert {"agent_key": WREN, "agent": "Wren"} in body["agents"]
    assert WREN in body["unmapped"]["agents"]
    assert "kim@unmapped.example" in body["addresses"]
    assert "kim@unmapped.example" in body["unmapped"]["addresses"]
    await client.post("/api/v2/ventures", headers=H, json={"title": "Foxtrot Works", "agent_keys": [WREN],
                                                          "mail_addresses": ["kim@unmapped.example"]})
    body = (await client.get("/api/v2/ventures")).json()
    assert WREN not in body["unmapped"]["agents"]
    assert "kim@unmapped.example" not in body["unmapped"]["addresses"]


async def test_read_only_user_reads_without_addresses_and_cannot_change(app, client):
    """Settings -> Ventures for a read-only user: the panel without edit controls. GET works with each venture's mail
    addresses replaced by a count (and no owner accounts); every change is 403."""
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role) values ('Viewer', 'member') returning id")).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'T', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute("insert into web_sessions (token_hash, user_id, device_id, expires_at) values (%s, %s, %s, %s)",
                           (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1)))
        await conn.execute("update ventures set archived_at = now() where slug = 'umbrella'")
    await _add_account(app, user, "viewer@ro.example")
    client.cookies.set("uacc_session", token)
    try:
        some_id = (await _rows(app, "select id from ventures limit 1"))[0]["id"]
        # Release 3.4: a member sees only their assigned active ventures (an archived one counts for nothing)
        async with app.state.pool.connection() as conn:
            await conn.execute("insert into user_ventures (user_id, venture_id) select %s, id from ventures "
                               "where slug in ('globex', 'umbrella')", (user,))
        r = await client.get("/api/v2/ventures")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["can_edit"] is False
        assert "@" not in json.dumps(body)
        assert [v["slug"] for v in body["ventures"]] == ["globex"]
        globex = body["ventures"][0]
        assert globex["mail_addresses"] == [] and globex["mail_accounts"] == 1
        assert body["addresses"] == [] and "unmapped" not in body and body["archived"] == []
        assert (await client.post("/api/v2/ventures", headers=H, json={"title": "Golf Works"})).status_code == 403
        assert (await client.patch(f"/api/v2/ventures/{some_id}", headers=H, json={"title": "Golf"})).status_code == 403
        assert (await client.post(f"/api/v2/ventures/{some_id}/archive", headers=H)).status_code == 403
        assert (await client.post(f"/api/v2/ventures/{some_id}/restore", headers=H)).status_code == 403
    finally:
        client.cookies.clear()
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from user_ventures where user_id = %s", (user,))


async def test_owner_listing_has_addresses_archived_and_can_edit(app, client, signed_in):
    body = (await client.get("/api/v2/ventures")).json()
    assert body["can_edit"] is True and body["archived"] == []
    globex = next(v for v in body["ventures"] if v["slug"] == "globex")
    assert globex["mail_addresses"] == ["owner@globex.example"] and globex["mail_accounts"] == 1


def _with_planner(app) -> Registry:
    planner = {"id": "hermes-planner", "runtime_kind": "hermes", "display_name": "Remy", "host": "t", "operator": "t",
          "base_url": "http://planner.test", "pinned_version": "0.21.5", "use_profile_prefix": False, "role": "planner",
          "main_profile": "default", "profiles": [{"key": "default", "display_name": "Remy"}]}
    return Registry(list(app.state.registry._by_id.values()) + [planner])


async def test_planner_is_a_normal_agent_of_initech(app, client, signed_in, monkeypatch):
    """Owner decision: Remy is a normal agent of one venture. The suite maps them into Initech (Task 12), so they are not
    "Not mapped" after the deploy though their config says role planner; unmapped they are listed like any main agent, and
    like any agent they can be in several ventures (Release 3.7)."""
    monkeypatch.setattr(app.state, "registry", _with_planner(app))
    body = (await client.get("/api/v2/ventures")).json()
    assert {"agent_key": "hermes-planner:default", "agent": "Remy"} in body["agents"]
    initech = next(v for v in body["ventures"] if v["slug"] == "initech")
    assert initech["agent_keys"] == ["hermes-planner:default"]
    assert "hermes-planner:default" not in body["unmapped"]["agents"]
    r = await client.patch(f"/api/v2/ventures/{initech['id']}", headers=H, json={"agent_keys": []})
    assert r.status_code == 200, r.text
    body = (await client.get("/api/v2/ventures")).json()
    assert "hermes-planner:default" in body["unmapped"]["agents"]
    r = await client.patch(f"/api/v2/ventures/{initech['id']}", headers=H, json={"agent_keys": ["hermes-planner:default"]})
    assert r.status_code == 200, r.text
    orbit = next(v for v in body["ventures"] if v["slug"] == "orbit")
    r = await client.patch(f"/api/v2/ventures/{orbit['id']}", headers=H,
                           json={"agent_keys": ["hermes-orbit-linux:default", "hermes-planner:default"]})
    assert r.status_code == 200, r.text  # Release 3.7: an agent may be in several ventures, the planner too
    async with app.state.pool.connection() as conn:
        rows = await ventures.listing(conn)
    assert "hermes-planner:default" not in ventures.unmapped_agent_keys(rows, _with_planner(app))


async def test_restore(app, client, signed_in):
    """Restore un-archives with the old title and mappings; refused (422) while an active venture has the same title
    (any case) or one of its addresses (Release 3.7: an agent in another active venture is fine); a venture that is
    not archived is 404."""
    v = (await client.post("/api/v2/ventures", headers=H, json={"title": "Lima Works", "agent_keys": [WREN],
                                                               "mail_addresses": ["ops@lima.example"]})).json()["venture"]
    assert (await client.post(f"/api/v2/ventures/{v['id']}/restore", headers=H)).status_code == 404  # still active
    await client.post(f"/api/v2/ventures/{v['id']}/archive", headers=H)
    body = (await client.get("/api/v2/ventures")).json()
    assert [a["id"] for a in body["archived"]] == [v["id"]] and body["archived"][0]["archived_at"]
    # the title is taken again, in another case, by a rename (a new venture could not take the archived one's slug)
    other = (await client.post("/api/v2/ventures", headers=H, json={"title": "Mike Works"})).json()["venture"]
    r = await client.patch(f"/api/v2/ventures/{other['id']}", headers=H, json={"title": "LIMA WORKS"})
    assert r.status_code == 200, r.text
    r = await client.post(f"/api/v2/ventures/{v['id']}/restore", headers=H)
    assert r.status_code == 422 and r.json()["detail"] == "a venture named LIMA WORKS already exists"
    await client.patch(f"/api/v2/ventures/{other['id']}", headers=H, json={"title": "Mike Works", "agent_keys": [WREN]})
    await client.patch(f"/api/v2/ventures/{other['id']}", headers=H,
                       json={"agent_keys": [], "mail_addresses": ["ops@lima.example"]})
    r = await client.post(f"/api/v2/ventures/{v['id']}/restore", headers=H)
    assert r.status_code == 422 and r.json()["detail"] == "ops@lima.example is already mapped to Mike Works"
    await client.patch(f"/api/v2/ventures/{other['id']}", headers=H, json={"mail_addresses": []})
    r = await client.post(f"/api/v2/ventures/{v['id']}/restore", headers=H)
    assert r.status_code == 200, r.text
    got = r.json()["venture"]
    assert got["archived_at"] is None and got["title"] == "Lima Works" and got["agent_keys"] == [WREN]
    assert got["mail_addresses"] == ["ops@lima.example"]
    body = (await client.get("/api/v2/ventures")).json()
    assert v["id"] in [x["id"] for x in body["ventures"]] and body["archived"] == []
    audit = await _rows(app, "select detail from audit_log where action = 'venture.restore' and target = %s", v["id"])
    assert audit and audit[-1]["detail"] == {"agents": 1, "addresses": 1}
    assert (await client.post(f"/api/v2/ventures/{v['id']}/restore", headers=H)).status_code == 404


async def test_restore_rechecks_the_title_rule(app, client, signed_in):
    """Parked T8 M1: a venture archived under an older title rule comes back only if its title passes today's."""
    v = (await client.post("/api/v2/ventures", headers=H, json={"title": "Oscar Works"})).json()["venture"]
    await client.post(f"/api/v2/ventures/{v['id']}/archive", headers=H)
    await _rows(app, "update ventures set title = 'PHP 5000 Fund' where id = %s returning id", v["id"])  # an old rule
    r = await client.post(f"/api/v2/ventures/{v['id']}/restore", headers=H)
    assert r.status_code == 422 and "cannot be restored" in r.json()["detail"] and "amount" in r.json()["detail"]
    assert (await _rows(app, "select archived_at from ventures where id = %s", v["id"]))[0]["archived_at"] is not None


async def test_restore_waits_for_the_ventures_lock(app, signed_in):
    """Restore takes the same advisory lock as save: while a save holds it, a restore of a venture with the same title
    waits, then sees the new title and is refused."""
    import asyncio
    p = _principal(signed_in)
    async with app.state.pool.connection() as conn:
        v = await ventures.save(conn, p, None, {"title": "November Ops"}, registry=app.state.registry)
        await ventures.archive(conn, p, v["id"])
    async with app.state.pool.connection() as holder, app.state.pool.connection() as conn2:
        async with holder.transaction():
            await holder.execute("select pg_advisory_xact_lock(hashtext('uacc.ventures'))")
            task = asyncio.create_task(ventures.restore(conn2, p, v["id"], registry=app.state.registry))
            await asyncio.sleep(0.3)
            assert not task.done()
            await holder.execute("insert into ventures (slug, title, position) values ('november-ops-2', 'NOVEMBER OPS', 99)")
        with pytest.raises(ventures.VentureConflict):
            await task


async def test_slug_kept_on_rename(app, client, signed_in):
    v = (await client.post("/api/v2/ventures", headers=H, json={"title": "Hotel Works"})).json()["venture"]
    assert v["slug"] == "hotel-works"
    r = await client.patch(f"/api/v2/ventures/{v['id']}", headers=H, json={"title": "Hotel Group", "position": 3})
    assert r.status_code == 200, r.text
    assert r.json()["venture"]["slug"] == "hotel-works" and r.json()["venture"]["title"] == "Hotel Group"
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Hotel Works"})
    assert r.status_code == 422  # the slug stays taken


async def test_archive_hides(app, client, signed_in):
    v = (await client.post("/api/v2/ventures", headers=H, json={"title": "India Works", "agent_keys": [WREN],
                                                               "mail_addresses": ["ops@india.example"]})).json()["venture"]
    r = await client.post(f"/api/v2/ventures/{v['id']}/archive", headers=H)
    assert r.status_code == 200, r.text
    assert v["id"] not in [x["id"] for x in (await client.get("/api/v2/ventures")).json()["ventures"]]
    async with app.state.pool.connection() as conn:
        assert v["id"] in [x["id"] for x in await ventures.listing(conn, include_archived=True)]
        assert await ventures.for_agent(conn, WREN) is None
        assert await ventures.for_address(conn, "ops@india.example") is None
    # the archived venture's agent and address are free again
    r = await client.post("/api/v2/ventures", headers=H, json={"title": "Juliet Works", "agent_keys": [WREN],
                                                              "mail_addresses": ["ops@india.example"]})
    assert r.status_code == 200, r.text
    assert (await client.patch(f"/api/v2/ventures/{v['id']}", headers=H, json={"title": "India"})).status_code == 404


async def test_audit_ids_and_counts_only(app, client, signed_in):
    v = (await client.post("/api/v2/ventures", headers=H, json={"title": "Kilo Works",
                                                               "mail_addresses": ["ops@kilo.example"]})).json()["venture"]
    await client.post(f"/api/v2/ventures/{v['id']}/archive", headers=H)
    rows = await _rows(app, "select action, target, detail from audit_log where target = %s order by id", v["id"])
    assert [r["action"] for r in rows] == ["venture.save", "venture.archive"]
    assert rows[0]["detail"] == {"agents": 0, "addresses": 1, "created": True}
    text = str(rows)
    assert "kilo.example" not in text and "Kilo" not in text


async def test_module_save_direct(app, signed_in):
    async with app.state.pool.connection() as conn:
        v = await ventures.save(conn, _principal(signed_in), None, {"title": "Lima Works"},
                                registry=app.state.registry)
        top = max(r["position"] for r in await ventures.listing(conn) if r["id"] != v["id"])
        assert v["slug"] == "lima-works" and v["position"] == top + 1
        with pytest.raises(ventures.VentureConflict):
            await ventures.save(conn, _principal(signed_in), None,
                                {"title": "Mike Works", "mail_addresses": ["owner@globex.example"]},
                                registry=app.state.registry)
