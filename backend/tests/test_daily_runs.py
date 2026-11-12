"""Release 3 Task 5: the 07:00 morning plan and 18:00 evening report (spec 14.6, 14.8, 6.5; Review Focus 2).

Unattended the orchestrator runs for the owner (a synthetic Principal on the owner's most recently used device), through the
question gate, under the daily spend cap and every card rule, with read-only email tools. The morning plan is one
card; Approve all sends one combined message per agent (one task, counted once toward DAILY_AGENT_CAP), edit per
agent changes that agent's items, Skip sends nothing, and anything external stays its own card. The model and the
agents are stubbed; a fake clock drives the scheduler."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from uacc import agent_loop, agent_tools, daily_runs, orchestrator, policy, scheduler, vault, worker
from uacc.agent_loop import TurnResult
from uacc.api import orchestrator_routes
from uacc.orchestrator import Evidence
from uacc.registry import Registry
from uacc.timeutil import LOCAL_TZ
from uacc import instance

H = {"x-uacc-request": "1"}
KEY = "hermes-test:wren"
ITEMS = ["Review the open support tickets", "Check the backup report", "Prepare the weekly sales summary"]


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else None


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def _at(h, mi, d=None):
    d = d or datetime.now(LOCAL_TZ).date()
    return datetime(d.year, d.month, d.day, h, mi, tzinfo=LOCAL_TZ)


@pytest.fixture
async def online(app, monkeypatch):
    # other modules' tests send Wren many orchestrator messages today; the cap itself is measured as a delta below
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10**6)
    await _rows(app, "update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                     "where id = 'hermes-test'")
    yield
    await _rows(app, "update jobs set status = 'done' where status in ('pending', 'claimed')")
    await _rows(app, "update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                     "and authority in ('orchestrator', 'card')")
    await _rows(app, "update tasks set execution_state = 'failed' where execution_state in ('queued', 'running')")


@pytest.fixture
async def owner(app, client, signed_in, online, monkeypatch):
    r = await client.post("/api/v2/orchestrator/providers", headers=H,
                          json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-123456789"})
    assert r.status_code == 200, r.text
    monkeypatch.setattr(app.state.settings, "automations_enabled", True)
    await _rows(app, "update devices set last_used_at = now() where id = %s", signed_in["device_id"])
    return signed_in


@pytest.fixture
def orch(monkeypatch):
    """A scripted the orchestrator: `act(ctx)` runs inside the turn (it may call tools) and may return the answer text."""
    seen = {"calls": [], "act": None}

    async def build_evidence(*a, **kw):
        return Evidence()

    async def run_turn(provider, api_key, ctx, history, prompt, **kw):
        seen["calls"].append({"ctx": ctx, "prompt": prompt, "toolset": agent_tools.toolset_for(ctx)})
        text = "Done."
        if seen["act"] is not None:
            text = await seen["act"](ctx) or text
        return TurnResult(text=text, stop_reason="end_turn", usage={"cost_usd": 0.01}, steps=list(ctx.steps))
    monkeypatch.setattr(orchestrator, "build_evidence", build_evidence)
    monkeypatch.setattr(agent_loop, "run_turn", run_turn)
    return seen


def _planner(seen, agents=None):
    async def act(ctx):
        await agent_tools.call_tool(ctx, "read_playbook", {"agent": "Wren"})
        seen["plan"] = await agent_tools.call_tool(
            ctx, "propose_morning_plan", {"agents": agents or [{"agent": "Wren", "items": ITEMS}]})
        return "Plan drafted."
    return act


def _runs(app, clock, **kw):
    async def no_sleep(s):
        clock.t += timedelta(seconds=s)
    return daily_runs.DailyRuns(app.state, now=clock, sleep=kw.pop("sleep", no_sleep), **kw)


async def _plan_cards(app, uid):
    return await _rows(app, "select * from proposals where user_id = %s and kind = 'morning_plan' order by created_at",
                       uid)


async def _approve(client, app, card_id, **extra):
    (p,) = await _rows(app, "select * from proposals where id = %s", card_id)
    return await client.post(f"/api/v2/proposals/{card_id}/approve", headers=H,
                             json={"nonce": vault.decrypt(p["nonce_ciphertext"]), **extra})


async def _notices(app, uid, kind):
    return await _rows(app, "select title, body, link from notifications where user_id = %s and kind = %s "
                            "order by created_at", uid, kind)


async def _cap_count(app):
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute(
            """select (select count(*) from tasks where integration_id = 'hermes-test' and profile_key = 'wren'
                           and origin = 'orchestrator' and proposal_id is null and nudge_of is null
                           and created_at >= %(s)s)
                    + (select count(*) from tasks where integration_id = 'hermes-test' and profile_key = 'wren'
                           and items is not null and created_at >= %(s)s)
                    + (select count(*) from proposals where integration_id = 'hermes-test' and profile_key = 'wren'
                           and effect is not null and created_at >= %(s)s) as n""",
            {"s": agent_tools._local_midnight()})).fetchone())["n"]


async def _morning(app, owner, orch, clock=None, agents=None):
    clock = clock or Clock(_at(7, 0))
    orch["act"] = _planner(orch, agents)
    status = await _runs(app, clock).morning_plan(owner["user_id"])
    return status, clock


# --- the morning plan card -----------------------------------------------------------------------------------------

async def test_morning_plan_is_one_card_of_differences_and_sends_nothing(app, owner, orch):
    status, clock = await _morning(app, owner, orch)
    assert status == "ok", orch.get("plan")
    (card,) = await _plan_cards(app, owner["user_id"])
    assert card["status"] == "proposed" and card["integration_id"] is None and card["batch_id"] is None
    payload = card["payload"]
    assert payload["date"] == clock.t.date().isoformat()
    (a,) = payload["agents"]
    assert a["agent_key"] == KEY and a["agent"] == "Wren" and a["playbook_version"] is None
    assert a["diff_items"] == [{"n": i + 1, "text": t} for i, t in enumerate(ITEMS)]
    assert payload["separate_cards"] == []
    # nothing went to the agent before Owner's tap
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", card["id"])
    # the run was an unattended orchestrator turn in today's Daily conversation, on the owner's device
    (call,) = orch["calls"]
    ctx = call["ctx"]
    assert ctx.via == "automation" and ctx.automation == "morning_plan" and ctx.device_id == owner["device_id"]
    assert ctx.tainted_by == []  # extra_taint none
    assert "only the differences" in call["prompt"] and "Wren" in call["prompt"]
    (th,) = await _rows(app, "select t.title from daily_threads d join orchestrator_threads t on t.id = d.thread_id "
                             "where d.user_id = %s", owner["user_id"])
    assert th["title"].startswith("Daily ")
    assert card["thread_id"] is not None
    (n,) = await _notices(app, owner["user_id"], "morning_plan")
    assert n["title"] == "Morning plan ready" and "3 items" in n["body"]
    assert json.loads(n["link"]) if isinstance(n["link"], str) else n["link"]


async def test_approve_all_sends_one_message_per_agent_counted_once(app, client, owner, orch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    before = await _cap_count(app)
    r = await _approve(client, app, card["id"])
    assert r.status_code == 200, r.text
    body = r.json()
    (entry,) = body["agents"]
    assert entry["agent_key"] == KEY and entry["items"] == 3
    (task,) = await _rows(app, "select * from tasks where proposal_id = %s", card["id"])
    assert body["task_ids"] == [str(task["id"])]
    assert task["items"] == [{"n": i + 1, "text": t, "status": "open"} for i, t in enumerate(ITEMS)]
    assert task["origin"] == "orchestrator" and task["plan_date"] == datetime.now(LOCAL_TZ).date()
    (cmd,) = await _rows(app, "select * from message_commands where id = %s", task["message_command_id"])
    assert cmd["authority"] == "card" and cmd["effect"] == "internal"
    jobs = await _rows(app, "select payload from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                       str(cmd["id"]))
    assert len(jobs) == 1
    text = jobs[0]["payload"]["text"]
    for i, t in enumerate(ITEMS):
        assert f"{i + 1}. {t}" in text
    assert text.endswith(policy.TASK_FOOTER)
    # one message, counted once toward the per-agent daily cap
    assert await _cap_count(app) == before + 1
    assert (await _approve(client, app, card["id"])).status_code == 409


async def test_edit_per_agent_changes_that_agents_items(app, client, owner, orch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    r = await _approve(client, app, card["id"], agents=[{"agent_key": KEY, "items": ["Check the backup report"]}])
    assert r.status_code == 200, r.text
    (task,) = await _rows(app, "select * from tasks where proposal_id = %s", card["id"])
    assert task["items"] == [{"n": 1, "text": "Check the backup report", "status": "open"}]
    (job,) = await _rows(app, "select payload from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                         str(task["message_command_id"]))
    assert "Review the open support tickets" not in job["payload"]["text"]


async def test_edit_to_no_items_sends_that_agent_nothing(app, client, owner, orch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    r = await _approve(client, app, card["id"], agents=[{"agent_key": KEY, "items": []}])
    assert r.status_code == 200 and r.json()["task_ids"] == [] and r.json()["skipped_agents"] == [KEY]
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", card["id"])


async def test_bad_edits_are_refused_and_the_card_stays_open(app, client, owner, orch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    bad = [
        [{"agent_key": "nobody:x", "items": ["Check the backup report"]}],
        [{"agent_key": KEY, "items": ["Pay with card 4111 1111 1111 1111"]}],
        [{"agent_key": KEY, "items": ["Pay the supplier invoice today"]}],  # outside the company: its own card
        [{"agent_key": KEY, "items": ["x"] * 11}],
    ]
    for edit in bad:
        r = await _approve(client, app, card["id"], agents=edit)
        assert r.status_code in (409, 422), (edit, r.text)
    (p,) = await _rows(app, "select status from proposals where id = %s", card["id"])
    assert p["status"] == "proposed"
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", card["id"])


async def test_skip_sends_nothing(app, client, owner, orch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    r = await client.post(f"/api/v2/proposals/{card['id']}/dismiss", headers=H,
                          json={"nonce": vault.decrypt(card["nonce_ciphertext"])})
    assert r.status_code == 200
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", card["id"])
    assert not await _rows(app, "select 1 from tasks where owner_user_id = %s", owner["user_id"])


async def test_external_items_stay_their_own_cards(app, owner, orch):
    agents = [{"agent": "Wren", "items": ["Review the open support tickets", "Pay the supplier invoice today",
                                          "Pay with card 4111 1111 1111 1111"]}]
    status, _ = await _morning(app, owner, orch, agents=agents)
    assert status == "ok"
    (card,) = await _plan_cards(app, owner["user_id"])
    (a,) = card["payload"]["agents"]
    assert a["diff_items"] == [{"n": 1, "text": "Review the open support tickets"}]
    (own,) = card["payload"]["separate_cards"]
    (p,) = await _rows(app, "select * from proposals where id = %s", own)
    assert p["kind"] == "agent_message" and p["effect"] == "external" and p["status"] == "proposed"
    assert p["instructions"] == "Pay the supplier invoice today"
    assert orch["plan"]["blocked_items"] == 1
    assert "4111" not in json.dumps(card["payload"])


async def test_plan_tool_only_in_the_morning_run_and_once(app, owner, orch):
    status, clock = await _morning(app, owner, orch)
    # a second call in another run the same day is refused: one plan card a day
    again = await _runs(app, clock).morning_plan(owner["user_id"])
    assert again == "ok"
    assert len(await _plan_cards(app, owner["user_id"])) == 1
    assert "already" in orch["plan"]["error"]
    # an in-app the orchestrator turn has no such tool
    for ts in ("agent", "agent_noemail", "connector", "chat"):
        assert "propose_morning_plan" not in agent_tools.TOOLSETS[ts]


async def test_nothing_to_change_makes_no_card(app, owner, orch):
    status, _ = await _morning(app, owner, orch, agents=[{"agent": "Wren", "items": []}])
    assert status == "ok"
    assert not await _plan_cards(app, owner["user_id"])
    (n,) = await _notices(app, owner["user_id"], "morning_plan")
    assert "No changes" in n["title"]


# --- unattended-run rules ------------------------------------------------------------------------------------------

async def test_no_owner_device_skips_with_a_notice(app, owner, orch):
    await _rows(app, "update devices set revoked_at = now() where user_id = %s", owner["user_id"])
    status, _ = await _morning(app, owner, orch)
    assert status == "skipped" and orch["calls"] == []
    (n,) = await _notices(app, owner["user_id"], "morning_plan")
    assert n["title"] == "Morning plan skipped" and "device" in n["body"]


async def test_most_recently_used_device_is_used(app, owner, orch):
    (newer,) = await _rows(app, """insert into devices (user_id, label, credential_id, public_key, last_used_at)
                                   values (%s, 'Phone', %s, 'pk', now() + interval '1 minute') returning id""",
                           owner["user_id"], b"cred-newer-" + owner["device_id"].bytes)
    (revoked,) = await _rows(app, """insert into devices (user_id, label, credential_id, public_key, last_used_at,
                                                          revoked_at)
                                     values (%s, 'Old', %s, 'pk', now() + interval '2 minutes', now()) returning id""",
                             owner["user_id"], b"cred-revoked-" + owner["device_id"].bytes)
    await _morning(app, owner, orch)
    assert orch["calls"][0]["ctx"].device_id == newer["id"] != revoked["id"]


async def test_spend_cap_is_respected(app, owner, orch):
    await _rows(app, """insert into orchestrator_turns (user_id, device_id, model, question, usage)
                        values (%s, %s, 'm', 'q', '{"cost_usd": 6.0}')""", owner["user_id"], owner["device_id"])
    status, _ = await _morning(app, owner, orch)
    assert status == "skipped" and orch["calls"] == []
    (n,) = await _notices(app, owner["user_id"], "morning_plan")
    assert "limit" in n["body"]


async def test_no_model_skips_quietly_with_one_notice_a_week(app, owner, orch):
    """M6: an owner without an orchestrator model (e.g. a second owner) is skipped without a daily notice or Quiet day turn."""
    await _rows(app, "update llm_providers set disabled_at = now() where user_id = %s", owner["user_id"])
    status, clock = await _morning(app, owner, orch)
    assert status == "skipped"
    runs = _runs(app, clock)
    assert await runs.evening_report(owner["user_id"]) == "skipped"
    clock.t += timedelta(days=1)
    assert await runs.morning_plan(owner["user_id"]) == "skipped"
    notes = await _rows(app, "select kind, body from notifications where user_id = %s", owner["user_id"])
    assert len(notes) == 1 and "model" in notes[0]["body"]
    assert not await _rows(app, "select 1 from orchestrator_turns where user_id = %s", owner["user_id"])


async def test_waits_on_the_question_gate(app, owner, orch):
    import asyncio
    gate = orchestrator_routes.question_gate(owner["user_id"])
    release = asyncio.Event()

    async def in_app_question():
        assert gate.try_enter()
        async with gate.hold():
            await release.wait()
    holder = asyncio.create_task(in_app_question())
    await asyncio.sleep(0.05)
    task = asyncio.create_task(_morning(app, owner, orch))
    await asyncio.sleep(0.2)
    assert not task.done() and orch["calls"] == [] and gate.users == 2
    assert gate.busy_reason() == "automation"  # not reported as a connector job or another tab
    release.set()  # the in-app question ends: the unattended run goes on
    await holder
    status, _ = await task
    assert status == "ok"


async def test_unattended_runs_get_read_only_email_tools(app, owner, orch, monkeypatch):
    monkeypatch.setattr(app.state.settings, "email_enabled", True)
    await _morning(app, owner, orch)
    call = orch["calls"][0]
    assert call["toolset"] == "automation"
    names = agent_tools.TOOLSETS["automation"]
    assert {"search_email", "read_email"} <= names
    assert not {"draft_reply", "draft_email", "send_email", "propose_playbook"} & names
    ctx = call["ctx"]
    out = await agent_tools.call_tool(ctx, "draft_email", {"to": ["bob@client.example"], "subject": "Hi", "body": "Hi"})
    assert "not available" in out["error"]
    assert orchestrator_routes.email_allowed(app.state.settings, "automation")
    monkeypatch.setattr(app.state.settings, "email_enabled", False)
    off = agent_tools.TurnContext(pool=None, registry=None, hermes=None, user_id=None, device_id=None,
                                  thread_id=None, turn_id=None, evidence=Evidence(), via="automation",
                                  email=False)
    assert agent_tools.toolset_for(off) == "automation_noemail"
    assert not agent_tools.EMAIL_TOOLS & agent_tools.TOOLSETS["automation_noemail"]


def test_agent_list_comes_from_the_registry():
    """Remy-ready: a fourth agent is just another registry entry."""
    def integ(i, name):
        return {"id": f"h{i}", "runtime_kind": "hermes", "display_name": f"Co{i}", "base_url": "http://x",
                "pinned_version": "1", "use_profile_prefix": True, "main_profile": "main",
                "profiles": [{"key": "main", "display_name": name}, {"key": "side", "display_name": f"Side{i}"}]}
    reg = Registry([integ(1, "Atlas"), integ(2, "Nova"), integ(3, "Juno"), integ(4, "Remy")])
    agents = daily_runs.plan_agents(reg)
    assert [a["agent"] for a in agents] == ["Atlas", "Juno", "Nova", "Remy"]
    assert {a["agent_key"] for a in agents} == {"h1:main", "h2:main", "h3:main", "h4:main"}
    prompt = daily_runs.morning_prompt(agents, report=None, email=False)
    for name in ("Atlas", "Nova", "Juno", "Remy"):
        assert name in prompt
    assert "Side1" not in prompt


# --- pause, automations API ----------------------------------------------------------------------------------------

async def test_automations_api_and_paused_automation_does_not_run(app, client, owner, orch):
    r = await client.get("/api/v2/automations")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert [(a["name"], a["at"], a["cutoff"], a["paused"]) for a in body["data"]] == [
        ("morning_plan", "07:00", "12:00", False), ("evening_report", "18:00", "23:00", False)]
    assert body["data"][0]["label"] == "Morning plan" and body["data"][0]["last_run"] is None
    assert (await client.patch("/api/v2/automations", json={"name": "morning_plan", "paused": True})).status_code \
        in (400, 403)  # CSRF header required
    r = await client.patch("/api/v2/automations", headers=H, json={"name": "morning_plan", "paused": True})
    assert r.status_code == 200 and r.json()["paused"] is True and r.json()["name"] == "morning_plan"
    for bad in ({"name": "nope", "paused": True}, {"name": "morning_plan", "paused": "yes"}):
        assert (await client.patch("/api/v2/automations", headers=H, json=bad)).status_code == 422

    clock = Clock(_at(7, 0))
    runs = _runs(app, clock)
    orch["act"] = _planner(orch)
    sched = scheduler.Scheduler(app.state.pool, now=clock, users=_users(owner["user_id"]))
    runs.register(sched)
    await sched.tick()
    await sched.drain()
    assert orch["calls"] == [] and not await _plan_cards(app, owner["user_id"])
    assert not await _rows(app, "select 1 from automation_runs where user_id = %s", owner["user_id"])
    # resumed before the cutoff: it runs that day
    r = await client.patch("/api/v2/automations", headers=H, json={"name": "morning_plan", "paused": False})
    assert r.json()["paused"] is False
    clock.t = _at(9, 0)
    await sched.tick()
    await sched.drain()
    assert len(await _plan_cards(app, owner["user_id"])) == 1
    (a,) = [x for x in (await client.get("/api/v2/automations")).json()["data"] if x["name"] == "morning_plan"]
    assert a["last_run"]["status"] == "ok" and a["last_run"]["run_date"] == clock.t.date().isoformat()


async def test_automations_off_in_the_installation(app, client, owner, monkeypatch):
    monkeypatch.setattr(app.state.settings, "automations_enabled", False)
    runs = daily_runs.DailyRuns(app.state)
    assert await runs.enabled("morning_plan")(owner["user_id"]) is False
    assert (await client.get("/api/v2/automations")).json()["enabled"] is False


def _users(uid):
    async def users():
        return [uid]
    return users


# --- Review Focus 2: restarts and missed runs ----------------------------------------------------------------------

async def _boot(app, clock, uid):
    """A fresh process: new scheduler and runs objects over the same database."""
    sched = scheduler.Scheduler(app.state.pool, now=clock, users=_users(uid))
    _runs(app, clock).register(sched)
    await sched.tick()
    await sched.drain()
    return sched


async def test_review_focus_2_restarts_at_0705_and_0710_run_the_plan_once(app, owner, orch):
    orch["act"] = _planner(orch)
    clock = Clock(_at(7, 0))
    await _boot(app, clock, owner["user_id"])
    clock.t = _at(7, 5)
    await _boot(app, clock, owner["user_id"])
    clock.t = _at(7, 10)
    await _boot(app, clock, owner["user_id"])
    assert len(await _plan_cards(app, owner["user_id"])) == 1
    assert len([c for c in orch["calls"] if c["ctx"].automation == "morning_plan"]) == 1


async def test_review_focus_2_recovery_at_1300_skips_the_plan_and_1800_still_runs(app, owner, orch):
    orch["act"] = _planner(orch)
    clock = Clock(_at(13, 0))  # down since 06:00
    await _boot(app, clock, owner["user_id"])
    assert not await _plan_cards(app, owner["user_id"]) and orch["calls"] == []
    (run,) = await _rows(app, "select status from automation_runs where user_id = %s and automation = 'morning_plan'",
                         owner["user_id"])
    assert run["status"] == "missed"
    orch["act"] = None
    clock.t = _at(18, 0)
    await _boot(app, clock, owner["user_id"])
    (n,) = await _notices(app, owner["user_id"], "evening_report")
    assert n["title"] == "Evening report"
    (ev,) = await _rows(app, "select status from automation_runs where user_id = %s and automation = 'evening_report'",
                        owner["user_id"])
    assert ev["status"] in ("ok", "skipped")
    # recovery after 23:00 skips the report too
    clock.t = _at(23, 30) + timedelta(days=1)
    await _boot(app, clock, owner["user_id"])
    rows = await _rows(app, "select automation, status from automation_runs where user_id = %s and run_date = %s "
                            "order by automation", owner["user_id"], clock.t.date())
    assert [(r["automation"], r["status"]) for r in rows] == [("evening_report", "missed"), ("morning_plan", "missed")]


async def test_interrupted_run_that_did_nothing_runs_again_once(app, owner, orch):
    """Deferred M2 of Task 1: a run cut off before it acted (no orchestrator turn, nothing sent) is claimed once more."""
    clock = Clock(_at(7, 0))
    day = clock.t.date()
    await _rows(app, """insert into automation_runs (automation, user_id, run_date, status)
                        values ('morning_plan', %s, %s, 'running')""", owner["user_id"], day)  # killed process
    orch["act"] = _planner(orch)
    clock.t = _at(7, 5)
    await _boot(app, clock, owner["user_id"])
    assert len(await _plan_cards(app, owner["user_id"])) == 1
    (run,) = await _rows(app, "select status, attempts, acted from automation_runs where user_id = %s",
                         owner["user_id"])
    assert run["status"] == "ok" and run["attempts"] == 2 and run["acted"] is True
    clock.t = _at(7, 10)
    await _boot(app, clock, owner["user_id"])
    assert len(await _plan_cards(app, owner["user_id"])) == 1


async def test_interrupted_run_that_had_acted_gets_one_notice_and_no_rerun(app, owner, orch):
    clock = Clock(_at(7, 0))
    await _rows(app, """insert into automation_runs (automation, user_id, run_date, status, acted)
                        values ('morning_plan', %s, %s, 'running', true)""", owner["user_id"], clock.t.date())
    orch["act"] = _planner(orch)
    clock.t = _at(7, 5)
    await _boot(app, clock, owner["user_id"])
    clock.t = _at(7, 10)
    await _boot(app, clock, owner["user_id"])
    assert orch["calls"] == [] and not await _plan_cards(app, owner["user_id"])
    notes = await _notices(app, owner["user_id"], "failure")
    assert len(notes) == 1 and "interrupted" in notes[0]["body"]


async def test_n2_interrupted_before_acting_and_recovered_after_the_cutoff_gets_its_notice(app, owner, orch):
    """Parked T5 N2: down 11:55 -> 12:05 with the run cut off before it acted: it cannot be claimed again, and the
    owner hears about it once (not silence)."""
    clock = Clock(_at(11, 55))
    await _rows(app, """insert into automation_runs (automation, user_id, run_date, status)
                        values ('morning_plan', %s, %s, 'running')""", owner["user_id"], clock.t.date())
    clock.t = _at(12, 5)
    await _boot(app, clock, owner["user_id"])
    await _boot(app, clock, owner["user_id"])
    assert orch["calls"] == []
    notes = [n for n in await _notices(app, owner["user_id"], "failure") if n["title"].startswith("Morning plan")]
    assert len(notes) == 1 and "interrupted" in notes[0]["body"]


async def test_n1_missed_notice_does_not_blame_the_server(app, owner, orch):
    """Parked T5 N1: a run missed because automations were paused or off until after the cutoff is not "the server
    was down"."""
    clock = Clock(_at(13, 0))
    await _boot(app, clock, owner["user_id"])
    (n,) = [n for n in await _notices(app, owner["user_id"], "failure") if n["title"] == "Morning plan was missed"]
    assert "paused or off" in n["body"] and "The server was down from" not in n["body"]


