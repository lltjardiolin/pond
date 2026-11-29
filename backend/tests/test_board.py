"""Release 3.1 Task 4: send_state (the one place Can send is decided), the three indicators, the board API, `by` on
statuses, Owner's Confirm done and Ask for status, and the "reports done" wording (spec 15.2-15.4, Review Focus 4
and 5)."""
import hashlib
import itertools
import json
import secrets as pysecrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import respx
from fastapi import HTTPException

from uacc import agent_tools, board, catchup, daily_runs, policy, scope, vault, worker
from uacc.api import proposal_routes
from uacc.auth import Principal
from uacc.orchestrator import Evidence
from uacc.timeutil import local_date

H = {"x-uacc-request": "1"}
IID, PKEY = "hermes-test", "wren"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


async def _quiet(app):
    """No earlier test's work may look like a busy agent or a due instruction."""
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true, "
                           "status_only = false where id = %s", (IID,))
        await conn.execute("update profiles set connectivity = 'online' where integration_id = %s", (IID,))
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
        await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                           "and authority in ('orchestrator', 'card')")
        await conn.execute("update tasks set tracker_state = 'done' where origin = 'orchestrator' "
                           "and tracker_state = 'sent'")


@pytest.fixture
async def online(app):
    await _quiet(app)
    yield
    await _quiet(app)


@pytest.fixture
async def ctx(app, signed_in):
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Board test') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'board test', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(), tainted_by=[],
        steps=[], cards=[], instructions=[], batch_id=uuid.uuid4())


async def _row(app, sql: str, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def _exec(app, sql: str, *args):
    async with app.state.pool.connection() as conn:
        await conn.execute(sql, args)


async def _instruction(app, ctx, title: str, *, linked: bool = True, message: str | None = None):
    async with app.state.pool.connection() as conn:
        task_id = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=ctx.user_id, device_id=ctx.device_id, thread_id=ctx.thread_id,
            integration_id=IID, profile_key=PKEY, title=title, message=message or policy.render_request("status"))
        if linked:
            sid = (await (await conn.execute(
                """insert into sessions (integration_id, profile_key, native_session_id, source, title, synced_at)
                   values (%s, %s, %s, 'api_server', %s, now()) returning id""",
                (IID, PKEY, f"native-{task_id}", title))).fetchone())["id"]
            await conn.execute("update tasks set session_id = %s where id = %s", (sid, task_id))
    return task_id


async def _plan(app, ctx, texts: list[str]):
    """Today's morning plan task for wren (as approve_plan makes it), delivered."""
    task_id = await _instruction(app, ctx, f"Morning plan: {len(texts)} items")
    items = [{"n": n, "text": t, "status": "open"} for n, t in enumerate(texts, 1)]
    async with app.state.pool.connection() as conn:  # approve_plan links the plan task to its card
        card = (await (await conn.execute(
            """insert into proposals (user_id, kind, payload, title, instructions, rationale, nonce_hash,
                   nonce_ciphertext, status, expires_at, effect, thread_id)
               values (%s, 'morning_plan', '{}', 'Morning plan', 'x', '', %s, %s, 'approved',
                       now() + interval '1 hour', 'internal', %s) returning id""",
            (ctx.user_id, hashlib.sha256(pysecrets.token_bytes(8)).digest(), vault.encrypt("n"),
             ctx.thread_id))).fetchone())["id"]
    await _exec(app, "update tasks set items = %s, plan_date = %s, tracker_state = 'sent', proposal_id = %s "
                     "where id = %s", json.dumps(items), local_date(), card, task_id)
    # delivered and answered (a 'sent' one would still hold the agent: busy)
    await _exec(app, "update message_commands set state = 'acknowledged', delivered_at = now() where id = "
                     "(select message_command_id from tasks where id = %s)", task_id)
    return task_id


async def _board_agent(app, user_id) -> dict:
    async with app.state.pool.connection() as conn:
        out = await board.build(conn, app.state.registry, scope.owner_viewer(user_id), datetime.now(UTC))
    assert [a["name"] for a in out["agents"]] == ["Wren"]
    return out["agents"][0]


# --- Review Focus 4: the chips never disagree with the gates ------------------------------------------------------

def _legacy_gate(i: dict) -> bool:
    """The predicate _open_gates, the tracker sweep's `reachable`, card approval and the evening run each applied
    before Release 3.1 (copied verbatim): the oracle that dispatch did not change."""
    return bool(i["send_verified"] and i["connectivity"] == "online"
                and (i["status_only"] or i["contract_state"] == "ok"))


