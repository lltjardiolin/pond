"""Release 3.8 Task 3: the `calendar` mark and who may see it, on every send path.

Calendar text (a turn that read the calendar, or anything derived from one: history, documents, memory, cards, tasks,
sessions, Chat, the connector's connection) reaches only an agent whose owner switched "Can see your calendar" on
(calendar_agent_access, per user), whatever its runtime. The email/Apollo rule (webhook agents only) is unchanged.
Synthetic taint labels stand in for the orchestrator's calendar tool (Task 4)."""
import hashlib
import json
import uuid

import pytest
import respx
from fastapi import HTTPException

from uacc import agent_tools, calendar, chat, connector, daily_runs, playbooks, policy, sessions, vault, worker
from uacc.agent_tools import ToolError, calendar_refusal_text
from uacc.api import orchestrator_routes
from uacc.auth import Principal

from .conftest import insert_person, sign_in_as
from .test_chat import API, H, _conv, claude_in, script  # noqa: F401
from .test_chat_tags import online, nova  # noqa: F401
from .test_leads_webhook import _connection, _fresh, _morning_ctx, _plan_card, _thread
from .test_sessions import (ECHO_TOPIC, _approve_all, _deliver, _echo_cards, _no_running_sessions,  # noqa: F401
                            _notes, _plan_wrapped, _round_tasks, _session, _started, trio, wrap)
from .test_webhook import (FIXED, IID, ECHO_ID, ECHO_KEY, ECHO_URL, PKEY, _send_job, _state, ctx, echo,  # noqa: F401
                           temp_master)

MSG = {"title": "Prepare for Thursday", "message": "Prepare the notes for Thursday's review"}


@pytest.fixture(autouse=True)
async def _no_grants(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from calendar_agent_access")
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from calendar_agent_access")


@pytest.fixture(autouse=True)
def _cap(monkeypatch):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)


async def _grant(app, user_id, iid, pkey, access="read"):
    async with app.state.pool.connection() as conn, conn.transaction():
        return await calendar.set_access(conn, user_id, iid, pkey, access, user_id, None)


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def _blocked(app, user_id, code="calendar") -> list[dict]:
    return [r for r in await _rows(app, "select detail, integration_id from audit_log where action = "
                                        "'orchestrator.blocked' and actor_user_id = %s order by id", user_id)
            if code in (r["detail"] or {}).get("codes", [])]


async def _cards(app, iid, title=MSG["title"]) -> list[dict]:
    return await _rows(app, "select * from proposals where integration_id = %s and title = %s", iid, title)


# --- the marks (pure) ------------------------------------------------------------------------------------------------

def test_marks_and_hosted_rule_split():
    assert agent_tools.outside_origins(["history:calendar", "email"]) == ["calendar", "email"]
    assert agent_tools.outside_taint(["calendar", "document:calendar"]) == []
    assert agent_tools.calendar_taint(["history:calendar", "agent:wren"]) == ["history:calendar"]
    assert agent_tools.marked_taint(["chat:calendar"]) == ["chat:calendar"]
    assert agent_tools.marked_taint(["chat", "chat:email", "agent:wren", "chat:calendar"]) == [
        "chat:email", "chat:calendar"]
    assert agent_tools.hosted_origins(["calendar", "apollo", "email"]) == ["apollo", "email"]
    assert agent_tools.hosted_origins(["calendar"]) == []
    assert agent_tools.OUTSIDE_TAINTS == ("email", "apollo", "sandbox")  # Release 3.9: a sandbox is outside text
    # Release 3.10 Task 4: a venture agent's brand answer is a mark origin too (not an outside-hosted one)
    assert agent_tools.MARK_ORIGINS == ("email", "apollo", "calendar", "sandbox", "brand")
    assert agent_tools.CALENDAR_TAINT == "calendar"
    # the email/Apollo rule is exactly as before
    assert agent_tools.outside_taint(["history:email", "chat:apollo", "evidence", "history"]) == [
        "history:email", "chat:apollo"]
    assert agent_tools.describe_outside(["history:calendar"]) == (
        "text from earlier in this conversation, written after reading the calendar")
    assert calendar_refusal_text("Wren") == "Wren can't see your calendar. Turn it on in Settings → Google or ask me to."


def test_later_turns_inherit_the_calendar_mark():
    """A later turn of the same orchestrator thread, a recalled memory note and a filed topic carry it, as email does."""
    from uacc.api.orchestrator_routes import initial_taint
    from uacc.orchestrator import Evidence
    assert initial_taint(Evidence(), [], None, thread_taint=[["evidence"], ["calendar"]]) == ["history:calendar"]
    assert initial_taint(Evidence(), [], None, recalled=[{"outside_sources": ["calendar"]}]) == ["memory:calendar"]
    assert initial_taint(Evidence(), [], {"topic_tainted": True, "topic_outside": ["calendar"]}) == \
        ["filing", "filing:calendar"]
    assert agent_tools.derived_labels("document", ["calendar", "email"]) == ["document:calendar", "document:email"]


def test_marked_placeholders_name_the_calendar():
    from uacc import memvault, orchestrator
    want = "an item from a turn that read email, Apollo, the calendar or a sandbox — open it to see"
    assert orchestrator.MARKED_PLACEHOLDER == worker.MARKED_TITLE == memvault.MARKED == want


# --- the orchestrator's message_agent: the card -----------------------------------------------------------------------

async def test_message_agent_refused_without_grant(app, ctx):  # noqa: F811
    ctx.tainted_by = ["evidence", "history:calendar"]
    with pytest.raises(ToolError) as err:
        await agent_tools.message_agent(ctx, {"agent": "wren", **MSG})
    assert str(err.value) == calendar_refusal_text("Wren")
    assert await _cards(app, IID) == []
    (row,) = (await _blocked(app, ctx.user_id))[-1:]  # audited, though the card's transaction failed
    assert row["integration_id"] == IID and row["detail"]["tainted_by"] == ["history:calendar"]
    assert "Thursday" not in json.dumps(row["detail"])
    # the webhook agent too (any runtime), with the calendar's words, not the email rule's
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", **MSG})
    assert out["error"] == calendar_refusal_text("Echo"), out
    # with the grant on: a card whose taint_source keeps the mark
    await _grant(app, ctx.user_id, IID, PKEY)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG})
    assert out.get("card") is True, out
    (card,) = await _cards(app, IID)
    assert f"history:calendar:{ctx.user_id}" in card["taint_source"].split(", ")
    # a turn that did not read the calendar is untouched by the switch
    await _grant(app, ctx.user_id, IID, PKEY, "off")
    ctx.tainted_by = ["evidence", "history"]
    assert (await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG})).get("card") is True


