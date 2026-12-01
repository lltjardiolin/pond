"""Release 3.4 Task 6 (spec 18.0, Review Focus 1): leads never reach Echo. Echo is a `webhook` agent (hosted outside the
company) and an outside-hosted sign-in account. With lead "Sam Carter" (company "Metro Region 4") saved, every path to
Echo refuses a text that names them or their company (code lead_name: any case, any spacing, whole words), whatever the
lead's status, pending ones included: Orchestrator's message_agent, a Chat tag, a morning plan item (made and approved), a
weekly plan outside item (Orchestrator's or Remy's), a playbook, Approve on an agent_message card, and last the worker before any
send (a hand-inserted command, whoever authorised it). A card to Echo written after reading email or Apollo is refused
(code outside_taint) even with no name in it. The same texts to Wren (hermes, standing in for Atlas) pass. The
outside-hosted account gets no Ideas (403; the listing still drops an idea naming a lead); its notices carry no task
text. The Leads list that cannot be read fails closed."""
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
import respx
from fastapi import HTTPException

from uacc import agent_tools, chat, daily_runs, ideas, leads, playbooks, policy, scope, weekly, worker
from uacc.api import proposal_routes
from uacc.auth import Principal
from uacc.timeutil import local_date

from .test_chat import API, _conv  # noqa: F401
from .test_daily_runs import owner, orch, online  # noqa: F401
from .test_leads import _save, clean_leads  # noqa: F401
from .test_scope import _as, _person
from .test_webhook import (FIXED, IID, ECHO_ID, ECHO_KEY, ECHO_URL, PKEY, _send_job, _state, ctx, echo,  # noqa: F401
                           temp_master)
from .test_weekly import _venture, isolated_ventures  # noqa: F401

H = {"x-uacc-request": "1"}
S = "/api/v2"
NAME, COMPANY = "Sam Carter", "Metro Region 4"


@pytest.fixture
async def mark(app, ctx, monkeypatch):  # noqa: F811
    """Lead Sam Carter (Metro Region 4), active; Wren's real daily cap is out of the way."""
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    return await _save(app, ctx.user_id, {"name": NAME, "company": COMPANY})


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def _echo_cards(app) -> int:
    return len(await _rows(app, "select 1 from proposals where integration_id = %s", ECHO_ID))


async def _blocked(app, user_id, code) -> list[dict]:
    return [r for r in await _rows(app, "select detail from audit_log where action = 'orchestrator.blocked' "
                                        "and actor_user_id = %s order by id", user_id)
            if code in (r["detail"] or {}).get("codes", [])]


# --- the rule -------------------------------------------------------------------------------------------------------

def test_lead_name_rule():
    lead = [NAME, COMPANY]
    f = policy.agent_rule_violations
    assert f("webhook", "Ask Sam Carter about the bid", [], lead) == ["lead_name"]
    assert f("webhook", "Prepare notes for sam   CARTER", [], lead) == ["lead_name"]  # any case, any spacing
    assert f("webhook", "Summarise metro\nregion 4 tenders", [], lead) == ["lead_name"]
    assert f("webhook", "Ask Samuel Carterson about it", [], lead) == []  # whole words only
    assert f("webhook", "Ask Metro Region 45 about it", [], lead) == []
    assert f("hermes", "Ask Sam Carter about the bid", [], lead) == []  # other runtimes ignore lead terms
    assert f("webhook", "Ask Al about it", [], ["Al"]) == []  # MIN_TERM_CHARS, as for personal terms
    assert f("webhook", "Email ana@example.com about Sam Carter", [], lead) == ["email_address", "lead_name"]
    assert policy.outside_hosted_violations("Pitch Sam Carter", [], lead) == ["lead_name"]
    assert f("webhook", "Ask Sam Carter", []) == []  # the default: no lead terms


async def test_lead_terms_for_only_webhook(app, mark):
    async with app.state.pool.connection() as conn:
        assert set(await agent_tools.lead_terms_for(conn, "webhook")) == {NAME, COMPANY}
        assert await agent_tools.lead_terms_for(conn, "hermes") == []
        assert set(await agent_tools.outside_terms(conn, app.state.registry, ECHO_ID)) == {NAME, COMPANY}
        assert await agent_tools.outside_terms(conn, app.state.registry, IID) == []


# --- the orchestrator's message_agent and request_from_agent --------------------------------------------------------------------

@pytest.mark.parametrize("message", ["Prepare notes on Sam Carter for Friday", "Summarise what metro  region 4 needs"])
async def test_message_agent_naming_a_lead_is_refused_for_echo_and_carded_for_wren(app, ctx, mark, message):  # noqa: F811
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Notes", "message": message})
    assert out.get("blocked") == ["lead_name"], out
    assert "names a lead" in out["note"] and "outside the company" in out["note"]
    assert await _echo_cards(app) == 0
    assert await _blocked(app, ctx.user_id, "lead_name")
    assert NAME not in json.dumps(ctx.steps[-1]["args"])  # the refused text is not kept with the turn
    wren = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Notes", "message": message})
    assert wren.get("card") is True, wren


@pytest.mark.parametrize("status,pending", [("lost", False), ("won", False), ("active", True)])
async def test_a_lost_won_or_pending_lead_still_blocks(app, ctx, status, pending):  # noqa: F811
    await _save(app, ctx.user_id, {"name": NAME, "company": COMPANY}, pending=pending, status=status)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Notes",
                                                             "message": "Prepare notes on Sam Carter"})
    assert out.get("blocked") == ["lead_name"], out


async def test_fixed_requests_to_echo_still_go_with_leads_saved(app, ctx, mark):  # noqa: F811
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "Echo", "kind": "status"})
    assert out.get("sent") is True, out
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "Echo", "kind": "draft_followup",
                                                                  "lead": NAME})
    assert not out.get("sent") and "lead's name is never sent" in out["error"], out  # 3.3: LEAD_KINDS
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "wren", "kind": "draft_followup",
                                                                  "lead": NAME})
    assert out.get("sent") is True, out


@pytest.mark.parametrize("taint", [["email"], ["evidence", "apollo"], ["email:thread-1"], ["Apollo"]])
async def test_card_after_reading_email_or_apollo_is_refused_for_echo(app, ctx, taint):  # noqa: F811
    ctx.tainted_by = list(taint)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Weekly summary",
                                                             "message": "Prepare the weekly summary for Owner"})
    assert out["error"] == ("Echo is hosted outside the company: a message written after reading email or Apollo is "
                            "never sent to it"), out
    assert await _echo_cards(app) == 0
    (row,) = (await _blocked(app, ctx.user_id, "outside_taint"))[-1:]  # audited, though the card's transaction failed
    assert row["detail"]["tainted_by"] == [t for t in taint if t != "evidence"]
    assert "weekly summary" not in json.dumps(row["detail"])


async def test_card_after_reading_email_still_goes_to_wren_and_other_taint_to_echo(app, ctx, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    ctx.tainted_by = ["email"]
    wren = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Weekly summary",
                                                              "message": "Prepare the weekly summary for Owner"})
    assert wren.get("card") is True, wren
    ctx.tainted_by = ["evidence", "history", "sessions:wren"]
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Weekly summary",
                                                             "message": "Prepare the weekly summary for Owner"})
    assert out.get("card") is True, out


# --- Chat: the owner's own tag -------------------------------------------------------------------------------------------

async def _tag(app, client, signed_in, agents, text, taint=()):
    cid = await _conv(client)
    principal = Principal(user_id=signed_in["user_id"], device_id=signed_in["device_id"], role="owner")
    return await chat.dispatch_agents(app.state, principal, uuid.UUID(cid), uuid.uuid4(), text, agents, list(taint), [])


async def test_chat_tag_naming_a_lead_is_refused_for_echo(app, client, signed_in, ctx, mark):  # noqa: F811
    (out,) = await _tag(app, client, signed_in, [(ECHO_ID, ECHO_KEY)], "@echo ask Sam Carter about the bid")
    assert out["kind"] == "refused" and out["blocked"] == ["lead_name"], out
    assert "names a lead" in out["reason"] and "Echo" in out["reason"]
    assert await _echo_cards(app) == 0
    (wren,) = await _tag(app, client, signed_in, [(IID, PKEY)], "@wren ask Sam Carter about the bid")
    assert wren["kind"] == "card", wren


