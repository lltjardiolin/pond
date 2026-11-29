"""Release 3.4 Task 2 (spec 18.4, Review Focus 2): ventures per person and the server-side member views. A member
assigned ORBIT's agent (here Wren) gets nothing of NORTHWIND's (here Kestrel) from any list, and a direct read of one of
its records is a 403 with exactly one `scope.denied` audit row; an untagged document is invisible to every member;
an outside-hosted member (Echo) gets statuses, counts and app-written titles only; an owner's own venture filter
(`mine=1`) hides and never refuses; members get a text-free push for board changes of their agents."""
import hashlib
import json
import secrets as pysecrets
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
import respx

from uacc import agent_tools, auth, board, documents, policy, scope, worker
from uacc.registry import Registry, sync_config
from uacc.timeutil import local_date

from .test_board import ctx, online, temp_master  # noqa: F401
from .test_weekly import _one, _plan, _task, _venture, isolated_ventures  # noqa: F401
from .test_week_routes import NEXT_WEEK, _at, _store

H = {"x-uacc-request": "1"}
S = "/api/v2"
W1, W2 = date(2026, 10, 19), date(2026, 10, 12)  # weeks no other test stores a review for
WREN, KESTREL = ("hermes-test", "wren"), ("hermes-kestrel", "default")
KAI_INT = {"id": "hermes-kestrel", "runtime_kind": "hermes", "display_name": "Kestrel Co", "host": "t", "operator": "t",
       "base_url": "http://kestrel.test", "pinned_version": "0.21.5", "use_profile_prefix": False, "send_verified": True,
       "main_profile": "default",
       "profiles": [{"key": "default", "display_name": "Kestrel", "role": None, "secret_ref": None}]}


async def _person(app, role: str, name: str, ventures=(), *, outside: bool = False) -> dict:
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await _one(conn, "insert into users (display_name, role, outside_hosted) values (%s, %s, %s) "
                                 "returning id", name, role, outside))["id"]
        device = (await _one(conn, "insert into devices (user_id, label, credential_id, public_key) "
                                   "values (%s, 'T', %s, %s) returning id",
                             user, pysecrets.token_bytes(16), b"pk"))["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1)))
        for v in ventures:
            await conn.execute("insert into user_ventures (user_id, venture_id) values (%s, %s)", (user, v))
    return {"user_id": user, "device_id": device, "token": token}


def _as(client, person: dict) -> None:
    client.cookies.set("uacc_session", person["token"])


async def _denied(app, user_id) -> list[dict]:
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(
            "select target, detail from audit_log where action = 'scope.denied' and actor_user_id = %s order by id",
            (user_id,))).fetchall()


@pytest.fixture
async def world(app, client, signed_in, isolated_ventures, monkeypatch):  # noqa: F811
    """Two main agents, Wren (venture ORBIT-T) and Kestrel (venture KESTREL-T); the signed-in owner; an owner's
    instruction to each; owner documents tagged to each, untagged and untrusted; a member assigned ORBIT-T only."""
    secret = next(p["secret_ref"] for p in app.state.registry.integration("hermes-test")["profiles"]
                  if p["key"] == "wren")  # Kestrel uses the test key, so its sessions can be listed
    kestrel = {**KAI_INT, "profiles": [{**KAI_INT["profiles"][0], "secret_ref": secret}]}
    await sync_config(app.state.pool, [kestrel])
    monkeypatch.setattr(app.state, "registry", Registry(list(app.state.registry._by_id.values()) + [kestrel]))
    owner = {"user_id": signed_in["user_id"], "device_id": signed_in["device_id"], "token": signed_in["token"]}
    w = {"owner": owner}
    async with app.state.pool.connection() as conn:
        w["orbit"] = await _venture(conn, "ORBIT T", [":".join(WREN)])
        w["kestrel"] = await _venture(conn, "KESTREL T", [":".join(KESTREL)])
        w["wren_task"] = await _task(conn, owner, WREN, title="Brief for Stark", excerpt="Wren reply words")
        w["kai_task"] = await _task(conn, owner, KESTREL, title="Kestrel secret plan", excerpt="Kestrel reply words")
        w["kai_session"] = (await _one(conn, """insert into sessions (integration_id, profile_key, native_session_id,
                                                   source, title) values ('hermes-kestrel', 'default', %s, 'api_server',
                                                   'Kestrel chat') returning id""", f"kestrel-{uuid.uuid4()}"))["id"]
        docs = {}
        for key, venture, untrusted in [("shared", w["orbit"], False), ("foreign", w["kestrel"], False),
                                        ("untagged", None, False), ("tainted", w["orbit"], True)]:
            d = await documents.create(conn, owner["user_id"], title=f"Owner doc {key}", body=f"{key} body",
                                       source="app", untrusted=untrusted)
            await conn.execute("update documents set venture_id = %s where id = %s", (venture, d["id"]))
            docs[key] = d["id"]
        w["docs"] = docs
    w["member"] = await _person(app, "member", "Ora Staff", [w["orbit"]])
    yield w
    client.cookies.clear()
    async with app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("delete from user_ventures")
        await conn.execute("update documents set venture_id = null where venture_id is not null")
        await conn.execute("delete from sessions where integration_id = 'hermes-kestrel'")
        await conn.execute("delete from tasks where integration_id = 'hermes-kestrel'")
        await conn.execute("delete from message_commands where integration_id = 'hermes-kestrel'")
        await conn.execute("delete from profiles where integration_id = 'hermes-kestrel'")
        await conn.execute("delete from integrations where id = 'hermes-kestrel'")


async def test_integrations_carry_no_software_versions_for_members(app, client, world):
    """Final review M-3: a member and the outside-hosted account get statuses, not the operator or which agent
    software versions run inside the company; an owner still gets them."""
    VERSIONS = {"operator", "pinned_version", "connector_version", "observed_version", "base_url", "host"}
    owner_row = (await client.get(f"{S}/integrations")).json()["data"][0]
    assert {"operator", "pinned_version", "connector_version"} <= set(owner_row)
    echo = await _person(app, "member", "Echo", [world["orbit"]], outside=True)
    for person in (world["member"], echo):
        _as(client, person)
        rows = (await client.get(f"{S}/integrations")).json()["data"]
        assert rows and all(not VERSIONS & set(r) for r in rows), rows
        assert all({"connectivity", "status_only", "send_verified", "contract_state"} <= set(r) for r in rows)


# --- Review Focus 2: a ORBIT-only member -------------------------------------------------------------------------

