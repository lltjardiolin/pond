"""Release 3.1 Task 6 fix round 1: the Decisions badge counts what the Decisions list shows (cards, unsnoozed stuck
instructions, unsnoozed "reports done" items), and Owner's Confirm done keeps what the agent reported (the Reported
stage stays apart from the Confirmed one, spec 15.3)."""
from datetime import UTC, datetime, timedelta

from uacc import catchup

from .test_board import H, _exec, _instruction, _plan, _row, ctx, online, temp_master  # noqa: F401


async def _count(client) -> tuple[int, int]:
    badge = (await client.get("/api/v2/decisions/count")).json()["count"]
    listed = (await client.get("/api/v2/decisions")).json()["count"]
    return badge, listed


def _board_waiting(b: dict, now: datetime) -> int:
    """What the Decisions screen lists from the board: unsnoozed stuck, and items the agent reports done."""
    n = 0
    for a in b["agents"]:
        n += sum(1 for s in a["stuck"] if not s["snoozed_until"] or datetime.fromisoformat(s["snoozed_until"]) <= now)
        n += sum(1 for i in a["working_on"] if i["state"] == "done" and i["by"] == "agent"
                 and (not i["snoozed_until"] or datetime.fromisoformat(i["snoozed_until"]) <= now))
        p = a["plan_today"]
        if p and (not p.get("snoozed_until") or datetime.fromisoformat(p["snoozed_until"]) <= now):
            n += sum(1 for i in p["items"] if i["status"] == "done" and i["by"] == "agent")
    return n


async def test_badge_counts_stuck_and_reports_done(app, client, signed_in, ctx, online):
    uid = signed_in["user_id"]
    start, listed = await _count(client)
    assert start == listed
    stuck = await _instruction(app, ctx, "Re-upload the the tender portal files")
    await _exec(app, "update tasks set tracker_state = 'stuck', stuck_reason = 'no reply after a status check' "
                     "where id = %s", stuck)
    assert await _count(client) == (start + 1, start + 1)
    done = await _instruction(app, ctx, "Stark brief")
    await _exec(app, "update tasks set tracker_state = 'done', done_by = 'agent' where id = %s", done)
    assert (await _count(client))[0] == start + 2
    plan = await _plan(app, ctx, ["Ask Mark", "Check VAT"])
    await _exec(app, """update tasks set items = jsonb_set(items, '{0}', items->0 || '{"status": "done", "by": "agent"}')
                        where id = %s""", plan)
    assert (await _count(client))[0] == start + 3
    # the count is exactly cards + what the board lists for Decisions
    b = (await client.get("/api/v2/board")).json()
    async with app.state.pool.connection() as conn:
        now = datetime.now(UTC)
        cards = len(await catchup.decision_rows(conn, uid, now, 1000))
        assert await catchup.decision_count(conn, uid, now) == cards + _board_waiting(b, now)
    # snoozed: out of the count; Owner's confirm: out of the count
    r = await client.post(f"/api/v2/tasks/{stuck}/snooze", headers=H, json={"until": "1h"})
    assert r.status_code == 200, r.text
    assert (await _count(client))[0] == start + 2
    r = await client.post(f"/api/v2/tasks/{done}/confirm", headers=H, json={"done": True})
    assert r.status_code == 200, r.text
    r = await client.post(f"/api/v2/tasks/{plan}/confirm", headers=H, json={"done": True, "item": 1})
    assert r.status_code == 200, r.text
    assert await _count(client) == (start, start)
    await _exec(app, "update tasks set tracker_state = 'done', done_by = 'owner' where id = %s", stuck)