async def test_chat_tag_card_tainted_by_email_is_refused_for_echo(app, client, signed_in, ctx):  # noqa: F811
    (out,) = await _tag(app, client, signed_in, [(ECHO_ID, ECHO_KEY)], "@echo write the weekly summary", ["email"])
    assert out["kind"] == "refused" and "after reading email or Apollo" in out["reason"], out


# --- the morning plan -----------------------------------------------------------------------------------------------

async def _morning_ctx(app, ctx, *, tainted_by=()):  # noqa: F811
    """A fresh owner with today's Daily conversation, in the 07:00 run (no card of theirs exists yet today)."""
    owner = await _person(app, "owner", "Plan Owner")
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Daily') returning id",
            (owner["user_id"],))).fetchone())["id"]
        await conn.execute("insert into daily_threads (user_id, run_date, thread_id) values (%s, %s, %s)",
                           (owner["user_id"], local_date(), thread))
    return replace(ctx, user_id=owner["user_id"], device_id=owner["device_id"], thread_id=thread, turn_id=None,
                   automation=daily_runs.MORNING, via="automation", tainted_by=list(tainted_by), steps=[], cards=[])


async def test_morning_plan_item_naming_a_lead_is_left_out_for_echo(app, ctx, mark):  # noqa: F811
    mctx = await _morning_ctx(app, ctx)
    item = "Prepare the notes for Sam Carter"
    out = await daily_runs.propose_plan(mctx, {"agents": [{"agent": "Echo", "items": [item, "Tidy the FAQ page"]},
                                                          {"agent": "Wren", "items": [item]}]})
    assert out["blocked_items"] == 1, out
    assert any("named a lead" in n and n.startswith("Echo") for n in out["notes"]), out
    (card,) = await _rows(app, "select payload from proposals where id = %s", uuid.UUID(out["card_id"]))
    by = {a["agent"]: [i["text"] for i in a["diff_items"]] for a in card["payload"]["agents"]}
    assert by["Echo"] == ["Tidy the FAQ page"] and by["Wren"] == [item]
    assert NAME not in json.dumps(by["Echo"])


async def test_morning_plan_after_reading_email_leaves_echo_out(app, ctx):  # noqa: F811
    mctx = await _morning_ctx(app, ctx, tainted_by=["email"])
    out = await daily_runs.propose_plan(mctx, {"agents": [{"agent": "Echo", "items": ["Tidy the FAQ page"]},
                                                          {"agent": "Wren", "items": ["Tidy the FAQ page"]}]})
    assert out["blocked_items"] == 1 and any("after reading email or Apollo" in n for n in out["notes"]), out
    (card,) = await _rows(app, "select payload from proposals where id = %s", uuid.UUID(out["card_id"]))
    assert [a["agent"] for a in card["payload"]["agents"]] == ["Wren"]


def _plan_card(ctx, iid, pkey, name, text, taint=None):  # noqa: F811
    return {"user_id": ctx.user_id, "thread_id": ctx.thread_id, "id": uuid.uuid4(), "taint_source": taint,
            "payload": {"date": local_date().isoformat(),
                        "agents": [{"agent_key": playbooks.agent_key(iid, pkey), "integration_id": iid,
                                    "profile_key": pkey, "agent": name, "diff_items": [{"n": 1, "text": text}]}]}}


async def test_morning_plan_approval_rechecks_lead_names_and_taint(app, ctx, mark):  # noqa: F811
    """A lead saved after the card was made still keeps the item from Echo at Approve; the same item for Wren gets past
    the item rules (the fake card then fails later, as it is not in the database)."""
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    text = "Prepare the notes for sam carter"
    async with app.state.pool.connection() as conn:
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await daily_runs.approve_plan(conn, principal, _plan_card(ctx, ECHO_ID, ECHO_KEY, "Echo", text), {})
        assert err.value.status_code == 409 and "names a lead" in err.value.detail
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await daily_runs.approve_plan(conn, principal, _plan_card(ctx, ECHO_ID, ECHO_KEY, "Echo",
                                                                          "Tidy the FAQ page", "evidence, email"), {})
        assert err.value.status_code == 409 and "after reading email or Apollo" in err.value.detail
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await daily_runs.approve_plan(conn, principal, _plan_card(ctx, IID, PKEY, "Wren", text), {})
        assert "lead" not in str(err.value.detail)


# --- the weekly plan (the orchestrator's and the planner's) ------------------------------------------------------------------------------

@pytest.mark.parametrize("drafted_by", ["planner", "loki"])
async def test_weekly_outside_item_naming_a_lead_gets_no_card_for_echo(app, ctx, mark, isolated_ventures,  # noqa: F811
                                                                      drafted_by):
    owner = await _person(app, "owner", "Week Owner")
    wctx = replace(ctx, user_id=owner["user_id"], device_id=owner["device_id"], tainted_by=["agent:planner"], cards=[])
    async with app.state.pool.connection() as conn:
        echo_v = await _venture(conn, "Echo T", [playbooks.agent_key(ECHO_ID, ECHO_KEY)])
        wren_v = await _venture(conn, "WREN T", [playbooks.agent_key(IID, PKEY)])
    item = "Email Sam Carter the harbor brochure"
    week = weekly.week_start(local_date()) + timedelta(days=7)
    try:
        out = await weekly.make_card(wctx, week_start=week, proposals={echo_v: [item], wren_v: [item]},
                                     drafted_by=drafted_by, taint="agent:Remy")
    finally:  # this owner's review row would make a member's Week screen ask which owner (test_route_roles)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from weekly_reviews where user_id = %s", (owner["user_id"],))
    assert any("Echo T" in n and "lead_name" in n for n in out["notes"]), out
    (card,) = out["separate_cards"]  # Wren's only
    (row,) = await _rows(app, "select integration_id from proposals where id = %s", uuid.UUID(card))
    assert row["integration_id"] == IID
    assert await _echo_cards(app) == 0


# --- playbooks ------------------------------------------------------------------------------------------------------

async def test_playbook_naming_a_lead_is_refused_for_echo_at_card_and_approve(app, ctx):  # noqa: F811
    text = "1. Prepare the notes for Sam Carter\n2. Tidy the FAQ page"
    out = await playbooks.propose(ctx, {"agent": "Echo", "text": "1. Tidy the FAQ page"})
    assert out.get("card") is True, out
    await _save(app, ctx.user_id, {"name": NAME, "company": COMPANY})
    out = await playbooks.propose(ctx, {"agent": "Echo", "text": text})
    assert out.get("blocked") == ["lead_name"], out
    wren = await playbooks.propose(ctx, {"agent": "wren", "text": text})
    assert wren.get("card") is True, wren
    # a playbook card made before the lead was saved is refused at Approve
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from leads")
    card_id = (await playbooks.propose(ctx, {"agent": "Echo", "text": text}))["card_id"]
    await _save(app, ctx.user_id, {"name": NAME, "company": COMPANY}, pending=True)
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card_id))
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    async with app.state.pool.connection() as conn:
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await playbooks.approve(conn, principal, p, {})
    assert err.value.status_code == 409 and "lead_name" in err.value.detail


# --- Approve on an agent_message card -------------------------------------------------------------------------------

class _Rollback(Exception):
    pass


async def _approve(app, ctx, card_id):  # noqa: F811
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card_id))
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    async with app.state.pool.connection() as conn:
        try:
            async with conn.transaction():
                out = await proposal_routes._approve_agent_message(conn, principal, p, {})
                raise _Rollback(out)  # nothing is kept: no task, no job
        except _Rollback as done:
            return done.args[0]