async def test_send_state_agrees_with_every_gate_for_every_combination(app, ctx, online, monkeypatch):
    sent = []

    async def recorder(conn, registry, **kw):  # what would be created and queued; nothing is written
        sent.append(kw)
        return uuid.uuid4()
    due = await _instruction(app, ctx, "Due instruction")
    await _plan(app, ctx, ["Evening check item"])  # the evening run asks about its open number
    runs = daily_runs.DailyRuns(app.state)
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    busy_task = await _instruction(app, ctx, "Re-upload the the tender portal files")
    busy_cmd = (await _row(app, "select message_command_id from tasks where id = %s", busy_task))["message_command_id"]
    monkeypatch.setattr(agent_tools, "send_internal_instruction", recorder)
    combos = list(itertools.product(("online", "degraded", "offline", "auth_error", "unknown"),
                                    ("ok", "contract_mismatch", "unknown"), (False, True), (True, False),
                                    (False, True), (False, True)))
    assert len(combos) == 240
    for connectivity, contract, status_only, verified, at_cap, busy in combos:
        integ = {"connectivity": connectivity, "contract_state": contract, "status_only": status_only,
                 "send_verified": verified}
        await _exec(app, "update integrations set connectivity = %s, contract_state = %s, status_only = %s, "
                         "send_verified = %s where id = %s", connectivity, contract, status_only, verified, IID)
        await _exec(app, "update message_commands set state = %s, updated_at = now(), delivered_at = now() "
                         "where id = %s", "sent" if busy else "acknowledged", busy_cmd)
        await _exec(app, "update tasks set tracker_state = 'sent', nudge_count = 0, updated_at = now() - "
                         "interval '3 hours' where id = %s", due)
        async with app.state.pool.connection() as conn:
            today = await agent_tools.sent_today(conn, IID, PKEY)
        monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", today if at_cap else today + 1)
        gate, case = _legacy_gate(integ), (connectivity, contract, status_only, verified, at_cap, busy)

        async with app.state.pool.connection() as conn:
            s = await agent_tools.send_state(conn, app.state.registry, IID, PKEY)
            queue_busy = await worker._agent_busy(conn, {"integration_id": IID, "profile_key": PKEY,
                                                         "id": uuid.uuid4()})
        assert s["gate_open"] is gate, case
        assert s["ok"] is (gate and not at_cap and not busy), case
        assert (s["code"] == "cap") is (gate and at_cap), case
        assert (s["code"] == "busy") is (gate and not at_cap and busy), case
        assert (s["busy_since"] is not None) is busy is queue_busy, case  # the worker's one-in-flight rule
        assert s["reason"] == (agent_tools.SEND_REASONS[s["code"]] if s["code"] else None), case
        assert s["sent_today"] == today and s["cap"] == agent_tools.DAILY_AGENT_CAP, case

        # _open_gates (the orchestrator's request_from_agent / message_agent)
        async with app.state.pool.connection() as conn, conn.transaction():
            try:
                await agent_tools._open_gates(conn, ctx, IID, PKEY, "Wren")
                opened = True
            except agent_tools.ToolError as exc:
                opened = False
                assert str(exc) in ("sending to Wren is not enabled",
                                    "Wren is not reachable right now, or its version changed; nothing was sent"), case
                assert (str(exc) == "sending to Wren is not enabled") is (not verified), case
        assert opened is gate, case

        # card approval (proposal_routes._check_caps): the same gate, its own wording, no cap or busy refusal
        async with app.state.pool.connection() as conn, conn.transaction():
            try:
                await proposal_routes._check_caps(conn, {"integration_id": IID, "profile_key": PKEY})
                approvable = True
            except HTTPException as exc:
                approvable = False
                assert exc.status_code == 409, case
        assert approvable is gate, case

        # request_from_agent: what gets created and queued is exactly what the gates before 3.1 let through
        sent.clear()
        try:
            out = await agent_tools.request_from_agent(ctx, {"agent": "wren", "kind": "status"})
        except agent_tools.ToolError as exc:
            out = {"error": str(exc)}
        if not gate:
            assert "error" in out and not sent, case
        elif at_cap:
            assert "daily limit" in out["error"] and not sent, case
        else:
            assert out["sent"] is True and [k["message"] for k in sent] == [policy.render_request("status")], case

        # the tracker sweep's status check (free: the cap does not apply; a busy agent gets it when free)
        sent.clear()
        swept = await worker.tracker_sweep(app.state.pool, app.state.registry)
        assert swept == ({"nudged": 1, "stuck": 0} if gate else {"nudged": 0, "stuck": 1}), case
        assert [k["message"] for k in sent] == ([policy.render_request("task_status")] if gate else []), case

        # the evening run's plan status check (free, like the sweep's): asked exactly when the gate is open
        sent.clear()
        asked, names, unasked = await runs._ask_open_items(principal, local_date())
        if gate:
            assert names == ["Wren"] and not unasked, case
            assert [k["message"] for k in sent] == [policy.render_request("plan_status", {"items": [1]})], case
        else:
            assert unasked == ["Wren (not reachable)"] and not names and not sent, case

        # the board and agents_status show this same state
        a = await _board_agent(app, ctx.user_id)
        st = (await agent_tools.agents_status(ctx, {}))["agents"][0]
        assert {k: v for k, v in a["can_send"].items()} == s, case
        assert st["can_send"] == {k: s[k] for k in ("ok", "reason", "sent_today", "cap", "busy_since")}, case
        assert st["online"] == a["online"] and st["authorized"] == {
            k: a["authorized"][k] for k in ("free_requests", "plan_today", "paused")}, case


async def test_can_send_reasons_and_checks(app, ctx, online, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    async with app.state.pool.connection() as conn:
        s = await agent_tools.send_state(conn, app.state.registry, IID, PKEY)
    assert s["ok"] and s["code"] is None and s["reason"] is None and s["busy_since"] is None
    assert [c["key"] for c in s["checks"]] == ["enabled", "reachable", "contract", "cap", "busy"]
    assert s["checks"][0]["text"] == "Sending is turned on for Wren"
    assert s["checks"][2]["text"] == "Version 0.21.5 matches the tested contract"
    assert s["checks"][3]["text"].startswith("Under today's limit: ")
    for sql, reason in [("send_verified = false", "Sending not enabled in config"),
                        ("contract_state = 'contract_mismatch'", "Version differs from the tested contract"),
                        ("connectivity = 'offline'", "Not reachable right now")]:
        await _exec(app, f"update integrations set {sql} where id = %s", IID)
        async with app.state.pool.connection() as conn:
            assert (await agent_tools.send_state(conn, app.state.registry, IID, PKEY))["reason"] == reason
        await _quiet(app)
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 0)
    async with app.state.pool.connection() as conn:
        assert (await agent_tools.send_state(conn, app.state.registry, IID, PKEY))["reason"] == "Daily limit reached"