@respx.mock
async def test_member_sees_only_their_ventures(app, client, world, monkeypatch):
    m = world["member"]
    _as(client, m)
    b = (await client.get(f"{S}/board")).json()
    assert [a["name"] for a in b["agents"]] == ["Wren"]
    text = json.dumps(b)
    assert "Kestrel" not in text and "Kestrel secret plan" not in text
    item = next(i for i in b["agents"][0]["working_on"] if i["task_id"] == str(world["wren_task"]))
    assert item["title"] == "Brief for Stark" and item["asked_by"] == "Owner"
    assert not {"thread_id", "session_id", "snoozed_until"} & set(item)  # no action fields
    assert b["agents"][0]["authorized"]["acts_by_card"] is False

    ints = (await client.get(f"{S}/integrations")).json()["data"]
    assert [i["id"] for i in ints] == ["hermes-test"]
    assert [p["profile_key"] for p in ints[0]["profiles"]] == ["wren"]
    assert "base_url" not in ints[0] and "host" not in ints[0]

    # sessions: Wren's list works; Kestrel's list and a Kestrel session's messages are 403, one audit row each
    respx.get("http://hermes.test/p/wren/api/sessions").respond(json={"data": [], "has_more": False})
    assert (await client.get(f"{S}/sessions?integration_id=hermes-test&profile_key=wren")).status_code == 200
    r = await client.get(f"{S}/sessions?integration_id=hermes-kestrel&profile_key=default")
    assert r.status_code == 403 and r.json()["detail"] == "not in your ventures"
    assert await _denied(app, m["user_id"]) == [{"target": "hermes-kestrel:default", "detail": {"what": "session"}}]
    r = await client.get(f"{S}/sessions/{world['kai_session']}/messages")
    assert r.status_code == 403
    assert (await _denied(app, m["user_id"]))[1:] == [{"target": str(world["kai_session"]),
                                                       "detail": {"what": "session"}}]

    # ventures: theirs only, no addresses, no unmapped
    v = (await client.get(f"{S}/ventures")).json()
    assert [x["id"] for x in v["ventures"]] == [str(world["orbit"])]
    assert "unmapped" not in v and v["archived"] == [] and v["can_edit"] is False
    assert [a["agent_key"] for a in v["agents"]] == ["hermes-test:wren"]

    # documents: the shared ORBIT doc and their own; the NORTHWIND, untagged and untrusted ones are invisible
    own = await client.post(f"{S}/documents", headers=H, json={"title": "My note", "body": "mine"})
    assert own.status_code == 200, own.text
    own_id = own.json()["id"]
    listed = {d["id"]: d["shared"] for d in (await client.get(f"{S}/documents")).json()["data"]}
    assert listed == {str(world["docs"]["shared"]): True, own_id: False}
    found = (await client.get(f"{S}/documents?q=body")).json()["data"]
    assert {d["id"] for d in found} <= {str(world["docs"]["shared"]), own_id}
    r = await client.get(f"{S}/documents/{world['docs']['shared']}")
    assert r.status_code == 200 and r.json()["shared"] is True and r.json()["body"] == "shared body"
    before = len(await _denied(app, m["user_id"]))
    for key in ("foreign", "untagged", "tainted"):
        r = await client.get(f"{S}/documents/{world['docs'][key]}")
        assert r.status_code == 403, key
    shared = world["docs"]["shared"]
    assert (await client.patch(f"{S}/documents/{shared}", headers=H,
                               json={"body": "x", "expected_version": 1})).status_code == 403
    assert (await client.delete(f"{S}/documents/{shared}", headers=H)).status_code == 403
    assert (await client.get(f"{S}/documents/{shared}/versions")).status_code == 403
    assert (await client.get(f"{S}/documents/{shared}/versions/1")).status_code == 403
    denied = (await _denied(app, m["user_id"]))[before:]
    assert [d["detail"] for d in denied] == [{"what": "document"}] * 7
    assert (await client.get(f"{S}/documents/{uuid.uuid4()}")).status_code == 404
    # their own document: as owners do today
    r = await client.patch(f"{S}/documents/{own_id}", headers=H, json={"body": "mine 2", "expected_version": 1})
    assert r.status_code == 200 and r.json()["version"] == 2
    assert (await client.get(f"{S}/documents/{own_id}/versions")).status_code == 200
    # a member does not tag documents
    r = await client.patch(f"{S}/documents/{own_id}", headers=H,
                           json={"venture_id": str(world["orbit"]), "expected_version": 2})
    assert r.status_code == 422
    assert (await client.delete(f"{S}/documents/{own_id}", headers=H)).status_code == 200
    # the owner never sees the member's document
    _as(client, world["owner"])
    assert (await client.get(f"{S}/documents/{own_id}")).status_code == 404


