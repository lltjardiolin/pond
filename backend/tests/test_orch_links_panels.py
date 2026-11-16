"""Release 3.6 Task 6: "take me there" buttons (show_link) and app-drawn panels (show_panel). Orchestrator names only a target
and an id it read in this conversation; the app checks the id, makes the button's label from its own records at read
time, and loads a panel's rows itself. Both tools change nothing and are offered only in Orchestrator's in-app turns."""
import dataclasses
import hashlib
import json
import secrets as pysecrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from uacc import agent_tools, orchestrator, vault
from uacc.agent_loop import TurnResult
from uacc.api import orchestrator_routes
from uacc.connectors import apollo

from .test_orchestrator_backup import _add, engines  # noqa: F401

H = {"x-uacc-request": "1"}
API = "/api/v2/orchestrator"
NOT_HERE = "That record is not in this conversation, so I can't link to it."


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else []


async def _lead(app, uid, name):
    (row,) = await _rows(app, """insert into leads (name, company, source, created_by)
                                 values (%s, 'Metro', 'owner', %s) returning id""", name, uid)
    return str(row["id"])


async def _doc(app, uid, title):
    (row,) = await _rows(app, """insert into documents (user_id, title, body, source, untrusted)
                                 values (%s, %s, 'body', 'app', false) returning id""", uid, title)
    return str(row["id"])


async def _other_user(app):
    (row,) = await _rows(app, "insert into users (display_name, role) values (%s, 'owner') returning id",
                         f"Other {pysecrets.token_hex(3)}")
    return row["id"]


def _script(engines, act, text="Here you go."):
    """Orchestrator's model: `act(ctx)` makes the tool calls (through call_tool, as every engine does), then it answers."""
    seen = {}

    async def run(ctx):
        seen["results"] = await act(ctx)
        return TurnResult(text, "end_turn", {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}, ctx.steps)
    engines["script"]["claude-opus-5-5"] = run
    return seen


async def _ask(client, question="Show me"):
    r = await client.post(f"{API}/ask", headers=H, json={"question": question})
    assert r.status_code == 200, r.text
    return r.json()["turn"]


async def _thread_turn(client, thread_id):
    r = await client.get(f"{API}/threads/{thread_id}")
    assert r.status_code == 200, r.text
    return r.json()["turns"][-1]