async def test_approve_rechecks_lead_names_and_taint_for_echo(app, ctx, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    msg = {"title": "Notes", "message": "Prepare notes on Sam Carter for Friday"}
    echo_card = (await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", **msg}))["card_id"]
    wren_card = (await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **msg}))["card_id"]
    await _save(app, ctx.user_id, {"name": NAME, "company": COMPANY}, status="lost")
    with pytest.raises(HTTPException) as err:
        await _approve(app, ctx, echo_card)
    assert err.value.status_code == 409 and "names a lead" in err.value.detail
    assert "task_id" in await _approve(app, ctx, wren_card)
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from leads")
        await conn.execute("update proposals set taint_source = 'evidence, apollo' where id = %s", (echo_card,))
    with pytest.raises(HTTPException) as err:
        await _approve(app, ctx, echo_card)
    assert err.value.status_code == 409 and err.value.detail.startswith("Echo is hosted outside the company")  # M-3
    async with app.state.pool.connection() as conn:
        await conn.execute("update proposals set taint_source = 'evidence' where id = %s", (echo_card,))
    assert "task_id" in await _approve(app, ctx, echo_card)


# --- the worker: the last gate before any send ----------------------------------------------------------------------

@pytest.mark.parametrize("authority", ["card", "owner"])
async def test_worker_refuses_a_hand_inserted_command_naming_a_lead(app, ctx, mark, authority):  # noqa: F811
    text = "Ask metro region 4 for the tender dates" + policy.CARD_FOOTER
    job, task_id = await _send_job(app, ctx, text, authority=authority)
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(ECHO_URL).respond(202)
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    assert not route.called  # nothing reached the webhook agent
    s = await _state(app, task_id)
    assert s["state"] == "failed" and s["reconciliation"] == "not sent: hard rules: lead_name", s
    (audit,) = await _rows(app, "select outcome, detail from audit_log where action = 'dispatch.blocked' "
                                "and target = (select message_command_id::text from tasks where id = %s)", task_id)
    assert audit["outcome"] == "hard_rule" and audit["detail"] == {"codes": ["lead_name"]}


async def test_worker_lets_the_same_text_go_to_wren(app, ctx, mark):  # noqa: F811
    cmd = {"authority": "card", "effect": "internal", "integration_id": IID}
    assert await worker._policy_refusal(app.state.pool, app.state.registry, cmd,
                                        "Ask metro region 4 for the tender dates" + policy.CARD_FOOTER) is None


async def test_worker_fails_closed_when_the_leads_list_cannot_be_read(app, ctx, monkeypatch):  # noqa: F811
    async def broken(conn):
        raise psycopg.OperationalError("leads unreadable")
    monkeypatch.setattr(leads, "lead_terms", broken)
    job, task_id = await _send_job(app, ctx, FIXED)
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(ECHO_URL).respond(202)
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    assert not route.called
    s = await _state(app, task_id)
    assert s["state"] == "failed" and s["reconciliation"] == "not sent: lead names unreadable", s
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Notes",
                                                             "message": "Tidy the FAQ page"})
    assert out["error"] == "lead names unreadable; nothing sent" and await _echo_cards(app) == 0


@pytest.mark.parametrize("text", [FIXED, policy.render_request("connection_test", {"n": 3}) + policy.TASK_FOOTER])
async def test_fixed_texts_and_test_connection_still_reach_echo(app, ctx, mark, text):  # noqa: F811
    with respx.mock(assert_all_called=True) as router:
        route = router.post(ECHO_URL).respond(202)
        job, task_id = await _send_job(app, ctx, text)
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    assert json.loads(route.calls[0].request.content)["text"] == text
    assert (await _state(app, task_id))["state"] == "sent"


# --- the outside-hosted account (the webhook agent's sign-in) ---------------------------------------------------------------------

async def _echo_listing(app, echo) -> list[dict]:
    """ideas.listing for Echo's account: its outside-hosted filter stays as defence in depth behind the 403."""
    async with app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, Principal(user_id=echo["user_id"], device_id=echo["device_id"],
                                                        role="member"))
        return await ideas.listing(conn, viewer)


async def test_outside_hosted_ideas_drop_a_lead(app, client, signed_in, isolated_ventures):  # noqa: F811
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        orbit = await _venture(conn, "ORBIT T")
        await conn.execute("delete from ideas")
        await _save(app, uid, {"name": NAME, "company": COMPANY}, pending=True)  # unconfirmed still counts
        pitch = await ideas.save(conn, uid, {"kind": "money", "title": "Pitch Sam Carter", "venture_id": orbit},
                                 pending=False)
        price = await ideas.save(conn, uid, {"kind": "webapp", "title": "Price page for Umbrella", "venture_id": orbit},
                                 pending=False)
    echo = await _person(app, "member", "Echo", [orbit], outside=True)
    staff = await _person(app, "member", "Ora Staff", [orbit])
    try:
        _as(client, echo)  # final review I-1: the API refuses the webhook agent's account outright ...
        r = await client.get(f"{S}/ideas")
        assert r.status_code == 403 and "Pitch" not in r.text and "Price page" not in r.text
        seen = await _echo_listing(app, echo)  # ... and the listing still drops an idea naming a lead
        assert [i["id"] for i in seen] == [price["id"]] and pitch["id"] not in json.dumps(seen, default=str)
        _as(client, staff)  # an inside member sees both
        assert {i["id"] for i in (await client.get(f"{S}/ideas")).json()["ideas"]} == {pitch["id"], price["id"]}
    finally:
        _as(client, signed_in)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from ideas")
            await conn.execute("delete from user_ventures where venture_id = %s", (orbit,))


async def test_outside_hosted_ideas_fail_closed_when_leads_unreadable(app, client, signed_in, isolated_ventures,  # noqa: F811
                                                                      monkeypatch):
    async def broken(conn):
        raise psycopg.OperationalError("leads unreadable")
    async with app.state.pool.connection() as conn:
        orbit = await _venture(conn, "ORBIT T")
        await conn.execute("delete from ideas")
        await ideas.save(conn, signed_in["user_id"], {"kind": "webapp", "title": "Price page for Umbrella",
                                                      "venture_id": orbit}, pending=False)
    echo = await _person(app, "member", "Echo", [orbit], outside=True)
    monkeypatch.setattr(leads, "lead_terms", broken)
    try:
        _as(client, echo)
        assert (await client.get(f"{S}/ideas")).status_code == 403  # final review I-1
        assert await _echo_listing(app, echo) == []  # the listing's own filter fails closed too
    finally:
        _as(client, signed_in)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from ideas")
            await conn.execute("delete from user_ventures where venture_id = %s", (orbit,))


async def test_outside_hosted_notice_and_push_carry_no_task_text(app, ctx, mark, isolated_ventures):  # noqa: F811
    """A board notice to Echo's account names only the agent: never the instruction's title (here a lead's name)."""
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "WREN T", [playbooks.agent_key(IID, PKEY)])
    echo = await _person(app, "member", "Echo", [v], outside=True)
    try:
        async with app.state.pool.connection() as conn:
            task = (await (await conn.execute(
                """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, acceptance,
                                      execution_state, verification_status, origin)
                   values (%s, %s, %s, 'Pitch Sam Carter', 'Pitch Sam Carter', '[]', 'queued', 'pending_evidence',
                           'orchestrator') returning id""", (ctx.user_id, IID, PKEY))).fetchone())["id"]
            await worker.notify_members(conn, app.state.registry, IID, PKEY, task, "done")
        rows = await _rows(app, "select * from notifications where user_id = %s", echo["user_id"])
        assert rows and all(NAME not in json.dumps(r, default=str) for r in rows)
        outbox = await _rows(app, "select * from push_outbox where user_id = %s", echo["user_id"])
        assert all(NAME not in json.dumps(r, default=str) for r in outbox)
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from user_ventures where venture_id = %s", (v,))


# --- fix round 1 ----------------------------------------------------------------------------------------------------
# I-1: what came from email or Apollo keeps that origin wherever it goes next (a follow-up turn, a filed topic, a Chat
# quote, a saved document, a memory note, a playbook, a weekly plan, yesterday's report); plain agent-text taint does
# not. I-2: playbooks. M-1: name variants. M-2: rule order. M-3: one agent name. M-4: plan approve fails closed (409).

ECHO_REFUSAL = "Echo is hosted outside the company: a message written after reading email or Apollo is never sent to it"


async def _card_to_echo(ctx):  # noqa: F811
    return await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Weekly summary",
                                                              "message": "Prepare the weekly summary for Owner"})