async def test_member_week_rows(app, client, world, monkeypatch):
    owner, m = world["owner"], world["member"]
    _at(monkeypatch, NEXT_WEEK)
    card = {"week_start": W1, "until": NEXT_WEEK.isoformat(), "unmapped": {"agents": ["Nova"], "addresses": 2},
            "ventures": [{"venture_id": str(vid), "slug": "x", "title": title,
                          "metrics": {"delivered": 3, "replied": 1, "confirmed": None, "emails_sent": None,
                                      "needs_reply": None},
                          "labels": {}, "items": [{"n": 1, "text": f"{title} item", "stage": "planned",
                                                   "label": "OWNER-CONFIRMED", "line": "planned"}]}
                         for vid, title in [(world["orbit"], "ORBIT T"), (world["kestrel"], "KESTREL T")]]}
    async with app.state.pool.connection() as conn:
        turn = (await _one(conn, """insert into orchestrator_turns (user_id, device_id, model, question, answer)
                                    values (%s, %s, 'app', 'q', '<agent_content>Remy: a steady week</agent_content>')
                                    returning id""", owner["user_id"], owner["device_id"]))["id"]
        await _plan(conn, owner["user_id"], world["orbit"], ["Orbit next"], week=W1 + timedelta(days=7))
        await _plan(conn, owner["user_id"], world["kestrel"], ["Kestrel next"], week=W1 + timedelta(days=7))
    await _store(app, owner["user_id"], W1, card, assessment_turn_id=turn, drafted_by="planner")
    _as(client, m)
    weeks = (await client.get(f"{S}/weeks")).json()["weeks"]
    assert {"week_start": W1.isoformat(), "owner": {"id": str(owner["user_id"]), "name": "Owner"}} in weeks
    r = await client.get(f"{S}/weeks/{W1}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert [v["title"] for v in body["scorecard"]["ventures"]] == ["ORBIT T"]
    assert body["scorecard"]["ventures"][0]["items"][0]["text"] == "ORBIT T item"
    assert body["scorecard"]["unmapped"] == {"agents": [], "addresses": 0}
    assert body["assessment"] is None  # ruling: the planner's free text covers every venture, no member sees it
    assert "steady week" not in json.dumps(body)
    assert [p["venture"] for p in body["next_plan"]] == ["ORBIT T"]
    assert body["next_plan"][0]["items"] == [{"n": 1, "text": "Orbit next"}]
    assert not {"card", "notes", "notes_doc_id", "thread_id", "scorecard_doc_id"} & set(body)
    assert "KESTREL T" not in json.dumps(body)
    # a second owner with a review that week: the member must name the owner
    other = await _person(app, "owner", "Kim")
    await _store(app, other["user_id"], W1, card)
    assert (await client.get(f"{S}/weeks/{W1}")).status_code == 422
    r = await client.get(f"{S}/weeks/{W1}?owner={other['user_id']}")
    assert r.status_code == 200 and r.json()["assessment"] is None
    assert (await client.get(f"{S}/weeks/{W1}?owner={uuid.uuid4()}")).status_code == 404


# --- outside-hosted (the webhook agent) ----------------------------------------------------------------------------------------

async def test_outside_hosted_board_titles(app, client, world):
    owner = world["owner"]
    echo = await _person(app, "member", "Echo", [world["orbit"]], outside=True)
    async with app.state.pool.connection() as conn:
        lead = await _task(conn, owner, WREN, title="Draft follow-up: Sam Carter", request_kind="draft_followup",
                           excerpt="Mark said yes")
        free = await _task(conn, owner, WREN, title="Call Mark about the bid", excerpt="Will call Mark")
        status = await _task(conn, owner, WREN, title="Status check", request_kind="status", excerpt="All fine")
        stuck = await _task(conn, owner, WREN, title="Chase Sam Carter", excerpt="Mark is away")
        await conn.execute("update tasks set tracker_state = 'stuck', stuck_reason = 'no reply' where id = %s",
                           (stuck,))
        today = local_date()
        plan = await _task(conn, owner, WREN, title="Morning plan with Mark", plan_date=today,
                           items=[{"n": 1, "text": "Phone Sam Carter", "status": "done", "by": "agent",
                                   "at": datetime.now(UTC).isoformat()},
                                  {"n": 2, "text": "Visit Metro", "status": "open"}])
    _as(client, echo)
    b = (await client.get(f"{S}/board")).json()
    a = b["agents"][0]
    assert a["plan_today"]["task_id"] == str(plan) and a["plan_today"]["title"] == scope.HIDDEN
    assert [i["text"] for i in a["plan_today"]["items"]] == [board.TEXT_HIDDEN] * 2
    assert [s["title"] for s in a["stuck"] if s["task_id"] == str(stuck)] == [scope.HIDDEN]
    assert any(d["n"] == 1 and d["title"] == board.TEXT_HIDDEN for d in a["done_week"])
    titles = {i["task_id"]: i["title"] for i in a["working_on"]}
    assert titles[str(lead)] == scope.HIDDEN and titles[str(free)] == scope.HIDDEN
    assert titles[str(world["wren_task"])] == scope.HIDDEN
    assert titles[str(status)] == "Status check"
    assert all(i["reply_excerpt_untrusted"] is None for i in a["working_on"])
    assert a["last_update"]["excerpt_untrusted"] is None
    text = json.dumps(b)
    for words in ("Mark", "Will call", "All fine", "Wren reply words", "Brief for Stark", "Metro"):
        assert words not in text, words


async def test_fixed_request_stores_its_kind(app, ctx, online, monkeypatch):  # noqa: F811
    """A status title is shown to an outside-hosted member because the task records which fixed request it is."""
    async def no_cap(*_a):
        return None
    monkeypatch.setattr(agent_tools, "_check_cap", no_cap)  # earlier tests may have spent today's cap
    out = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "status"})
    assert out["sent"], out
    async with app.state.pool.connection() as conn:
        row = await _one(conn, "select request_kind from tasks where id = %s", out["instruction_id"])
    assert row["request_kind"] == "status"


async def test_outside_hosted_no_sessions_docs_assessment(app, client, world, monkeypatch):
    owner = world["owner"]
    echo = await _person(app, "member", "Echo", [world["orbit"]], outside=True)
    _at(monkeypatch, NEXT_WEEK)
    card = {"week_start": W2, "until": NEXT_WEEK.isoformat(), "unmapped": {},
            "ventures": [{"venture_id": str(world["orbit"]), "slug": "x", "title": "ORBIT T", "metrics": {},
                          "labels": {}, "items": [{"n": 1, "text": "Call Sam Carter", "stage": "planned",
                                                   "label": "OWNER-CONFIRMED", "line": "planned"}]}]}
    async with app.state.pool.connection() as conn:
        turn = (await _one(conn, """insert into orchestrator_turns (user_id, device_id, model, question, answer)
                                    values (%s, %s, 'app', 'q', '<agent_content>Remy words</agent_content>')
                                    returning id""", owner["user_id"], owner["device_id"]))["id"]
        await _plan(conn, owner["user_id"], world["orbit"], ["Pitch Sam Carter"], week=W2 + timedelta(days=7))
    await _store(app, owner["user_id"], W2, card, assessment_turn_id=turn, drafted_by="planner")
    _as(client, echo)
    r = await client.get(f"{S}/sessions?integration_id=hermes-test&profile_key=wren")
    assert r.status_code == 403
    assert await _denied(app, echo["user_id"]) == [{"target": "hermes-test:wren", "detail": {"what": "session"}}]
    me = (await client.get(f"{S}/auth/status")).json()
    assert me["outside_hosted"] is True  # the nav hides Documents and Sessions
    body = (await client.get(f"{S}/weeks/{W2}")).json()
    assert body["assessment"] is None
    assert body["scorecard"]["ventures"][0]["items"][0]["text"] == "Item (text hidden)"
    assert body["next_plan"][0]["items"] == [{"n": 1, "text": "Item (text hidden)"}]
    assert "Mark" not in json.dumps(body) and "Remy words" not in json.dumps(body)