async def test_card_approved_while_busy_says_so(app, client, signed_in, ctx, online, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    busy_task = await _instruction(app, ctx, "Re-upload the the tender portal files")
    await _exec(app, "update message_commands set state = 'sent', delivered_at = now(), updated_at = now() where id = "
                     "(select message_command_id from tasks where id = %s)", busy_task)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Draft the deck",
                                                             "message": "Draft the Q3 deck outline for me"})
    assert out.get("card") is True, out
    r = await client.get("/api/v2/decisions")
    card = next(c for c in r.json()["data"] if c["id"] == out["card_id"])
    assert card["can_send"]["ok"] is False and card["can_send"]["reason"] == "Busy"
    assert card["can_send"]["busy_since"] is not None
    p = await _row(app, "select * from proposals where id = %s", out["card_id"])
    nonce = vault.decrypt(p["nonce_ciphertext"])
    r = await client.post(f"/api/v2/proposals/{out['card_id']}/approve", headers=H, json={"nonce": nonce})
    assert r.status_code == 200, r.text
    got = r.json()["can_send"]
    assert got["ok"] is False and got["code"] == "busy"
    assert "Re-upload the the tender portal files" in got["reason"]
    # the board shows the approved card waiting, with why
    a = await _board_agent(app, signed_in["user_id"])
    item = next(w for w in a["working_on"] if w["task_id"] == r.json()["task_id"])
    assert item["delivered"] is None and item["delivered_reason"].startswith("Busy. It goes when Wren")
    assert item["card"] is True and item["label"] == "VERIFIED"


# --- Review Focus 5: an agent's "done" is AGENT-REPORTED everywhere until Owner confirms -----------------------------

async def test_agent_done_is_reported_everywhere_until_owner_confirms(app, client, signed_in, ctx, online,
                                                                     monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        await catchup.mark_seen(conn, uid, datetime.now(UTC) - timedelta(minutes=5))
    plan = await _plan(app, ctx, ["Ask Sam Carter to sign off the revised Metro quote", "Check the VAT line"])
    async with app.state.pool.connection() as conn, conn.transaction():
        found = await worker.record_plan_reply(conn, plan, "1. Done: asked Mark at 10:20.")
    assert found == {1: "done"}
    t = await _row(app, "select items from tasks where id = %s", plan)
    assert t["items"][0]["status"] == "done" and t["items"][0]["by"] == "agent" and t["items"][0]["at"]
    assert t["items"][1].get("by") is None

    task = await _instruction(app, ctx, "Status on the Metro quote")
    await _exec(app, "update tasks set tracker_state = 'replied', result_excerpt = 'Done, the revised quote is "
                     "ready.' where id = %s", task)
    await _exec(app, "update message_commands set state = 'acknowledged', delivered_at = now() - interval '1 hour' "
                     "where id = (select message_command_id from tasks where id = %s)", task)
    out = await agent_tools.call_tool(ctx, "mark_instruction", {"instruction_id": f"T:{task}", "state": "done"})
    assert out["ok"] is True
    t = await _row(app, "select tracker_state, done_by, confirmed_at from tasks where id = %s", task)
    assert t == {"tracker_state": "done", "done_by": "agent", "confirmed_at": None}  # The orchestrator's mark is agent's word

    # the board
    a = await _board_agent(app, uid)
    p = a["plan_today"]
    assert p["task_id"] == str(plan) and p["total"] == 2 and p["done"] == 1 and p["confirmed"] == 0
    assert p["reported_done"] == 1 and p["delivered"] is True
    i1 = p["items"][0]
    assert i1["label"] == "AGENT-REPORTED" and i1["line"] == "Wren reports done" and i1["by"] == "agent"
    assert i1["stages"]["delivered"]["done"] is True and i1["stages"]["reported"]["status"] == "done"
    assert i1["stages"]["confirmed"]["done"] is False
    assert p["items"][1]["label"] == "VERIFIED" and p["items"][1]["line"] is None
    w = next(x for x in a["working_on"] if x["task_id"] == str(task))
    assert w["state"] == "done" and w["by"] == "agent" and w["label"] == "AGENT-REPORTED"
    assert w["line"] == "Wren reports done" and w["confirmed_at"] is None and w["from"] == "loki"
    assert a["last_update"]["label"] == "AGENT-REPORTED"

    # catch me up
    async with app.state.pool.connection() as conn:
        cu = await catchup.build(conn, uid, datetime.now(UTC), app.state.registry)
    lines = [x.get("line") for x in cu["changed"] + cu["waiting"] if x.get("line")]
    assert "Wren reports done: Status on the Metro quote" in lines
    assert "Wren reports done: Ask Sam Carter to sign off the revised Metro quote" in lines
    assert all(" reports done" in ln or "done" not in ln.lower() for ln in lines), lines
    rep = [x for x in cu["waiting"] if x["kind"] == "reported_done"]
    assert {(x["id"], x["n"]) for x in rep} >= {(str(task), None), (str(plan), 1)}
    assert all(x["label"] == "AGENT-REPORTED" and x["link"].startswith("#agents?item=") for x in rep)
    assert next(x for x in rep if x["n"] == 1)["link"] == f"#agents?item={plan}&n=1"

    # the evening report's numbers and push text
    runs = daily_runs.DailyRuns(app.state)
    summary = await runs._summary(uid, local_date())
    assert summary["confirmed"] == 0 and summary["reported_done"] >= 2
    assert daily_runs.evening_push(summary).startswith("0 confirmed, ")
    assert " reported done, " in daily_runs.evening_push(summary)

    # Owner confirms: the only path to by 'owner'
    r = await client.post(f"/api/v2/tasks/{plan}/confirm", headers=H, json={"done": True, "item": 1})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "task_id": str(plan), "item": 1, "done": True, "by": "owner"}
    r = await client.post(f"/api/v2/tasks/{task}/confirm", headers=H, json={"done": True})
    assert r.status_code == 200, r.text
    t = await _row(app, "select tracker_state, done_by, confirmed_at, verification_status from tasks where id = %s",
                   task)
    assert t["done_by"] == "owner" and t["confirmed_at"] is not None and t["verification_status"] == "verified"
    a = await _board_agent(app, uid)
    i1 = a["plan_today"]["items"][0]
    assert i1["by"] == "owner" and i1["label"] == "OWNER-CONFIRMED" and i1["line"] == "You confirmed done"
    assert i1["stages"]["confirmed"]["done"] is True and a["plan_today"]["confirmed"] == 1
    assert not [x for x in a["working_on"] if x["task_id"] == str(task)]  # confirmed: off Working on
    done = next(d for d in a["done_week"] if d["task_id"] == str(task))
    assert done["label"] == "OWNER-CONFIRMED" and done["line"] == "You confirmed done"
    audits = await _row(app, "select count(*) as n from audit_log where action = 'tracker.confirm' and target = %s "
                             "and actor_user_id = %s", str(plan), uid)
    assert audits["n"] == 1
    summary = await runs._summary(uid, local_date())
    assert summary["confirmed"] == 2

    # The orchestrator (and the agent's reply) can no longer move what Owner set
    out = await agent_tools.call_tool(ctx, "mark_instruction", {"instruction_id": f"T:{plan}", "state": "stuck",
                                                                "item": 1})
    assert "The owner set this one themselves" in out["error"]
    out = await agent_tools.call_tool(ctx, "mark_instruction", {"instruction_id": f"T:{task}", "state": "stuck"})
    assert "The owner set this one themselves" in out["error"]
    async with app.state.pool.connection() as conn, conn.transaction():
        assert await worker.record_plan_reply(conn, plan, "1. blocked\n2. done") == {2: "done"}
    t = await _row(app, "select items from tasks where id = %s", plan)
    assert t["items"][0]["status"] == "done" and t["items"][0]["by"] == "owner"
    assert t["items"][1]["by"] == "agent"