def _fresh(ctx, **kw):  # noqa: F811
    """The same person in a new turn of their own (a new thread unless given), with no taint yet."""
    return replace(ctx, tainted_by=list(kw.pop("tainted_by", [])), steps=[], cards=[], instructions=[], **kw)


async def _thread(app, user_id) -> uuid.UUID:
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute("insert into orchestrator_threads (user_id, title) values (%s, 'T') "
                                          "returning id", (user_id,))).fetchone())["id"]


@pytest.mark.parametrize("label,outside", [
    ("email", True), ("apollo", True), ("history:email", True), ("filing:apollo", True), ("chat:email", True),
    ("document:email", True), ("memory:apollo", True), ("playbook:email", True), ("weekly_plan:email", True),
    ("history", False), ("evidence", False), ("chat", False), ("agent:planner", False), ("sessions:wren", False),
    ("filing", False), ('document "Plan" (Orchestrator)', False)])
def test_outside_labels(label, outside):
    assert bool(agent_tools.outside_taint([label])) is outside
    assert agent_tools.outside_origins(["history:email", "chat:apollo", "evidence"]) == ["apollo", "email"]


def test_initial_taint_carries_email_through_history_filing_and_memory():
    from uacc.api.orchestrator_routes import initial_taint
    from uacc.orchestrator import Evidence
    assert initial_taint(Evidence(), [], None, thread_taint=[["evidence"], None, ["history"]]) == []
    assert initial_taint(Evidence(), [], None, thread_taint=[["evidence"], ["email"]]) == ["history:email"]
    assert initial_taint(Evidence(), [], None, thread_taint=[["history:apollo"]]) == ["history:apollo"]  # inherited
    assert initial_taint(Evidence(), [], {"topic_tainted": True, "topic_outside": ["email"]}) == \
        ["filing", "filing:email"]
    assert initial_taint(Evidence(), [], None, recalled=[{"outside_sources": []}, {"outside_sources": ["apollo"]}]) \
        == ["memory:apollo"]


async def test_follow_up_turn_after_reading_email_cannot_card_echo(app, client, owner, orch, echo, monkeypatch):  # noqa: F811
    """Turn 1 reads mail; turn 2 in the same conversation asks for a card to Echo: refused ("history:email"). A new
    conversation is not affected."""
    from .test_daily_runs import H as DH
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    out = {}

    async def read_mail(ctx):
        agent_tools._taint(ctx, "email")  # as search_email does
        return "Two new emails."

    async def card(ctx):
        out["taint"] = list(ctx.tainted_by)
        out["echo"] = await _card_to_echo(ctx)
        out["wren"] = await agent_tools.call_tool(ctx, "message_agent", {
            "agent": "wren", "title": "Weekly summary", "message": "Prepare the weekly summary for Owner"})
        return "Done."

    orch["act"] = read_mail
    r = await client.post("/api/v2/orchestrator/ask", headers=DH, json={"question": "What came in by mail?"})
    assert r.status_code == 200, r.text
    thread = r.json()["turn"]["thread_id"]
    orch["act"] = card
    r = await client.post("/api/v2/orchestrator/ask", headers=DH,
                          json={"question": "Ask Echo to prepare the weekly summary", "thread_id": thread})
    assert r.status_code == 200, r.text
    assert "history:email" in out["taint"] and out["echo"]["error"] == ECHO_REFUSAL, out
    assert out["wren"].get("card") is True, out
    r = await client.post("/api/v2/orchestrator/ask", headers=DH, json={"question": "Ask Echo for the summary"})
    assert r.status_code == 200 and out["echo"].get("card") is True and "history:email" not in out["taint"], out


async def test_filed_topic_from_an_email_turn_taints_who_reads_it(app, ctx):  # noqa: F811
    ctx.tainted_by = ["email"]
    filed = await agent_tools.call_tool(ctx, "file_conversation", {"channel": "general", "topic": "Harbor bid"})
    assert filed.get("filed"), filed
    (row,) = await _rows(app, "select topic_outside from orchestrator_threads where id = %s", ctx.thread_id)
    assert row["topic_outside"] == ["email"]
    other = _fresh(ctx, thread_id=await _thread(app, ctx.user_id))
    await agent_tools.call_tool(other, "list_channels", {})
    assert "channels:email" in other.tainted_by
    assert (await _card_to_echo(other))["error"] == ECHO_REFUSAL