async def test_webhook_agent_with_grant_gets_calendar_card_but_not_email(app, ctx):  # noqa: F811
    await _grant(app, ctx.user_id, ECHO_ID, ECHO_KEY)
    ctx.tainted_by = ["history:calendar"]
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", **MSG})
    assert out.get("card") is True, out
    ctx.tainted_by = ["history:calendar", "email"]
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Echo", **MSG})
    assert out["error"] == agent_tools.outside_taint_error("Echo"), out
    assert len(await _cards(app, ECHO_ID)) == 1


async def test_grant_is_per_user(app, ctx, second_owner):  # noqa: F811
    """Owner B's switch for Wren is about B's calendar: it never lets owner A's calendar-marked card through."""
    await _grant(app, second_owner["user_id"], IID, PKEY)
    ctx.tainted_by = ["calendar"]
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG})
    assert out["error"] == calendar_refusal_text("Wren"), out
    async with app.state.pool.connection() as conn:
        assert await calendar.agent_can_see(conn, second_owner["user_id"], IID, PKEY)
        assert not await calendar.agent_can_see(conn, ctx.user_id, IID, PKEY)
        assert not await calendar.agent_can_see(conn, None, IID, PKEY)


async def _wren_free(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                           "and integration_id = %s", (IID,))
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', "
                           "send_verified = true where id = %s", (IID,))
        await conn.execute("update profiles set connectivity = 'online' where integration_id = %s", (IID,))


async def test_fixed_status_request_from_a_calendar_thread_is_sent(app, ctx):  # noqa: F811
    """Ruling (concerns 1+2): the app's own template carries no turn text, so it goes without the grant; a free-text
    message from the same thread, and a fixed kind with a lead's name, are still refused."""
    ctx.tainted_by = ["history:calendar"]
    await _wren_free(app)
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "wren", "kind": "status"})
    assert out.get("sent") is True, out
    (t,) = await _rows(app, "select outside_sources from tasks where id = %s", uuid.UUID(out["instruction_id"]))
    assert t["outside_sources"] == [agent_tools.calendar_label(ctx.user_id)]  # the mark still travels with the task
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG})
    assert out["error"] == calendar_refusal_text("Wren"), out
    await _wren_free(app)
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "wren", "kind": "draft_followup",
                                                                  "lead": "Ana Cruz"})
    assert out["error"] == calendar_refusal_text("Wren"), out
    assert agent_tools.calendar_exempt_kind("status") and agent_tools.calendar_exempt_kind("task_status")
    assert agent_tools.calendar_exempt_kind("plan_status") and agent_tools.calendar_exempt_kind("weekly_scorecard")
    assert not any(agent_tools.calendar_exempt_kind(k) for k in policy.LEAD_KINDS)
    assert not agent_tools.calendar_exempt_kind(None)
    # final fix I-1: text that only matches a template is exempt only for the slotless kinds a Chat tag makes
    assert agent_tools.CALENDAR_SLOTLESS_KINDS == {"status", "today", "open_items"}
    assert not any(agent_tools.calendar_exempt_text(k) for k in ("weekly_scorecard", "plan_status", "task_status",
                                                                 "connection_test", None, *policy.LEAD_KINDS))


# A text a calendar invitation could steer the orchestrator into: the weekly template, its venture rows carrying
# calendar words
STEERED = policy.render_request("weekly_scorecard", {"week": __import__("datetime").date(2026, 11, 16), "rows": [
    {"venture": "Acme Buyout Thu", "delivered": 0, "replied": 0, "confirmed": 0, "emails_sent": 0, "needs_reply": 0,
     "items": []}]})


async def test_a_weekly_shaped_message_from_a_calendar_turn_is_refused(app, ctx):  # noqa: F811
    """Final fix I-1: weekly_scorecard's rows interpolate venture names, so the orchestrator's message_agent whose text
    fullmatches the weekly template is refused for an agent without the grant: at the card, at Approve and in the
    worker."""
    from uacc.api import proposal_routes
    assert policy.fixed_request_kind(STEERED) == "weekly_scorecard"
    ctx.tainted_by = ["evidence", "calendar"]
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Weekly scorecard",
                                                             "message": STEERED})
    assert out["error"] == calendar_refusal_text("Wren"), out
    assert await _cards(app, IID, "Weekly scorecard") == []
    p = {"taint_source": agent_tools.calendar_label(ctx.user_id), "instructions": STEERED + policy.CARD_FOOTER,
         "user_id": ctx.user_id, "integration_id": IID, "profile_key": PKEY}
    async with app.state.pool.connection() as conn:
        with pytest.raises(HTTPException) as err:
            await proposal_routes.calendar_recheck(conn, p, "Wren", ctx.user_id)
    assert err.value.status_code == 409
    cmd = {"authority": "card", "effect": "internal", "integration_id": IID, "profile_key": PKEY,
           "task_marks": ["calendar"], "task_owner": ctx.user_id, "task_request_kind": None}
    out = await worker._policy_refusal(app.state.pool, app.state.registry, cmd, STEERED + policy.CARD_FOOTER)
    assert out is not None and out[2] == {"codes": ["calendar"]}, out
    # the app's own weekly send (request_kind stored by send_internal_instruction, orchestrator authority) still goes
    for app_cmd in ({**cmd, "task_request_kind": "weekly_scorecard"}, {**cmd, "authority": "orchestrator"}):
        assert await worker._policy_refusal(app.state.pool, app.state.registry, app_cmd,
                                            STEERED + policy.TASK_FOOTER) is None


