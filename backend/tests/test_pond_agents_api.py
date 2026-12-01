"""Release 3.9 Task 2: Pond agents are main agents of the synthetic integration `pond` (the registry, the board, Chat
tags, the calendar list, the integrations list) and the owner's routes under /api/v2/pond. Turning Read email or
Calendar on needs the passkey, and Calendar sets the owner's grant; members read only their ventures' agents, and
only the safe fields."""
import hashlib
import secrets as pysecrets
import uuid
from datetime import datetime, timedelta

import pytest
import respx

from uacc import agent_tools, chat, claude_code, daily_runs, orchestrator, pond_agents, registry as registry_mod
from uacc.agent_tools import ToolError
from uacc.pond_agents import AgentInvalid
from uacc.registry import POND, Registry, load_config

from .conftest import drop_pond_agents, unlink_ventures
from .test_webhook import ctx, echo  # noqa: F401

API = "/api/v2"
P = f"{API}/pond/agents"
H = {"x-uacc-request": "1"}
NEW = {"name": "Chaser", "description": "Chases leads after a call", "instructions": "Chase leads after three days."}


@pytest.fixture(autouse=True)
async def _clean(app):
    await drop_pond_agents(app)
    yield
    await drop_pond_agents(app)


async def _unverify(app, person) -> None:
    """The session is outside the passkey window."""
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = now() - interval '1 minute' "
                           "where token_hash = %s", (hashlib.sha256(person["token"].encode()).digest(),))


async def _verify(app, person) -> None:
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = now() + interval '10 minutes' "
                           "where token_hash = %s", (hashlib.sha256(person["token"].encode()).digest(),))


async def _grant(app, user_id, agent_id) -> str | None:
    async with app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "select access from calendar_agent_access where user_id = %s and integration_id = 'pond' "
            "and profile_key = %s", (user_id, str(agent_id)))).fetchone()
    return row["access"] if row else None


async def _create(client, **over) -> dict:
    r = await client.post(P, headers=H, json={**NEW, **over})
    assert r.status_code == 201, r.text
    return r.json()["agent"]


async def test_new_agent_is_a_main_agent_everywhere(app, client, signed_in, stepped_up):
    a = await _create(client)
    reg = app.state.registry
    assert reg.main_agents()["chaser"] == (POND, a["id"])
    assert reg.is_main(POND, a["id"]) and reg.pond_status(a["id"]) == "active"
    assert reg.display_name(POND, a["id"]) == "Chaser"
    assert a["tools"] == ["read_pond", "sandbox", "save"] and a["calendar"] is False and a["version"] == 1
    board = (await client.get(f"{API}/board")).json()
    card = next(c for c in board["agents"] if c["profile_key"] == a["id"])
    assert card["pond"] == {"agent_id": a["id"], "status": "active"} and card["integration_id"] == POND
    assert card["can_send"]["ok"] is True
    assert all(c["pond"] is None for c in board["agents"] if c["integration_id"] != POND)
    assert chat.agent_tags("@chaser hi", reg).agents == [(POND, a["id"])]
    # Settings → Calendar does not list a Pond agent: its switch is the Calendar group on its Tools tab
    cal = (await client.get(f"{API}/calendar/agents")).json()["agents"]
    assert all(c["integration_id"] != POND for c in cal)
    # an archived agent keeps its profiles row (tasks reference it) but leaves the integrations list
    gone = await _create(client, name="Gone")
    assert (await client.post(f"{P}/{gone['id']}/status", headers=H, json={"status": "archived"})).status_code == 200
    ints = (await client.get(f"{API}/integrations")).json()["data"]
    pond = next(i for i in ints if i["id"] == POND)
    assert [p["display_name"] for p in pond["profiles"]] == ["Chaser"]
    assert (pond["host"], pond["operator"], pond["base_url"], pond["connector_version"]) == (
        "pond", "pond", "internal://pond", "pond-1")
    assert (pond["connectivity"], pond["contract_state"], pond["send_verified"]) == ("online", "ok", True)
    async with app.state.pool.connection() as conn:
        rows = await (await conn.execute("select profile_key, connectivity from profiles "
                                         "where integration_id = 'pond'")).fetchall()
    assert {(r["profile_key"], r["connectivity"]) for r in rows} >= {(a["id"], "online"), (gone["id"], "online")}
    listed = (await client.get(P)).json()
    assert listed["limit"] == {"used": 1, "max": 20}
    assert [x["name"] for x in listed["agents"]] == ["Chaser", "Gone"]  # an owner sees archived ones too