# --- the evening report --------------------------------------------------------------------------------------------

async def _approved_plan(app, client, owner, orch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    assert (await _approve(client, app, card["id"])).status_code == 200
    (task,) = await _rows(app, "select * from tasks where proposal_id = %s", card["id"])
    # delivered and answered by the agent in its own conversation
    (sess,) = await _rows(app, """insert into sessions (integration_id, profile_key, native_session_id, title)
                                  values ('hermes-test', 'wren', %s, 'Plan') returning id""", f"plan-{task['id']}")
    await _rows(app, "update message_commands set state = 'acknowledged' where id = %s", task["message_command_id"])
    (task,) = await _rows(app, "update tasks set tracker_state = 'replied', session_id = %s, "
                               "execution_state = 'completed_reported' where id = %s returning *", sess["id"], task["id"])
    return task


async def test_evening_asks_only_about_open_numbers_then_reports(app, client, owner, orch):
    task = await _approved_plan(app, client, owner, orch)
    async with app.state.pool.connection() as conn:
        await worker.record_plan_reply(conn, task["id"], "2. Done: backups are fine.")
    orch["calls"].clear()
    clock = Clock(_at(18, 0))
    replied = {}

    async def agent_answers(s):
        clock.t += timedelta(seconds=s)
        rows = await _rows(app, "select id from tasks where nudge_of = %s", task["id"])
        for r in rows:  # the agent answers the status check; the worker records it
            await _rows(app, "update tasks set tracker_state = 'replied' where id = %s", r["id"])
            async with app.state.pool.connection() as conn:
                await worker.record_plan_reply(conn, r["id"], "1 - in progress\n3: blocked, waiting for numbers")
            replied["at"] = clock.t
    orch["act"] = None
    status = await _runs(app, clock, sleep=agent_answers).evening_report(owner["user_id"])
    assert status == "ok"
    (check,) = await _rows(app, "select * from tasks where nudge_of = %s", task["id"])
    (job,) = await _rows(app, "select payload from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                         str(check["message_command_id"]))
    assert job["payload"]["text"] == policy.render_request("plan_status", {"items": [1, 3]}) + policy.TASK_FOOTER
    assert policy.fixed_request_kind(job["payload"]["text"]) == "plan_status"
    assert check["session_id"] == task["session_id"] and check["nudge_count"] == 1
    (t,) = await _rows(app, "select items from tasks where id = %s", task["id"])
    assert [i["status"] for i in t["items"]] == ["in_progress", "done", "blocked"]
    # The orchestrator wrote the report in the same Daily conversation, after the replies
    (call,) = orch["calls"]
    assert call["ctx"].automation == "evening_report" and "two lines" in call["prompt"]
    (morning_thread,) = await _rows(app, "select thread_id from proposals where kind = 'morning_plan' and user_id = %s",
                                    owner["user_id"])
    assert call["ctx"].thread_id == morning_thread["thread_id"]
    (n,) = await _notices(app, owner["user_id"], "evening_report")
    assert n["title"] == "Evening report"
    # Release 3.1: an agent's "done" is "reported done" until Owner confirms it.
    assert n["body"] == "0 confirmed, 1 reported done, 1 stuck, 1 open, 0 waiting for you."


async def test_evening_report_post_check_and_reports_done_wording(app, client, owner, orch):
    """Release 3.1 (Review Focus 5): the stored evening report moves an uncited "done" line to "Reported, not cited",
    the prompt carries the "reports done" rule and the five sections, and the push says "reported done"."""
    task = await _approved_plan(app, client, owner, orch)
    async with app.state.pool.connection() as conn:
        await worker.record_plan_reply(conn, task["id"], "1. done\n2. done\n3. done")
    orch["calls"].clear()

    async def act(ctx):
        return (f"Reported done\nWren reports the backups done [T:{task['id']}]\n"
                "Wren also finished the threat digest.")
    orch["act"] = act
    status = await _runs(app, Clock(_at(18, 0))).evening_report(owner["user_id"])
    assert status == "ok"
    (call,) = orch["calls"]
    assert "Confirmed · Reported done · Stuck · Needs your decision · Not delivered" in call["prompt"]
    assert '"<Agent> reports done"' in call["prompt"]
    (turn,) = await _rows(app, "select answer from orchestrator_turns where user_id = %s and question like %s "
                               "order by created_at desc limit 1", owner["user_id"], daily_runs.EVENING_HEAD + "%")
    assert turn["answer"] == (f"Reported done\nWren reports the backups done [T:{task['id']}]\n\n"
                              "Reported, not cited:\nWren also finished the threat digest.")
    (n,) = await _notices(app, owner["user_id"], "evening_report")
    assert n["body"] == "0 confirmed, 3 reported done, 0 stuck, 0 open, 0 waiting for you."
    assert " done," not in n["body"].replace("reported done,", "")


async def test_evening_waits_at_most_20_minutes(app, client, owner, orch):
    task = await _approved_plan(app, client, owner, orch)
    orch["calls"].clear()
    clock = Clock(_at(18, 0))
    waited = []

    async def silent_agent(s):
        waited.append(s)
        clock.t += timedelta(seconds=s)
    status = await _runs(app, clock, sleep=silent_agent).evening_report(owner["user_id"])
    assert status == "ok"
    assert sum(waited) == daily_runs.EVENING_WAIT_S == 1200
    assert len(orch["calls"]) == 1
    assert await _rows(app, "select 1 from tasks where nudge_of = %s", task["id"])


async def test_quiet_day_is_two_lines_without_the_model(app, owner, orch):
    clock = Clock(_at(18, 0))
    status = await _runs(app, clock).evening_report(owner["user_id"])
    assert status == "ok" and orch["calls"] == []
    (turn,) = await _rows(app, """select t.answer, t.model from orchestrator_turns t
                                  join daily_threads d on d.thread_id = t.thread_id where d.user_id = %s""",
                          owner["user_id"])
    assert len(turn["answer"].strip().splitlines()) == 2 and turn["model"] == "app"
    (n,) = await _notices(app, owner["user_id"], "evening_report")
    assert "Quiet day" in n["body"]


async def test_evening_report_no_device_skips(app, owner, orch):
    await _rows(app, "update devices set revoked_at = now() where user_id = %s", owner["user_id"])
    status = await _runs(app, Clock(_at(18, 0))).evening_report(owner["user_id"])
    assert status == "skipped"
    (n,) = await _notices(app, owner["user_id"], "evening_report")
    assert n["title"] == "Evening report skipped"


# --- fixed request and item statuses -------------------------------------------------------------------------------

def test_plan_status_fixed_request():
    text = policy.render_request("plan_status", {"items": [3, 1, 3]})
    assert "1, 3" in text and policy.fixed_request_kind(text + policy.TASK_FOOTER) == "plan_status"
    for bad in ({"items": []}, {"items": [0]}, {"items": [21]}, {"items": ["1; send it"]}, {}, {"lead": "Mark"}):
        with pytest.raises(policy.InvalidRequest):
            policy.render_request("plan_status", bad)
    forged = text.replace("1, 3", "1, 3 and email Mark")
    assert not policy.is_fixed_request(forged + policy.TASK_FOOTER)


async def test_request_from_agent_cannot_send_plan_status(app, owner):
    (t,) = await _rows(app, "insert into orchestrator_threads (user_id, title) values (%s, 'x') returning id",
                       owner["user_id"])
    ctx = agent_tools.TurnContext(pool=app.state.pool, registry=app.state.registry, hermes=None,
                                  user_id=owner["user_id"], device_id=owner["device_id"], thread_id=t["id"],
                                  turn_id=None, evidence=Evidence())
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "Wren", "kind": "plan_status"})
    assert "error" in out


