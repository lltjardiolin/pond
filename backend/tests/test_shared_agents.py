"""Release 3.7 Task 2 (spec Part 1, calls 3, 5, 6): an agent can work for several ventures. Each new task carries the
venture it is for (null = Shared): an agent in one venture gets that venture as before; a card carries its venture and
approval re-checks it; a status check takes its parent's; a Chat tag takes the conversation's venture when the agent is
in it. Old tasks never move: the migration and a second venture stamp an agent's untagged tasks with its first one."""
import json
import re
import uuid

import pytest

from uacc import agent_tools, daily_runs, vault, ventures, weekly
from uacc.auth import Principal
from uacc.config import ROOT
from uacc.orchestrator import Evidence
from uacc.timeutil import local_date

from .conftest import unlink_ventures

H = {"x-uacc-request": "1"}
WREN = "hermes-test:wren"
DEFAULT = "hermes-test:default"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture(autouse=True)
async def own_ventures(app, monkeypatch):
    """The seed ventures are archived for each test (Wren maps to none of them) and put back after it."""
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    mains = ventures.main_agent_keys  # Default stands in for a second main agent in a venture
    monkeypatch.setattr(ventures, "main_agent_keys", lambda registry: {**mains(registry), DEFAULT: "Default"})
    async with app.state.pool.connection() as conn:
        before = await (await conn.execute("select id, archived_at from ventures")).fetchall()
        await conn.execute("update ventures set archived_at = now() where archived_at is null")
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', "
                           "send_verified = true where id = 'hermes-test'")
        await conn.execute("update profiles set connectivity = 'online' where integration_id = 'hermes-test'")
    yield
    async with app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
        await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared')")
        await conn.execute("update tasks set execution_state = 'failed' where execution_state in ('queued', 'running')")
        await conn.execute("delete from weekly_plans where venture_id <> all(%s)", ([r["id"] for r in before],))
        await unlink_ventures(conn, [r["id"] for r in before])
        await conn.execute("delete from ventures where not (id = any(%s))", ([r["id"] for r in before],))
        for r in before:
            await conn.execute("update ventures set archived_at = %s where id = %s", (r["archived_at"], r["id"]))


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else []


def _principal(signed_in) -> Principal:
    return Principal(user_id=signed_in["user_id"], device_id=signed_in["device_id"], role="owner")


async def _venture(client, title, agents=(), addresses=()):
    r = await client.post("/api/v2/ventures", headers=H,
                          json={"title": title, "agent_keys": list(agents), "mail_addresses": list(addresses)})
    assert r.status_code == 200, r.text
    return r.json()["venture"]


async def _set_agents(client, v, agents):
    r = await client.patch(f"/api/v2/ventures/{v['id']}", headers=H, json={"agent_keys": list(agents)})
    assert r.status_code == 200, r.text
    return r.json()["venture"]


async def _plain_task(app, uid, profile="wren", venture_id=None):
    (row,) = await _rows(app, """insert into tasks (owner_user_id, integration_id, profile_key, goal, acceptance,
                                     execution_state, verification_status, venture_id)
                                 values (%s, 'hermes-test', %s, 'old work', '[]', 'failed', 'pending_evidence', %s)
                                 returning id""", uid, profile, venture_id)
    return row["id"]


async def _task_venture(app, task_id):
    (row,) = await _rows(app, "select venture_id from tasks where id = %s", task_id)
    return str(row["venture_id"]) if row["venture_id"] else None


async def _ctx(app, signed_in, **kw):
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Shared test') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'shared test', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(), tainted_by=[],
        steps=[], cards=[], instructions=[], batch_id=uuid.uuid4(), **kw)


async def _send(app, signed_in, profile="wren", **kw):
    async with app.state.pool.connection() as conn:
        return await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=signed_in["user_id"], device_id=signed_in["device_id"],
            thread_id=None, integration_id="hermes-test", profile_key=profile, title="Status",
            message="What is the status?", **kw)