async def test_chat_quote_of_a_orchestrator_answer_that_read_mail(app, client, signed_in, ctx):  # noqa: F811
    cid = uuid.UUID(await _conv(client))
    async with app.state.pool.connection() as conn:
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id, tainted_by, answer)
               values (%s, %s, 'm', 'q', %s, '{evidence,email}', 'Mark wrote about the harbor bid') returning id""",
            (ctx.user_id, ctx.device_id, ctx.thread_id))).fetchone())["id"]
        answer = (await (await conn.execute(
            """insert into chat_messages (conversation_id, role, text, status, loki_turn_id)
               values (%s, 'loki', 'Mark wrote about the harbor bid', 'done', %s) returning id""",
            (cid, turn))).fetchone())["id"]
        rows = await chat.taint_sources(conn, cid, ctx.user_id)
        taint, _ = await chat.message_taint(conn, cid, ctx.user_id, [{"kind": "message", "id": str(answer)}],
                                            app.state.registry, rows=rows, hits=set())
        assert await chat.conversation_origins(conn, cid) == ["email"]
    assert taint == ["chat", "chat:email"], taint
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    (out,) = await chat.dispatch_agents(app.state, principal, cid, uuid.uuid4(), "@echo write the weekly summary",
                                        [(ECHO_ID, ECHO_KEY)], taint, [])
    assert out["kind"] == "refused" and out["reason"] == ECHO_REFUSAL, out
    (plain,) = await chat.dispatch_agents(app.state, principal, cid, uuid.uuid4(), "@echo write the weekly summary",
                                          [(ECHO_ID, ECHO_KEY)], ["chat"], [])
    assert plain["kind"] == "card", plain  # a quote of plain chat text alone stays allowed


async def test_document_saved_after_reading_mail_taints_who_reads_it(app, ctx):  # noqa: F811
    engine = _fresh(ctx, chat="claude", tainted_by=["chat", "chat:email"])
    saved = await agent_tools.save_document(engine, {"title": "Harbor bid notes", "body": "What the email said"})
    doc_id = saved["saved"]
    (row,) = await _rows(app, "select outside_sources from documents where id = %s", uuid.UUID(doc_id[2:]))
    assert row["outside_sources"] == ["email"]
    for tool, args in (("read_document", {"id": doc_id}), ("search_documents", {"query": "Harbor bid notes"})):
        reader = _fresh(ctx, thread_id=await _thread(app, ctx.user_id))
        await agent_tools.call_tool(reader, tool, args)
        assert "document:email" in reader.tainted_by, (tool, reader.tainted_by)
        assert (await _card_to_echo(reader))["error"] == ECHO_REFUSAL


async def test_memory_note_saved_after_reading_mail_keeps_the_mark(app, ctx):  # noqa: F811
    # Release 3.4 Task 8: a turn that read Apollo remembers nothing (tests/test_apollo.py), so this mark is email's
    ctx.tainted_by = ["email"]
    out = await agent_tools.call_tool(ctx, "remember", {"note": "The harbor bid closes on Friday."})
    (row,) = await _rows(app, "select id, outside_sources from orchestrator_memory where id = %s",
                         uuid.UUID(out["memory_id"]))
    assert row["outside_sources"] == ["email"]
    # read back through the memory vault: the note behind a hit re-applies its mark
    vid = uuid.uuid4()
    async with app.state.pool.connection() as conn:
        await conn.execute(
            """insert into vault_notes (id, user_id, kind, title, trust, source, db_table, db_id, body_hash, path,
                                        body, created_at, updated_at)
               values (%s, %s, 'memory', 'Harbor bid', 'UNKNOWN', 'loki', 'orchestrator_memory', %s, 'h', 'p', 'b',
                       now(), now())""", (vid, ctx.user_id, str(row["id"])))
        try:
            assert await agent_tools.note_origins(conn, ctx.user_id, [{"id": str(vid)}]) == ["email"]
        finally:
            await conn.execute("delete from vault_notes where id = %s", (vid,))


async def test_playbook_after_reading_mail(app, ctx, monkeypatch):  # noqa: F811
    """I-2: refused for Echo at propose (audited) and at approve; Wren's keeps the mark and read_playbook re-applies
    it, so a later turn that reads it cannot card Echo."""
    from uacc.api import proposal_routes as pr
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    ctx.tainted_by = ["evidence", "email"]
    out = await agent_tools.call_tool(ctx, "propose_playbook", {"agent": "Echo", "text": "1. Tidy the FAQ page"})
    assert out["error"] == ECHO_REFUSAL, out
    assert await _blocked(app, ctx.user_id, "outside_taint")
    wren = await agent_tools.call_tool(ctx, "propose_playbook", {"agent": "wren", "text": "1. Tidy the FAQ page"})
    assert wren.get("card") is True, wren
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(wren["card_id"]))
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    async with app.state.pool.connection() as conn, conn.transaction():
        await pr.check_daily_cap(conn, p)
        await playbooks.approve(conn, principal, p, {})
    reader = _fresh(ctx, thread_id=await _thread(app, ctx.user_id))
    await agent_tools.call_tool(reader, "read_playbook", {"agent": "wren"})
    assert "Wren's playbook:email" in reader.tainted_by
    assert (await _card_to_echo(reader))["error"] == ECHO_REFUSAL
    # a webhook agent playbook card that reached the store from a mail-tainted turn is refused at approve
    clean = _fresh(ctx)
    echo_card = (await agent_tools.call_tool(clean, "propose_playbook", {"agent": "Echo", "text": "1. Tidy FAQ"}))
    async with app.state.pool.connection() as conn:
        await conn.execute("update proposals set taint_source = 'apollo' where id = %s", (echo_card["card_id"],))
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(echo_card["card_id"]))
    async with app.state.pool.connection() as conn:
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await playbooks.approve(conn, principal, p, {})
    assert err.value.status_code == 409 and err.value.detail.startswith("Echo is hosted outside the company")


async def test_weekly_plan_drafted_after_reading_mail_keeps_the_mark(app, ctx, isolated_ventures):  # noqa: F811
    owner = await _person(app, "owner", "Week Owner")
    wctx = replace(ctx, user_id=owner["user_id"], device_id=owner["device_id"], tainted_by=["email"], cards=[])
    async with app.state.pool.connection() as conn:
        wren_v = await _venture(conn, "WREN T", [playbooks.agent_key(IID, PKEY)])
    week = weekly.week_start(local_date()) + timedelta(days=7)
    try:
        out = await weekly.make_card(wctx, week_start=week, proposals={wren_v: ["Tidy the FAQ page"]},
                                     drafted_by="loki", taint="")
        assert out.get("card_id"), out
        (row,) = await _rows(app, "select outside_sources from weekly_plans where proposal_id = %s",
                             uuid.UUID(out["card_id"]))
        assert row["outside_sources"] == ["email"]
        async with app.state.pool.connection() as conn:  # make it this week's active plan, then read it
            await conn.execute("update weekly_plans set status = 'active', week_start = %s where proposal_id = %s",
                               (weekly.week_start(local_date()), uuid.UUID(out["card_id"])))
        reader = _fresh(wctx, tainted_by=[])
        await agent_tools.call_tool(reader, "read_weekly_plan", {"agent": "wren"})
        assert "weekly_plan:email" in reader.tainted_by
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from weekly_reviews where user_id = %s", (owner["user_id"],))


async def test_morning_run_inherits_an_evening_report_that_read_mail(app, ctx):  # noqa: F811
    owner = await _person(app, "owner", "Report Owner")
    yesterday = local_date() - timedelta(days=1)
    thread = await _thread(app, owner["user_id"])
    async with app.state.pool.connection() as conn:
        await conn.execute("insert into daily_threads (user_id, run_date, thread_id) values (%s, %s, %s)",
                           (owner["user_id"], yesterday, thread))
        await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id, tainted_by, answer)
               values (%s, %s, 'm', %s, %s, '{email}', 'Report.')""",
            (owner["user_id"], owner["device_id"], daily_runs.EVENING_HEAD + " ...", thread))
    report, untrusted, origins, _ = await daily_runs.DailyRuns(app.state)._yesterday_report(owner["user_id"],
                                                                                        local_date())
    assert report == "Report." and untrusted and origins == ["email"]


async def test_apollo_taint_hook(app, ctx):  # noqa: F811
    """For Release 3.4 Task 8: an Apollo tool calls agent_tools.taint_apollo(ctx); the turn then cannot card Echo."""
    agent_tools.taint_apollo(ctx)
    assert ctx.tainted_by == [agent_tools.APOLLO_TAINT]
    assert (await _card_to_echo(ctx))["error"] == ECHO_REFUSAL


@pytest.mark.parametrize("taint", [["chat"], ["agent:planner", "history"], ["filing", "channels"]])
async def test_plain_agent_text_taint_still_cards_echo(app, ctx, taint):  # noqa: F811
    ctx.tainted_by = list(taint)
    assert (await _card_to_echo(ctx)).get("card") is True


@pytest.mark.parametrize("lead,text", [
    ("Jose Carter", "Prepare notes for José Carter"), ("José Carter", "prepare notes for JOSE carter"),
    ("Sam Carter", "Prepare notes for Sam\u200bCarter"), ("Sam Carter", "Prepare notes for Sa\u200bm Carter"),
    ("Sam Carter", "Prepare notes for sam-carter"),
    ("Sam Carter", "Prepare notes for Sam_Carter"), ("Sam Carter", "Prepare notes for Carter, Sam"),
    ("Metro Region 4", "Ask Metro-Region-4 for dates"), ("Café Luna", "Order from cafe luna")])
def test_lead_name_variants(lead, text):
    assert policy.agent_rule_violations("webhook", text, [], [lead]) == ["lead_name"], text


@pytest.mark.parametrize("text", ["Ask Samuel Carterson", "Ask the Carter Marketing team", "Order from Luna Cafeteria"])
def test_lead_name_variants_still_whole_words(text):
    assert policy.agent_rule_violations("webhook", text, [], ["Sam Carter", "Café Luna"]) == [], text


async def test_card_number_is_named_even_when_leads_are_unreadable(app, ctx, monkeypatch):  # noqa: F811
    """M-2: the fixed rules run before the Leads list is read."""
    async def broken(conn):
        raise psycopg.OperationalError("leads unreadable")
    monkeypatch.setattr(leads, "lead_terms", broken)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Card",
                                                             "message": "Use card 4111 1111 1111 1111 today"})
    assert out.get("blocked") and "card_number" in out["blocked"], out


async def test_plan_approve_with_leads_unreadable_is_a_409(app, ctx, monkeypatch):  # noqa: F811
    """M-4: as Approve on an agent_message card."""
    async def broken(conn):
        raise psycopg.OperationalError("leads unreadable")
    monkeypatch.setattr(leads, "lead_terms", broken)
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    async with app.state.pool.connection() as conn:
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await daily_runs.approve_plan(conn, principal,
                                              _plan_card(ctx, ECHO_ID, ECHO_KEY, "Echo", "Tidy the FAQ page"), {})
    assert err.value.status_code == 409 and "Leads list could not be read" in err.value.detail


async def test_lead_refusals_name_the_agent(app, ctx, mark):  # noqa: F811
    """M-3: every refusal names the agent as Owner knows it (Echo), never the matched lead or company."""
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", "title": "Notes",
                                                             "message": "Prepare notes on Sam Carter"})
    assert "never sent to Echo" in out["note"] and NAME not in out["note"] and COMPANY not in out["note"]


# --- fix round 2 ----------------------------------------------------------------------------------------------------
# N-1: the connector never reaches a webhook agent, and a connection that read marked content keeps the mark. N-2:
# instructions, cards, plan items, reminders, leads and ideas from a marked turn keep the mark; the starting context
# shows them as a placeholder, and a tool that returns their text marks the turn. N-3: matcher. N-4: the plan card
# says who was left out and why.

from uacc import connector, orchestrator, reminders  # noqa: E402