async def test_outside_hosted_has_no_documents(app, client, world):
    """Ruling C (spec 18.0): Echo sees no documents at all, not even their own: every documents route is a 403 with one
    scope.denied row."""
    echo = await _person(app, "member", "Echo", [world["orbit"]], outside=True)
    async with app.state.pool.connection() as conn:
        own = (await documents.create(conn, echo["user_id"], title="Echo old note", body="x", source="app",
                                      untrusted=False))["id"]
    _as(client, echo)
    shared = world["docs"]["shared"]
    calls = [("GET", f"{S}/documents", None), ("POST", f"{S}/documents", {"title": "Echo note"}),
             ("GET", f"{S}/documents/{own}", None), ("GET", f"{S}/documents/{shared}", None),
             ("PATCH", f"{S}/documents/{own}", {"body": "y", "expected_version": 1}),
             ("DELETE", f"{S}/documents/{own}", None), ("GET", f"{S}/documents/{own}/versions", None),
             ("GET", f"{S}/documents/{own}/versions/1", None)]
    for method, path, body in calls:
        r = await client.request(method, path, headers=H, json=body)
        assert r.status_code == 403 and r.json()["detail"] == "not in your ventures", path
    rows = await _denied(app, echo["user_id"])
    assert len(rows) == len(calls) and all(r["detail"] == {"what": "document"} for r in rows)
    assert rows[0]["target"] == "documents" and rows[2]["target"] == str(own)
    async with app.state.pool.connection() as conn:  # nothing was created or deleted
        assert (await _one(conn, "select count(*) as n from documents where user_id = %s and deleted_at is null",
                           echo["user_id"]))["n"] == 1


# --- an owner's own filter --------------------------------------------------------------------------------------

async def test_owner_mine_filter(app, client, world):
    owner = world["owner"]
    _as(client, owner)
    me = await client.get(f"{S}/people/me/ventures")
    assert me.status_code == 200 and me.json()["venture_ids"] == [] and me.json()["can_edit"] is True
    # nothing saved yet: My ventures shows nothing, with a hint (ruling), and never refuses
    for path, key in [("board", "agents"), ("integrations", "data"), ("ventures", "ventures"), ("documents", "data")]:
        body = (await client.get(f"{S}/{path}?mine=1")).json()
        assert body[key] == [] and body["mine_hint"] == scope.MINE_HINT, path
        assert (await client.get(f"{S}/{path}")).json()["mine_hint"] is None
    r = await client.put(f"{S}/people/me/ventures", headers=H, json={"venture_ids": [str(world["orbit"])]})
    assert r.status_code == 200, r.text
    assert (await client.get(f"{S}/people/me/ventures")).json()["venture_ids"] == [str(world["orbit"])]
    # the owner tags a document (null clears)
    doc = world["docs"]["untagged"]
    r = await client.patch(f"{S}/documents/{doc}", headers=H, json={"venture_id": str(world["orbit"]),
                                                                    "expected_version": 1})
    assert r.status_code == 200 and r.json()["venture_id"] == str(world["orbit"]) and r.json()["version"] == 1
    assert (await client.patch(f"{S}/documents/{doc}", headers=H, json={"venture_id": str(uuid.uuid4()),
                                                                        "expected_version": 1})).status_code == 422

    full = [a["name"] for a in (await client.get(f"{S}/board")).json()["agents"]]
    assert full == ["Kestrel", "Wren"]
    assert [a["name"] for a in (await client.get(f"{S}/board?mine=1")).json()["agents"]] == ["Wren"]
    assert {i["id"] for i in (await client.get(f"{S}/integrations?mine=1")).json()["data"]} == {"hermes-test"}
    assert "hermes-kestrel" in {i["id"] for i in (await client.get(f"{S}/integrations")).json()["data"]}
    assert [v["id"] for v in (await client.get(f"{S}/ventures?mine=1")).json()["ventures"]] == [str(world["orbit"])]
    mine_docs = {d["id"] for d in (await client.get(f"{S}/documents?mine=1")).json()["data"]}
    assert mine_docs == {str(world["docs"]["shared"]), str(world["docs"]["tainted"]), str(doc)}
    assert str(world["docs"]["foreign"]) in {d["id"] for d in (await client.get(f"{S}/documents")).json()["data"]}
    # the filter never refuses: a NORTHWIND document still reads
    assert (await client.get(f"{S}/documents/{world['docs']['foreign']}?mine=1")).status_code == 200
    r = await client.patch(f"{S}/documents/{doc}", headers=H, json={"venture_id": None, "expected_version": 1})
    assert r.status_code == 200 and r.json()["venture_id"] is None
    assert await _denied(app, owner["user_id"]) == []


# --- People: assigning ventures ---------------------------------------------------------------------------------