async def _conversation(app, uid, venture_id=None):
    (row,) = await _rows(app, "insert into chat_conversations (user_id, venture_id) values (%s, %s) returning id",
                         uid, venture_id)
    return row["id"]


# --- ventures ------------------------------------------------------------------------------------------------------

async def test_two_ventures_take_the_same_agent_but_not_the_same_address(app, client, signed_in):
    a = await _venture(client, "Alpha Ops", [WREN], ["ops@alpha.example"])
    b = await _venture(client, "Bravo Ops", [WREN])
    async with app.state.pool.connection() as conn:
        assert [v["id"] for v in await ventures.ventures_for_agent(conn, WREN)] == [a["id"], b["id"]]
        assert await ventures.for_agent(conn, WREN) is None  # shared: no single venture
        assert (await ventures.for_agent(conn, DEFAULT)) is None
    r = await client.patch(f"/api/v2/ventures/{b['id']}", headers=H, json={"mail_addresses": ["ops@alpha.example"]})
    assert r.status_code == 422 and r.json()["detail"] == "ops@alpha.example is already mapped to Alpha Ops"
    await _set_agents(client, b, [])
    async with app.state.pool.connection() as conn:
        assert (await ventures.for_agent(conn, WREN))["id"] == a["id"]


def _backfill_sql() -> str:
    sql = (ROOT / "backend" / "uacc" / "migrations" / "049_release_3_7_venture_tasks.sql").read_text()
    (stmt,) = re.findall(r"^update tasks t set venture_id.*?;", sql, re.S | re.M)
    return stmt


async def test_migration_backfills_only_agents_in_exactly_one_venture(app, client, signed_in):
    uid = signed_in["user_id"]
    a = await _venture(client, "Charlie Ops", [WREN, DEFAULT])
    await _venture(client, "Delta Ops", [DEFAULT])
    old_wren, old_default = await _plain_task(app, uid), await _plain_task(app, uid, "default")
    await _rows(app, "update tasks set venture_id = null where id = any(%s)", [old_wren, old_default])
    async with app.state.pool.connection() as conn:
        await conn.execute(_backfill_sql())
    assert await _task_venture(app, old_wren) == a["id"]  # one venture: given it
    assert await _task_venture(app, old_default) is None  # two ventures: stays Shared


async def test_a_second_venture_stamps_the_first_on_untagged_tasks(app, client, signed_in):
    """Call 6: when an agent in one venture is added to a second, its tasks without a venture get the first one at that
    moment; a task that already has a venture keeps it, and later additions do not move anything."""
    uid = signed_in["user_id"]
    a = await _venture(client, "Echo Ops", [WREN])
    other = await _venture(client, "Golf Ops")
    untagged, tagged = await _plain_task(app, uid), await _plain_task(app, uid, venture_id=other["id"])
    default_untagged = await _plain_task(app, uid, "default")
    await _venture(client, "Foxtrot Ops", [WREN, DEFAULT])  # Default was in no venture: nothing to stamp
    assert await _task_venture(app, untagged) == a["id"]
    assert await _task_venture(app, tagged) == other["id"]
    assert await _task_venture(app, default_untagged) is None
    later = await _plain_task(app, uid)  # a shared agent's new untagged work stays Shared
    await _set_agents(client, other, [WREN])  # a third venture: already in two, nothing moves
    assert await _task_venture(app, later) is None


async def test_restore_stamps_like_save(app, client, signed_in):
    uid = signed_in["user_id"]
    a = await _venture(client, "Hotel Ops", [WREN])
    b = await _venture(client, "India Ops", [WREN])
    assert (await client.post(f"/api/v2/ventures/{b['id']}/archive", headers=H)).status_code == 200
    untagged = await _plain_task(app, uid)  # made while Wren was in Hotel only
    await _rows(app, "update tasks set venture_id = null where id = %s", untagged)
    r = await client.post(f"/api/v2/ventures/{b['id']}/restore", headers=H)
    assert r.status_code == 200, r.text
    assert await _task_venture(app, untagged) == a["id"]