async def test_pond_not_in_known_names_and_company_never_matches(app, client, signed_in, chaser, ctx):
    assert "Pond" not in app.state.registry.known_names()
    assert "Chaser" in app.state.registry.known_names()
    with pytest.raises(ToolError):
        agent_tools._agent(ctx, "pond")
    assert agent_tools._agent(ctx, "Chaser") == (POND, str(chaser["id"]), "Chaser")
    with pytest.raises(ToolError) as e:
        await agent_tools.recent_sessions(ctx, {"agent": "Chaser"})
    assert "a Pond agent" in str(e.value)


async def test_paused_agent_gate_closed_and_archived_hidden(app, client, signed_in, chaser):
    aid = str(chaser["id"])
    r = await client.post(f"{P}/{aid}/status", headers=H, json={"status": "paused"})
    assert r.status_code == 200 and r.json()["agent"]["status"] == "paused"
    reg = app.state.registry
    assert reg.pond_status(aid) == "paused" and reg.main_agents()["chaser"] == (POND, aid)
    async with app.state.pool.connection() as conn:
        state = await agent_tools.send_state(conn, reg, POND, aid)
    assert state["gate_open"] is False and state["code"] == "not_enabled" and state["reason"] == "Chaser is paused"
    assert state["checks"][0] == {"key": "enabled", "ok": False, "text": "Chaser is paused"}
    assert agent_tools.gate_error(state, "Chaser") == "Chaser is paused; nothing was sent"
    card = next(c for c in (await client.get(f"{API}/board")).json()["agents"] if c["profile_key"] == aid)
    assert card["pond"]["status"] == "paused" and card["can_send"]["gate_open"] is False
    async with app.state.pool.connection() as conn:
        audit = await (await conn.execute(
            "select detail from audit_log where action = 'pond.agent_status' and target = %s order by id desc "
            "limit 1", (aid,))).fetchone()
    assert audit["detail"]["via"] == "screen" and audit["detail"]["status"] == "paused"
    assert (await client.post(f"{P}/{aid}/status", headers=H, json={"status": "archived"})).status_code == 200
    assert "chaser" not in reg.main_agents() and not reg.is_main(POND, aid) and reg.pond_status(aid) is None
    assert all(c["profile_key"] != aid for c in (await client.get(f"{API}/board")).json()["agents"])
    back = await client.post(f"{P}/{aid}/status", headers=H, json={"status": "active"})
    assert back.status_code == 200 and reg.main_agents()["chaser"] == (POND, aid)