async def test_people_ventures_rules(app, client, world):
    owner, m = world["owner"], world["member"]
    _as(client, owner)
    async with app.state.pool.connection() as conn:
        archived = await _venture(conn, "Old T")
        await conn.execute("update ventures set archived_at = now() where id = %s", (archived,))
    p = f"{S}/people/{m['user_id']}"
    assert (await client.patch(p, headers=H, json={"venture_ids": [str(archived)]})).status_code == 422
    assert (await client.patch(p, headers=H, json={"venture_ids": [str(uuid.uuid4())]})).status_code == 422
    r = await client.patch(p, headers=H, json={"venture_ids": [str(world["orbit"]), str(world["kestrel"])],
                                               "outside_hosted": True})
    assert r.status_code == 200, r.text
    people = {x["id"]: x for x in (await client.get(f"{S}/people")).json()["data"]}
    assert set(people[str(m["user_id"])]["venture_ids"]) == {str(world["orbit"]), str(world["kestrel"])}
    assert people[str(m["user_id"])]["outside_hosted"] is True
    assert people[str(owner["user_id"])]["outside_hosted"] is False
    # an owner is never outside-hosted
    other = await _person(app, "owner", "Kim")
    assert (await client.patch(f"{S}/people/{other['user_id']}", headers=H,
                               json={"outside_hosted": True})).status_code == 422
    assert (await client.patch(p, headers=H, json={"role": "owner", "outside_hosted": True})).status_code == 422
    # turning someone into an owner clears it
    assert (await client.patch(p, headers=H, json={"role": "owner"})).status_code == 200
    async with app.state.pool.connection() as conn:
        assert (await _one(conn, "select outside_hosted from users where id = %s", m["user_id"]))["outside_hosted"] \
            is False
        audit_row = await _one(conn, "select detail from audit_log where action = 'person.ventures' "
                                     "and target = %s order by id desc limit 1", str(m["user_id"]))
    assert audit_row["detail"] == {"ventures": 2}
    # invites carry both, and accept applies them (archived ventures dropped)
    r = await client.post(f"{S}/people/invites", headers=H,
                          json={"display_name": "Owner X", "role": "owner", "outside_hosted": True})
    assert r.status_code == 422
    assert (await client.post(f"{S}/people/invites", headers=H, json={"display_name": "Y",
                                                                     "venture_ids": [str(archived)]})).status_code == 422
    r = await client.post(f"{S}/people/invites", headers=H,
                          json={"display_name": "Echo", "venture_ids": [str(world["orbit"])], "outside_hosted": True})
    assert r.status_code == 200, r.text
    async with app.state.pool.connection() as conn:
        await conn.execute("update ventures set archived_at = null where id = %s", (archived,))
        await conn.execute("update invites set venture_ids = venture_ids || %s::uuid where id = %s",
                           (archived, r.json()["id"]))
        await conn.execute("update ventures set archived_at = now() where id = %s", (archived,))

    class Verified:
        credential_id, credential_public_key, sign_count = pysecrets.token_bytes(16), b"pk", 0
    async with app.state.pool.connection() as conn:
        device = await auth._store_device(conn, {}, Verified(), principal=None, label="Echo phone",
                                          bootstrap_token=None, invite_token=r.json()["code"])
        user = (await _one(conn, "select u.id, u.role, u.outside_hosted from devices d join users u on u.id = d.user_id"
                                 " where d.id = %s", device))
        got = await (await conn.execute("select venture_id from user_ventures where user_id = %s",
                                        (user["id"],))).fetchall()
    assert user["role"] == "member" and user["outside_hosted"] is True
    assert [g["venture_id"] for g in got] == [world["orbit"]]

    # a member reads their own ventures and cannot change them
    _as(client, await _person(app, "member", "Staff", [world["kestrel"]]))
    me = (await client.get(f"{S}/people/me/ventures")).json()
    assert me["venture_ids"] == [str(world["kestrel"])] and me["can_edit"] is False
    assert [v["title"] for v in me["ventures"]] == ["KESTREL T"]
    assert (await client.put(f"{S}/people/me/ventures", headers=H, json={"venture_ids": []})).status_code == 403


# --- member push -------------------------------------------------------------------------------------------------

async def test_member_push(app, client, world):
    owner = world["owner"]
    orbit_member = world["member"]
    kai_member = await _person(app, "member", "Kestrel Staff", [world["kestrel"]])
    off = await _person(app, "member", "Off Staff", [world["orbit"]])
    async with app.state.pool.connection() as conn:
        await conn.execute("update users set disabled_at = now() where id = %s", (off["user_id"],))
        task = await _task(conn, owner, WREN, title="Draft follow-up: Sam Carter", excerpt="Mark said yes")
        cmd = {"task_id": task, "task_origin": "orchestrator", "integration_id": WREN[0], "profile_key": WREN[1],
               "task_request_kind": None}
        for _ in range(2):
            await worker._track(conn, cmd, "replied")
        await worker._track(conn, cmd, "failed")
        await board.confirm(conn, auth.Principal(user_id=owner["user_id"], device_id=owner["device_id"],
                                                 role="owner"), task, True, None)

    async def notes(person):
        async with app.state.pool.connection() as conn:
            return await (await conn.execute(
                "select kind, title, body, link, dedupe_key from notifications where user_id = %s order by id",
                (person["user_id"],))).fetchall()
    got = await notes(orbit_member)
    assert [n["dedupe_key"] for n in got] == [f"board:{orbit_member['user_id']}:{task}:{s}"
                                              for s in ("replied", "failed", "done")]
    assert all(n["kind"] == "board_change" and n["title"] == "Wren has an update" and n["body"] == ""
               and n["link"] == {"tab": "agents"} for n in got)
    assert "Mark" not in json.dumps(got, default=str)
    assert await notes(kai_member) == [] and await notes(off) == []
    assert not [n for n in await notes(owner) if n["kind"] == "board_change"]


# --- fix round 1 -------------------------------------------------------------------------------------------------

@respx.mock
async def test_weekly_scorecard_never_reaches_a_member(app, client, world):
    """I-1: the planner's weekly_scorecard reply assesses every venture, so it is off a member's board (items, last
    update) and its conversation is off a member's Sessions; the owner still sees it."""
    owner, m = world["owner"], world["member"]
    async with app.state.pool.connection() as conn:
        weekly_task = await _task(conn, owner, WREN, title="Weekly scorecard, week of 9 Nov",
                                  request_kind="weekly_scorecard", excerpt="KESTREL T had a weak week")
        await conn.execute("update tasks set updated_at = now() + interval '1 minute' where id = %s", (weekly_task,))
        nudge = await _task(conn, owner, WREN, title="Status check", nudge_of=weekly_task,
                            excerpt="KESTREL T still weak")
        native = f"weekly-{uuid.uuid4()}"
        sid = (await _one(conn, """insert into sessions (integration_id, profile_key, native_session_id, source,
                                   title) values ('hermes-test', 'wren', %s, 'api_server', 'Weekly') returning id""",
                          native))["id"]
        await conn.execute("update tasks set session_id = %s where id = %s", (sid, weekly_task))
    _as(client, m)
    text = json.dumps((await client.get(f"{S}/board")).json())
    assert str(weekly_task) not in text and str(nudge) not in text and "KESTREL T" not in text
    respx.get("http://hermes.test/p/wren/api/sessions").respond(json={"data": [
        {"id": native, "source": "api_server", "title": "Weekly", "message_count": 2, "started_at": 1.0,
         "last_active": 2.0, "ended_at": None, "parent_session_id": None}], "has_more": False})
    listed = (await client.get(f"{S}/sessions?integration_id=hermes-test&profile_key=wren")).json()["data"]
    assert native not in {x["native_session_id"] for x in listed}
    assert (await client.get(f"{S}/sessions/{sid}/messages")).status_code == 403
    assert (await _denied(app, m["user_id"]))[-1] == {"target": str(sid), "detail": {"what": "session"}}
    _as(client, owner)
    agent = next(a for a in (await client.get(f"{S}/board")).json()["agents"] if a["name"] == "Wren")
    assert str(weekly_task) in json.dumps(agent)