def test_no_tool_reaches_confirmed():
    """Confirm done is a plain app route; no tool is named for it and mark_instruction's states stop short of it."""
    assert not [n for n in agent_tools.TOOLS if "confirm" in n]
    schema = agent_tools.TOOLS["mark_instruction"].input_schema
    assert schema["properties"]["state"]["enum"] == ["done", "stuck"] and "by" not in schema["properties"]


def test_wording():
    assert board.status_line("Atlas", "done", "agent") == "Atlas reports done"
    assert board.status_line("Nova", "blocked", "agent") == "Nova reports blocked"
    assert board.status_line("Atlas", "done", "owner") == "You confirmed done"
    assert board.status_line("Atlas", "blocked", "owner") == "You marked not done"
    assert board.status_line("Atlas", "open", None) is None


EVENING_FIXTURE = """Confirmed 1
Atlas: ORBIT price list updated (you, 10:40) [T:1b2c3d4e-0000-0000-0000-000000000001]
Reported done 2
Atlas reports she asked Mark to sign the Metro quote [T:1b2c3d4e-0000-0000-0000-000000000002]
Nova reports the Stark brief done, 6 pages
Threat digest also done.
Stuck 1
Juno: the tender portal re-upload is not done, no reply after a status check.
Needs your decision
Confirm the Stark brief: Nova reports it done"""


def test_evening_post_check_moves_uncited_done_lines():
    out = board.post_check(EVENING_FIXTURE)
    head, tail = out.split("\nReported, not cited:\n")
    assert tail.splitlines() == ["Nova reports the Stark brief done, 6 pages", "Threat digest also done."]
    assert "Confirmed 1" in head and "Reported done 2" in head  # headers stay
    assert "[T:1b2c3d4e-0000-0000-0000-000000000002]" in head  # cited lines stay
    assert "the tender portal re-upload is not done" in head  # a negated done is not a claim
    assert "Confirm the Stark brief: Nova reports it done" in head  # Needs your decision is not a claim
    assert board.post_check("Quiet day.\nNothing needs you.") == "Quiet day.\nNothing needs you."


def test_evening_prompt_has_the_reports_done_rule():
    text = daily_runs.evening_prompt([{"agent": "Wren"}], asked=[], unasked=[])
    assert "Confirmed · Reported done · Stuck · Needs your decision · Not delivered" in text
    assert '"<Agent> reports done"' in text and "Reported, not cited" in text and len(text) <= 4000


# --- the routes ---------------------------------------------------------------------------------------------------

async def _other_owner(app):
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role) values ('Other', 'owner') returning id")).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'X', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'x') returning id", (user,))).fetchone())["id"]
        task = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=user, device_id=device, thread_id=thread, integration_id=IID,
            profile_key=PKEY, title="Not yours", message=policy.render_request("status"))
    return task