async def test_a_document_saved_after_reading_the_calendar_marks_who_reads_it(app, ctx):  # noqa: F811
    writer = _fresh(ctx, chat="claude", tainted_by=["chat", "chat:calendar"])
    doc_id = (await agent_tools.save_document(writer, {"title": "Thursday notes", "body": "Ana at 3pm"}))["saved"]
    (row,) = await _rows(app, "select outside_sources from documents where id = %s", uuid.UUID(doc_id[2:]))
    assert row["outside_sources"] == [agent_tools.calendar_label(ctx.user_id)]
    reader = _fresh(ctx, thread_id=await _thread(app, ctx.user_id))
    await agent_tools.call_tool(reader, "read_document", {"id": doc_id})
    assert f"document:calendar:{ctx.user_id}" in reader.tainted_by
    out = await agent_tools.call_tool(reader, "message_agent", {"agent": "wren", **MSG})
    assert out["error"] == calendar_refusal_text("Wren"), out
    ctx.tainted_by = ["calendar"]
    out = await agent_tools.call_tool(ctx, "remember", {"note": "Thursday is busy."})
    (note,) = await _rows(app, "select outside_sources from orchestrator_memory where id = %s",
                          uuid.UUID(out["memory_id"]))
    assert note["outside_sources"] == [agent_tools.calendar_label(ctx.user_id)]


# --- Approve on the card ---------------------------------------------------------------------------------------------

async def test_card_approve_rechecks_grant(app, client, signed_in, ctx):  # noqa: F811
    await _grant(app, ctx.user_id, IID, PKEY)
    ctx.tainted_by = ["document:calendar"]
    card_id = (await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG}))["card_id"]
    await _grant(app, ctx.user_id, IID, PKEY, "off")
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card_id))
    jobs = len(await _rows(app, "select id from jobs where kind = 'send_message'"))
    r = await client.post(f"/api/v2/proposals/{card_id}/approve", headers=H,
                          json={"nonce": vault.decrypt(p["nonce_ciphertext"])})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == f"{calendar_refusal_text('Wren')} Nothing was sent."
    assert len(await _rows(app, "select id from jobs where kind = 'send_message'")) == jobs  # nothing queued
    (p,) = await _rows(app, "select status from proposals where id = %s", uuid.UUID(card_id))
    assert p["status"] == "proposed"  # the card stays open
    # switched on again: it goes, and its task keeps the calendar mark (the worker's final gate reads it)
    await _grant(app, ctx.user_id, IID, PKEY)
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card_id))
    r = await client.post(f"/api/v2/proposals/{card_id}/approve", headers=H,
                          json={"nonce": vault.decrypt(p["nonce_ciphertext"])})
    assert r.status_code == 200, r.text
    (t,) = await _rows(app, "select outside_sources from tasks where id = %s", uuid.UUID(r.json()["task_id"]))
    assert t["outside_sources"] == [agent_tools.calendar_label(ctx.user_id)]


# --- fix round 1: the mark names whose calendar it is -----------------------------------------------------------------

def test_calendar_marks_name_their_owner():
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert agent_tools.calendar_label(a) == f"calendar:{a}"
    assert agent_tools.qualify(["calendar", "history:calendar", "email", f"idea:calendar:{b}"], a) == [
        f"calendar:{a}", f"history:calendar:{a}", "email", f"idea:calendar:{b}"]
    assert agent_tools.outside_origins([f"idea:calendar:{b}", "history:email"]) == [f"calendar:{b}", "email"]
    assert agent_tools.derived_labels("chat", [f"calendar:{b}"]) == [f"chat:calendar:{b}"]
    assert agent_tools.calendar_taint([f"chat:calendar:{b}", "chat"]) == [f"chat:calendar:{b}"]
    assert agent_tools.outside_taint([f"chat:calendar:{b}"]) == [] and agent_tools.hosted_origins([f"calendar:{b}"]) == []
    assert agent_tools.calendar_owners([f"idea:calendar:{b}", "history:calendar"], a) == sorted([a, b])
    assert agent_tools.describe_outside([f"history:calendar:{b}"]) == (
        "text from earlier in this conversation, written after reading the calendar")


async def test_taint_hook_names_the_turns_person(app, ctx):  # noqa: F811
    agent_tools.taint_calendar(ctx)
    agent_tools._taint(ctx, "calendar")  # a bare label is the turn's person's too
    assert ctx.tainted_by == [agent_tools.calendar_label(ctx.user_id)]


async def test_another_owners_calendar_needs_their_grant(app, ctx, second_owner):  # noqa: F811
    """A's calendar -> an idea -> B's orchestrator lists it -> B (who let Wren see B's calendar) messages Wren: refused,
    naming A; once A lets Wren see A's calendar, it goes."""
    from uacc import ideas
    from dataclasses import replace
    a = ctx.user_id
    writer = replace(ctx, tainted_by=[], steps=[], cards=[])
    agent_tools.taint_calendar(writer)
    async with app.state.pool.connection() as conn:
        idea = await ideas.save(conn, a, {"title": "Thursday clinic follow-up", "kind": "money", "next_step": "",
                                          "venture_id": None, "document_id": None}, pending=False,
                                outside_sources=agent_tools.turn_origins(writer))
        assert (await (await conn.execute("select outside_sources from ideas where id = %s",
                                          (uuid.UUID(str(idea["id"])),))).fetchone())["outside_sources"] == [
            agent_tools.calendar_label(a)]
        thread = (await (await conn.execute("insert into orchestrator_threads (user_id, title) values (%s, 'B') "
                                            "returning id", (second_owner["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'ideas', %s) returning id""",
            (second_owner["user_id"], second_owner["device_id"], thread))).fetchone())["id"]
    b = replace(ctx, user_id=second_owner["user_id"], device_id=second_owner["device_id"], thread_id=thread,
                turn_id=turn, tainted_by=[], steps=[], cards=[])
    await agent_tools.call_tool(b, "list_ideas", {})
    assert f"idea:calendar:{a}" in b.tainted_by, b.tainted_by
    await _grant(app, second_owner["user_id"], IID, PKEY)
    out = await agent_tools.call_tool(b, "message_agent", {"agent": "wren", **MSG})
    assert out["error"] == "Owner hasn't let Wren see their calendar.", out
    (row,) = (await _blocked(app, second_owner["user_id"]))[-1:]
    assert row["detail"]["owner"] == str(a)
    await _grant(app, a, IID, PKEY)
    out = await agent_tools.call_tool(b, "message_agent", {"agent": "wren", **MSG})
    assert out.get("card") is True, out
    (card,) = await _rows(app, "select taint_source from proposals where id = %s", uuid.UUID(out["card_id"]))
    assert f"idea:calendar:{a}" in card["taint_source"].split(", ")
    # only A's calendar is in B's turn: A's switch decides, B's being off does not matter
    await _grant(app, second_owner["user_id"], IID, PKEY, "off")
    assert (await agent_tools.call_tool(b, "message_agent", {"agent": "wren", **MSG})).get("card") is True


async def test_a_mark_from_two_owners_needs_both(app, ctx, second_owner):  # noqa: F811
    a, b = ctx.user_id, second_owner["user_id"]
    ctx.tainted_by = [agent_tools.calendar_label(a), f"idea:calendar:{b}"]
    await _grant(app, a, IID, PKEY)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG})
    assert out["error"] == "Owner Two hasn't let Wren see their calendar.", out
    await _grant(app, a, IID, PKEY, "off")
    await _grant(app, b, IID, PKEY)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG})
    assert out["error"] == calendar_refusal_text("Wren"), out  # the acting person's own calendar first
    await _grant(app, a, IID, PKEY)
    assert (await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG})).get("card") is True