async def test_member_board_wording_and_owners_only(app, client, world):
    """M-2: a never-sent message reads "not sent", not the worker's note (it can name an internal host); M-3: an
    owner's tap reads "Confirmed done", never "You confirmed done"; M-4: a demoted owner's instructions are off."""
    owner, m = world["owner"], world["member"]
    async with app.state.pool.connection() as conn:
        failed = await _task(conn, owner, WREN, title="Failed one", state="failed")
        await conn.execute("update message_commands set reconciliation = 'transport: http://hermes.internal:8642/x' "
                           "where id = (select message_command_id from tasks where id = %s)", (failed,))
        await conn.execute("update tasks set tracker_state = 'failed' where id = %s", (failed,))
        confirmed = await _task(conn, owner, WREN, title="Confirmed one", done_by="owner", confirmed_at=datetime.now(UTC))
        demoted = await _person(app, "owner", "Former")
        gone = await _task(conn, demoted, WREN, title="Former owner's ask")
        await conn.execute("update users set role = 'member' where id = %s", (demoted["user_id"],))
    _as(client, m)
    a = next(x for x in (await client.get(f"{S}/board")).json()["agents"] if x["name"] == "Wren")
    item = next(i for i in a["working_on"] if i["task_id"] == str(failed))
    assert item["delivered_reason"] == "not sent" and item["stages"]["delivered"]["reason"] == "not sent"
    done = next(d for d in a["done_week"] if d["task_id"] == str(confirmed))
    assert done["line"] == "Confirmed done"
    text = json.dumps(a)
    assert "hermes.internal" not in text and "You confirmed" not in text and str(gone) not in text
    _as(client, owner)
    a = next(x for x in (await client.get(f"{S}/board")).json()["agents"] if x["name"] == "Wren")
    assert next(d for d in a["done_week"] if d["task_id"] == str(confirmed))["line"] == "You confirmed done"


async def test_sessions_audit_target_is_a_known_agent(app, client, world):
    """M-5: the scope.denied target is a registry key, never the caller's own text."""
    m = world["member"]
    _as(client, m)
    r = await client.get(f"{S}/sessions?integration_id=x%3Cscript%3E&profile_key=" + "y" * 300)
    assert r.status_code == 403
    assert (await _denied(app, m["user_id"]))[-1]["target"] == "unknown agent"


async def test_deny_on_its_own_connection(app, world):
    """M-1: inside the caller's transaction, deny still answers 403 with its audit row kept, and the caller's own
    uncommitted write is not committed by it."""
    from fastapi import HTTPException
    m = world["member"]
    marker = f"deny-{uuid.uuid4()}"
    with pytest.raises(HTTPException) as exc:
        async with app.state.pool.connection() as conn, conn.transaction():
            await conn.execute("update users set display_name = %s where id = %s", (marker, m["user_id"]))
            viewer = await scope.viewer_for(conn, auth.Principal(user_id=m["user_id"], device_id=m["device_id"],
                                                                 role="member"))
            await scope.deny(app.state.pool, viewer, what="lead", target="L1")
    assert exc.value.status_code == 403
    assert (await _denied(app, m["user_id"]))[-1] == {"target": "L1", "detail": {"what": "lead"}}
    async with app.state.pool.connection() as conn:
        assert (await _one(conn, "select display_name from users where id = %s", m["user_id"]))["display_name"] \
            == "Ora Staff"


async def test_background_jobs_owners_only(app, world, monkeypatch):
    """Ruling B (parked M2): mail sync and the memory vault run for owners only, so a demoted owner's stop."""
    from types import SimpleNamespace

    from uacc import mail, memvault
    owner = world["owner"]
    demoted = await _person(app, "owner", "Demoted")
    async with app.state.pool.connection() as conn:
        ids = {}
        for who in (owner, demoted):
            ids[who["user_id"]] = (await _one(conn, """insert into mail_accounts (user_id, address, provider,
                                                imap_host, imap_port, smtp_host, smtp_port, username,
                                                password_ciphertext)
                                            values (%s, %s, 'other', 'imap.test', 993, 'smtp.test', 465, %s, %s)
                                            returning id""", who["user_id"], f"{uuid.uuid4().hex[:8]}@x.test",
                                           "u", b"x"))["id"]
        await conn.execute("update users set role = 'member', vault_enabled = true where id = %s",
                           (demoted["user_id"],))
        await conn.execute("update users set vault_enabled = true where id = %s", (owner["user_id"],))
    synced = []

    async def fake_sync(pool, account_id, now):
        synced.append(account_id)

    async def no_purge(pool, now):
        return None
    monkeypatch.setattr(mail, "sync_account", fake_sync)
    monkeypatch.setattr(mail, "purge", no_purge)
    await mail.sync_all(app.state.pool, datetime.now(UTC), settings=SimpleNamespace(email_enabled=True))
    assert ids[owner["user_id"]] in synced and ids[demoted["user_id"]] not in synced
    try:
        async with app.state.pool.connection() as conn:
            assert await memvault.enabled(conn, owner["user_id"]) is True
            assert await memvault.enabled(conn, demoted["user_id"]) is False
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set vault_enabled = false where id = any(%s)",
                               ([owner["user_id"], demoted["user_id"]],))
            await conn.execute("delete from mail_accounts where id = any(%s)", (list(ids.values()),))


# --- fix round 2 -------------------------------------------------------------------------------------------------

async def test_concurrent_refusals_do_not_starve_the_pool(app, client, world, monkeypatch):
    """N-1: a refusal is decided on the route's connection and written after it is released, so 12 refused requests
    at once (more than the pool's 10 connections) all answer 403 with their audit rows, without a pool stall."""
    import asyncio
    import contextlib
    import contextvars
    m = world["member"]
    _as(client, m)
    # the guard: no request ever asks the pool for a second connection while it holds one
    held, nested = contextvars.ContextVar("held", default=0), []
    real = app.state.pool.connection

    @contextlib.asynccontextmanager
    async def tracked(*a, **kw):
        if held.get():
            nested.append(True)
        token = held.set(held.get() + 1)
        try:
            async with real(*a, **kw) as conn:
                yield conn
        finally:
            held.reset(token)
    monkeypatch.setattr(app.state.pool, "connection", tracked)
    paths = [f"{S}/sessions?integration_id=hermes-kestrel&profile_key=default"] * 6 + \
        [f"{S}/documents/{world['docs']['foreign']}"] * 6
    before = len(await _denied(app, m["user_id"]))
    answers = await asyncio.wait_for(asyncio.gather(*(client.get(p) for p in paths)), timeout=15)
    assert [r.status_code for r in answers] == [403] * 12
    assert len(await _denied(app, m["user_id"])) - before == 12
    assert nested == []


