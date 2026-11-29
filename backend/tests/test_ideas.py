"""Release 3.4 Task 5 (spec 18.2, 18.0): the Ideas list. Money ideas and web-app ideas, each with one next step, an
optional venture and an optional write-up document of the saving owner; untouched for 30 days an active idea is parked
by the app (hourly job, no model, no notification); a change touches it, and setting a parked idea active again clears
who parked it. No amount anywhere. Members read their ventures' confirmed ideas only (an idea with no venture is
owner-only); the outside-hosted account gets a 403 (the listing still filters it, in depth). Orchestrator's
list_ideas (G: evidence, OWNER-CONFIRMED), save_idea (pending from a tainted turn) and update_idea (refused in a
tainted turn) are in the in-app sets only."""
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from uacc import agent_tools, documents, ideas, leads, orchestrator, scope
from uacc.auth import Principal
from uacc.orchestrator import Evidence

from .test_board import ctx, online, temp_master  # noqa: F401
from .test_leads import clean_leads  # noqa: F401
from .test_scope import _as, _denied, _person
from .test_weekly import _one, _venture, isolated_ventures  # noqa: F401

H = {"x-uacc-request": "1"}
S = "/api/v2"


@pytest.fixture(autouse=True)
async def clean_ideas(app):
    """Ideas are instance-wide: each test starts and ends with none."""
    async def wipe():
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from ideas")
    await wipe()
    yield
    await wipe()


@pytest.fixture
async def idea_ventures(app, isolated_ventures):  # noqa: F811
    """Test ventures; the ideas and assignments that point at them go first, before the ventures are removed."""
    yield
    async with app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("delete from ideas")
        await conn.execute("delete from user_ventures")


async def _save(app, actor, fields, *, pending=False, **at):
    async with app.state.pool.connection() as conn:
        idea = await ideas.save(conn, actor, {"kind": "webapp", **fields}, pending=pending)
        if at:
            sets = ", ".join(f"{k} = %s" for k in at)
            await conn.execute(f"update ideas set {sets} where id = %s", (*at.values(), idea["id"]))
    return idea


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def _call(ctx, name, args):  # noqa: F811
    return await agent_tools.call_tool(ctx, name, args)


# --- fields -----------------------------------------------------------------------------------------------------------

async def test_save_idea_labels_and_fields(app, client, signed_in):
    r = await client.post(f"{S}/ideas", headers=H, json={"title": "  Booking  app for gyms ", "kind": "webapp",
                                                          "next_step": "Sketch the three screens"})
    assert r.status_code == 200, r.text
    idea = r.json()["idea"]
    assert idea["title"] == "Booking app for gyms" and idea["kind"] == "webapp"
    assert idea["kind_label"] == "Web-app idea" and idea["status"] == "active" and idea["pending"] is False
    assert idea["parked_by"] is None and idea["parked_note"] is None and idea["venture"] is None
    assert idea["document_id"] is None and idea["days_untouched"] == 0
    money = await client.post(f"{S}/ideas", headers=H, json={"title": "Resell domain names", "kind": "money"})
    assert money.json()["idea"]["kind_label"] == "Money idea"
    assert (await client.post(f"{S}/ideas", headers=H, json={"title": "X Y", "kind": "crypto"})).status_code == 422
    async with app.state.pool.connection() as conn:
        audit = await (await conn.execute("select target, detail from audit_log where action = 'idea.save' "
                                          "and actor_user_id = %s order by id", (signed_in["user_id"],))).fetchall()
    assert [a["target"] for a in audit] == [idea["id"], money.json()["idea"]["id"]]
    assert "Booking" not in str(audit) and "domain" not in str(audit)


@pytest.mark.parametrize("field,value", [
    ("title", "Sell 500 units at PHP 5,000"), ("title", "Charge $300 a month"), ("title", "X"), ("title", "x" * 121),
    ("title", "Two\nlines"), ("next_step", "Ask PHP 20,000 upfront"), ("next_step", "x" * 201),
    ("next_step", "Card 4111 1111 1111 1111 on file"),
])
async def test_bad_idea_text_refused(app, client, signed_in, field, value):
    body = {"title": "Booking app", "kind": "webapp", field: value}
    r = await client.post(f"{S}/ideas", headers=H, json=body)
    assert r.status_code == 422, r.text
    if "PHP" in value or "$" in value:
        assert "amount" in r.json()["detail"]
    assert await _rows(app, "select 1 from ideas") == []