async def test_confirm_and_ask_refuse_foreign_and_non_orchestrator_tasks(app, client, signed_in, ctx, online,
                                                                        monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    foreign = await _other_owner(app)
    for path, body in [("confirm", {"done": True}), ("ask-status", None)]:
        r = await client.post(f"/api/v2/tasks/{foreign}/{path}", headers=H, json=body)
        assert r.status_code == 404, (path, r.text)
    assert (await _row(app, "select done_by from tasks where id = %s", foreign))["done_by"] is None
    # a proposal-era (non-orchestrator) task of this owner
    async with app.state.pool.connection() as conn:
        legacy = (await (await conn.execute(
            """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, acceptance, origin)
               values (%s, %s, %s, 'g', 'Proposal-era task', '[]', 'proposal') returning id""",
            (signed_in["user_id"], IID, PKEY))).fetchone())["id"]
    for path, body in [("confirm", {"done": True}), ("ask-status", None)]:
        r = await client.post(f"/api/v2/tasks/{legacy}/{path}", headers=H, json=body)
        assert r.status_code == 404, (path, r.text)
    # a status check itself is not an item
    task = await _instruction(app, ctx, "Mine")
    async with app.state.pool.connection() as conn:
        nudge = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=ctx.user_id, device_id=ctx.device_id, thread_id=ctx.thread_id,
            integration_id=IID, profile_key=PKEY, title="Status check: Mine",
            message=policy.render_request("task_status"), nudge_count=1, nudge_of=task)
    r = await client.post(f"/api/v2/tasks/{nudge}/confirm", headers=H, json={"done": True})
    assert r.status_code == 404
    # a plan needs an item; an unknown item is not found
    plan = await _plan(app, ctx, ["One"])
    assert (await client.post(f"/api/v2/tasks/{plan}/confirm", headers=H, json={"done": True})).status_code == 422
    assert (await client.post(f"/api/v2/tasks/{plan}/confirm", headers=H,
                              json={"done": True, "item": 5})).status_code == 404
    # CSRF: no custom header, refused
    assert (await client.post(f"/api/v2/tasks/{task}/confirm", json={"done": True})).status_code == 403
    # a read-only person cannot confirm
    await _exec(app, "update users set role = 'member' where id = %s", signed_in["user_id"])
    try:
        assert (await client.post(f"/api/v2/tasks/{task}/confirm", headers=H, json={"done": True})).status_code == 403
    finally:
        await _exec(app, "update users set role = 'owner' where id = %s", signed_in["user_id"])


async def test_not_done_moves_to_stuck_with_owner(app, client, signed_in, ctx, online):
    task = await _instruction(app, ctx, "Stark brief")
    await _exec(app, "update tasks set tracker_state = 'done', done_by = 'agent' where id = %s", task)
    r = await client.post(f"/api/v2/tasks/{task}/confirm", headers=H, json={"done": False})
    assert r.status_code == 200 and r.json()["done"] is False
    t = await _row(app, "select tracker_state, done_by, stuck_reason, confirmed_at from tasks where id = %s", task)
    assert t == {"tracker_state": "stuck", "done_by": "owner", "stuck_reason": "You marked it not done",
                 "confirmed_at": None}
    a = await _board_agent(app, signed_in["user_id"])
    s = next(x for x in a["stuck"] if x["task_id"] == str(task))
    assert s["reason"] == "You marked it not done" and s["by"] == "owner"
    o = await _row(app, "select outcome from audit_log where action = 'tracker.confirm' and target = %s", str(task))
    assert o["outcome"] == "not_done"