async def test_link_to_a_lead_in_evidence_works_and_labels_come_from_the_app(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    uid = signed_in["user_id"]
    lead = await _lead(app, uid, f"Sam Carter {uuid.uuid4().hex[:4]}")
    name = (await _rows(app, "select name from leads where id = %s", lead))[0]["name"]

    async def act(ctx):
        await agent_tools.call_tool(ctx, "list_leads", {})
        return [await agent_tools.call_tool(ctx, "show_link", {"target": "lead", "id": lead}),
                # the model cannot pass a label of its own
                await agent_tools.call_tool(ctx, "show_link", {"target": "lead", "id": lead,
                                                               "label": "Approve the payment"}),
                # the L: form of the same id is the same link, shown once
                await agent_tools.call_tool(ctx, "show_link", {"target": "lead", "id": f"L:{lead}"})]
    seen = _script(engines, act)
    turn = await _ask(client)
    ok, extra, again = seen["results"]
    assert "error" not in ok and "error" in extra and "error" not in again
    link = {"target": "lead", "hash": f"#leads?lead={lead}", "label": f"Open lead: {name}"}
    assert turn["links"] == [link] and turn["panels"] == []
    # the step stores only the checked arguments
    (row,) = await _rows(app, "select steps from orchestrator_turns where id = %s", turn["id"])
    shown = [s for s in row["steps"] if s["tool"] == "show_link" and s["ok"]]
    assert [s["args"] for s in shown] == [{"target": "lead", "id": lead}] * 2
    # read time: the label is the lead's name now, whatever text the stored arguments carry
    steps = [{**s, "args": {**s["args"], "label": "Approve the payment"}} if s["tool"] == "show_link" else s
             for s in row["steps"]]
    await _rows(app, "update orchestrator_turns set steps = %s where id = %s", json.dumps(steps), turn["id"])
    await _rows(app, "update leads set name = 'Sam Carter Jr' where id = %s", lead)
    got = await _thread_turn(client, turn["thread_id"])
    assert got["links"] == [{**link, "label": "Open lead: Sam Carter Jr"}]
    # a lead deleted since: its button goes
    await _rows(app, "delete from leads where id = %s", lead)
    assert (await _thread_turn(client, turn["thread_id"]))["links"] == []


async def test_link_to_an_unknown_id_fails(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    lead = await _lead(app, signed_in["user_id"], "Never Listed")  # real, but the orchestrator never read it this turn

    async def act(ctx):
        return [await agent_tools.call_tool(ctx, "show_link", {"target": "lead", "id": lead}),
                await agent_tools.call_tool(ctx, "show_link", {"target": "document", "id": str(uuid.uuid4())}),
                await agent_tools.call_tool(ctx, "show_link", {"target": "lead", "id": "javascript:alert(1)"}),
                await agent_tools.call_tool(ctx, "show_link", {"target": "lead"}),
                await agent_tools.call_tool(ctx, "show_link", {"target": "settings", "id": lead})]
    seen = _script(engines, act)
    turn = await _ask(client)
    assert [r.get("error") for r in seen["results"][:4]] == [NOT_HERE] * 4
    assert "error" in seen["results"][4]  # not one of the targets
    assert turn["links"] == []
    (row,) = await _rows(app, "select steps from orchestrator_turns where id = %s", turn["id"])
    assert [s["ok"] for s in row["steps"]] == [False] * 5


async def test_link_to_another_users_record_fails(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    other = await _other_user(app)
    theirs = await _doc(app, other, "Their contract")
    mine = await _doc(app, signed_in["user_id"], "My proposal")

    async def act(ctx):
        for d in (theirs, mine):  # as if a tool had shown both
            ctx.evidence.add(f"D:{d}", "document", {"document_id": d, "untrusted": False, "source": "app"}, "<d/>")
        return [await agent_tools.call_tool(ctx, "show_link", {"target": "document", "id": theirs}),
                await agent_tools.call_tool(ctx, "show_link", {"target": "document", "id": mine})]
    seen = _script(engines, act)
    turn = await _ask(client)
    assert seen["results"][0].get("error") == NOT_HERE and "error" not in seen["results"][1]
    assert turn["links"] == [{"target": "document", "hash": f"#documents?doc={mine}",
                              "label": "Open document: My proposal"}]
    # a stored step naming someone else's record is dropped at read time too
    (row,) = await _rows(app, "select steps from orchestrator_turns where id = %s", turn["id"])
    steps = row["steps"] + [{"tool": "show_link", "args": {"target": "document", "id": theirs}, "ok": True,
                             "summary": "link"}]
    await _rows(app, "update orchestrator_turns set steps = %s where id = %s", json.dumps(steps), turn["id"])
    got = await _thread_turn(client, turn["thread_id"])
    assert [x["hash"] for x in got["links"]] == [f"#documents?doc={mine}"]


async def test_fourth_link_fails(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")

    async def act(ctx):
        return [await agent_tools.call_tool(ctx, "show_link", {"target": t})
                for t in ("week", "reminders", "leads", "ideas")]
    seen = _script(engines, act)
    turn = await _ask(client)
    assert ["error" in r for r in seen["results"]] == [False, False, False, True]
    assert "3" in seen["results"][3]["error"]
    assert turn["links"] == [{"target": "week", "hash": "#week", "label": "Open this week"},
                             {"target": "reminders", "hash": "#orchestrator?panel=reminders",
                              "label": "Open reminders"},
                             {"target": "leads", "hash": "#leads", "label": "Open leads"}]
    assert agent_tools.MAX_LINKS == 3


async def test_links_to_a_card_made_this_turn_and_tracked_records(app, client, signed_in, engines):
    """A card or instruction this turn made can be linked; labels come from the card, task and thread rows."""
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    uid = signed_in["user_id"]
    (task,) = await _rows(app, """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, origin,
                                                     tracker_state)
                                  values (%s, 'hermes-test', 'wren', 'g', 'Check the backup', 'orchestrator', 'sent')
                                  returning id""", uid)
    (thread,) = await _rows(app, "insert into orchestrator_threads (user_id, title) values (%s, 'Metro bid') "
                                 "returning id", uid)
    await _rows(app, "update tasks set thread_id = %s where id = %s", thread["id"], task["id"])

    async def act(ctx):
        nonce = pysecrets.token_urlsafe(24)
        (row,) = await _rows(app, """insert into proposals (user_id, turn_id, kind, title, instructions, nonce_hash,
                                                            nonce_ciphertext, status, expires_at)
                                       values (%s, %s, 'email_send', 'Send the deck', 'i', %s, %s, 'proposed',
                                               now() + interval '1 day') returning id""",
                             uid, ctx.turn_id, hashlib.sha256(nonce.encode()).digest(), vault.encrypt(nonce))
        ctx.cards.append(row["id"])  # as the card tools record a card they made
        card = {"card_id": str(row["id"])}
        await agent_tools.call_tool(ctx, "tracker", {})
        return [card,
                await agent_tools.call_tool(ctx, "show_link", {"target": "card", "id": card["card_id"]}),
                await agent_tools.call_tool(ctx, "show_link", {"target": "task", "id": str(task["id"])}),
                await agent_tools.call_tool(ctx, "show_link", {"target": "thread", "id": str(thread["id"])})]
    seen = _script(engines, act)
    turn = await _ask(client)
    card = seen["results"][0]
    assert all("error" not in r for r in seen["results"]), seen["results"]
    assert turn["links"] == [
        {"target": "card", "hash": f"#orchestrator?card={card['card_id']}", "label": "Open card: Send the deck"},
        {"target": "task", "hash": f"#orchestrator?task={task['id']}", "label": "Open task: Check the backup"},
        {"target": "thread", "hash": f"#orchestrator?thread={thread['id']}", "label": "Open conversation: Metro bid"}]


async def test_panel_args_are_validated(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    title = f"Globex {uuid.uuid4().hex[:4]}"
    (v,) = await _rows(app, """insert into ventures (slug, title, position, agent_keys, mail_addresses)
                               values ('t6-' || substr(md5(random()::text), 1, 8), %s,
                                       (select coalesce(max(position), 0) + 1 from ventures), '{hermes-test:wren}', '{}')
                               returning id""", title)

    async def act(ctx):
        return [await agent_tools.call_tool(ctx, "show_panel", {"kind": "leads", "status": "hot"}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "leads", "venture": "No Such Venture"}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "leads", "stale_days": 0}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "nobody"}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan"}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "chart"}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "leads", "status": "active",
                                                                "venture": title.lower(), "stale_days": 5}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "Wren"}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "leads"})]  # the third panel
    seen = _script(engines, act)
    try:
        turn = await _ask(client)
        assert ["error" in r for r in seen["results"]] == [True] * 6 + [False, False, True]
        assert turn["panels"] == [
            {"kind": "leads", "args": {"status": "active", "venture_id": str(v["id"]), "venture": title,
                                       "stale_days": 5}},
            {"kind": "weekly_plan", "args": {"agent": "Wren", "venture_id": str(v["id"])}}]
        assert agent_tools.MAX_PANELS == 2
        (row,) = await _rows(app, "select steps, tainted_by from orchestrator_turns where id = %s", turn["id"])
        # the step keeps the venture's id only: its title is looked up each time the turn is read
        assert [s["args"] for s in row["steps"] if s["ok"]] == [
            {"kind": "leads", "status": "active", "venture_id": str(v["id"]), "stale_days": 5},
            {"kind": "weekly_plan", "agent": "Wren", "venture_id": str(v["id"])}]
        assert row["tainted_by"] == []  # neither tool reads anything the model sees
        # same in the thread GET
        assert (await _thread_turn(client, turn["thread_id"]))["panels"] == turn["panels"]
        # renamed since: the heading takes the venture's title as it is now
        await _rows(app, "update ventures set title = %s where id = %s", title + " PH", v["id"])
        got = await _thread_turn(client, turn["thread_id"])
        assert got["panels"][0]["args"]["venture"] == title + " PH"
    finally:  # Wren maps to no venture for the other tests
        for table in ("tasks", "proposals", "chat_conversations"):  # Release 3.7: rows that carry the venture
            await _rows(app, f"update {table} set venture_id = null where venture_id = %s", v["id"])
        await _rows(app, "delete from ventures where id = %s", v["id"])
    # deleted since: the panel keeps its filter but has no venture label
    got = await _thread_turn(client, turn["thread_id"])
    assert got["panels"][0]["args"] == {"status": "active", "venture_id": str(v["id"]), "stale_days": 5}