async def test_no_money_columns(app):
    cols = await _rows(app, "select column_name from information_schema.columns where table_name = 'ideas'")
    assert cols and not [c for c in cols if any(w in c["column_name"]
                                                for w in ("amount", "value", "price", "currency", "php"))]


async def test_document_must_be_the_owners(app, client, signed_in):
    uid = signed_in["user_id"]
    other = await _person(app, "owner", "Kim T")
    async with app.state.pool.connection() as conn:
        mine = await documents.create(conn, uid, title="Garden app write-up", body="b", source="app", untrusted=False)
        theirs = await documents.create(conn, other["user_id"], title="Hers", body="b", source="app",
                                        untrusted=False)
        gone = await documents.create(conn, uid, title="Deleted", body="b", source="app", untrusted=False)
        await conn.execute("update documents set deleted_at = now() where id = %s", (gone["id"],))
    ok = await client.post(f"{S}/ideas", headers=H, json={"title": "Garden app", "kind": "webapp",
                                                           "document_id": str(mine["id"])})
    assert ok.status_code == 200 and ok.json()["idea"]["document_id"] == str(mine["id"])
    for doc in (theirs["id"], gone["id"], uuid.uuid4()):
        r = await client.post(f"{S}/ideas", headers=H, json={"title": "Other app", "kind": "webapp",
                                                              "document_id": str(doc)})
        assert r.status_code == 422 and "your own" in r.json()["detail"], r.text
    r = await client.patch(f"{S}/ideas/{ok.json()['idea']['id']}", headers=H, json={"document_id": str(theirs["id"])})
    assert r.status_code == 422
    cleared = await client.patch(f"{S}/ideas/{ok.json()['idea']['id']}", headers=H, json={"document_id": None})
    assert cleared.status_code == 200 and cleared.json()["idea"]["document_id"] is None


# --- the 30-day park ----------------------------------------------------------------------------------------------

async def test_park_at_30_days_not_before(app, signed_in):
    uid = signed_in["user_id"]
    now = datetime.now(UTC)
    old = await _save(app, uid, {"title": "Old idea"}, touched_at=now - timedelta(days=30))
    young = await _save(app, uid, {"title": "Young idea"}, touched_at=now - timedelta(days=29, hours=23))
    done = await _save(app, uid, {"title": "Done idea"}, status="done", touched_at=now - timedelta(days=90))
    owner_parked = await _save(app, uid, {"title": "Owner parked"}, status="parked", parked_by="owner",
                               touched_at=now - timedelta(days=90))
    pending = await _save(app, uid, {"title": "Pending idea"}, pending=True, touched_at=now - timedelta(days=40))
    async with app.state.pool.connection() as conn:
        assert await ideas.park_stale(conn, now) == 1
        assert await ideas.park_stale(conn, now) == 0  # already parked
    rows = {r["id"]: r for r in await _rows(app, "select id, status, parked_by from ideas")}
    assert (rows[uuid.UUID(old["id"])]["status"], rows[uuid.UUID(old["id"])]["parked_by"]) == ("parked", "app")
    assert rows[uuid.UUID(young["id"])]["status"] == "active"
    assert rows[uuid.UUID(done["id"])]["status"] == "done"  # done is never parked
    assert rows[uuid.UUID(owner_parked["id"])]["parked_by"] == "owner"
    assert rows[uuid.UUID(pending["id"])]["status"] == "active"
    async with app.state.pool.connection() as conn:
        out = ideas.out(await ideas.row(conn, old["id"]), viewer=scope.owner_viewer(uid))
    assert out["parked_note"] == "Parked by the app after 30 days untouched" == ideas.PARKED_NOTE
    assert ideas.PARK_AFTER == timedelta(days=30)
    # no model, no notification: nothing queued for push or the notification list
    assert await _rows(app, "select 1 from notifications where created_at > %s", now) == []