async def test_outside_hosted_refusal_target_is_an_id(app, client, world):
    """N-2: the audit target of a refused documents request is a document id only when the path holds one."""
    echo = await _person(app, "member", "Echo", [world["orbit"]], outside=True)
    _as(client, echo)
    assert (await client.get(f"{S}/documents/not-a-uuid%3Cscript%3E")).status_code in (403, 422)
    rows = await _denied(app, echo["user_id"])
    assert rows and rows[-1]["target"] == "invalid id"
    assert (await client.get(f"{S}/documents/{world['docs']['shared']}")).status_code == 403
    assert (await _denied(app, echo["user_id"]))[-1]["target"] == str(world["docs"]["shared"])


async def test_reconcile_purges_a_demoted_owner_and_rebuilds_on_promotion(app, world, tmp_path, monkeypatch):
    """N-3: the hourly reconcile removes a demoted owner's vault (another owner's stays), and after promotion back the
    next reconcile writes it again from the database."""
    from uacc import memvault, vault
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()
    monkeypatch.setattr(memvault, "VAULT_DIR", tmp_path / "vault")
    monkeypatch.setattr(memvault, "GRAPH_DIR", tmp_path / "graph")
    owner = world["owner"]
    kim = await _person(app, "owner", "Kim")

    async def notes(user_id) -> int:
        async with app.state.pool.connection() as conn:
            return (await _one(conn, "select count(*) as n from vault_notes where user_id = %s", user_id))["n"]
    async with app.state.pool.connection() as conn:
        for who in (owner, kim):
            await documents.create(conn, who["user_id"], title=f"Vault note {uuid.uuid4().hex[:6]}", body="text",
                                   source="app", untrusted=False)
        await conn.execute("update users set vault_enabled = true where id = any(%s)",
                           ([owner["user_id"], kim["user_id"]],))
    try:
        await memvault.reconcile_all(app.state.pool)
        assert await notes(owner["user_id"]) > 0 and await notes(kim["user_id"]) > 0
        kim_dir = memvault.user_dir(kim["user_id"])
        assert kim_dir.exists()
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set role = 'member' where id = %s", (kim["user_id"],))
        await memvault.reconcile_all(app.state.pool)
        assert await notes(kim["user_id"]) == 0 and not kim_dir.exists()
        assert await notes(owner["user_id"]) > 0
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set role = 'owner' where id = %s", (kim["user_id"],))
        await memvault.reconcile_all(app.state.pool)
        assert await notes(kim["user_id"]) > 0 and kim_dir.exists()
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set vault_enabled = false where id = any(%s)",
                               ([owner["user_id"], kim["user_id"]],))
        await memvault.reconcile_all(app.state.pool)


@respx.mock
async def test_weekly_session_hidden_from_dispatch(app, client, world):
    """N-4: Remy's weekly conversation is hidden from members from dispatch on: before the run names its session (any
    session of the agent started since the request), and by the command's own link."""
    owner, m = world["owner"], world["member"]
    async with app.state.pool.connection() as conn:
        unlinked = await _task(conn, owner, WREN, title="Weekly scorecard", request_kind="weekly_scorecard")
        new_native, old_native, cmd_native = (f"{k}-{uuid.uuid4()}" for k in ("new", "old", "cmd"))
        cmd_sid = (await _one(conn, """insert into sessions (integration_id, profile_key, native_session_id, source)
                                       values ('hermes-test', 'wren', %s, 'api_server') returning id""",
                              cmd_native))["id"]
        linked = await _task(conn, owner, WREN, title="Weekly scorecard 2", request_kind="weekly_scorecard")
        await conn.execute("update message_commands set session_id = %s where id = "
                           "(select message_command_id from tasks where id = %s)", (cmd_sid, linked))
    now = datetime.now(UTC).timestamp()
    respx.get("http://hermes.test/p/wren/api/sessions").respond(json={"data": [
        {"id": n, "source": "api_server", "title": n[:3], "message_count": 1, "started_at": t, "last_active": t,
         "ended_at": None, "parent_session_id": None}
        for n, t in [(new_native, now + 5), (old_native, now - 7 * 86400), (cmd_native, now - 9 * 86400)]],
        "has_more": False})
    _as(client, m)
    listed = {x["native_session_id"] for x in
              (await client.get(f"{S}/sessions?integration_id=hermes-test&profile_key=wren")).json()["data"]}
    assert old_native in listed and new_native not in listed and cmd_native not in listed
    assert (await client.get(f"{S}/sessions/{cmd_sid}/messages")).status_code == 403
    _as(client, owner)
    listed = {x["native_session_id"] for x in
              (await client.get(f"{S}/sessions?integration_id=hermes-test&profile_key=wren")).json()["data"]}
    assert {new_native, old_native, cmd_native} <= listed
    assert unlinked


async def test_dispatch_links_the_named_session(app, ctx, online, monkeypatch):  # noqa: F811
    """N-4: when the run admission names its new session, the task and command are linked at dispatch."""
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    async with app.state.pool.connection() as conn:
        task = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=ctx.user_id, device_id=ctx.device_id, thread_id=ctx.thread_id,
            integration_id="hermes-test", profile_key="wren", title="Weekly", message=policy.render_request("status"),
            request_kind=None)
        t = await _one(conn, "select message_command_id from tasks where id = %s", task)
        job = await _one(conn, "select * from jobs where kind = 'send_message' and status = 'pending' "
                               "and payload->>'command_id' = %s", str(t["message_command_id"]))
    native = f"admit-{uuid.uuid4()}"
    with respx.mock(assert_all_called=False) as router:
        router.post("http://hermes.test/p/wren/v1/runs").respond(
            202, json={"run_id": f"run-{task.hex[:8]}", "status": "started", "session_id": native})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    async with app.state.pool.connection() as conn:
        row = await _one(conn, """select s.native_session_id as t_native, c.session_id = t.session_id as same
                                  from tasks t join sessions s on s.id = t.session_id
                                  join message_commands c on c.id = t.message_command_id where t.id = %s""", task)
    assert row == {"t_native": native, "same": True}


# --- fix round 3 -------------------------------------------------------------------------------------------------