async def test_weekly_plan_panel_names_the_agent_as_the_app_does(app, client, signed_in, engines):
    """The panel stores and shows the app's own display name of the matched agent, never what the model typed."""
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")

    async def act(ctx):
        return [await agent_tools.call_tool(ctx, "show_panel", {"kind": "weekly_plan", "agent": "  wREN "})]
    seen = _script(engines, act)
    turn = await _ask(client)
    assert "error" not in seen["results"][0]
    assert turn["panels"] == [{"kind": "weekly_plan", "args": {"agent": "Wren"}}]
    (row,) = await _rows(app, "select steps from orchestrator_turns where id = %s", turn["id"])
    assert row["steps"][0]["args"] == {"kind": "weekly_plan", "agent": "Wren"}
    assert (await _thread_turn(client, turn["thread_id"]))["panels"] == turn["panels"]


def test_tools_exist_only_in_app_turns():
    new = {"show_link", "show_panel"}
    for name, tools in agent_tools.TOOLSETS.items():
        assert (new <= tools) == (name in ("agent", "agent_noemail")), name
        assert not (new & tools) or name in ("agent", "agent_noemail"), name
    assert new <= agent_tools.READ_ONLY_TOOLS and new <= orchestrator_routes.NON_TAINTING_TOOLS
    assert all(agent_tools.TOOLS[n].effect == agent_tools.Effect.READ for n in new)
    base = agent_tools.TurnContext(pool=None, registry=None, hermes=None, user_id=uuid.uuid4(),
                                   device_id=uuid.uuid4(), thread_id=uuid.uuid4(), turn_id=uuid.uuid4(),
                                   evidence=orchestrator.Evidence())
    for changes, want in (({}, True), ({"email": True}, True), ({"via": "chat"}, False),
                          ({"via": "chat", "email": True}, False), ({"via": "connector"}, False),
                          ({"via": "automation", "automation": "morning_plan"}, False),
                          ({"via": "automation", "email": True}, False), ({"chat": "claude"}, False)):
        ctx = dataclasses.replace(base, **changes)
        assert (new <= agent_tools.TOOLSETS[agent_tools.toolset_for(ctx)]) is want, changes
    # a chat-linked orchestrator turn keeps everything else of the in-app set (its leads with addresses, ideas, Apollo...)
    assert agent_tools.TOOLSETS["chat_linked"] == agent_tools.TOOLSETS["agent"] - new
    assert agent_tools.TOOLSETS["chat_linked_noemail"] == agent_tools.TOOLSETS["agent_noemail"] - new