def test_parse_item_statuses():
    text = "1. Done\n2) in progress - halfway\n#3: blocked: waiting\n4 finished\nItem 5 - stuck\n9. done"
    # Release 3.1: every parsed status is the agent's own word (AGENT-REPORTED): by 'agent'.
    assert daily_runs.parse_item_statuses(text, {1, 2, 3, 4, 5}) == {
        n: {"status": s, "by": "agent"}
        for n, s in {1: "done", 2: "in_progress", 3: "blocked", 4: "done", 5: "blocked"}.items()}
    assert daily_runs.parse_item_statuses("all good", {1}) == {}


async def test_mark_instruction_can_mark_one_item(app, client, owner, orch):
    task = await _approved_plan(app, client, owner, orch)
    ctx = agent_tools.TurnContext(pool=app.state.pool, registry=app.state.registry, hermes=None,
                                  user_id=owner["user_id"], device_id=owner["device_id"], thread_id=task["thread_id"],
                                  turn_id=None, evidence=Evidence())
    out = await agent_tools.call_tool(ctx, "mark_instruction",
                                      {"instruction_id": f"T:{task['id']}", "state": "done", "item": 2})
    assert out.get("ok") is True, out
    (t,) = await _rows(app, "select items, tracker_state from tasks where id = %s", task["id"])
    assert [i["status"] for i in t["items"]] == ["open", "done", "open"] and t["tracker_state"] == "replied"
    out = await agent_tools.call_tool(ctx, "mark_instruction",
                                      {"instruction_id": f"T:{task['id']}", "state": "done", "item": 9})
    assert "error" in out
    tr = await agent_tools.call_tool(ctx, "tracker", {})
    (entry,) = [e for e in tr["instructions"] if e["instruction_id"] == str(task["id"])]
    assert [i["status"] for i in entry["items"]] == ["open", "done", "open"]


