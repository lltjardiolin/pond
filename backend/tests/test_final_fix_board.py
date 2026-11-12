"""Release 3.1 final fix round (Astra final review): an OpenClaw message is recorded delivered only on evidence the
agent took it (P2), and an earlier day's plan item an agent reports done stays on the board, confirmable (P2)."""
import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from uacc import agent_tools, catchup, openclaw_cli, worker
from uacc.timeutil import local_date

from .test_board import H, _board_agent, _exec, _instruction, _plan, _row, ctx, online, temp_master  # noqa: F401


@pytest.fixture
def as_openclaw(app, monkeypatch):
    reg = app.state.registry
    real = reg.integration
    monkeypatch.setattr(reg, "integration", lambda iid: {**real(iid), "runtime_kind": "openclaw"})


async def _send_openclaw(app, ctx, monkeypatch, title, turn):
    """An instruction to Nova over the OpenClaw CLI, handed to the worker; `turn` stands in for the CLI."""
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    monkeypatch.setattr(openclaw_cli, "run_agent_turn", turn)
    task_id = await _instruction(app, ctx, title, linked=False)
    t = await _row(app, "select * from tasks where id = %s", task_id)
    job = await _row(app, "select * from jobs where kind = 'send_message' and status = 'pending' "
                          "and payload->>'command_id' = %s", str(t["message_command_id"]))
    await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    return task_id, t["message_command_id"]


async def _settle():
    await asyncio.gather(*list(worker._BACKGROUND))


async def _item(app, uid, task_id):
    a = await _board_agent(app, uid)
    return next(w for w in a["working_on"] if w["task_id"] == str(task_id))


@pytest.mark.parametrize("case", ["exit", "timeout"])
async def test_openclaw_not_admitted_is_not_delivered(app, signed_in, ctx, online, as_openclaw, monkeypatch, case):
    gate = asyncio.Event()

    async def turn(text, session_key):
        await gate.wait()
        if case == "timeout":
            raise openclaw_cli.OpenClawError("timed out", status="timeout", timed_out=True)
        raise openclaw_cli.OpenClawError("OpenClaw exited with code 1")

    task_id, cmd_id = await _send_openclaw(app, ctx, monkeypatch, f"Not admitted ({case})", turn)
    cmd = await _row(app, "select state, delivered_at from message_commands where id = %s", cmd_id)
    assert cmd["state"] == "sent" and cmd["delivered_at"] is None  # claimed (no second turn), not yet delivered
    item = await _item(app, signed_in["user_id"], task_id)
    assert item["delivered"] is None and item["stages"]["delivered"]["done"] is None and item["sent_at"] is None
    gate.set()
    await _settle()
    cmd = await _row(app, "select state, delivered_at from message_commands where id = %s", cmd_id)
    assert cmd["delivered_at"] is None
    item = await _item(app, signed_in["user_id"], task_id)
    assert item["delivered"] is not True and item["stages"]["delivered"]["done"] is not True
    assert item["delivered_reason"]
    if case == "exit":
        assert cmd["state"] == "failed" and item["delivered"] is False
    else:
        assert cmd["state"] == "uncertain" and item["delivered"] is None


async def test_openclaw_ran_is_delivered(app, signed_in, ctx, online, as_openclaw, monkeypatch):
    async def ok(text, session_key):
        return {"text": "On it.", "runId": "r-ok", "status": "ok"}

    task_id, cmd_id = await _send_openclaw(app, ctx, monkeypatch, "Admitted", ok)
    await _settle()
    cmd = await _row(app, "select state, delivered_at from message_commands where id = %s", cmd_id)
    assert cmd["state"] == "acknowledged" and cmd["delivered_at"] is not None

    async def ran_but_failed(text, session_key):  # the agent answered with an error status: it did get the message
        raise openclaw_cli.OpenClawError("agent status error", status="error", raw={"runId": "r-err", "status": "error"})

    task_id, cmd_id = await _send_openclaw(app, ctx, monkeypatch, "Ran, then failed", ran_but_failed)
    await _settle()
    cmd = await _row(app, "select state, delivered_at from message_commands where id = %s", cmd_id)
    assert cmd["state"] == "failed" and cmd["delivered_at"] is not None
    assert (await _item(app, signed_in["user_id"], task_id))["delivered"] is True


def test_delivery_sent_without_evidence_is_not_delivered():
    assert agent_tools.delivery("sent", None, None, None)[0] is None
    assert agent_tools.delivery("sent", datetime.now(UTC), None, None) == (True, None)
    assert agent_tools.delivery("failed", None, None, "OpenClaw exited with code 1") == \
        (False, "OpenClaw exited with code 1")


async def test_yesterdays_reported_done_plan_item_stays_confirmable(app, client, signed_in, ctx, online,
                                                                    monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    uid = signed_in["user_id"]
    now = datetime.now(UTC)
    async with app.state.pool.connection() as conn:
        before = await catchup.decision_count(conn, uid, now)
    plan = await _plan(app, ctx, ["Send the bid bond", "Chase the BIR form"])
    async with app.state.pool.connection() as conn, conn.transaction():
        await worker.record_plan_reply(conn, plan, "1. Done: sent the bid bond.")
    await _exec(app, "update tasks set plan_date = %s, created_at = now() - interval '1 day', "
                     "updated_at = now() - interval '20 hours' where id = %s", local_date() - timedelta(days=1), plan)

    a = await _board_agent(app, uid)
    assert (a["plan_today"] or {}).get("task_id") != str(plan)
    (old,) = [p for p in a["plans_open"] if p["task_id"] == str(plan)]
    assert old["date"] == (local_date() - timedelta(days=1)).isoformat() and old["reported_done"] == 1
    assert old["items"][0]["status"] == "done" and old["items"][0]["by"] == "agent"
    async with app.state.pool.connection() as conn:
        cu = await catchup.build(conn, uid, datetime.now(UTC), app.state.registry)
        assert await catchup.decision_count(conn, uid, datetime.now(UTC)) == before + 1  # header == list
    link = next(x for x in cu["waiting"] if x["kind"] == "reported_done" and x["id"] == str(plan))
    assert link["link"] == f"#agents?item={plan}&n=1"

    r = await client.post(f"/api/v2/tasks/{plan}/confirm", headers=H, json={"done": True, "item": 1})
    assert r.status_code == 200, r.text
    a = await _board_agent(app, uid)
    assert all(p["task_id"] != str(plan) for p in a["plans_open"])  # confirmed: nothing left for Owner
    async with app.state.pool.connection() as conn:
        assert await catchup.decision_count(conn, uid, datetime.now(UTC)) == before


async def test_plans_older_than_a_week_are_not_kept(app, signed_in, ctx, online, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    plan = await _plan(app, ctx, ["Old item"])
    async with app.state.pool.connection() as conn, conn.transaction():
        await worker.record_plan_reply(conn, plan, "1. Done.")
    await _exec(app, "update tasks set plan_date = %s, updated_at = now() - interval '8 days' where id = %s",
                local_date() - timedelta(days=8), plan)
    a = await _board_agent(app, signed_in["user_id"])
    assert all(p["task_id"] != str(plan) for p in a["plans_open"])