async def _connection(app, ctx):  # noqa: F811
    async with app.state.pool.connection() as conn:
        cid = f"c-{uuid.uuid4().hex[:8]}"
        await conn.execute("insert into connector_clients (client_id, info, client_name) values (%s, '{}', 'Claude')",
                           (cid,))
        row = (await (await conn.execute(
            """insert into connections (user_id, client_id, client_name, app, redirect_uri, device_id)
               values (%s, %s, 'Claude', 'claude', 'https://claude.ai/cb', %s) returning id""",
            (ctx.user_id, cid, ctx.device_id))).fetchone())
    return connector.Link(str(row["id"]), ctx.user_id, "claude", ctx.device_id, None)


CONNECTOR_REFUSAL = ("Echo is hosted outside the company: nothing from the Claude or ChatGPT connector is ever sent "
                     "to it; nothing was sent and no card was made")


async def test_connector_never_reaches_echo(app, ctx, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    cctx = _fresh(ctx, via="connector", tainted_by=["connector"])
    assert (await _card_to_echo(cctx))["error"] == CONNECTOR_REFUSAL
    out = await agent_tools.call_tool(cctx, "request_from_agent", {"agent": "Echo", "kind": "status"})
    assert out["error"] == CONNECTOR_REFUSAL, out
    assert await _echo_cards(app) == 0
    assert len(await _blocked(app, ctx.user_id, "connector")) >= 2
    wren = await agent_tools.call_tool(cctx, "message_agent", {"agent": "wren", "title": "Weekly summary",
                                                               "message": "Prepare the weekly summary for Owner"})
    assert wren.get("card") is True, wren
    # the connector's own message_agent tool, through its write turn
    link = await _connection(app, ctx)
    with pytest.raises(Exception) as err:
        await connector._message_agent(app, link, "Echo", "Weekly summary", "Prepare the weekly summary for Owner")
    assert "connector is ever sent" in str(err.value)


async def test_connector_connection_keeps_the_mark_and_writes_it(app, ctx):  # noqa: F811
    """An ask_orchestrator answer from a turn that read mail marks the connection: its later write turns start with
    "connector:email", and a document or memory suggestion it saves carries the mark."""
    link = await _connection(app, ctx)
    thread = await _thread(app, ctx.user_id)
    async with app.state.pool.connection() as conn:
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id, tainted_by, answer)
               values (%s, %s, 'm', 'q', %s, '{connector,email}', 'Ana wrote') returning id""",
            (ctx.user_id, ctx.device_id, thread))).fetchone())["id"]
        await conn.execute("insert into connector_jobs (connection_id, user_id, thread_id, status, turn_id) "
                           "values (%s, %s, %s, 'answered', %s)", (link.connection_id, ctx.user_id, thread, turn))
    assert await connector.connection_origins(app, link) == []  # not read by the client yet
    await connector._fetch(app, link, f"L:{thread}", None)  # the answer reaches the client: it marks the connection
    assert await connector.connection_origins(app, link) == ["email"]
    saved = await connector._save_document(app, link, "Notes for later", "Some notes", None)
    (doc,) = await _rows(app, "select outside_sources from documents where id = %s", uuid.UUID(saved["id"][2:]))
    assert doc["outside_sources"] == ["email"]
    out = await connector._write_turn(app, link, "remember", {"note": "The harbor bid closes on Friday."})
    (note,) = await _rows(app, "select outside_sources from orchestrator_memory where id = %s",
                          uuid.UUID(out["memory_id"]))
    assert note["outside_sources"] == ["email"]
    (wt,) = await _rows(app, "select tainted_by from orchestrator_turns where thread_id = "
                             "(select thread_id from connections where id = %s) order by created_at desc limit 1",
                        uuid.UUID(link.connection_id))
    assert "connector:email" in wt["tainted_by"]


async def test_connector_fetch_of_a_marked_document_marks_the_connection(app, ctx):  # noqa: F811
    link = await _connection(app, ctx)
    from uacc import documents
    async with app.state.pool.connection() as conn:
        doc = await documents.create(conn, ctx.user_id, title="Mail notes", body="b", source="loki", untrusted=False,
                                     outside_sources=["apollo"])
    assert await connector.connection_origins(app, link) == []
    await connector._fetch(app, link, f"D:{doc['id']}", None)
    assert await connector.connection_origins(app, link) == ["apollo"]


async def _task_row(app, ctx, title, marks, **cols):  # noqa: F811
    extra = "".join(f", {k}" for k in cols)
    vals = "".join(", %s" for _ in cols)
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute(
            f"""insert into tasks (owner_user_id, integration_id, profile_key, goal, title, acceptance, execution_state,
                                   verification_status, origin, thread_id, outside_sources{extra})
                values (%s, %s, %s, %s, %s, '[]', 'queued', 'pending_evidence', 'orchestrator', %s, %s{vals})
                returning id""",
            (ctx.user_id, IID, PKEY, title, title, ctx.thread_id, marks, *cols.values()))).fetchone())["id"]


async def test_marked_items_are_placeholders_in_the_starting_context(app, ctx):  # noqa: F811
    marked = await _task_row(app, ctx, "Draft quote for Ana Cruz at Globex", ["email"])
    plain = await _task_row(app, ctx, "Tidy the FAQ page", [])
    async with app.state.pool.connection() as conn:
        rem = await reminders.create(conn, ctx.user_id, "Call Ana Cruz back", datetime.now(UTC) - timedelta(minutes=1),
                                     ctx.thread_id, tainted_by=["evidence", "email"])
    await reminders.fire_due(app.state.pool, datetime.now(UTC))
    (n,) = await _rows(app, "select title, body from notifications where link->>'reminder_id' = %s", str(rem["id"]))
    assert "Ana" not in n["title"] and n["title"] == "Reminder"  # text-free
    ev = await orchestrator.build_evidence(app.state.pool, app.state.registry, app.state.hermes, ctx.user_id)
    text = "\n".join(ev.lines)
    assert "Ana Cruz" not in text and "Globex" not in text
    assert orchestrator.MARKED_PLACEHOLDER in text and "Tidy the FAQ page" in text
    assert f"T:{marked}" in ev.links and f"T:{plain}" in ev.links
    from uacc.api.orchestrator_routes import initial_taint
    assert not agent_tools.outside_taint(initial_taint(ev, [], None))  # the snapshot does not mark the turn


async def test_tools_returning_marked_items_mark_the_turn(app, ctx, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)  # earlier tests used up Wren's real daily cap
    await _task_row(app, ctx, "Draft quote for Ana Cruz at Globex", ["email"])
    reader = _fresh(ctx)
    await agent_tools.call_tool(reader, "tracker", {})
    assert "tracker:email" in reader.tainted_by
    assert (await _card_to_echo(reader))["error"] == ECHO_REFUSAL
    # a card made in a mail turn, read back through pending_cards
    mailer = _fresh(ctx, tainted_by=["email"])
    made = await agent_tools.call_tool(mailer, "message_agent", {"agent": "wren", "title": "Harbor bid",
                                                                 "message": "Summarise the harbor bid for Owner"})
    assert made.get("card") is True, made
    cards = _fresh(ctx, chat="claude")  # a Chat engine's read-only tool
    got = await agent_tools.call_tool(cards, "pending_cards", {})
    assert "card:email" in cards.tainted_by, got


async def test_tasks_from_marked_turns_keep_the_mark(app, ctx, monkeypatch):  # noqa: F811
    """A fixed request, an approved card and a status check of a marked task all keep it."""
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    mailer = _fresh(ctx, tainted_by=["email"])
    out = await agent_tools.call_tool(mailer, "request_from_agent", {"agent": "wren", "kind": "draft_followup",
                                                                     "lead": "Ana Cruz"})
    (t,) = await _rows(app, "select outside_sources from tasks where id = %s", uuid.UUID(out["instruction_id"]))
    assert t["outside_sources"] == ["email"]
    card = await agent_tools.call_tool(mailer, "message_agent", {"agent": "wren", "title": "Quote",
                                                                 "message": "Prepare a quote outline for Ana Cruz"})
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card["card_id"]))
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    async with app.state.pool.connection() as conn:
        try:
            async with conn.transaction():
                task_id = (await proposal_routes._approve_agent_message(conn, principal, p, {}))["task_id"]
                (row,) = await (await conn.execute("select outside_sources from tasks where id = %s",
                                                   (uuid.UUID(task_id),))).fetchall()
                assert row["outside_sources"] == ["email"]
                raise _Rollback()
        except _Rollback:
            pass
    async with app.state.pool.connection() as conn:
        nudge = await agent_tools.send_internal_instruction(
            conn, app.state.registry, user_id=ctx.user_id, device_id=ctx.device_id, thread_id=ctx.thread_id,
            integration_id=IID, profile_key=PKEY, title="Status check: Draft follow-up: Ana Cruz",
            message=policy.render_request("task_status"), nudge_count=1, nudge_of=uuid.UUID(out["instruction_id"]))
    (n,) = await _rows(app, "select outside_sources from tasks where id = %s", nudge)
    assert n["outside_sources"] == ["email"]


async def test_marked_leads_and_ideas(app, client, signed_in, ctx, isolated_ventures):  # noqa: F811
    """A lead or idea saved in a marked turn keeps the mark after Owner confirms it; list_leads and list_ideas mark
    the turn that reads it; the outside-hosted account never sees a marked idea."""
    mailer = _fresh(ctx, tainted_by=["email"])
    lead = await agent_tools.call_tool(mailer, "save_lead", {"name": "Ana Cruz", "company": "Globex"})
    async with app.state.pool.connection() as conn:
        orbit = await _venture(conn, "ORBIT T")
        await conn.execute("delete from ideas")
    idea = await agent_tools.call_tool(mailer, "save_idea", {"title": "Garden planner app", "kind": "webapp"})
    async with app.state.pool.connection() as conn:
        await conn.execute("update leads set pending = false where id = %s", (uuid.UUID(lead["lead_id"][2:]),))
        await conn.execute("update ideas set pending = false, venture_id = %s where id = %s",
                           (orbit, uuid.UUID(idea["idea_id"][2:])))
        await ideas.save(conn, ctx.user_id, {"kind": "webapp", "title": "Price page for Umbrella", "venture_id": orbit},
                         pending=False)
    (row,) = await _rows(app, "select outside_sources from leads where id = %s", uuid.UUID(lead["lead_id"][2:]))
    assert row["outside_sources"] == ["email"]  # confirming keeps it
    for tool, label in (("list_leads", "lead:email"), ("list_ideas", "idea:email")):
        reader = _fresh(ctx)
        await agent_tools.call_tool(reader, tool, {})
        assert label in reader.tainted_by, (tool, reader.tainted_by)
    echo = await _person(app, "member", "Echo", [orbit], outside=True)
    try:
        _as(client, echo)
        assert (await client.get(f"{S}/ideas")).status_code == 403  # final review I-1
        seen = [i["title"] for i in await _echo_listing(app, echo)]  # the listing hides marked ideas too
        assert seen == ["Price page for Umbrella"], seen
    finally:
        _as(client, signed_in)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from ideas")
            await conn.execute("delete from user_ventures where venture_id = %s", (orbit,))


@pytest.mark.parametrize("lead,text", [
    ("Sam Carter", "Prepare notes for Sam⁢Carter"), ("Sam Carter", "Prepare notes for S⁣am Carter"),
    ("Sam Carter", "Prepare notes for Sаm Carter"), ("Sam Carter", "Prepare notes for Ѕam Carter"),
    ("Jan van Berg", "Prepare notes for van Berg, Jan"), ("Jan van Berg", "Prepare notes for Berg, Jan van"),
    ("Sam Carter", "Prepare notes for Ｓａｍ Carter")])
def test_lead_name_variants_round_2(lead, text):
    assert policy.agent_rule_violations("webhook", text, [], [lead]) == ["lead_name"], text


async def test_plan_card_says_who_was_left_out_and_why(app, ctx, mark):  # noqa: F811
    mctx = await _morning_ctx(app, ctx, tainted_by=["Wren's playbook:email"])
    out = await daily_runs.propose_plan(mctx, {"agents": [{"agent": "Echo", "items": ["Tidy the FAQ page"]},
                                                          {"agent": "Wren", "items": ["Tidy the FAQ page"]}]})
    (left,) = out["left_out"]
    assert left["agent"] == "Echo" and "Wren's playbook" in left["reason"] and "email" in left["reason"]
    (card,) = await _rows(app, "select payload, instructions from proposals where id = %s", uuid.UUID(out["card_id"]))
    assert card["payload"]["left_out"] == [left]
    assert "Left out:" in card["instructions"] and "Echo: 1 item not on this card" in card["instructions"]
    named = await _morning_ctx(app, ctx)
    out = await daily_runs.propose_plan(named, {"agents": [{"agent": "Echo", "items": ["Notes for Sam Carter"]},
                                                           {"agent": "Wren", "items": ["Tidy the FAQ page"]}]})
    (card,) = await _rows(app, "select instructions from proposals where id = %s", uuid.UUID(out["card_id"]))
    assert "Echo: 1 item not on this card, because it names a lead" in card["instructions"]
    assert NAME not in card["instructions"]


# --- fix round 3 ----------------------------------------------------------------------------------------------------
# N2-a: sessions carry their instruction's mark. N2-b: the evening report note. M-a: no record titles on the plan card.
# M-b: indexed lookups. M-c: no nested pool connections in connector routes. M-d: mail leads in the unattended runs.

from uacc import memvault, sessions_sync  # noqa: E402


async def _session(app, native, title="Draft quote for Ana Cruz at Globex"):
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute(
            """insert into sessions (integration_id, profile_key, native_session_id, source, title, started_at, synced_at)
               values (%s, %s, %s, 'api_server', %s, now(), now()) returning id""",
            (IID, PKEY, native, title))).fetchone())["id"]


async def test_session_of_a_marked_instruction_carries_the_mark(app, ctx, monkeypatch):  # noqa: F811
    native = f"sess-{uuid.uuid4().hex[:8]}"
    sid = await _session(app, native)
    await _task_row(app, ctx, "Draft quote for Ana Cruz at Globex", ["email"], session_id=sid)
    plain_native = f"sess-{uuid.uuid4().hex[:8]}"
    plain = await _session(app, plain_native, "Tidy the FAQ page")

    async def get_messages(target, nid):
        return {"data": [{"role": "user", "content": "Draft quote for Ana Cruz at Globex", "timestamp": 1}]}

    async def list_sessions(target, limit=10):
        return {"data": [{"id": native, "title": "Draft quote for Ana Cruz at Globex", "message_count": 2},
                         {"id": plain_native, "title": "Tidy the FAQ page", "message_count": 2}]}
    monkeypatch.setattr(app.state.hermes, "get_messages", get_messages)
    monkeypatch.setattr(app.state.hermes, "list_sessions", list_sessions)
    reader = _fresh(ctx)
    await agent_tools.call_tool(reader, "read_session", {"session_id": f"S:{sid}"})
    assert "session:email" in reader.tainted_by
    assert (await _card_to_echo(reader))["error"] == ECHO_REFUSAL
    lister = _fresh(ctx)
    await agent_tools.call_tool(lister, "recent_sessions", {"agent": "wren"})
    assert "session:email" in lister.tainted_by
    other = _fresh(ctx)
    await agent_tools.call_tool(other, "read_session", {"session_id": f"S:{plain}"})
    assert not agent_tools.outside_taint(other.tainted_by)


async def test_openclaw_session_key_finds_its_task(app, ctx):  # noqa: F811
    task = await _task_row(app, ctx, "Draft quote for Ana Cruz", ["apollo"])
    sid = await _session(app, f"agent:main:uacc-{task}")
    async with app.state.pool.connection() as conn:
        marks = await agent_tools.session_origins(conn, [{"id": sid, "native_session_id": f"agent:main:uacc-{task}"}])
    assert marks == {str(sid): ["apollo"]}


async def test_snapshot_uses_the_placeholder_for_marked_sessions(app, ctx, monkeypatch):  # noqa: F811
    native = f"sess-{uuid.uuid4().hex[:8]}"
    sid = await _session(app, native)
    await _task_row(app, ctx, "Draft quote for Ana Cruz at Globex", ["email"], session_id=sid)

    async def list_sessions(target, limit=12):
        return {"data": [{"id": native, "title": "Draft quote for Ana Cruz at Globex", "message_count": 2}]}

    async def get_messages(target, nid):
        return {"data": [{"role": "user", "content": "Draft quote for Ana Cruz at Globex", "timestamp": 1}]}
    monkeypatch.setattr(app.state.hermes, "list_sessions", list_sessions)
    monkeypatch.setattr(app.state.hermes, "get_messages", get_messages)
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', status_only = false where id = %s",
                           (IID,))
        await conn.execute("update profiles set connectivity = 'online' where integration_id = %s", (IID,))
    ev = await orchestrator.build_evidence(app.state.pool, app.state.registry, app.state.hermes, ctx.user_id,
                                           focus_session_id=str(sid))
    text = "\n".join(ev.lines)
    assert f"S:{sid}" in text and "Ana Cruz" not in text and "Globex" not in text, text
    assert orchestrator.MARKED_PLACEHOLDER in text


async def test_worker_copies_the_placeholder_not_a_marked_title(app, ctx):  # noqa: F811
    assert worker.MARKED_TITLE == orchestrator.MARKED_PLACEHOLDER == memvault.MARKED
    job, task_id = await _send_job(app, ctx, FIXED)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set outside_sources = '{email}', title = 'Draft quote for Ana Cruz' "
                           "where id = %s", (task_id,))
        cmd = await worker._command(conn, json.loads(job["payload"])["command_id"] if isinstance(job["payload"], str)
                                    else job["payload"]["command_id"])
    assert cmd["session_title"] == worker.MARKED_TITLE


async def test_evening_report_note_hides_marked_items(app, ctx):  # noqa: F811
    owner = await _person(app, "owner", "Report Owner")
    octx = replace(ctx, user_id=owner["user_id"], device_id=owner["device_id"])
    day = local_date()
    thread = await _thread(app, owner["user_id"])
    await _task_row(app, octx, "Draft quote for Ana Cruz at Globex", ["email"])
    await _task_row(app, octx, "Tidy the FAQ page", [])
    await _task_row(app, octx, "Morning plan", ["email"], plan_date=day,
                    items=json.dumps([{"n": 1, "text": "Call Ana Cruz", "status": "open"}]))
    vctx = memvault._Ctx(user_id=owner["user_id"], terms=[], agents={}, channels={}, venture_channels={}, names=[])
    async with app.state.pool.connection() as conn:
        body = (await memvault._day_summary(conn, vctx, day, datetime.now(UTC)))["summary"]
        assert "Ana Cruz" not in body and "Globex" not in body and "Tidy the FAQ page" in body, body
        assert memvault.MARKED in body
        # the report note itself resolves to the day's marks too
        await conn.execute("insert into daily_threads (user_id, run_date, thread_id) values (%s, %s, %s)",
                           (owner["user_id"], day, thread))
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id, tainted_by, answer)
               values (%s, %s, 'm', 'evening', %s, '{}', 'Report.') returning id""",
            (owner["user_id"], owner["device_id"], thread))).fetchone())["id"]
        vid = uuid.uuid4()
        await conn.execute(
            """insert into vault_notes (id, user_id, kind, title, trust, source, db_table, db_id, body_hash, path,
                                        body, created_at, updated_at)
               values (%s, %s, 'report', 'Evening report', 'UNKNOWN', 'loki', 'orchestrator_turns', %s, 'h', 'p',
                       'b', now(), now())""", (vid, owner["user_id"], str(turn)))
        try:
            assert await agent_tools.note_origins(conn, owner["user_id"], [{"id": str(vid)}]) == ["email"]
        finally:
            await conn.execute("delete from vault_notes where id = %s", (vid,))