async def test_approve_and_worker_check_the_source_owners_not_the_approver(app, ctx, second_owner):  # noqa: F811
    from uacc.api import proposal_routes
    a = ctx.user_id
    await _grant(app, a, IID, PKEY)
    ctx.tainted_by = ["calendar"]
    card_id = (await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", **MSG}))["card_id"]
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card_id))
    async with app.state.pool.connection() as conn:
        await proposal_routes.calendar_recheck(conn, p, "Wren", second_owner["user_id"])  # B approves: A's grant is on
        await _grant(app, a, IID, PKEY, "off")
        with pytest.raises(HTTPException) as err:
            await proposal_routes.calendar_recheck(conn, p, "Wren", second_owner["user_id"])
        assert err.value.detail == "Owner hasn't let Wren see their calendar. Nothing was sent."
    cmd = {"authority": "card", "effect": "internal", "integration_id": IID, "profile_key": PKEY,
           "task_marks": agent_tools.outside_origins(p["taint_source"].split(", ")),
           "task_owner": second_owner["user_id"]}  # the task of B's approval
    await _grant(app, second_owner["user_id"], IID, PKEY)  # B's grant does not cover A's calendar
    out = await worker._policy_refusal(app.state.pool, app.state.registry, cmd, "Prepare it" + policy.CARD_FOOTER)
    assert out[3] == "Not sent: Owner hasn't let Wren see their calendar.", out
    await _grant(app, a, IID, PKEY)
    assert await worker._policy_refusal(app.state.pool, app.state.registry, cmd,
                                        "Prepare it" + policy.CARD_FOOTER) is None


async def test_a_greyed_fixed_request_card_passes_the_calendar_gate(app, ctx):  # noqa: F811
    """Minor 1: "@wren status" while Wren can't be sent to becomes the template's card: it passes the calendar gate at
    make_agent_card and at Approve, as the template would have been sent; free text from the same turn does not."""
    from uacc.api import proposal_routes
    ctx.tainted_by = ["chat", "chat:calendar"]
    message = policy.render_request("status")
    async with app.state.pool.connection() as conn, conn.transaction():
        out = await agent_tools.make_agent_card(conn, ctx, IID, PKEY, "Wren", policy.request_title("status", None),
                                                message, require_draft=False, wait_closed_gate=True)
    assert out.get("card") is True, out
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(out["card_id"]))
    async with app.state.pool.connection() as conn:
        await proposal_routes.calendar_recheck(conn, p, "Wren", ctx.user_id)  # no refusal
        with pytest.raises(HTTPException):
            await proposal_routes.calendar_recheck(conn, {**p, "instructions": "Prepare the Thursday notes"}, "Wren",
                                                   ctx.user_id)
    with pytest.raises(ToolError) as err:
        async with app.state.pool.connection() as conn, conn.transaction():
            await agent_tools.make_agent_card(conn, ctx, IID, PKEY, "Wren", "Notes", "Prepare the Thursday notes",
                                              require_draft=False, wait_closed_gate=True)
    assert str(err.value) == calendar_refusal_text("Wren")


# --- the worker: the last gate ---------------------------------------------------------------------------------------

FREE = "Prepare the notes for Thursday's review" + policy.CARD_FOOTER


@pytest.mark.parametrize("authority", ["card", "orchestrator", "owner"])
async def test_worker_final_gate_refuses_marked_task(app, ctx, authority):  # noqa: F811
    job, task_id = await _send_job(app, ctx, FREE, authority=authority)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set outside_sources = '{calendar}' where id = %s", (task_id,))
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(ECHO_URL).respond(202)
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    assert not route.called  # nothing reached the webhook agent
    s = await _state(app, task_id)
    assert s["state"] == "failed" and s["reconciliation"] == "not sent: calendar access is off", s
    (a,) = await _rows(app, "select outcome, detail from audit_log where action = 'dispatch.refused' "
                            "and target = (select message_command_id::text from tasks where id = %s)", task_id)
    assert a["outcome"] == "policy" and a["detail"] == {"codes": ["calendar"]}
    (n,) = await _rows(app, "select body from notifications where dedupe_key = "
                            "(select 'cmd:' || message_command_id || ':failed' from tasks where id = %s)", task_id)
    assert n["body"].startswith("Not sent: " + calendar_refusal_text("Echo"))


async def test_worker_lets_a_marked_task_go_with_the_grant(app, ctx):  # noqa: F811
    await _grant(app, ctx.user_id, ECHO_ID, ECHO_KEY)
    with respx.mock(assert_all_called=True) as router:
        route = router.post(ECHO_URL).respond(202)
        job, task_id = await _send_job(app, ctx, FREE, authority="card")
        async with app.state.pool.connection() as conn:
            await conn.execute("update tasks set outside_sources = '{calendar}' where id = %s", (task_id,))
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    assert route.called and (await _state(app, task_id))["state"] == "sent"