@respx.mock
async def test_weekly_hiding_is_time_bounded(app, client, world):
    """R2-1: the unlinked branch only counts a weekly request from the last 2 days that was not refused before
    admission, so an old or never-admitted one does not hide Remy's sessions with no start time."""
    owner = world["owner"]
    m = await _person(app, "member", "Kestrel Staff", [world["kestrel"]])  # Kestrel: no other test's weekly request
    async with app.state.pool.connection() as conn:
        old = await _task(conn, owner, KESTREL, title="Weekly old", request_kind="weekly_scorecard")
        await conn.execute("update tasks set created_at = now() - interval '3 days' where id = %s", (old,))
        refused = await _task(conn, owner, KESTREL, title="Weekly refused", request_kind="weekly_scorecard",
                              state="failed")
        await conn.execute("update tasks set tracker_state = 'failed' where id = %s", (refused,))
    native = f"nostart-{uuid.uuid4()}"
    respx.get("http://kestrel.test/api/sessions").respond(json={"data": [
        {"id": native, "source": "api_server", "title": "Remy chat", "message_count": 1, "started_at": None,
         "last_active": None, "ended_at": None, "parent_session_id": None}], "has_more": False})
    _as(client, m)
    listed = {x["native_session_id"] for x in
              (await client.get(f"{S}/sessions?integration_id=hermes-kestrel&profile_key=default")).json()["data"]}
    assert native in listed
    async with app.state.pool.connection() as conn:  # the same session is hidden while a fresh request waits
        fresh = await _task(conn, owner, KESTREL, title="Weekly fresh", request_kind="weekly_scorecard")
    listed = {x["native_session_id"] for x in
              (await client.get(f"{S}/sessions?integration_id=hermes-kestrel&profile_key=default")).json()["data"]}
    assert native not in listed
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from tasks where id = %s", (fresh,))


async def test_sessions_get_a_start_time(app, world):
    """R2-1: a session linked at dispatch starts now; a sync fills a missing start and never overwrites one."""
    from uacc.sessions_sync import upsert_sessions
    native = f"start-{uuid.uuid4()}"
    async with app.state.pool.connection() as conn:
        await conn.execute("""insert into sessions (integration_id, profile_key, native_session_id, source)
                              values ('hermes-test', 'wren', %s, 'api_server')""", (native,))
        await upsert_sessions(conn, "hermes-test", "wren", [{"id": native, "started_at": 1_700_000_000.0}])
        first = (await _one(conn, "select started_at from sessions where native_session_id = %s",
                            native))["started_at"]
        assert first is not None
        await upsert_sessions(conn, "hermes-test", "wren", [{"id": native, "started_at": 1_800_000_000.0}])
        assert (await _one(conn, "select started_at from sessions where native_session_id = %s",
                           native))["started_at"] == first
    cmd = {"integration_id": "hermes-test", "profile_key": "wren", "session_title": "T", "id": None,
           "task_id": None}
    linked = f"linked-{uuid.uuid4()}"
    async with app.state.pool.connection() as conn:  # a command row to link
        cmd["id"] = (await _one(conn, """insert into message_commands (client_command_id, actor_user_id, device_id,
                                         content_digest, integration_id, profile_key, mode, authority, effect)
                                     values (gen_random_uuid(), %s, %s, %s, 'hermes-test', 'wren', 'new_session',
                                             'card', 'internal') returning id""",
                                world["owner"]["user_id"], world["owner"]["device_id"],
                                pysecrets.token_bytes(32)))["id"]
    await worker._link_new_session(app.state.pool, cmd, linked)
    async with app.state.pool.connection() as conn:
        assert (await _one(conn, "select started_at from sessions where native_session_id = %s",
                           linked))["started_at"] is not None


async def test_dispatch_link_failure_never_requeues(app, ctx, online, monkeypatch):  # noqa: F811
    """R2-2: the job is finished before the dispatch link; a failing link is logged, the job stays done and the
    command stays sent."""
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    async with app.state.pool.connection() as conn:
        task = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=ctx.user_id, device_id=ctx.device_id, thread_id=ctx.thread_id,
            integration_id="hermes-test", profile_key="wren", title="Linked", message=policy.render_request("status"))
        t = await _one(conn, "select message_command_id from tasks where id = %s", task)
        job = await _one(conn, "select * from jobs where kind = 'send_message' and status = 'pending' "
                               "and payload->>'command_id' = %s", str(t["message_command_id"]))

    async def broken(*_a, **_kw):
        raise RuntimeError("link failed")
    monkeypatch.setattr(worker, "_link_new_session", broken)
    with respx.mock(assert_all_called=False) as router:
        router.post("http://hermes.test/p/wren/v1/runs").respond(
            202, json={"run_id": f"run-{task.hex[:8]}", "status": "started", "session_id": "s-x"})
        await worker.run_job(app.state.pool, app.state.registry, app.state.hermes, job)
    async with app.state.pool.connection() as conn:
        assert (await _one(conn, "select status from jobs where id = %s", job["id"]))["status"] == "done"
        assert (await _one(conn, "select state from message_commands where id = %s",
                           t["message_command_id"]))["state"] == "sent"


async def test_member_board_hides_titles_from_someone_elses_calendar(app, client, world):
    """Final fix M-5: a member sees worker.MARKED_TITLE for a task written after reading an owner's calendar (the
    spec's member anti-goal); an email-marked title stays (the 3.4 precedent), and the owner sees the title."""
    owner, m = world["owner"], world["member"]
    async with app.state.pool.connection() as conn:
        cal = await _task(conn, owner, WREN, title="Prep for the Acme call Thu 15:00")
        mail = await _task(conn, owner, WREN, title="Reply to the supplier email")
        await conn.execute("update tasks set outside_sources = %s where id = %s",
                           ([agent_tools.calendar_label(owner["user_id"])], cal))
        await conn.execute("update tasks set outside_sources = '{email}' where id = %s", (mail,))
    _as(client, m)
    a = next(x for x in (await client.get(f"{S}/board")).json()["agents"] if x["name"] == "Wren")
    titles = {i["task_id"]: i["title"] for i in a["working_on"] + a["stuck"] + a["done_week"]}
    assert titles[str(cal)] == worker.MARKED_TITLE and titles[str(mail)] == "Reply to the supplier email"
    assert "Acme" not in json.dumps(a)
    _as(client, owner)
    a = next(x for x in (await client.get(f"{S}/board")).json()["agents"] if x["name"] == "Wren")
    assert {i["task_id"]: i["title"] for i in a["working_on"]}[str(cal)] == "Prep for the Acme call Thu 15:00"