def test_describe_outside_never_copies_a_title():
    label = 'document "Ana Cruz: email recap" (Claude)'
    # follow-up 3 (N7): a word in a title is not an origin (origins match whole ':'-parts); a document read in a
    # mail-marked turn carries document:email
    assert not agent_tools.outside_taint([label]) and agent_tools.outside_taint(["document:email"])
    words = agent_tools.describe_outside([label, "document:email", "history:apollo", "Wren's playbook:email",
                                          "email:thread-9"])
    assert "Ana" not in words and "Cruz" not in words and "recap" not in words, words
    assert words == ("text from a document, written after reading email or Apollo; text from a document, written "
                     "after reading email; text from earlier in this conversation, written after reading Apollo; "
                     "text from Wren's playbook, written after reading email; email")


async def test_connector_routes_never_nest_pool_connections(app, ctx, monkeypatch):  # noqa: F811
    """M-c: 12 connector calls at once (more than the pool's 10) finish, and none asks for a second connection
    while it holds one."""
    import asyncio
    import contextlib
    import contextvars
    link = await _connection(app, ctx)
    from uacc import documents
    async with app.state.pool.connection() as conn:
        doc = await documents.create(conn, ctx.user_id, title="Shared notes", body="b", source="claude",
                                     untrusted=True, outside_sources=["email"])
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

    async def save(n):
        return await connector._save_document(app, link, f"Note {n} {uuid.uuid4().hex[:6]}", "body", None)

    async def refused():
        with pytest.raises(Exception):
            await connector._message_agent(app, link, "Echo", "Summary", "Prepare the weekly summary")
    calls = [save(n) for n in range(4)] + [connector._fetch(app, link, f"D:{doc['id']}", None) for _ in range(4)] \
        + [connector._search(app, link, "Shared notes") for _ in range(2)] + [refused() for _ in range(2)]
    await asyncio.wait_for(asyncio.gather(*calls), timeout=20)
    assert nested == []
    assert await connector.connection_origins(app, link) == ["email"]