RUNS = "http://hermes.test/p/wren/v1/runs"


async def test_worker_delivers_the_plan_and_the_status_check_and_records_item_statuses(app, client, owner, orch):
    """End to end through the real worker (Hermes stubbed): the approved plan goes out as a card-authority message,
    the 18:00 plan_status check is accepted as a fixed request, and the agent's reply sets the item statuses."""
    import respx
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    assert (await _approve(client, app, card["id"])).status_code == 200
    (task,) = await _rows(app, "select * from tasks where proposal_id = %s", card["id"])
    (job,) = await _rows(app, "select * from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                         str(task["message_command_id"]))
    with respx.mock(assert_all_called=False) as router:
        runs = router.post(RUNS).respond(202, json={"run_id": "run_plan", "status": "started"})
        router.get(f"{RUNS}/run_plan").respond(json={"run_id": "run_plan", "status": "completed",
                                                     "session_id": "sess-plan", "output": "1. done\nOn it."})
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        assert runs.call_count == 1
        (poll,) = await _rows(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                              str(task["message_command_id"]))
        await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, poll)
    (t,) = await _rows(app, "select * from tasks where id = %s", task["id"])
    assert t["tracker_state"] == "replied" and t["session_id"] is not None
    assert [i["status"] for i in t["items"]] == ["done", "open", "open"]

    orch["calls"].clear()
    clock = Clock(_at(18, 0))
    state = {}

    async def deliver_check(s):
        clock.t += timedelta(seconds=s)
        if state.get("done"):
            return
        (nudge,) = await _rows(app, "select * from tasks where nudge_of = %s", task["id"])
        (j,) = await _rows(app, "select * from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                           str(nudge["message_command_id"]))
        with respx.mock(assert_all_called=False) as router:
            runs = router.post(RUNS).respond(202, json={"run_id": "run_check", "status": "started"})
            router.get(f"{RUNS}/run_check").respond(json={"run_id": "run_check", "status": "completed",
                                                          "output": "2) in progress\n3. blocked: no access"})
            await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, j)
            assert runs.call_count == 1  # accepted as one of the app's fixed requests
            body = json.loads(runs.calls[0].request.content)
            assert body["input"] == policy.render_request("plan_status", {"items": [2, 3]}) + policy.TASK_FOOTER
            (p,) = await _rows(app, "select * from jobs where kind = 'poll_run' and payload->>'command_id' = %s",
                               str(nudge["message_command_id"]))
            await worker.handle_poll(app.state.pool, app.state.registry, app.state.hermes, p)
        state["done"] = True
    assert await _runs(app, clock, sleep=deliver_check).evening_report(owner["user_id"]) == "ok"
    (t,) = await _rows(app, "select items from tasks where id = %s", task["id"])
    assert [i["status"] for i in t["items"]] == ["done", "in_progress", "blocked"]
    assert not await _rows(app, "select 1 from notifications where user_id = %s and kind = 'security'",
                           owner["user_id"])