async def test_widening_groups_need_passkey_and_set_grant(app, client, signed_in):
    uid = signed_in["user_id"]
    a = await _create(client)
    await _unverify(app, signed_in)
    wide = {"base_version": 1, "tools": [*a["tools"], "read_email"]}
    r = await client.put(f"{P}/{a['id']}", headers=H, json=wide)
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    narrow = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 1, "tools": ["save"]})
    assert narrow.status_code == 200 and narrow.json()["saved"]["version"] == 2  # narrowing needs no passkey
    # R8: Create that turns Calendar on needs it too
    r = await client.post(P, headers=H, json={**NEW, "name": "Booker", "tools": ["calendar"]})
    assert r.status_code == 401
    await _verify(app, signed_in)
    r = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 2, "tools": ["save", "read_email"]})
    assert r.status_code == 200, r.text
    assert await _grant(app, uid, a["id"]) is None  # read_email has no grant
    on = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 3, "tools": ["save", "calendar"]})
    assert on.status_code == 200 and on.json()["agent"]["calendar"] is True
    assert await _grant(app, uid, a["id"]) == "read"
    off = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 4, "tools": ["save"]})
    assert off.status_code == 200 and off.json()["agent"]["calendar"] is False
    assert await _grant(app, uid, a["id"]) == "off"
    booker = await _create(client, name="Booker", tools=["calendar"])
    assert booker["calendar"] is True and await _grant(app, uid, booker["id"]) == "read"
    # R7: Restore (and Undo) that turn Calendar back on need the passkey and set the grant
    await _unverify(app, signed_in)
    r = await client.post(f"{P}/{a['id']}/restore", headers=H, json={"version": 4})
    assert r.status_code == 401
    await _verify(app, signed_in)
    r = await client.post(f"{P}/{a['id']}/restore", headers=H, json={"version": 4})
    assert r.status_code == 200 and r.json()["agent"]["tools"] == ["calendar", "save"]
    assert await _grant(app, uid, a["id"]) == "read"
    off = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 6, "tools": ["save"]})
    assert off.status_code == 200 and await _grant(app, uid, a["id"]) == "off"
    await _unverify(app, signed_in)
    r = await client.post(f"{P}/{a['id']}/undo", headers=H, json={"version": 7})
    assert r.status_code == 401
    await _verify(app, signed_in)
    r = await client.post(f"{P}/{a['id']}/undo", headers=H, json={"version": 7})
    assert r.status_code == 200 and r.json()["agent"]["version"] == 8
    assert await _grant(app, uid, a["id"]) == "read"
    # the calendar route refuses a Pond agent either way (final review): the grant follows its Calendar group only
    for access in ("off", "read"):
        r = await client.put(f"{API}/calendar/agents/pond/{booker['id']}", headers=H, json={"access": access})
        assert r.status_code == 409 and r.json()["detail"] == "Booker's calendar switch is the Calendar group on its " \
            "Tools tab."
    assert await _grant(app, uid, booker["id"]) == "read"
    r = await client.put(f"{API}/calendar/agents/pond/{a['id']}", headers=H, json={"access": "read"})
    assert r.status_code == 409


async def test_save_shows_version_and_undo(app, client, signed_in):
    a = await _create(client)
    r = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 1, "description": "Version two"})
    assert r.status_code == 200, r.text
    body = r.json()
    saved_at = datetime.fromisoformat(body["agent"]["changed_at"])
    until = datetime.fromisoformat(body["saved"]["undo_until"])
    assert body["saved"]["version"] == 2 and until - saved_at == timedelta(seconds=15)
    assert body["agent"]["change_note"] == "What it does" and body["agent"]["instructions"] == NEW["instructions"]
    same = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 2, "description": "Version two"})
    assert same.json()["saved"] == {"version": 2, "undo_until": None}  # nothing changed
    stale = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 1, "description": "Three"})
    assert stale.status_code == 409 and "Reload" in stale.json()["detail"]
    bad = await client.put(f"{P}/{a['id']}", headers=H, json={"base_version": 2, "name": "Wren"})
    assert bad.status_code == 422 and bad.json()["detail"] == "The name Wren is taken. Pick another."
    key = await client.put(f"{P}/{a['id']}", headers=H,
                           json={"base_version": 2, "instructions": "Use ANTHROPIC_API_KEY=sk-ant-abc123456789"})
    assert key.status_code == 422 and key.json()["detail"] == pond_agents.KEY_REFUSED
    u = await client.post(f"{P}/{a['id']}/undo", headers=H, json={"version": 2})
    assert u.status_code == 200 and u.json()["agent"]["description"] == NEW["description"]
    assert u.json()["agent"]["version"] == 3
    late = await client.post(f"{P}/{a['id']}/undo", headers=H, json={"version": 2})
    assert late.status_code == 409 and late.json()["detail"] == "Too late to undo; restore an older version instead."
    vs = (await client.get(f"{P}/{a['id']}/versions")).json()["versions"]
    assert [v["version"] for v in vs] == [3, 2, 1] and vs[0]["change_note"] == "Undid version 2"
    missing = uuid.uuid4()
    assert (await client.put(f"{P}/{missing}", headers=H, json={"base_version": 1})).status_code == 404
    assert (await client.get(f"{P}/{missing}/versions")).status_code == 404
    taken = await client.post(P, headers=H, json=NEW)
    assert taken.status_code == 422  # a live Pond agent's name