@pytest.mark.parametrize("text", [FIXED, policy.render_request("task_status") + policy.TASK_FOOTER,
                                  policy.render_request("plan_status", {"items": [1, 2]}) + policy.TASK_FOOTER])
async def test_status_check_after_access_switched_off_is_sent(app, ctx, text):  # noqa: F811
    """Ruling: a status check (fixed template) of a calendar-marked task still goes after the switch is off."""
    await _grant(app, ctx.user_id, ECHO_ID, ECHO_KEY)
    await _grant(app, ctx.user_id, ECHO_ID, ECHO_KEY, "off")
    with respx.mock(assert_all_called=True) as router:
        route = router.post(ECHO_URL).respond(202)
        job, task_id = await _send_job(app, ctx, text)
        async with app.state.pool.connection() as conn:
            await conn.execute("update tasks set outside_sources = '{calendar}' where id = %s", (task_id,))
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    assert route.called and (await _state(app, task_id))["state"] == "sent"


async def test_worker_gate_reads_the_task_owners_grant_for_any_runtime(app, ctx, second_owner):  # noqa: F811
    cmd = {"authority": "card", "effect": "internal", "integration_id": IID, "profile_key": PKEY,
           "task_marks": ["calendar"], "task_owner": ctx.user_id}
    text = "Prepare the notes" + policy.CARD_FOOTER
    await _grant(app, second_owner["user_id"], IID, PKEY)  # someone else's switch
    out = await worker._policy_refusal(app.state.pool, app.state.registry, cmd, text)
    assert out == ("policy", "calendar access is off", {"codes": ["calendar"]},
                   "Not sent: " + calendar_refusal_text("Wren"))
    assert await worker._policy_refusal(app.state.pool, app.state.registry, {**cmd, "task_owner": None}, text)
    await _grant(app, ctx.user_id, IID, PKEY)
    assert await worker._policy_refusal(app.state.pool, app.state.registry, cmd, text) is None
    assert await worker._policy_refusal(app.state.pool, app.state.registry,
                                        {**cmd, "task_marks": ["email"]}, text) is None  # Wren: email is fine
    await _grant(app, ctx.user_id, IID, PKEY, "off")
    assert await worker._policy_refusal(app.state.pool, app.state.registry, cmd, FIXED) is None  # the app's template


# --- the morning plan ------------------------------------------------------------------------------------------------

async def test_morning_plan_items_left_out_and_approve_refused(app, ctx):  # noqa: F811
    mctx = await _morning_ctx(app, ctx, tainted_by=["history:calendar"])
    await _grant(app, mctx.user_id, ECHO_ID, ECHO_KEY)  # the webhook agent may see it; Wren may not
    out = await daily_runs.propose_plan(mctx, {"agents": [{"agent": "Echo", "items": ["Tidy the FAQ page"]},
                                                          {"agent": "Wren", "items": ["Tidy the FAQ page"]}]})
    assert out["blocked_items"] == 1, out
    assert any(n.startswith(f"Wren: {calendar_refusal_text('Wren')} Its items were left out") for n in out["notes"])
    assert out["left_out"] == [{"agent": "Wren", "items": 1, "code": "calendar",
                                "reason": "this run read text from earlier in this conversation, written after "
                                          "reading the calendar"}]
    (card,) = await _rows(app, "select payload, instructions, taint_source from proposals where id = %s",
                          uuid.UUID(out["card_id"]))
    assert [a["agent"] for a in card["payload"]["agents"]] == ["Echo"]
    assert "Wren can't see your calendar" in card["instructions"]
    # approve_plan of a card carrying the calendar mark: 409 for an agent without the grant
    principal = Principal(user_id=mctx.user_id, device_id=mctx.device_id, role="owner")
    async with app.state.pool.connection() as conn:
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await daily_runs.approve_plan(conn, principal, _plan_card(mctx, IID, PKEY, "Wren", "Tidy the FAQ page",
                                                                          "evidence, history:calendar"), {})
        assert err.value.status_code == 409
        assert err.value.detail == f"{calendar_refusal_text('Wren')} Nothing was sent."
        with pytest.raises(HTTPException) as err:  # the webhook agent, with the grant, gets past this rule (fails later: fake card)
            async with conn.transaction():
                await daily_runs.approve_plan(conn, principal, _plan_card(
                    mctx, ECHO_ID, ECHO_KEY, "Echo", "Tidy the FAQ page", "evidence, history:calendar"), {})
        assert "calendar" not in str(err.value.detail)


async def test_morning_plan_without_calendar_reads_no_grant(app, ctx):  # noqa: F811
    mctx = await _morning_ctx(app, ctx, tainted_by=["history"])
    out = await daily_runs.propose_plan(mctx, {"agents": [{"agent": "Wren", "items": ["Tidy the FAQ page"]}]})
    assert out["blocked_items"] == 0 and out.get("plan") is True, out


# --- playbooks -------------------------------------------------------------------------------------------------------

async def test_playbook_approve_refused_without_grant(app, ctx):  # noqa: F811
    ctx.tainted_by = ["memory:calendar"]
    with pytest.raises(ToolError) as err:
        await playbooks.propose(ctx, {"agent": "wren", "text": "1. Tidy the FAQ page"})
    assert str(err.value) == calendar_refusal_text("Wren")
    assert (await agent_tools.call_tool(ctx, "propose_playbook", {"agent": "wren", "text": "1. Tidy the FAQ page"})
            )["error"] == calendar_refusal_text("Wren")
    await _grant(app, ctx.user_id, IID, PKEY)
    card_id = (await playbooks.propose(ctx, {"agent": "wren", "text": "1. Tidy the FAQ page"}))["card_id"]
    (row,) = await _rows(app, "select outside_sources from playbooks where proposal_id = %s", uuid.UUID(card_id))
    assert row["outside_sources"] == [agent_tools.calendar_label(ctx.user_id)]
    await _grant(app, ctx.user_id, IID, PKEY, "off")
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card_id))
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    async with app.state.pool.connection() as conn:
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await playbooks.approve(conn, principal, p, {})
        assert err.value.status_code == 409
        assert err.value.detail == f"{calendar_refusal_text('Wren')} It was not approved."
        # the stored playbook's own mark counts too (a card whose taint_source lost it)
        await conn.execute("update proposals set taint_source = 'evidence' where id = %s", (p["id"],))
        with pytest.raises(HTTPException) as err:
            async with conn.transaction():
                await playbooks.approve(conn, principal, {**p, "taint_source": "evidence"}, {})
        assert "can't see your calendar" in err.value.detail
    await _grant(app, ctx.user_id, IID, PKEY)
    async with app.state.pool.connection() as conn, conn.transaction():
        assert (await playbooks.approve(conn, principal, p, {}))["version"] >= 1