async def test_confirm_keeps_what_the_agent_reported(app, client, signed_in, ctx, online):
    plan = await _plan(app, ctx, ["Ask Sam Carter to sign off the revised Metro quote", "Check VAT"])
    reported_at = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
    await _exec(app, """update tasks set items = jsonb_set(items, '{0}', items->0 ||
                            jsonb_build_object('status', 'done', 'by', 'agent', 'at', %s::text)) where id = %s""",
                reported_at, plan)
    task = await _instruction(app, ctx, "Status on the Metro quote")
    await _exec(app, "update tasks set tracker_state = 'replied', result_excerpt = 'Revised quote is ready.' "
                     "where id = %s", task)
    await _exec(app, "update message_commands set state = 'acknowledged', delivered_at = now() - interval '1 hour', "
                     "updated_at = now() - interval '10 minutes' "
                     "where id = (select message_command_id from tasks where id = %s)", task)
    for body, tid in (({"done": True, "item": 1}, plan), ({"done": True}, task)):
        r = await client.post(f"/api/v2/tasks/{tid}/confirm", headers=H, json=body)
        assert r.status_code == 200, r.text
    b = (await client.get("/api/v2/board")).json()["agents"][0]
    i1 = b["plan_today"]["items"][0]
    assert i1["by"] == "owner" and i1["label"] == "OWNER-CONFIRMED"
    assert i1["stages"]["reported"] == {"done": True, "at": reported_at, "status": "done", "label": "AGENT-REPORTED"}
    assert i1["stages"]["confirmed"]["done"] is True
    t = await _row(app, "select items from tasks where id = %s", plan)
    assert t["items"][0]["reported_status"] == "done" and t["items"][0]["reported_at"] == reported_at
    # the never-reported item 2 confirmed by Owner: nothing reported, still confirmed
    r = await client.post(f"/api/v2/tasks/{plan}/confirm", headers=H, json={"done": True, "item": 2})
    i2 = (await client.get("/api/v2/board")).json()["agents"][0]["plan_today"]["items"][1]
    assert i2["stages"]["reported"]["done"] is False and i2["stages"]["confirmed"]["done"] is True
    # the instruction: off Working on, but its stages (done_week / tracker) keep the reply
    row = await _row(app, "select reported_state, reported_at from tasks where id = %s", task)
    assert row["reported_state"] == "replied" and row["reported_at"] is not None
    from uacc import board as board_mod
    async with app.state.pool.connection() as conn:
        t = await (await conn.execute(
            """select t.*, c.state as command_state, c.delivered_at, c.native_run_id as command_run_id,
                      c.reconciliation, c.updated_at as command_updated_at
               from tasks t left join message_commands c on c.id = t.message_command_id where t.id = %s""",
            (task,))).fetchone()
    item = board_mod._instruction(t, "Wren", {"ok": True, "code": None, "reason": None})
    assert item["label"] == "OWNER-CONFIRMED" and item["by"] == "owner"
    assert item["stages"]["reported"]["done"] is True and item["stages"]["reported"]["status"] == "replied"
    assert item["stages"]["reported"]["at"] is not None and item["stages"]["confirmed"]["done"] is True
    # Not done on an agent-reported item also keeps it
    other = await _instruction(app, ctx, "Threat digest")
    await _exec(app, "update tasks set tracker_state = 'done', done_by = 'agent' where id = %s", other)
    r = await client.post(f"/api/v2/tasks/{other}/confirm", headers=H, json={"done": False})
    s = next(x for x in (await client.get("/api/v2/board")).json()["agents"][0]["stuck"] if x["task_id"] == str(other))
    assert s["stages"]["reported"]["done"] is True and s["stages"]["reported"]["status"] == "done"
    await _exec(app, "update tasks set tracker_state = 'done', done_by = 'owner' where id = %s", other)


async def test_each_stage_carries_its_own_label(app, client, signed_in, ctx, online):
    """Fix round 2 (M-13): Planned is OWNER-CONFIRMED only for Owner's word (a card they approved, a plan they approved, a
    Chat tag); the orchestrator's own card-less fixed request is the app's record of it, VERIFIED."""
    plan = await _plan(app, ctx, ["Check VAT"])
    own = await _instruction(app, ctx, "Draft a follow-up to Sam Carter")  # request_from_agent: no card
    b = (await client.get("/api/v2/board")).json()["agents"][0]
    item = b["plan_today"]["items"][0]
    assert item["stages"]["planned"]["label"] == "OWNER-CONFIRMED"
    w = next(x for x in b["working_on"] if x["task_id"] == str(own))
    assert w["card"] is False and w["from"] == "loki"
    assert w["stages"]["planned"]["label"] == "VERIFIED"
    for st in (item["stages"], w["stages"]):
        assert st["delivered"]["label"] == "VERIFIED" and st["reported"]["label"] == "AGENT-REPORTED"
        assert st["confirmed"]["label"] == "OWNER-CONFIRMED"
    # the same instruction with a card Owner approved: their word
    await _exec(app, "update tasks set proposal_id = (select proposal_id from tasks where id = %s) where id = %s",
                plan, own)
    w = next(x for x in (await client.get("/api/v2/board")).json()["agents"][0]["working_on"]
             if x["task_id"] == str(own))
    assert w["card"] is True and w["stages"]["planned"]["label"] == "OWNER-CONFIRMED"
    await _exec(app, "update tasks set tracker_state = 'done', done_by = 'owner' where id = %s", own)