@pytest.fixture
async def venture_with_chaser(app, member_signed_in, chaser):
    async with app.state.pool.connection() as conn:
        venture = (await (await conn.execute(
            "insert into ventures (slug, title, position, agent_keys) values (%s, 'Chase', 98, %s) returning id",
            (f"chase-{pysecrets.token_hex(4)}", [f"pond:{chaser['id']}"]))).fetchone())["id"]
        await conn.execute("insert into user_ventures (user_id, venture_id) values (%s, %s)",
                           (member_signed_in["user_id"], venture))
    yield venture
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from user_ventures where venture_id = %s", (venture,))
        await unlink_ventures(conn, [r["id"] for r in await (await conn.execute(
            "select id from ventures where id <> %s", (venture,))).fetchall()])
        await conn.execute("delete from ventures where id = %s", (venture,))


async def test_member_sees_only_safe_fields_in_ventures(app, client, signed_in, member_signed_in,
                                                        venture_with_chaser, chaser):
    other_fields = pond_agents.check_fields({**NEW, "name": "Hidden"}, taken_names=set())
    async with app.state.pool.connection() as conn:
        hidden = await pond_agents.create(conn, signed_in["user_id"], other_fields, via="screen")
    await pond_agents.refresh(app.state.pool)
    listed = (await client.get(P)).json()
    assert [a["name"] for a in listed["agents"]] == ["Chaser"]
    (one,) = listed["agents"]
    assert set(one) == {"id", "name", "description", "status", "model", "skills", "version"}
    assert one["skills"] == []
    got = await client.get(f"{P}/{chaser['id']}")
    assert got.status_code == 200 and "instructions" not in got.json()["agent"] and "tools" not in got.json()["agent"]
    assert "files_marked" not in got.json()["agent"]  # Release 3.10 Task 12: owners only
    r = await client.get(f"{P}/{hidden['id']}")
    assert r.status_code == 404
    async with app.state.pool.connection() as conn:
        denied = await (await conn.execute(
            "select detail from audit_log where action = 'scope.denied' and target = %s", (str(hidden["id"]),)
        )).fetchall()
    assert [d["detail"] for d in denied] == [{"what": "pond_agent"}]
    assert (await client.post(P, headers=H, json={**NEW, "name": "Sneaky"})).status_code == 403
    assert (await client.put(f"{P}/{chaser['id']}", headers=H, json={"base_version": 1})).status_code == 403
    assert (await client.get(f"{P}/{chaser['id']}/versions")).status_code == 403
    board = (await client.get(f"{API}/board")).json()
    assert [c["name"] for c in board["agents"] if c["integration_id"] == POND] == ["Chaser"]


async def test_owner_sees_the_files_mark(app, client, signed_in, chaser):
    """Release 3.10 Task 12: the agent page says its files wait for the tap while outside text is in its files
    (pond_workspace_marks); a flag only, never the labels; a wipe clears it."""
    from uacc import sandbox as sbx
    got = (await client.get(f"{P}/{chaser['id']}")).json()["agent"]
    assert got["files_marked"] is False
    await sbx.mark_workspace(app.state.pool, chaser["id"], ["email"])
    got = (await client.get(f"{P}/{chaser['id']}")).json()["agent"]
    assert got["files_marked"] is True and "email" not in str(got.get("files_marked"))
    async with app.state.pool.connection() as conn:
        await sbx.clear_workspace_marks(conn, chaser["id"])
    assert (await client.get(f"{P}/{chaser['id']}")).json()["agent"]["files_marked"] is False


class _NoHermes:
    async def list_sessions(self, *a, **kw):
        return {"data": []}