async def test_playbook_for_echo_with_grant_is_not_refused_by_the_hosted_rule(app, ctx):  # noqa: F811
    """playbooks.approve's webhook check uses hosted_origins: a calendar-only mark is the webhook agent's grant's business."""
    await _grant(app, ctx.user_id, ECHO_ID, ECHO_KEY)
    ctx.tainted_by = ["calendar"]
    card_id = (await playbooks.propose(ctx, {"agent": "Echo", "text": "1. Tidy the FAQ page"}))["card_id"]
    (p,) = await _rows(app, "select * from proposals where id = %s", uuid.UUID(card_id))
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    async with app.state.pool.connection() as conn, conn.transaction():
        assert (await playbooks.approve(conn, principal, p, {}))["version"] >= 1


# --- Chat ------------------------------------------------------------------------------------------------------------

async def _loki_answer(app, ctx, cid, taint) -> uuid.UUID:
    async with app.state.pool.connection() as conn:
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id, tainted_by, answer)
               values (%s, %s, 'm', 'q', %s, %s, 'You meet Ana at 3pm Thursday') returning id""",
            (ctx.user_id, ctx.device_id, ctx.thread_id, taint))).fetchone())["id"]
        return (await (await conn.execute(
            """insert into chat_messages (conversation_id, role, text, status, loki_turn_id)
               values (%s, 'loki', 'You meet Ana at 3pm Thursday', 'done', %s) returning id""",
            (cid, turn))).fetchone())["id"]


async def test_at_orchestrator_from_chat_keeps_calendar_mark(app, client, signed_in, ctx, monkeypatch):  # noqa: F811
    cid = await _conv(client)
    answer = await _loki_answer(app, ctx, uuid.UUID(cid), ["evidence", "history:calendar"])
    seen = []

    async def ask_from_chat(state, principal, question, title, track, **kw):
        seen.append(kw["taint"])
        return ctx.thread_id
    monkeypatch.setattr(orchestrator_routes, "ask_from_chat", ask_from_chat)
    q = await client.post(f"{API}/conversations/{cid}/quote", headers=H, json={"message_id": str(answer)})
    assert q.status_code == 200, q.text
    r = await client.post(f"{API}/conversations/{cid}/messages", headers=H,
                          json={"text": "> You meet Ana at 3pm Thursday\n@orchestrator what should I prepare?"})
    assert r.status_code == 202, r.text
    assert seen and "chat:calendar" in seen[-1] and "chat" in seen[-1], seen
    # and a tag of Wren from the same quote is refused (the card's taint carries the mark)
    principal = Principal(user_id=ctx.user_id, device_id=ctx.device_id, role="owner")
    (out,) = await chat.dispatch_agents(app.state, principal, uuid.UUID(cid), uuid.uuid4(), "@wren prepare it",
                                        [(IID, PKEY)], ["chat", "chat:calendar"], [])
    assert out["kind"] == "refused" and out["reason"] == calendar_refusal_text("Wren"), out


async def test_chat_quote_of_an_agent_reply_to_a_calendar_task(app, client, signed_in, ctx):  # noqa: F811
    """An agent allowed to see the calendar may quote it back in Chat: its reply carries the calendar mark (only the
    calendar: an agent reply to an email-marked task stays unmarked, as before)."""
    cid = uuid.UUID(await _conv(client))
    job, task_id = await _send_job(app, ctx, FIXED)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set outside_sources = '{calendar,email}' where id = %s", (task_id,))
        reply = (await (await conn.execute(
            """insert into chat_messages (conversation_id, role, text, status, agent_integration_id,
                                          agent_profile_key, task_id, agent_event)
               values (%s, 'agent', 'The owner meets Ana on Thursday at 3pm', 'done', %s, %s, %s, 'replied')
               returning id""", (cid, ECHO_ID, ECHO_KEY, task_id))).fetchone())["id"]
        rows = await chat.taint_sources(conn, cid, ctx.user_id)
        taint, _ = await chat.message_taint(conn, cid, ctx.user_id, [{"kind": "message", "id": str(reply)}],
                                            app.state.registry, rows=rows, hits=set())
        assert await chat.conversation_origins(conn, cid) == ["calendar"]
        assert "chat:calendar" in taint and "chat:email" not in taint, taint
        await conn.execute("update tasks set outside_sources = '{email}' where id = %s", (task_id,))
        assert await chat.conversation_origins(conn, cid) == []
        rows = await chat.taint_sources(conn, cid, ctx.user_id)
        taint, _ = await chat.message_taint(conn, cid, ctx.user_id, [{"kind": "message", "id": str(reply)}],
                                            app.state.registry, rows=rows, hits=set())
        assert not agent_tools.marked_taint(taint), taint


# --- the connector ---------------------------------------------------------------------------------------------------

async def test_connector_message_agent_after_its_calendar_mark(app, ctx):  # noqa: F811
    link = await _connection(app, ctx)
    async with app.state.pool.connection() as conn:
        await conn.execute("update connections set outside_sources = '{calendar}' where id = %s",
                           (uuid.UUID(link.connection_id),))
    assert await connector.connection_origins(app, link) == ["calendar"]
    with pytest.raises(Exception) as err:
        await connector._message_agent(app, link, "Wren", MSG["title"], MSG["message"])
    assert calendar_refusal_text("Wren") in str(err.value)
    await _grant(app, ctx.user_id, IID, PKEY)
    out = await connector._message_agent(app, link, "Wren", MSG["title"], MSG["message"])
    assert out["card"] is True
    (card,) = await _rows(app, "select taint_source from proposals where id = %s", uuid.UUID(out["card_id"]))
    assert "connector:calendar" in card["taint_source"]


# --- agent sessions --------------------------------------------------------------------------------------------------

async def test_session_round_not_sent_to_agent_without_grant(app, client, claude_in, script, nova):  # noqa: F811
    cid, out, s = await _started(app, client)
    await _approve_all(client, cid, out)
    r1 = await _round_tasks(app, s["id"], 1)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set outside_sources = '{calendar}' where id = %s", (r1["hermes-test"]["id"],))
    await _grant(app, claude_in["user_id"], "hermes-test", "wren")  # Wren may see it; Nova may not
    await _deliver(app, r1["hermes-test"], "Wren: the owner is free on Thursday afternoon.")
    await _deliver(app, r1["hermes-two"], "Nova: start lower.")
    texts = await _notes(client, cid)
    assert f"Round 2 was not sent to Nova: {calendar_refusal_text('Nova')}" in texts, texts
    assert "Round 2 of 3: Wren." in texts
    r2 = await _round_tasks(app, s["id"], 2)
    assert set(r2) == {"hermes-test"} and r2["hermes-test"]["outside_sources"] == ["calendar"]
    rows = await _blocked(app, claude_in["user_id"])
    assert rows and rows[-1]["integration_id"] == "hermes-two" and rows[-1]["detail"]["session_round"] == 2
    # the agent with the grant still gets its round, exactly as the worker re-renders it
    async with app.state.pool.connection() as conn:
        expected = await sessions.expected_text(conn, r2["hermes-test"]["id"])
    posted = []
    await _deliver(app, r2["hermes-test"], "Wren: still Thursday.", posted=posted)
    assert posted and posted[0]["input"] == expected


@pytest.mark.parametrize("granted", [False, True])
async def test_session_summary_card_refused_without_grant(app, client, claude_in, script, trio, granted):  # noqa: F811
    cid, out, s = await _started(app, client, ECHO_TOPIC)
    await _approve_all(client, cid, out)
    r1 = await _round_tasks(app, s["id"], 1)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set outside_sources = '{calendar}' where id = %s", (r1["hermes-test"]["id"],))
    for iid, pkey in (("hermes-test", "wren"), ("hermes-two", "main")) + (((ECHO_ID, ECHO_KEY),) if granted else ()):
        await _grant(app, claude_in["user_id"], iid, pkey)
    for n in (1, 2):
        rn = await _round_tasks(app, s["id"], n)
        await _deliver(app, rn["hermes-test"], "Wren: Thursday works." if n == 1 else "NOTHING TO ADD")
        await _deliver(app, rn["hermes-two"], "Nova: start lower." if n == 1 else "NOTHING TO ADD")
    s = await _session(app, cid)
    cards = await _echo_cards(app, s["id"])
    if granted:
        assert s["summary_state"] == "open" and len(cards) == 1
        (p,) = await _rows(app, "select taint_source from proposals where id = %s", cards[0]["id"])
        assert "session:calendar" in p["taint_source"]
    else:
        assert s["summary_state"] == "skipped" and cards == []
        assert f"Echo was not asked to summarize: {calendar_refusal_text('Echo')}" in await _notes(client, cid)


async def test_wrapup_make_task_refused_without_grant(app, client, claude_in, script, nova, wrap):  # noqa: F811
    answer = "Plan.\nSTEP | Nova | Set the package prices by Tuesday\nSTEP | Wren | Draft the quote"
    cid, s = await _plan_wrapped(app, client, wrap, answer)
    r1 = await _round_tasks(app, s["id"], 1)
    async with app.state.pool.connection() as conn:
        await conn.execute("update tasks set outside_sources = '{calendar}' where id = %s", (r1["hermes-test"]["id"],))
    await _grant(app, claude_in["user_id"], "hermes-test", "wren")
    before = len(await _rows(app, "select id from proposals"))
    r = await client.post(f"{API}/sessions/{s['id']}/make-task", headers=H, json={"step": 1})
    assert r.status_code == 409 and r.json()["detail"] == calendar_refusal_text("Nova"), r.text
    assert len(await _rows(app, "select id from proposals")) == before
    r = await client.post(f"{API}/sessions/{s['id']}/make-task", headers=H, json={"step": 2})
    assert r.status_code == 200, r.text
    (p,) = await _rows(app, "select taint_source from proposals where id = %s", uuid.UUID(r.json()["card_id"]))
    assert "session:calendar" in p["taint_source"]


# --- the grant routes ------------------------------------------------------------------------------------------------

async def test_grant_routes_owner_only_and_audited(app, client, signed_in):
    r = await client.get("/api/v2/calendar/agents")
    assert r.status_code == 200, r.text
    wren = next(a for a in r.json()["agents"] if a["integration_id"] == IID)
    assert wren == {"integration_id": IID, "profile_key": PKEY, "agent": "Wren", "company": "Test", "access": "off",
                    "outside": False}
    r = await client.put(f"/api/v2/calendar/agents/{IID}/{PKEY}", headers=H, json={"access": "read"})
    assert r.status_code == 200, r.text
    assert r.json()["access"] == "read" and r.json()["agent"] == f"{IID}:{PKEY}"
    assert next(a for a in (await client.get("/api/v2/calendar/agents")).json()["agents"]
                if a["integration_id"] == IID)["access"] == "read"
    (a,) = (await _rows(app, "select detail, target from audit_log where action = 'agent.calendar_access' "
                             "and actor_user_id = %s order by id", signed_in["user_id"]))[-1:]
    assert a["detail"] == {"agent": f"{IID}:{PKEY}", "from": "off", "to": "read", "by": str(signed_in["user_id"])}
    assert a["target"] == str(signed_in["user_id"])
    r = await client.put(f"/api/v2/calendar/agents/{IID}/{PKEY}", headers=H, json={"access": "off"})
    assert r.status_code == 200
    (a,) = (await _rows(app, "select detail from audit_log where action = 'agent.calendar_access' "
                             "and actor_user_id = %s order by id", signed_in["user_id"]))[-1:]
    assert a["detail"]["from"] == "read" and a["detail"]["to"] == "off"
    # only main agents, only off/read
    assert (await client.put(f"/api/v2/calendar/agents/{IID}/default", headers=H,
                             json={"access": "read"})).status_code == 404
    assert (await client.put("/api/v2/calendar/agents/nobody/x", headers=H, json={"access": "read"})).status_code == 404
    assert (await client.put(f"/api/v2/calendar/agents/{IID}/{PKEY}", headers=H,
                             json={"access": "write"})).status_code == 422
    # a member is refused
    member = await insert_person(app, "member", "Member")
    sign_in_as(client, member)
    assert (await client.get("/api/v2/calendar/agents")).status_code == 403
    assert (await client.put(f"/api/v2/calendar/agents/{IID}/{PKEY}", headers=H,
                             json={"access": "read"})).status_code == 403
    async with app.state.pool.connection() as conn:
        assert await calendar.grants(conn, member["user_id"]) == {}


async def test_webhook_grant_needs_confirm(app, client, signed_in, echo):  # noqa: F811
    listed = next(a for a in (await client.get("/api/v2/calendar/agents")).json()["agents"]
                  if a["integration_id"] == ECHO_ID)
    assert listed["outside"] is True and listed["access"] == "off" and listed["agent"] == "Echo"
    r = await client.put(f"/api/v2/calendar/agents/{ECHO_ID}/{ECHO_KEY}", headers=H, json={"access": "read"})
    assert r.status_code == 409
    assert r.json()["detail"] == {"confirm_required": True,
                                  "message": "Echo is hosted outside Pond; your events will leave this server."}
    async with app.state.pool.connection() as conn:
        assert await calendar.grants(conn, signed_in["user_id"]) == {}
    # the passkey step-up, as People (ruling, concern 5)
    token_hash = hashlib.sha256(signed_in["token"].encode()).digest()
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = now() - interval '1 minute' "
                           "where token_hash = %s", (token_hash,))
    r = await client.put(f"/api/v2/calendar/agents/{ECHO_ID}/{ECHO_KEY}", headers=H,
                         json={"access": "read", "confirm": True})
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True, r.text
    async with app.state.pool.connection() as conn:
        assert await calendar.grants(conn, signed_in["user_id"]) == {}
    # a company agent needs no step-up; switching off never does
    assert (await client.put(f"/api/v2/calendar/agents/{IID}/{PKEY}", headers=H,
                             json={"access": "read"})).status_code == 200
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = now() + interval '10 minutes' "
                           "where token_hash = %s", (token_hash,))
    r = await client.put(f"/api/v2/calendar/agents/{ECHO_ID}/{ECHO_KEY}", headers=H,
                         json={"access": "read", "confirm": True})
    assert r.status_code == 200 and r.json()["access"] == "read"
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = now() - interval '1 minute' "
                           "where token_hash = %s", (token_hash,))
    r = await client.put(f"/api/v2/calendar/agents/{ECHO_ID}/{ECHO_KEY}", headers=H, json={"access": "off"})
    assert r.status_code == 200 and r.json()["access"] == "off"  # switching off needs no confirm or step-up


async def test_disconnect_drops_the_grants(app, client, signed_in):
    await _grant(app, signed_in["user_id"], IID, PKEY)
    r = await client.delete("/api/v2/calendar/connection", headers=H)
    assert r.status_code == 200
    async with app.state.pool.connection() as conn:
        assert not await calendar.agent_can_see(conn, signed_in["user_id"], IID, PKEY)


async def test_weekly_taint_detail_stores_calendar_marks_in_words(app, ctx, second_owner):  # noqa: F811
    """Final fix (Task 4 parked): a weekly outside card's payload.taint_detail never keeps a raw calendar:<uuid>."""
    from types import SimpleNamespace

    from uacc import weekly
    me, other = ctx.user_id, second_owner["user_id"]
    wctx = SimpleNamespace(user_id=me, pool=app.state.pool,
                           tainted_by=["agent:Remy", f"calendar:{me}", f"document:calendar:{other}", "calendar"])
    detail = await weekly._taint_detail(wctx)
    assert detail == ["Remy", "your calendar", "Owner Two's calendar (a document)"], detail
    assert not any(str(me) in d or str(other) in d for d in detail)