async def test_mail_lead_does_not_leave_echo_out_of_the_morning_plan(app, ctx):  # noqa: F811
    """M-d: the 07:00 run's list_leads shows a mail lead only as a count, so the run is not marked and Echo's items
    stay; an item naming that lead is still refused for Echo."""
    async with app.state.pool.connection() as conn:
        await leads.save(conn, ctx.user_id, {"name": "Ana Cruz", "company": "Globex", "source": "mail"},
                         pending=False, outside_sources=["email"])
        await leads.save(conn, ctx.user_id, {"name": "Ben Ramos", "company": "Initech"}, pending=False)
    mctx = await _morning_ctx(app, ctx)
    out = await agent_tools.call_tool(mctx, "list_leads", {})
    assert "leads" in out, out
    assert [r["name"] for r in out["leads"]] == ["Ben Ramos"] and out["from_mail"]["count"] == 1, out
    assert "Ana Cruz" not in json.dumps(out) and not agent_tools.outside_taint(mctx.tainted_by)
    plan = await daily_runs.propose_plan(mctx, {"agents": [
        {"agent": "Echo", "items": ["Tidy the FAQ page", "Prepare notes for ana cruz"]},
        {"agent": "Wren", "items": ["Tidy the FAQ page"]}]})
    (card,) = await _rows(app, "select payload from proposals where id = %s", uuid.UUID(plan["card_id"]))
    by = {a["agent"]: [i["text"] for i in a["diff_items"]] for a in card["payload"]["agents"]}
    assert by["Echo"] == ["Tidy the FAQ page"], by
    # in the app the same list marks the turn
    inapp = _fresh(ctx)
    await agent_tools.call_tool(inapp, "list_leads", {})
    assert "lead:email" in inapp.tainted_by


async def test_connector_search_of_a_marked_session_marks_the_connection(app, ctx):  # noqa: F811
    """R3-1: a session whose instruction was marked shows its (synced, agent-written) title in connector search; the
    search must mark the connection like documents, tasks and memory notes do."""
    link = await _connection(app, ctx)
    native = f"sess-{uuid.uuid4().hex[:8]}"
    sid = await _session(app, native, "Quote follow-up Zebrafinch")
    await _task_row(app, ctx, "Draft the reply", ["email"], session_id=sid)  # only the session title matches
    assert await connector.connection_origins(app, link) == []
    out = await connector._search(app, link, "Zebrafinch")
    assert any(r["id"] == f"S:{sid}" for r in out["results"])
    assert await connector.connection_origins(app, link) == ["email"]