async def test_hourly_job_parks_and_purges_pending(app, signed_in):
    uid = signed_in["user_id"]
    now = datetime.now(UTC)
    stale = await _save(app, uid, {"title": "Stale idea"}, touched_at=now - timedelta(days=31))
    await _save(app, uid, {"title": "Old pending"}, pending=True, created_at=now - timedelta(days=8))
    kept = await _save(app, uid, {"title": "New pending"}, pending=True, created_at=now - timedelta(days=6))
    await ideas.run(app.state.pool, now)
    rows = {str(r["id"]): r for r in await _rows(app, "select id, status, parked_by from ideas")}
    assert set(rows) == {stale["id"], kept["id"]}
    assert rows[stale["id"]]["parked_by"] == "app"
    assert "ideas.park" in app.state.scheduler._intervals  # registered hourly in main.py


async def test_patch_unparks_and_touches(app, client, signed_in):
    uid = signed_in["user_id"]
    now = datetime.now(UTC)
    idea = await _save(app, uid, {"title": "Garden app"}, status="parked", parked_by="app",
                       touched_at=now - timedelta(days=40))
    r = await client.patch(f"{S}/ideas/{idea['id']}", headers=H, json={"status": "active"})
    assert r.status_code == 200, r.text
    got = r.json()["idea"]
    assert got["status"] == "active" and got["parked_by"] is None and got["parked_note"] is None
    assert got["days_untouched"] == 0
    (row,) = await _rows(app, "select touched_at from ideas where id = %s", uuid.UUID(idea["id"]))
    assert row["touched_at"] > now - timedelta(minutes=1)
    # any change touches; a no-op does not
    async with app.state.pool.connection() as conn:
        await conn.execute("update ideas set touched_at = %s where id = %s", (now - timedelta(days=10), idea["id"]))
    same = await client.patch(f"{S}/ideas/{idea['id']}", headers=H, json={"title": "Garden app"})
    assert same.json()["idea"]["days_untouched"] == 10
    step = await client.patch(f"{S}/ideas/{idea['id']}", headers=H, json={"next_step": "Call two gyms"})
    assert step.json()["idea"]["days_untouched"] == 0 and step.json()["idea"]["next_step"] == "Call two gyms"
    # the owner parking it themselves: parked_by owner, no app note
    mine = await client.patch(f"{S}/ideas/{idea['id']}", headers=H, json={"status": "parked"})
    assert mine.json()["idea"]["parked_by"] == "owner" and mine.json()["idea"]["parked_note"] is None
    done = await client.patch(f"{S}/ideas/{idea['id']}", headers=H, json={"status": "done"})
    assert done.json()["idea"]["parked_by"] is None
    assert (await client.patch(f"{S}/ideas/{uuid.uuid4()}", headers=H, json={"status": "done"})).status_code == 404
    assert (await client.patch(f"{S}/ideas/{idea['id']}", headers=H, json={})).status_code == 422
    audit = await _rows(app, "select detail from audit_log where action = 'idea.update' and target = %s order by id",
                        idea["id"])
    assert audit[0]["detail"] == {"fields": ["status"]}
    assert "Garden" not in str(audit)