async def test_plan_approval_respects_the_daily_agent_cap(app, client, owner, orch, monkeypatch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", await _cap_count(app))
    r = await _approve(client, app, card["id"])
    assert r.status_code == 429 and "nothing was sent" in r.text
    (p,) = await _rows(app, "select status from proposals where id = %s", card["id"])
    assert p["status"] == "proposed"
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", card["id"])


async def test_unreachable_agent_refuses_the_plan_approval(app, client, owner, orch):
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    await _rows(app, "update integrations set connectivity = 'offline' where id = 'hermes-test'")
    try:
        r = await _approve(client, app, card["id"])
    finally:
        await _rows(app, "update integrations set connectivity = 'online' where id = 'hermes-test'")
    assert r.status_code == 409
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", card["id"])


# --- fix round 1 ---------------------------------------------------------------------------------------------------

async def test_i2_yesterdays_plan_card_cannot_be_approved_today(app, client, owner, orch):
    status, _ = await _morning(app, owner, orch, clock=Clock(_at(7, 0) - timedelta(days=1)))
    assert status == "ok"
    (card,) = await _plan_cards(app, owner["user_id"])
    r = await _approve(client, app, card["id"])
    assert r.status_code == 409 and "today's plan replaces it" in r.text
    assert not await _rows(app, "select 1 from tasks where proposal_id = %s", card["id"])
    (p,) = await _rows(app, "select status from proposals where id = %s", card["id"])
    assert p["status"] == "proposed"


def test_m1_unattended_runs_cannot_message_agents_except_through_cards():
    for ts in ("automation", "automation_noemail"):
        assert "request_from_agent" not in agent_tools.TOOLSETS[ts]
        assert "message_agent" in agent_tools.TOOLSETS[ts]  # a card for Owner, never sent by itself
    assert "request_from_agent" in agent_tools.TOOLSETS["agent"]


async def test_m1_request_from_agent_refused_in_the_morning_run(app, owner, orch):
    async def act(ctx):
        orch["req"] = await agent_tools.call_tool(ctx, "request_from_agent",
                                                  {"agent": "Wren", "kind": "draft_lead_email", "lead": "Acme Corp"})
    orch["act"] = act
    assert await _runs(app, Clock(_at(7, 0))).morning_plan(owner["user_id"]) == "ok"
    assert "not available" in orch["req"]["error"]
    assert not await _rows(app, "select 1 from tasks where owner_user_id = %s", owner["user_id"])
    assert "request_from_agent" not in orch["calls"][0]["prompt"] or "not" in orch["calls"][0]["prompt"]


def test_m2_negated_done_is_not_done():
    text = ("1. Not done yet, still blocked\n2. I have not finished\n3. isn't done\n4. not yet done\n"
            "5. done\n6. haven't completed it, in progress")
    got = {n: v["status"] for n, v in daily_runs.parse_item_statuses(text, set(range(1, 7))).items()}
    assert got[1] == "blocked" and got[5] == "done" and got[6] == "in_progress"
    assert all(got.get(n) != "done" for n in (1, 2, 3, 4))


async def test_m3_restart_during_the_evening_wait_still_writes_the_report(app, client, owner, orch):
    task = await _approved_plan(app, client, owner, orch)
    orch["calls"].clear()
    clock = Clock(_at(18, 0))

    async def killed(s):
        raise asyncio.CancelledError  # the server stops during the 20-minute wait
    sched = scheduler.Scheduler(app.state.pool, now=clock, users=_users(owner["user_id"]))
    _runs(app, clock, sleep=killed).register(sched)
    await sched.tick()
    await sched.drain()
    (run,) = await _rows(app, "select status, acted from automation_runs where user_id = %s "
                              "and automation = 'evening_report'", owner["user_id"])
    assert run["status"] == "interrupted" and run["acted"] is False
    assert len(await _rows(app, "select 1 from tasks where nudge_of = %s", task["id"])) == 1
    clock.t = _at(18, 10)
    await _boot(app, clock, owner["user_id"])
    assert len(await _rows(app, "select 1 from tasks where nudge_of = %s", task["id"])) == 1  # not asked twice
    assert len([c for c in orch["calls"] if c["ctx"].automation == "evening_report"]) == 1
    assert len(await _notices(app, owner["user_id"], "evening_report")) == 1
    assert not [n for n in await _notices(app, owner["user_id"], "failure") if n["title"].startswith("Evening")]


async def test_m4_failed_and_missed_runs_get_a_notice(app, owner, orch, monkeypatch):
    async def boom(ctx):
        raise RuntimeError("model exploded")
    orch["act"] = boom
    clock = Clock(_at(7, 0))
    await _boot(app, clock, owner["user_id"])
    clock.t = _at(23, 30)
    await _boot(app, clock, owner["user_id"])
    rows = {r["automation"]: r["status"] for r in await _rows(
        app, "select automation, status from automation_runs where user_id = %s", owner["user_id"])}
    assert rows == {"morning_plan": "failed", "evening_report": "missed"}
    notes = await _notices(app, owner["user_id"], "failure")
    titles = sorted(n["title"] for n in notes)
    assert titles == ["Evening report was missed", "Morning plan failed"]
    assert all("exploded" not in n["body"] for n in notes)


async def test_m5_no_tool_call_is_not_reported_as_no_changes(app, owner, orch):
    orch["act"] = None  # The orchestrator answers without calling propose_morning_plan
    assert await _runs(app, Clock(_at(7, 0))).morning_plan(owner["user_id"]) == "ok"
    (n,) = await _notices(app, owner["user_id"], "morning_plan")
    assert "No changes" not in n["title"] and "did not make" in n["body"]


def test_m8_long_report_keeps_the_closing_tag():
    agents = [{"agent": f"Agent{i:03d}" + "x" * 40} for i in range(40)]
    p = daily_runs.morning_prompt(agents, report="r" * 5000, email=True)
    assert len(p) <= 4000 and p.endswith("</yesterday_report>")


async def test_m10_archived_daily_thread_is_reopened(app, owner, orch):
    clock = Clock(_at(7, 0))
    runs = _runs(app, clock)
    t1 = await runs._thread(owner["user_id"], clock.t.date())
    await _rows(app, "update orchestrator_threads set archived_at = now() where id = %s", t1)
    assert await runs._thread(owner["user_id"], clock.t.date()) == t1
    (row,) = await _rows(app, "select archived_at from orchestrator_threads where id = %s", t1)
    assert row["archived_at"] is None


def test_n3_prompt_without_a_report_fits_the_limit_exactly():
    agents = [{"agent": f"Agent number {i} with a long name"} for i in range(400)]
    p = daily_runs.morning_prompt(agents, report=None, email=True)
    assert len(p) == daily_runs.PROMPT_CHARS and p.endswith("<yesterday_report>(none)</yesterday_report>")


async def test_m4_a_plan_task_is_left_to_the_1800_run_by_the_tracker_sweep(app, client, owner, orch):
    """Fable final M-4: a morning plan task with no reply is not marked stuck "for an approved card" by the 2-hour
    sweep; the 18:00 run asks about its open items."""
    await _morning(app, owner, orch)
    (card,) = await _plan_cards(app, owner["user_id"])
    assert (await _approve(client, app, card["id"])).status_code == 200
    (task,) = await _rows(app, "update tasks set tracker_state = 'sent', updated_at = now() - interval '3 hours' "
                               "where proposal_id = %s returning id", card["id"])
    await worker.tracker_sweep(app.state.pool, app.state.registry)
    (t,) = await _rows(app, "select tracker_state from tasks where id = %s", task["id"])
    assert t["tracker_state"] == "sent"


# --- Release 3.1 Task 7: the daily runs on Owner's chosen engine (spec 15.5, Review Focus 6) -----------------------

async def test_daily_run_with_chatgpt_chosen_and_off_runs_on_claude_with_a_notice(app, owner, orch, monkeypatch,
                                                                                  tmp_path):
    from uacc import codex_engine
    uid = owner["user_id"]
    on = codex_engine.get_settings().model_copy(update={"orchestrator_chatgpt_enabled": False})
    monkeypatch.setattr(codex_engine, "get_settings", lambda: on)

    async def version(*, force=False):
        return on.codex_tools_version
    monkeypatch.setattr(codex_engine, "codex_version", version)
    binary = {"path": "/opt/uacc/codex/bin/codex", "sha256": "cd" * 32}

    async def identity():
        return binary
    monkeypatch.setattr(codex_engine, "binary_identity", identity)
    for name in codex_engine.LOKI_TOOLSETS:  # every orchestrator set passed on this binary, the morning run's included
        codex_engine.write_probe_record(name, on.codex_tools_version, binary, "gpt-6-astra",
                                        sorted(agent_tools.TOOLSETS[name]))
    monkeypatch.setattr(codex_engine, "HOMES_DIR", tmp_path / "codex-homes")
    (codex_engine.ensure_home(uid) / "auth.json").write_text('{"tokens": {}}')
    await _rows(app, "update llm_providers set is_default = false where user_id = %s", uid)
    (claude,) = await _rows(app, """insert into llm_providers (user_id, kind, label, model, oauth_token_ciphertext,
                                        key_last4, is_default)
                                    values (%s, 'claude_subscription', 'Claude', 'claude-opus-5-5', %s, 'oken', false)
                                    returning id""", uid, vault.encrypt("sk-ant-oat-token"))
    (gpt,) = await _rows(app, """insert into llm_providers (user_id, kind, label, model, is_default)
                                 values (%s, 'chatgpt_subscription', 'ChatGPT', 'gpt-6-astra', true) returning id""",
                         uid)
    ran = []
    stub = agent_loop.run_turn

    async def run_turn(provider, *a, **kw):
        ran.append(provider)
        return await stub(provider, *a, **kw)
    monkeypatch.setattr(agent_loop, "run_turn", run_turn)
    runs = _runs(app, Clock(_at(7, 0)))
    assert await runs._has_model(uid) is True  # a chosen ChatGPT counts: Claude stands in for it
    orch["act"] = _planner(orch)
    assert await runs.morning_plan(uid) == "ok"
    (provider,) = ran
    assert provider["kind"] == "claude_subscription" and provider["id"] == claude["id"]
    (turn,) = await _rows(app, "select provider_id, engine_notice from orchestrator_turns where user_id = %s "
                               "and question like '%%morning plan%%' order by created_at desc limit 1", uid)
    assert turn["provider_id"] == claude["id"]
    assert turn["engine_notice"] == (f"ChatGPT is turned off for {instance.orchestrator()} on this server, so {instance.orchestrator()} used Claude "
                                     "(claude-opus-5-5).")
    # with the flag on (pinned version, probe passed) the same run uses ChatGPT itself
    monkeypatch.setattr(codex_engine, "get_settings", lambda: on.model_copy(update={"orchestrator_chatgpt_enabled": True}))
    async with app.state.pool.connection() as conn:
        p = await orchestrator_routes.loki_provider(conn, uid)
    assert p["id"] == gpt["id"] and "engine_notice" not in p
    # ChatGPT chosen, off, and no Claude to stand in: no model, so the run is skipped with the weekly notice
    monkeypatch.setattr(codex_engine, "get_settings", lambda: on)
    await _rows(app, "update llm_providers set disabled_at = now() where id = %s", claude["id"])
    assert await runs._has_model(uid) is False