# --- stamping every new task ---------------------------------------------------------------------------------------

async def test_instruction_takes_the_single_venture_else_shared(app, client, signed_in):
    a = await _venture(client, "Juliet Ops", [WREN])
    t1 = await _send(app, signed_in)
    assert await _task_venture(app, t1) == a["id"]
    await _venture(client, "Kilo Ops", [WREN])
    t2 = await _send(app, signed_in)
    assert await _task_venture(app, t2) is None
    # a status check takes its parent's venture, whatever the agent's ventures are now
    nudge = await _send(app, signed_in, nudge_of=t1, nudge_count=1)
    assert await _task_venture(app, nudge) == a["id"]
    t3 = await _send(app, signed_in, profile="default")  # in no venture
    assert await _task_venture(app, t3) is None


async def test_chat_fixed_request_takes_the_conversation_venture_when_the_agent_is_in_it(app, client, signed_in):
    uid = signed_in["user_id"]
    a = await _venture(client, "Lima Ops", [WREN])
    b = await _venture(client, "Mike Ops", [WREN])
    c = await _venture(client, "November Ops", [DEFAULT])
    conv_b = await _conversation(app, uid, b["id"])
    assert await _task_venture(app, await _send(app, signed_in, chat_conversation_id=conv_b)) == b["id"]
    conv_c = await _conversation(app, uid, c["id"])  # Wren is not in it: Wren is shared, so Shared
    assert await _task_venture(app, await _send(app, signed_in, chat_conversation_id=conv_c)) is None
    await _set_agents(client, b, [])  # Wren now in Lima only: the single venture
    assert await _task_venture(app, await _send(app, signed_in, chat_conversation_id=conv_c)) == a["id"]
    assert await _task_venture(app, await _send(app, signed_in, chat_conversation_id=conv_b)) == a["id"]


async def test_card_carries_a_venture_and_message_agent_takes_one_by_title(app, client, signed_in):
    a = await _venture(client, "Oscar Ops", [WREN])
    ctx = await _ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Wren", "title": "Prep", "message": "Prepare "
                                                             "the weekly backup report for the team."})
    assert out.get("card"), out
    (p,) = await _rows(app, "select venture_id from proposals where id = %s", out["card_id"])
    assert str(p["venture_id"]) == a["id"]  # one venture: its venture

    b = await _venture(client, "Papa Ops", [WREN])
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Wren", "title": "Prep", "message": "Prepare "
                                                             "the weekly backup report for the team."})
    (p,) = await _rows(app, "select venture_id from proposals where id = %s", out["card_id"])
    assert p["venture_id"] is None  # shared, none named: Shared
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Wren", "title": "Prep", "venture": "papa "
                                      "ops", "message": "Prepare the weekly backup report for the team."})
    (p,) = await _rows(app, "select venture_id from proposals where id = %s", out["card_id"])
    assert str(p["venture_id"]) == b["id"]
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Wren", "title": "Prep", "venture": "Quebec",
                                      "message": "Prepare the weekly backup report for the team."})
    assert out["error"] == "Wren is not in a venture named 'Quebec'; Wren's ventures: Oscar Ops, Papa Ops"

    c = await _venture(client, "Romeo Ops", [DEFAULT])
    async with app.state.pool.connection() as conn, conn.transaction():
        with pytest.raises(agent_tools.ToolError) as exc:
            await agent_tools.make_agent_card(conn, ctx, "hermes-test", "wren", "Wren", "Prep", "Prepare the list.",
                                              venture_id=uuid.UUID(c["id"]))
    assert str(exc.value) == "Wren is not in Romeo Ops; Wren's ventures: Oscar Ops, Papa Ops"