async def test_probe_and_evidence_skip_pond(app, signed_in, chaser):
    with respx.mock(assert_all_called=False) as router:  # no route: any HTTP call would fail
        out = await registry_mod.probe(app.state.pool, app.state.registry, app.state.hermes, POND)
        assert router.calls.call_count == 0
    assert out == {"integration_id": POND, "connectivity": "online", "pond": True}
    ev = await orchestrator.build_evidence(app.state.pool, app.state.registry, _NoHermes(), signed_in["user_id"])
    assert not any(i.startswith("I:pond") or i.startswith("P:pond") for i in ev.links)


async def test_pond_agents_not_in_plans_or_playbooks(app, signed_in, chaser, ctx):
    assert ctx.registry.main_agents()["chaser"] == (POND, str(chaser["id"]))
    assert all(a["integration_id"] != POND for a in daily_runs.plan_agents(ctx.registry))
    with pytest.raises(ToolError) as e:
        await agent_tools.propose_playbook(ctx, {"agent": "Chaser", "text": "1. Chase the leads"})
    assert str(e.value) == "Pond agents have no playbook: change how it works on its page."


async def test_refresh_survives_restart(app, signed_in, chaser, monkeypatch):
    settings = app.state.settings
    fresh = Registry(load_config(settings.integrations_file, tailnet_suffix=settings.tailnet_suffix))
    assert "chaser" not in fresh.main_agents()
    monkeypatch.setattr(pond_agents, "REGISTRY", fresh)
    await pond_agents.refresh(app.state.pool)
    assert fresh.main_agents()["chaser"] == (POND, str(chaser["id"]))
    assert fresh.keyed(POND) and fresh.dispatch_mode(POND, None) == "pond"
    assert fresh.dispatch_mode("hermes-test", None) == "new_session"
    assert fresh.dispatch_mode("hermes-test", "s1") == "session" and not fresh.keyed("hermes-test")


# --- the store's re-checks (Task 1 review ruling) ------------------------------------------------------------------

def _echo_registry(app) -> Registry:
    """The app's registry plus a configured main agent called Echo."""
    echo = {"id": "hermes-echo", "runtime_kind": "hermes", "display_name": "EchoCo", "host": "t", "operator": "t",
            "base_url": "http://echo.test", "pinned_version": "0.21.5", "use_profile_prefix": True,
            "main_profile": "echo", "profiles": [{"key": "echo", "display_name": "Echo"}]}
    return Registry([*(app.state.registry.integration(i) for i in app.state.registry.integration_ids()), echo])


async def test_restore_undo_and_unarchive_check_the_fields_again(app, signed_in, monkeypatch):
    uid = signed_in["user_id"]
    reg = _echo_registry(app)
    async with app.state.pool.connection() as conn:
        a = await pond_agents.create(conn, uid, pond_agents.check_fields({**NEW, "name": "Echo"}, taken_names=set()),
                                     via="screen")
        b = await pond_agents.save_version(
            conn, a["id"], uid, pond_agents.check_fields({**NEW, "name": "Echo-two"}, taken_names=set()),
            base_version=1, via="screen")
        with pytest.raises(AgentInvalid) as e:  # a configured main agent is called Echo now
            await pond_agents.restore(conn, a["id"], uid, 1, registry=reg)
        assert str(e.value) == "The name Echo is taken. Pick another."
        with pytest.raises(AgentInvalid):
            await pond_agents.undo(conn, a["id"], uid, 2, b["changed_at"] + timedelta(seconds=1), registry=reg)
        assert (await pond_agents.current(conn, a["id"]))["version"] == 2  # nothing written
        await pond_agents.set_status(conn, a["id"], uid, "archived", via="card")
        monkeypatch.setattr(claude_code, "MODELS", list(m for m in claude_code.MODELS
                                                         if m != pond_agents.DEFAULT_MODEL))
        with pytest.raises(AgentInvalid):  # its model left the list while it was archived
            await pond_agents.set_status(conn, a["id"], uid, "active")
        assert (await pond_agents.current(conn, a["id"]))["status"] == "archived"
        row = await (await conn.execute(
            "select detail from audit_log where action = 'pond.agent_status' and target = %s order by id desc limit 1",
            (str(a["id"]),))).fetchone()
        assert row["detail"]["via"] == "card"