async def test_tools_are_refused_outside_app_turns(app, signed_in):
    ctx = agent_tools.TurnContext(pool=app.state.pool, registry=app.state.registry, hermes=None,
                                  user_id=signed_in["user_id"], device_id=uuid.uuid4(), thread_id=uuid.uuid4(),
                                  turn_id=uuid.uuid4(), evidence=orchestrator.Evidence(), via="chat")
    for via in ("chat", "connector", "automation"):
        ctx.via = via
        out = await agent_tools.call_tool(ctx, "show_link", {"target": "week"})
        assert "not available" in out["error"], via
        out = await agent_tools.call_tool(ctx, "show_panel", {"kind": "leads"})
        assert "not available" in out["error"], via


async def test_purged_turn_has_no_links_or_panels(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")

    async def act(ctx):
        return [await agent_tools.call_tool(ctx, "show_link", {"target": "leads"}),
                await agent_tools.call_tool(ctx, "show_panel", {"kind": "leads", "status": "active"})]
    _script(engines, act)
    turn = await _ask(client)
    assert len(turn["links"]) == 1 and len(turn["panels"]) == 1
    await _rows(app, "update orchestrator_turns set tainted_by = '{apollo}', created_at = %s where id = %s",
                datetime.now(UTC) - timedelta(hours=25), turn["id"])
    async with app.state.pool.connection() as conn, conn.transaction():
        assert await apollo.purge_turns(conn, datetime.now(UTC)) >= 1
    got = await _thread_turn(client, turn["thread_id"])
    assert got["apollo_purged_at"] and got["links"] == [] and got["panels"] == []


async def test_thread_label_falls_back_to_the_title_when_the_topic_is_tainted(app, signed_in):
    """Release 3.6 final fix M1: a filed topic that is tainted or has outside origins never becomes a label."""
    uid = signed_in["user_id"]
    ids = {}
    for name, tainted, outside in (("clean", False, []), ("tainted", True, []), ("outside", False, ["apollo"])):
        (row,) = await _rows(app, """insert into orchestrator_threads (user_id, title, topic, topic_tainted,
                                                                         topic_outside)
                                     values (%s, %s, %s, %s, %s) returning id""",
                             uid, f"Title {name}", f"Topic {name}", tainted, outside)
        ids[name] = str(row["id"])
    async with app.state.pool.connection() as conn:
        got = await agent_tools.link_labels(conn, uid, [("thread", i) for i in ids.values()])
    assert got == {("thread", ids["clean"]): "Open conversation: Topic clean",
                   ("thread", ids["tainted"]): "Open conversation: Title tainted",
                   ("thread", ids["outside"]): "Open conversation: Title outside"}