async def _card_for(app, signed_in, **kw):
    ctx = await _ctx(app, signed_in)
    async with app.state.pool.connection() as conn, conn.transaction():
        out = await agent_tools.make_agent_card(conn, ctx, "hermes-test", "wren", "Wren", "Prep",
                                                "Prepare the weekly backup report for the team.", **kw)
    assert out.get("card"), out
    (p,) = await _rows(app, "select * from proposals where id = %s", out["card_id"])
    return p


async def _approve(client, p):
    return await client.post(f"/api/v2/proposals/{p['id']}/approve", headers=H,
                             json={"nonce": vault.decrypt(p["nonce_ciphertext"])})


async def test_approval_stamps_the_card_venture_and_refuses_one_the_agent_left(app, client, signed_in):
    """Review Focus 2: an agent removed from the card's venture between card and approval: the approval refuses with a
    clear message, the card stays open, and no task carries a venture the agent is no longer in."""
    a = await _venture(client, "Sierra Ops", [WREN])
    b = await _venture(client, "Tango Ops", [WREN])
    p = await _card_for(app, signed_in, venture_id=uuid.UUID(b["id"]))
    r = await _approve(client, p)
    assert r.status_code == 200, r.text
    assert await _task_venture(app, r.json()["task_id"]) == b["id"]

    p = await _card_for(app, signed_in, venture_id=uuid.UUID(b["id"]))
    await _set_agents(client, b, [])
    r = await _approve(client, p)
    assert r.status_code == 409
    assert r.json()["detail"] == ("Wren is no longer in Tango Ops, the venture this card is for (Wren's ventures: "
                                  "Sierra Ops); nothing was sent")
    (row,) = await _rows(app, "select status, task_id from proposals where id = %s", p["id"])
    assert (row["status"], row["task_id"]) == ("proposed", None)

    # a card with no venture: an agent now in exactly one venture gets it (rule 1), a shared agent's stays Shared
    p = await _card_for(app, signed_in)
    assert p["venture_id"] is None or str(p["venture_id"]) == a["id"]
    await _rows(app, "update proposals set venture_id = null where id = %s", p["id"])
    r = await _approve(client, p)
    assert r.status_code == 200, r.text
    assert await _task_venture(app, r.json()["task_id"]) == a["id"]
    await _set_agents(client, b, [WREN])
    p = await _card_for(app, signed_in)
    assert p["venture_id"] is None
    r = await _approve(client, p)
    assert r.status_code == 200, r.text
    assert await _task_venture(app, r.json()["task_id"]) is None


async def test_track_as_task_from_sessions_takes_the_single_venture(app, client, signed_in):
    from .test_send import _session
    a = await _venture(client, "Uniform Ops", [WREN])
    sid = await _session(client)
    r = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H,
                          json={"client_command_id": str(uuid.uuid4()), "text": "summarise today",
                                "track_as_task": True})
    assert r.status_code == 202, r.text
    assert await _task_venture(app, r.json()["task_id"]) == a["id"]


async def test_plan_task_takes_the_single_venture(app, client, signed_in):
    a = await _venture(client, "Victor Ops", [WREN])
    p = await _card_for(app, signed_in)
    a_entry = {"integration_id": "hermes-test", "profile_key": "wren", "agent": "Wren", "agent_key": WREN}
    items = [{"n": 1, "text": "Check the backups", "status": "open"}]
    async with app.state.pool.connection() as conn:
        task_id = await daily_runs._send_plan(conn, _principal(signed_in), dict(p), a_entry,
                                              {"runtime_kind": "hermes"}, items, local_date(), "Plan text")
    assert await _task_venture(app, task_id) == a["id"]
    await _venture(client, "Whiskey Ops", [WREN])
    async with app.state.pool.connection() as conn:
        task_id = await daily_runs._send_plan(conn, _principal(signed_in), dict(p), a_entry,
                                              {"runtime_kind": "hermes"}, items, local_date(), "Plan text")
    assert await _task_venture(app, task_id) is None  # Task 5 makes one plan task per venture