async def test_pending_confirm_and_discard(app, client, signed_in):
    uid = signed_in["user_id"]
    active = await _save(app, uid, {"title": "Active idea"})
    pending = await _save(app, uid, {"title": "Pending idea"}, pending=True)
    other = await _save(app, uid, {"title": "Other pending"}, pending=True)
    r = await client.delete(f"{S}/ideas/{active['id']}", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "set it to done or parked"
    assert (await client.patch(f"{S}/ideas/{pending['id']}", headers=H, json={"status": "done"})).status_code == 409
    assert (await client.delete(f"{S}/ideas/{pending['id']}", headers=H)).status_code == 200
    assert (await client.delete(f"{S}/ideas/{pending['id']}", headers=H)).status_code == 404
    c = await client.post(f"{S}/ideas/{other['id']}/confirm", headers=H)
    assert c.status_code == 200 and c.json()["idea"]["pending"] is False
    assert (await client.post(f"{S}/ideas/{other['id']}/confirm", headers=H)).status_code == 409
    listed = (await client.get(f"{S}/ideas")).json()["ideas"]
    assert {i["id"] for i in listed} == {active["id"], other["id"]}


# --- who sees what ----------------------------------------------------------------------------------------------------

async def test_member_idea_scope(app, client, signed_in, idea_ventures):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        orbit, kestrel = await _venture(conn, "ORBIT T"), await _venture(conn, "KESTREL T")
        doc = await documents.create(conn, uid, title="Write-up", body="b", source="app", untrusted=False)
    ours = await _save(app, uid, {"title": "Garden planner app", "venture_id": orbit, "document_id": doc["id"]})
    theirs = await _save(app, uid, {"title": "Kestrel idea", "venture_id": kestrel})
    untagged = await _save(app, uid, {"title": "Untagged idea"})
    pending = await _save(app, uid, {"title": "Pending ORBIT idea", "venture_id": orbit}, pending=True)

    owner_list = (await client.get(f"{S}/ideas")).json()["ideas"]
    assert {r["id"] for r in owner_list} == {ours["id"], theirs["id"], untagged["id"], pending["id"]}
    assert [r["id"] for r in (await client.get(f"{S}/ideas?venture={kestrel}")).json()["ideas"]] == [theirs["id"]]
    assert (await client.get(f"{S}/ideas?status=wild")).status_code == 422

    member = await _person(app, "member", "Ora Staff", [orbit])
    _as(client, member)
    got = (await client.get(f"{S}/ideas")).json()["ideas"]
    assert [r["id"] for r in got] == [ours["id"]]
    assert (await client.get(f"{S}/ideas?venture={kestrel}")).json()["ideas"] == []
    for method, path in [("POST", f"{S}/ideas"), ("PATCH", f"{S}/ideas/{ours['id']}"),
                         ("POST", f"{S}/ideas/{pending['id']}/confirm"), ("DELETE", f"{S}/ideas/{pending['id']}")]:
        r = await client.request(method, path, headers=H, json={"title": "X Y", "kind": "money"})
        assert r.status_code == 403 and r.json()["detail"] == "not allowed for your role", path

    # outside-hosted (the webhook agent, final review I-1): no Ideas at all, a 403 and one scope.denied row as with Leads, with
    # no idea text in the response or the audit row
    async with app.state.pool.connection() as conn:
        await leads.save(conn, uid, {"name": "Sam Carter", "company": "Metro Region 4"}, pending=False)
    named = await _save(app, uid, {"title": "App for Sam Carter", "venture_id": orbit})
    company = await _save(app, uid, {"title": "Portal idea", "next_step": "Show Metro Region 4", "venture_id": orbit})
    echo = await _person(app, "member", "Echo", [orbit], outside=True)
    _as(client, echo)
    r = await client.get(f"{S}/ideas")
    assert r.status_code == 403 and r.json()["detail"] == scope.DENIED
    assert ours["title"] not in r.text
    denied = await _denied(app, echo["user_id"])
    assert [(d["target"], d["detail"]) for d in denied] == [("ideas", {"what": "idea"})]
    # defence in depth: the listing itself still applies the outside-hosted rule (a lead's name or company keeps an
    # idea out; never a document link)
    async with app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(
            conn, Principal(user_id=echo["user_id"], device_id=echo["device_id"], role="member"))
        seen = await ideas.listing(conn, viewer)
    assert viewer.outside_hosted
    assert [i["id"] for i in seen] == [ours["id"]]
    assert "document_id" not in seen[0]
    assert named["id"] not in str(seen) and company["id"] not in str(seen)



async def test_owner_mine_filter(app, client, signed_in, idea_ventures):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        orbit, kestrel = await _venture(conn, "ORBIT T"), await _venture(conn, "KESTREL T")
        await conn.execute("insert into user_ventures (user_id, venture_id) values (%s, %s)", (uid, orbit))
    a = await _save(app, uid, {"title": "Orbit idea", "venture_id": orbit})
    await _save(app, uid, {"title": "Kestrel idea", "venture_id": kestrel})
    await _save(app, uid, {"title": "No venture"})
    mine = (await client.get(f"{S}/ideas?mine=1")).json()["ideas"]
    assert [r["id"] for r in mine] == [a["id"]]
    parked = await _save(app, uid, {"title": "Parked idea"}, status="parked", parked_by="app")
    assert [r["id"] for r in (await client.get(f"{S}/ideas?status=parked")).json()["ideas"]] == [parked["id"]]


# --- the orchestrator's tools -----------------------------------------------------------------------------------------------------

async def test_save_idea_untainted_is_saved(app, ctx, idea_ventures):  # noqa: F811
    async with app.state.pool.connection() as conn:
        await _venture(conn, "CASTLE T")
    out = await _call(ctx, "save_idea", {"title": "Garden planner app", "kind": "webapp", "venture": "castle t",
                                         "next_step": "Sketch screens"})
    assert out["pending"] is False and out["idea_id"].startswith("G:"), out
    (row,) = await _rows(app, "select pending, created_by, venture_id is not null as tagged from ideas")
    assert not row["pending"] and row["created_by"] == ctx.user_id and row["tagged"]
    bad = await _call(ctx, "save_idea", {"title": "Charge PHP 5,000", "kind": "money"})
    assert "amount" in bad["error"]
    unknown = await _call(ctx, "save_idea", {"title": "Some app", "kind": "webapp", "venture": "nope"})
    assert "unknown venture" in unknown["error"]


async def test_save_idea_with_document(app, ctx, signed_in):  # noqa: F811
    async with app.state.pool.connection() as conn:
        doc = await documents.create(conn, signed_in["user_id"], title="W", body="b", source="app", untrusted=False)
    out = await _call(ctx, "save_idea", {"title": "Garden app", "kind": "webapp", "document": f"D:{doc['id']}"})
    assert out["pending"] is False, out
    (row,) = await _rows(app, "select document_id from ideas")
    assert str(row["document_id"]) == str(doc["id"])
    other = await _call(ctx, "save_idea", {"title": "Other app", "kind": "webapp", "document": f"D:{uuid.uuid4()}"})
    assert "your own" in other["error"]


@pytest.mark.parametrize("taint", [["email"], ["apollo"], ["evidence"], ["evidence", "chat"]])
async def test_save_idea_from_tainted_turn_is_pending(app, ctx, taint):  # noqa: F811
    ctx.tainted_by = list(taint)
    ctx.question = None
    out = await _call(ctx, "save_idea", {"title": "Garden planner app", "kind": "webapp"})
    assert out["pending"] is True and "waiting for the owner's OK in Ideas" in out["note"], out
    (row,) = await _rows(app, "select pending, turn_id from ideas")
    assert row["pending"] and row["turn_id"] == ctx.turn_id
    assert (await _call(ctx, "list_ideas", {}))["ideas"] == []  # pending ideas are never listed


async def test_save_idea_in_owners_words_despite_baseline_taint(app, ctx):  # noqa: F811
    ctx.tainted_by, ctx.question = ["evidence", "history"], "Save a web-app idea: garden  planner app, next step " \
                                                            "sketch screens"
    out = await _call(ctx, "save_idea", {"title": "Garden planner app", "kind": "webapp",
                                         "next_step": "Sketch screens"})
    assert out["pending"] is False, out
    ctx.question = "Save a web-app idea: garden planner app"
    other = await _call(ctx, "save_idea", {"title": "Garden planner app two", "kind": "webapp"})
    assert other["pending"] is True


async def test_update_idea_tool(app, ctx, signed_in):  # noqa: F811
    idea = await _save(app, signed_in["user_id"], {"title": "Garden app"}, status="parked", parked_by="app")
    gid = f"G:{idea['id']}"
    ok = await _call(ctx, "update_idea", {"idea_id": gid, "status": "active", "next_step": "Call a gym"})
    assert ok["idea_updated"] == gid and ok["status"] == "active", ok
    (row,) = await _rows(app, "select parked_by, next_step from ideas")
    assert row["parked_by"] is None and row["next_step"] == "Call a gym"
    assert "nothing to change" in (await _call(ctx, "update_idea", {"idea_id": gid}))["error"]
    assert "not found" in (await _call(ctx, "update_idea", {"idea_id": f"G:{uuid.uuid4()}",
                                                            "status": "done"}))["error"]
    assert "amount" in (await _call(ctx, "update_idea", {"idea_id": gid, "next_step": "Ask $500"}))["error"]
    for taint in (["evidence"], ["email"]):
        ctx.tainted_by, ctx.question = taint, "Set the garden app to done"
        refused = await _call(ctx, "update_idea", {"idea_id": gid, "status": "done"})
        assert "ask the owner to change it in Ideas" in refused["error"]
    (row,) = await _rows(app, "select status from ideas")
    assert row["status"] == "active"


async def test_list_ideas_evidence(app, ctx, signed_in, idea_ventures):  # noqa: F811
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        castle = await _venture(conn, "CASTLE T")
    a = await _save(app, uid, {"title": "Garden app", "venture_id": castle, "next_step": "Sketch"})
    b = await _save(app, uid, {"title": "Parked one"}, status="parked", parked_by="app")
    await _save(app, uid, {"title": "Pending one"}, pending=True)
    out = await _call(ctx, "list_ideas", {})
    assert {r["id"] for r in out["ideas"]} == {f"G:{a['id']}", f"G:{b['id']}"}
    gid = f"G:{a['id']}"
    assert orchestrator.trust_label(gid, ctx.evidence) == "OWNER-CONFIRMED"
    valid, invalid = orchestrator.check_citations(f"The garden app [{gid}]", ctx.evidence)
    assert [v["id"] for v in valid] == [gid] and not invalid
    assert [r["id"] for r in (await _call(ctx, "list_ideas", {"status": "parked"}))["ideas"]] == [f"G:{b['id']}"]
    assert [r["id"] for r in (await _call(ctx, "list_ideas", {"venture": "CASTLE T"}))["ideas"]] == [gid]
    assert orchestrator.trust_label(gid, Evidence()) == "UNKNOWN"


def test_idea_tools_only_in_app():
    sets = agent_tools.TOOLSETS
    tools = {"list_ideas", "save_idea", "update_idea"}
    for name in ("agent", "agent_noemail"):
        assert tools <= sets[name]
    for name in ("connector", "chat", "automation", "automation_noemail"):
        assert not tools & sets[name], name
    assert agent_tools.TOOLS["list_ideas"].effect == "read"
    assert agent_tools.TOOLS["save_idea"].effect == agent_tools.TOOLS["update_idea"].effect == "internal"


async def test_idea_tools_refused_outside_their_sets(app, ctx):  # noqa: F811
    ctx.via = "connector"
    assert "not available" in (await _call(ctx, "list_ideas", {}))["error"]
    ctx.via, ctx.chat = None, "claude"
    assert "not available" in (await _call(ctx, "save_idea", {"title": "Garden app", "kind": "webapp"}))["error"]
    ctx.chat, ctx.via, ctx.automation = None, "automation", "morning_plan"
    assert "not available" in (await _call(ctx, "list_ideas", {}))["error"]
    assert "not available" in (await _call(ctx, "save_idea", {"title": "Garden app", "kind": "webapp"}))["error"]
    assert await _rows(app, "select 1 from ideas") == []


async def test_tainted_save_with_a_document_stays_pending(app, ctx, signed_in):  # noqa: F811
    """A document link is never 'Owner's words': in any tainted turn the idea waits for their OK."""
    async with app.state.pool.connection() as conn:
        doc = await documents.create(conn, signed_in["user_id"], title="W", body="b", source="app", untrusted=False)
    ctx.tainted_by, ctx.question = ["evidence"], "Save a web-app idea: garden app"
    out = await _call(ctx, "save_idea", {"title": "Garden app", "kind": "webapp", "document": f"D:{doc['id']}"})
    assert out["pending"] is True, out


# --- fix round 1 ------------------------------------------------------------------------------------------------------

async def _echo_sees(app, client, signed_in, idea_ventures):  # noqa: F811
    async with app.state.pool.connection() as conn:
        orbit = await _venture(conn, "ORBIT T")
    echo = await _person(app, "member", "Echo", [orbit], outside=True)
    return orbit, echo


async def _echo_listing(app, echo) -> list[dict]:
    """The listing's own outside-hosted filter (defence in depth: the API refuses Echo first, final review I-1)."""
    async with app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(
            conn, Principal(user_id=echo["user_id"], device_id=echo["device_id"], role="member"))
        return await ideas.listing(conn, viewer)


async def test_echo_filter_checks_personal_terms(app, client, signed_in, idea_ventures):  # noqa: F811
    """I-1: the outside-hosted rule includes every owner's personal terms, as on every other outside-hosted path."""
    from uacc import vault
    uid = signed_in["user_id"]
    orbit, echo = await _echo_sees(app, client, signed_in, idea_ventures)
    async with app.state.pool.connection() as conn:
        await conn.execute("update users set personal_terms_ciphertext = %s where id = %s",
                           (vault.encrypt('["Maple Street"]'), uid))
    plain = await _save(app, uid, {"title": "Garden planner app", "venture_id": orbit})
    await _save(app, uid, {"title": "Rental app", "next_step": "Ask about the Maple Street flat", "venture_id": orbit})
    _as(client, echo)
    assert (await client.get(f"{S}/ideas")).status_code == 403
    assert [i["id"] for i in await _echo_listing(app, echo)] == [plain["id"]]


async def test_echo_gets_no_ideas_when_terms_unreadable(app, client, signed_in, idea_ventures):  # noqa: F811
    uid = signed_in["user_id"]
    orbit, echo = await _echo_sees(app, client, signed_in, idea_ventures)
    await _save(app, uid, {"title": "Garden planner app", "venture_id": orbit})
    async with app.state.pool.connection() as conn:
        await conn.execute("update users set personal_terms_ciphertext = %s where id = %s",
                           (b"not a fernet token", uid))
    _as(client, echo)
    assert (await client.get(f"{S}/ideas")).status_code == 403
    assert await _echo_listing(app, echo) == []  # fail closed
    member = await _person(app, "member", "Ora Staff", [orbit])
    _as(client, member)  # an inside member is not affected
    assert len((await client.get(f"{S}/ideas")).json()["ideas"]) == 1


async def test_park_audit_in_the_same_transaction(app, signed_in, monkeypatch):
    """M-1: a failing audit insert leaves no idea parked without its idea.park row."""
    uid = signed_in["user_id"]
    idea = await _save(app, uid, {"title": "Old idea"}, touched_at=datetime.now(UTC) - timedelta(days=31))

    async def broken(*_a, **_k):
        raise RuntimeError("audit down")
    monkeypatch.setattr(ideas.audit, "record", broken)
    async with app.state.pool.connection() as conn:
        with pytest.raises(RuntimeError):
            await ideas.park_stale(conn, datetime.now(UTC))
    (row,) = await _rows(app, "select status from ideas where id = %s", uuid.UUID(idea["id"]))
    assert row["status"] == "active"


async def test_parked_note_dropped_once_edited(app, client, signed_in):
    """M-2: an edit touches an app-parked idea; it stays parked, but no longer 'after 30 days untouched'."""
    idea = await _save(app, signed_in["user_id"], {"title": "Garden app"},
                       touched_at=datetime.now(UTC) - timedelta(days=31))
    async with app.state.pool.connection() as conn:
        await ideas.park_stale(conn, datetime.now(UTC))
    listed = (await client.get(f"{S}/ideas")).json()["ideas"][0]
    assert listed["parked_note"] == ideas.PARKED_NOTE
    got = (await client.patch(f"{S}/ideas/{idea['id']}", headers=H, json={"next_step": "Call a gym"})).json()["idea"]
    assert got["status"] == "parked" and got["parked_by"] == "app" and got["parked_note"] is None
    assert got["days_untouched"] == 0


async def test_deleted_document_is_not_shown(app, client, signed_in):
    """M-4: documents are soft-deleted; the idea's link to a deleted one reads as none."""
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        doc = await documents.create(conn, uid, title="W", body="b", source="app", untrusted=False)
    await _save(app, uid, {"title": "Garden app", "document_id": doc["id"]})
    async with app.state.pool.connection() as conn:
        await conn.execute("update documents set deleted_at = now() where id = %s", (doc["id"],))
    assert (await client.get(f"{S}/ideas")).json()["ideas"][0]["document_id"] is None