@pytest.mark.parametrize("label", ["agent:brandon", "agent:emailer", "session:apollonia", "agent:sandboxer",
                                   "tracker:calendary", "agent:calendar-bot", "document:emails"])
def test_a_name_that_starts_like_an_origin_is_not_one(label):
    """Follow-up 3, N7: origins match whole ':'-parts, so an agent called Brandon or Emailer is not "brand" or
    "email"."""
    assert agent_tools._label_origins(label) == set()
    assert agent_tools.outside_origins([label]) == []
    assert agent_tools._outside_origin(label) is None
    assert agent_tools.qualify([label], "11111111-2222-3333-4444-555555555555") == [label]


@pytest.mark.parametrize("label,origins", [
    ("email", {"email"}), ("email:thread-1", {"email"}), ("history:email", {"email"}),
    ("instructions:email", {"email"}), ("history:apollo", {"apollo"}), ("document:apollo", {"apollo"}),
    ("chat:calendar", {"calendar"}), ("calendar", {"calendar"}),
    ("calendar:11111111-2222-3333-4444-555555555555", {"calendar:11111111-2222-3333-4444-555555555555"}),
    ("idea:calendar:11111111-2222-3333-4444-555555555555", {"calendar:11111111-2222-3333-4444-555555555555"}),
    ("sandbox", {"sandbox"}), ("history:sandbox", {"sandbox"}), ("brand", {"brand"}), ("brand:northwind", {"brand"}),
    ("skill:brand", {"brand"}), ("instructions:history:email", {"email"}), (" Email ", {"email"})])
def test_real_origin_labels_still_match(label, origins):
    assert agent_tools._label_origins(label) == origins