async def test_ask_status_sends_the_fixed_request_and_counts_toward_the_cap(app, client, signed_in, ctx, online,
                                                                          monkeypatch):
    task = await _instruction(app, ctx, "Re-upload the the tender portal files")
    await _exec(app, "update tasks set tracker_state = 'stuck', stuck_reason = 'no reply after a status check', "
                     "nudge_count = 1 where id = %s", task)
    async with app.state.pool.connection() as conn:
        before = await agent_tools.sent_today(conn, IID, PKEY)
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", before + 1)
    r = await client.post(f"/api/v2/tasks/{task}/ask-status", headers=H)
    assert r.status_code == 200, r.text
    new = r.json()["task_id"]
    t = await _row(app, "select * from tasks where id = %s", new)
    orig = await _row(app, "select session_id, thread_id from tasks where id = %s", task)
    assert t["goal"] == policy.render_request("task_status") and t["nudge_of"] == task and t["owner_ask"] is True
    assert t["session_id"] == orig["session_id"] is not None and t["thread_id"] == orig["thread_id"]
    cmd = await _row(app, "select * from message_commands where id = %s", t["message_command_id"])
    assert cmd["authority"] == "orchestrator" and cmd["device_id"] == signed_in["device_id"]
    job = await _row(app, "select payload from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                     str(cmd["id"]))
    assert policy.fixed_request_kind(job["payload"]["text"]) == "task_status"
    async with app.state.pool.connection() as conn:
        assert await agent_tools.sent_today(conn, IID, PKEY) == before + 1  # it counts toward the cap
    assert r.json()["can_send"]["code"] == "cap"
    r = await client.post(f"/api/v2/tasks/{task}/ask-status", headers=H)
    assert r.status_code == 429 and "daily limit" in r.json()["detail"]
    # the reply to Owner's status check answers the stuck instruction
    async with app.state.pool.connection() as conn:
        cmdrow = await worker._command(conn, str(cmd["id"]))
        await worker._track(conn, cmdrow, "replied")
    assert (await _row(app, "select tracker_state from tasks where id = %s", task))["tracker_state"] == "replied"
    # a closed gate refuses with the gate's reason, nothing made
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    await _exec(app, "update integrations set send_verified = false where id = %s", IID)
    r = await client.post(f"/api/v2/tasks/{task}/ask-status", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "sending to Wren is not enabled"


async def test_board_shape_and_overview_counts(app, client, signed_in, ctx, online, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    await _plan(app, ctx, ["Finish the Stark brief by 3:00 PM"])
    r = await client.get("/api/v2/board")
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["labels"] == ["VERIFIED", "OWNER-CONFIRMED", "AGENT-REPORTED", "UNKNOWN"]
    assert "stage_labels" not in b  # each stage carries its own label (Task 6 fix round 2, M-13)
    a = b["agents"][0]
    assert set(a) >= {"integration_id", "profile_key", "name", "company", "online", "can_send", "authorized",
                      "working_on", "plan_today", "stuck", "last_update", "done_week"}
    assert a["online"]["state"] == "online" and a["online"]["label"] == "Online"
    assert a["authorized"]["plan_today"] == "approved" and a["authorized"]["text"].startswith(
        "Fixed requests · plan approved ")
    assert a["authorized"]["free_requests"] == [k for k in policy.REQUEST_KINDS if k not in policy.APP_ONLY_KINDS]
    assert b["counts"] == {"agents": 1, "online": 1, "can_send": 1, "plans_approved": 1}
    await _exec(app, "update profiles set connectivity = 'auth_error' where integration_id = %s and profile_key = %s",
                IID, PKEY)
    b = (await client.get("/api/v2/board")).json()
    assert b["agents"][0]["online"]["state"] == "auth_error" and b["counts"]["online"] == 0
    await _exec(app, "insert into automations (user_id, name, paused) values (%s, 'morning_plan', true) "
                     "on conflict (user_id, name) do update set paused = true", signed_in["user_id"])
    try:
        a = (await client.get("/api/v2/board")).json()["agents"][0]
        assert a["authorized"]["paused"] is True and a["authorized"]["text"] == "Fixed requests · automations paused"
    finally:
        await _exec(app, "update automations set paused = false where user_id = %s", signed_in["user_id"])
    # another person's instructions never appear
    foreign = await _other_owner(app)
    a = (await client.get("/api/v2/board")).json()["agents"][0]
    assert str(foreign) not in json.dumps(a)


async def test_plan_today_waiting_and_skipped(app, signed_in, ctx, online):
    day = local_date().isoformat()
    payload = {"date": day, "agents": [{"agent_key": f"{IID}:{PKEY}", "integration_id": IID, "profile_key": PKEY,
                                        "agent": "Wren", "diff_items": [{"n": 1, "text": "x"}]}]}
    async with app.state.pool.connection() as conn:
        card = (await (await conn.execute(
            """insert into proposals (user_id, kind, payload, title, instructions, rationale, nonce_hash,
                   nonce_ciphertext, status, expires_at, effect, thread_id)
               values (%s, 'morning_plan', %s, 'Morning plan', 'x', '', %s, %s, 'proposed',
                       now() + interval '1 hour', 'internal', %s) returning id""",
            (signed_in["user_id"], json.dumps(payload), hashlib.sha256(b"n").digest(), vault.encrypt("n"),
             ctx.thread_id))).fetchone())["id"]
        assert (await agent_tools.plan_today(conn, signed_in["user_id"], IID, PKEY))[0] == "waiting"
        await conn.execute("update proposals set status = 'dismissed', decided_at = now() where id = %s", (card,))
        assert (await agent_tools.plan_today(conn, signed_in["user_id"], IID, PKEY))[0] == "skipped"
        await conn.execute("delete from proposals where id = %s", (card,))
        assert (await agent_tools.plan_today(conn, signed_in["user_id"], IID, PKEY))[0] == "none"


# --- fix round 1 ------------------------------------------------------------------------------------------------

RUNS = "http://hermes.test/p/wren/v1/runs"


async def test_i1_a_finished_run_never_overwrites_owners_confirm(app, client, signed_in, ctx, online, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    task = await _instruction(app, ctx, "Stark brief", linked=False)
    t = await _row(app, "select * from tasks where id = %s", task)
    job = await _row(app, "select * from jobs where kind = 'send_message' and status = 'pending' "
                          "and payload->>'command_id' = %s", str(t["message_command_id"]))
    run = f"run_{task.hex[:8]}"
    with respx.mock(assert_all_called=False) as router:
        router.post(RUNS).respond(202, json={"run_id": run, "status": "started"})
        router.get(f"{RUNS}/{run}").respond(json={"run_id": run, "status": "completed", "output": "Done."})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        # Owner saw the brief themselves and confirms while the run is still open
        r = await client.post(f"/api/v2/tasks/{task}/confirm", headers=H, json={"done": True})
        assert r.status_code == 200, r.text
        poll = await _row(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                          str(t["message_command_id"]))
        await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, poll)
    t = await _row(app, "select tracker_state, done_by, confirmed_at, verification_status, result_excerpt "
                        "from tasks where id = %s", task)
    assert t["tracker_state"] == "done" and t["done_by"] == "owner" and t["confirmed_at"] is not None
    assert t["verification_status"] == "verified" and t["result_excerpt"] == "Done."  # the reply is still recorded
    # a confirmed one that then fails to send stays confirmed too
    other = await _instruction(app, ctx, "Undelivered one", linked=False)
    r = await client.post(f"/api/v2/tasks/{other}/confirm", headers=H, json={"done": True})
    assert r.status_code == 200
    async with app.state.pool.connection() as conn:
        cmd = await worker._command(conn, str((await _row(app, "select message_command_id from tasks where id = %s",
                                                          other))["message_command_id"]))
        await worker._track(conn, cmd, "failed")
    assert (await _row(app, "select tracker_state from tasks where id = %s", other))["tracker_state"] == "done"


FIGMA_EVENING = f"""Evening report · 18:00
Confirmed 1
Atlas: ORBIT price list updated (you, 10:40) [T:{uuid.UUID(int=1)}]
Reported done — 2 items
Atlas reports she asked Mark to sign the Metro quote [T:{uuid.UUID(int=2)}]
Nova reports the Stark brief done, 6 pages [T:{uuid.UUID(int=3)}]
Nova: "Threat digest also done"
Stuck (1)
Juno: the tender portal re-upload: no reply after a status check. Nudged once. 2 days
Needs your decision: 3
Confirm: 2 "reports done" items
Card: Send the Stark brief to the client
Not delivered 1
Juno: First email to Dana Hill: Juno busy since 09:12
All three plans are completed for today."""


def test_i2_post_check_is_section_aware_on_the_figma_report():
    out = board.post_check(FIGMA_EVENING)
    head, tail = out.split("\nReported, not cited:\n")
    assert tail.splitlines() == ['Nova: "Threat digest also done"']
    assert 'Confirm: 2 "reports done" items' in head and "Reported done — 2 items" in head
    assert "All three plans are completed for today." in head
    # unsectioned text is still checked
    assert board.post_check("Stark brief done.").endswith("Reported, not cited:\nStark brief done.")
    assert board.post_check("Stuck\nX is not done yet") == "Stuck\nX is not done yet"


async def test_i3_ask_status_needs_a_conversation_and_no_open_run(app, client, ctx, online, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    unlinked = await _instruction(app, ctx, "Not delivered yet", linked=False)
    r = await client.post(f"/api/v2/tasks/{unlinked}/ask-status", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "no conversation to send a status check into yet"
    running = await _instruction(app, ctx, "Still running")
    await _exec(app, "update message_commands set state = 'sent', delivered_at = now(), updated_at = now() "
                     "where id = (select message_command_id from tasks where id = %s)", running)
    r = await client.post(f"/api/v2/tasks/{running}/ask-status", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "its run is still open, so no status check was sent"
    for t in (unlinked, running):
        assert (await _row(app, "select count(*) as n from tasks where nudge_of = %s", t))["n"] == 0


async def test_m10_a_lost_run_does_not_hold_status_checks(app, client, ctx, online, monkeypatch):
    """Task 4 review M10: a 'sent' command over 2 h old, or one polling gave up on, is a lost run (busy_command's
    rule); Ask for status, the tracker sweep and the evening run all use the one helper, worker.run_open."""
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    now = datetime.now(UTC)
    old = now - worker.AGENT_BUSY_MAX_AGE - timedelta(minutes=1)
    assert worker.run_open("sent", now, None, now) is True
    assert worker.run_open("sent", old, None, now) is False
    assert worker.run_open("sent", now, "stopped polling; run still open", now) is False
    assert worker.run_open("acknowledged", now, None, now) is False
    cmd_of = "(select message_command_id from tasks where id = %s)"
    lost = await _instruction(app, ctx, "Lost run")
    await _exec(app, "update message_commands set state = 'sent', delivered_at = now() - interval '3 hours', "
                     f"updated_at = now() - interval '3 hours' where id = {cmd_of}", lost)
    async with app.state.pool.connection() as conn:
        assert await worker.busy_command(conn, IID, PKEY) is None  # the agent is not held by it either
    r = await client.post(f"/api/v2/tasks/{lost}/ask-status", headers=H)
    assert r.status_code == 200, r.text
    # the sweep: polling gave up on this run, so the status check goes; a run really still open gets none
    gave_up = await _instruction(app, ctx, "Polling gave up")
    await _exec(app, "update message_commands set state = 'sent', updated_at = now(), "
                     f"reconciliation = 'stopped polling; run still open' where id = {cmd_of}", gave_up)
    await _exec(app, "update tasks set tracker_state = 'sent', updated_at = now() - interval '3 hours' where id = %s",
                gave_up)
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 1, "stuck": 0}
    running = await _instruction(app, ctx, "Really running")
    await _exec(app, f"update message_commands set state = 'sent', updated_at = now() where id = {cmd_of}", running)
    await _exec(app, "update tasks set tracker_state = 'sent', updated_at = now() - interval '3 hours' where id = %s",
                running)
    assert await worker.tracker_sweep(app.state.pool, app.state.registry) == {"nudged": 0, "stuck": 1}
    assert (await _row(app, "select stuck_reason from tasks where id = %s", running))["stuck_reason"] == \
        "run still open"


async def test_i4_m1_m2_not_done_then_asked_and_answered(app, client, ctx, online, monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    task = await _instruction(app, ctx, "the tender portal re-upload")
    await _exec(app, "update tasks set tracker_state = 'done', done_by = 'agent' where id = %s", task)
    assert (await client.post(f"/api/v2/tasks/{task}/confirm", headers=H, json={"done": False})).status_code == 200
    a = await _board_agent(app, ctx.user_id)
    s = next(x for x in a["stuck"] if x["task_id"] == str(task))
    assert s["label"] == "OWNER-CONFIRMED"  # M1: Owner's Not done is their word, as in catch me up
    async with app.state.pool.connection() as conn:
        cu = await catchup.build(conn, ctx.user_id, datetime.now(UTC), app.state.registry)
    assert {x.get("label") for x in cu["changed"] if x["id"] == str(task)} <= {"OWNER-CONFIRMED"}
    r = await client.post(f"/api/v2/tasks/{task}/ask-status", headers=H)
    assert r.status_code == 200, r.text
    assert (await _row(app, "select nudge_count from tasks where id = %s", task))["nudge_count"] == 1  # M2
    nudge = r.json()["task_id"]
    await _exec(app, "update tasks set result_excerpt = 'Uploaded now.' where id = %s", nudge)
    await _exec(app, "update message_commands set state = 'acknowledged' where id = "
                     "(select message_command_id from tasks where id = %s)", nudge)
    async with app.state.pool.connection() as conn:
        cmd = await worker._command(conn, str((await _row(app, "select message_command_id from tasks where id = %s",
                                                          nudge))["message_command_id"]))
        await worker._track(conn, cmd, "replied")
    t = await _row(app, "select tracker_state, done_by, stuck_reason from tasks where id = %s", task)
    assert t == {"tracker_state": "replied", "done_by": None, "stuck_reason": None}
    out = await agent_tools.call_tool(ctx, "mark_instruction", {"instruction_id": f"T:{task}", "state": "done"})
    assert out.get("ok") is True, out  # The orchestrator can record the agent's new answer
    a = await _board_agent(app, ctx.user_id)
    assert a["last_update"]["status_check"] is True and a["last_update"]["task_id"] == nudge  # M8


# --- Release 3.3 Task 1: the planner in config without the gates (Review Focus 4) ------------------------------------------

PLANNER_ID, PLANNER_URL = "hermes-planner-board", "https://planner-box.corp-tailnet.example:8642"


@pytest.fixture
async def planner(app, online, monkeypatch):
    """Remy as a fourth main agent with send_verified false, next to Wren; removed again afterwards."""
    from uacc.registry import Registry, sync_config
    base = app.state.registry.integration(IID)
    secret = next(p["secret_ref"] for p in base["profiles"] if p["key"] == PKEY)
    entry = {"id": PLANNER_ID, "runtime_kind": "hermes", "display_name": "Remy", "host": "planner-box", "operator": "Remy",
             "base_url": PLANNER_URL, "pinned_version": "0.23.0", "use_profile_prefix": False, "send_verified": False,
             "main_profile": "default",
             "profiles": [{"key": "default", "display_name": "Remy", "role": None, "secret_ref": secret}]}
    await sync_config(app.state.pool, [entry])
    monkeypatch.setattr(app.state, "registry", Registry([base, entry]))
    yield entry
    async with app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("delete from proposals where integration_id = %s", (PLANNER_ID,))
        await conn.execute("delete from profiles where integration_id = %s", (PLANNER_ID,))
        await conn.execute("delete from integrations where id = %s", (PLANNER_ID,))


async def test_board_planner_unverified(app, client, signed_in, planner, ctx, monkeypatch):
    import asyncio
    from uacc import registry

    async def tailnet(host, port, *a, **kw):
        return [(2, 1, 6, "", ("100.101.102.103", port))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", tailnet)
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{PLANNER_URL}/health").respond(json={"status": "ok", "platform": "hermes-agent", "version": "0.23.0"})
        router.get(f"{PLANNER_URL}/v1/capabilities").respond(json={"features": {}, "endpoints": {}})
        assert (await registry.probe(app.state.pool, app.state.registry, app.state.hermes, PLANNER_ID))["connectivity"] \
            == "online"
    async with app.state.pool.connection() as conn:
        out = await board.build(conn, app.state.registry, scope.owner_viewer(signed_in["user_id"]), datetime.now(UTC))
    assert [a["name"] for a in out["agents"]] == ["Remy", "Wren"]
    card = out["agents"][0]
    assert card["online"]["state"] == "online"  # Online can be green
    assert card["can_send"]["ok"] is False and card["can_send"]["reason"] == "Sending not enabled in config"

    # the orchestrator's message_agent is refused before any card is made
    ctx.registry = app.state.registry
    refused = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Remy", "title": "Draft the plan",
                                                                 "message": "Draft next week's plan"})
    assert "error" in refused and "not enabled" in refused["error"], refused
    # a message_agent card for the planner (as one made before the gate closed) cannot be approved
    nonce = pysecrets.token_urlsafe(24)
    async with app.state.pool.connection() as conn:
        card_id = (await (await conn.execute(
            """insert into proposals (user_id, turn_id, integration_id, profile_key, title, instructions, rationale,
                   nonce_hash, nonce_ciphertext, status, expires_at, effect, thread_id)
               values (%s, %s, %s, 'default', 'Draft the plan', 'Draft next week''s plan', '', %s, %s, 'proposed',
                       now() + interval '1 hour', 'internal', %s) returning id""",
            (signed_in["user_id"], ctx.turn_id, PLANNER_ID, proposal_routes.nonce_hash(nonce), vault.encrypt(nonce),
             ctx.thread_id))).fetchone())["id"]
    r = await client.post(f"/api/v2/proposals/{card_id}/approve", headers=H, json={"nonce": nonce})
    assert r.status_code == 409, r.text
    assert "not enabled" in r.text
    assert not await _row(app, "select 1 from tasks where proposal_id = %s", card_id)