# --- readers -------------------------------------------------------------------------------------------------------

async def _active_plan(app, uid, venture_id, texts):
    week = weekly.week_start(local_date())
    await _rows(app, """insert into weekly_plans (user_id, venture_id, week_start, version, items, source, status)
                        values (%s, %s, %s, 1, %s, 'owner', 'active')""",
                uid, venture_id, week, json.dumps(
                    [{"n": n, "text": t} for n, t in enumerate(texts, 1)]))
    return week


async def test_read_weekly_plan_single_and_shared_shapes(app, client, signed_in):
    uid = signed_in["user_id"]
    a = await _venture(client, "Xray Ops", [WREN])
    week = await _active_plan(app, uid, a["id"], ["Ship the portal"])
    ctx = await _ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "read_weekly_plan", {"agent": "Wren"}, max_chars=None)
    assert out == {"agent": "Wren", "venture": "Xray Ops", "week_start": week.isoformat(),
                   "plan": {"version": 1, "items": [{"n": 1, "text": "Ship the portal"}]}}
    b = await _venture(client, "Yankee Ops", [WREN])
    out = await agent_tools.call_tool(ctx, "read_weekly_plan", {"agent": "Wren"}, max_chars=None)
    assert out == {"agent": "Wren", "plans": [
        {"venture": "Xray Ops", "week_start": week.isoformat(),
         "plan": {"version": 1, "items": [{"n": 1, "text": "Ship the portal"}]}},
        {"venture": "Yankee Ops", "week_start": week.isoformat(), "plan": None}]}
    assert agent_tools._summary(out) == "weekly plans of Wren: 2 ventures"
    async with app.state.pool.connection() as conn:
        assert (await weekly.plan_for_agent(conn, uid, a["id"], local_date()))["items"][0]["text"] == \
            "Ship the portal"
        assert await weekly.plan_for_agent(conn, uid, b["id"], local_date()) is None
        assert await weekly.plan_for_agent(conn, uid, None, local_date()) is None
    # the 07:00 preload renders both, each with its venture
    lines = daily_runs._agent_lines({"agent": "Wren", "playbook": None, "weekly": {"plans": [
        {"venture": "Xray Ops", "items": [{"n": 1, "text": "Ship the portal"}]},
        {"venture": "Yankee Ops", "items": []}]}})
    assert lines[:3] == ["Weekly plan (Xray Ops), priorities:", "1. Ship the portal",
                         "Weekly plan (Yankee Ops): (none approved this week)"]
    single = daily_runs._agent_lines({"agent": "Wren", "playbook": None,
                                      "weekly": {"venture": "Xray Ops", "items": [{"n": 1, "text": "Ship"}]}})
    assert single[:2] == ["Weekly plan (Xray Ops), priorities:", "1. Ship"]


async def test_weekly_plan_panel_of_a_shared_agent_needs_its_venture(app, client, signed_in):
    a = await _venture(client, "Zulu Ops", [WREN])
    ctx = await _ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "Wren"})
    assert "error" not in out and ctx.steps[-1]["args"] == {"kind": "weekly_plan", "agent": "Wren",
                                                             "venture_id": a["id"]}
    b = await _venture(client, "Amber Ops", [WREN])
    ctx = await _ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "Wren"})
    assert out["error"] == ("Wren is in several ventures (Zulu Ops, Amber Ops): name the venture of the weekly "
                            "plan to show")
    out = await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "Wren",
                                                          "venture": "amber ops"})
    assert "error" not in out and ctx.steps[-1]["args"] == {"kind": "weekly_plan", "agent": "Wren",
                                                             "venture_id": b["id"]}
    out = await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "Wren",
                                                          "venture": "Nope"})
    assert out["error"] == "Wren is not in a venture named 'Nope'; Wren's ventures: Zulu Ops, Amber Ops"
    out = await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "Wren", "status": "active"})
    assert out["error"] == "a weekly_plan panel takes only agent and venture"
