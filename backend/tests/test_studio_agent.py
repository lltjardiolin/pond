"""Release 3.10 Task 10: the Studio agent. Add Studio (one tap, the reserved name), a Studio
turn's limits (12 tool calls, 5 minutes of sandbox time), the orchestrator's card to the Studio end to end (approve, the
worker's turn, deliver_file, the Drive save), and the refusals outside a conversation the owner started.

The sandbox is the fake helper (tests/fake_sandbox.py), Claude is the `fake_claude` fixture and Google is FakeGoogle:
no test reaches Docker, Claude, Google or the network."""
import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from uacc import (agent_tools, brand, claude_code, drive_save, instance, orchestrator, pond_agents, pond_turns,
                  shipped_skills, studio, worker)
from uacc.api import proposal_routes

from .conftest import drop_pond_agents, insert_person, loki_ctx, sign_in_as
from .test_board import temp_master  # noqa: F401  (fixture: cards seal their nonce)

H = {"x-uacc-request": "1"}
API = "/api/v2/pond"
PPTX = b"PK\x03\x04" + b"\x14\x00" + b"p" * 200


@pytest.fixture
async def clean(app):
    """No Pond agent before or after (Add Studio needs none with the Studio group)."""
    await drop_pond_agents(app)
    yield
    await drop_pond_agents(app)


@pytest.fixture(autouse=True)
async def _no_notes(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from venture_brand_notes")
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from venture_brand_notes")
        await conn.execute("delete from notifications where kind in ('file_ready', 'file_saved', 'file_wait')")


async def _one(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def _all(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


# --- Add Studio --------------------------------------------------------------------------------------------------------

async def test_add_studio_once(app, client, signed_in, sandbox_with_studio, clean):
    r = await client.get(f"{API}/agents")
    assert r.status_code == 200
    assert r.json()["studio"] == {"ready": True, "can_add": True, "words": None}
    r = await client.post(f"{API}/studio", headers=H)
    assert r.status_code == 201, r.text
    a = r.json()["agent"]
    assert a["name"] == studio.NAME == "Studio" and a["description"] == studio.DESCRIPTION
    assert a["tools"] == sorted(studio.GROUPS) and a["model"] == pond_agents.DEFAULT_MODEL
    assert [(s["skill_id"], s["name"], s["pin"]) for s in a["skills"]] == [(n, n, None) for n in studio.SKILLS]
    assert all(n in shipped_skills.all_shipped() for n in studio.SKILLS)
    assert a["instructions"] == studio.instructions() and a["version"] == 1
    # the registry knows it at once: a main agent the orchestrator can brief
    assert app.state.registry.main_agents()["studio"] == ("pond", a["id"])
    audit = await _one(app, "select * from audit_log where action = 'pond.studio_added' and target = %s", a["id"])
    assert audit["detail"] == {"agent_id": a["id"], "version": 1} and audit["actor_user_id"] == signed_in["user_id"]
    # once is enough: hidden afterwards, a second tap is a 409
    assert (await client.get(f"{API}/agents")).json()["studio"] == {"ready": True, "can_add": False, "words": None}
    again = await client.post(f"{API}/studio", headers=H)
    assert again.status_code == 409 and again.json()["detail"] == studio.NOT_NOW
    # nobody else takes the name: the form, the store and a rename refuse it
    form = await client.post(f"{API}/agents", headers=H, json={"name": "studio", "description": "Mine"})
    assert form.status_code == 422 and "taken" in form.json()["detail"]
    with pytest.raises(pond_agents.AgentInvalid):
        pond_agents.check_fields({"name": "Studio", "description": "x"}, taken_names=set())
    fields = pond_agents.check_fields({"name": "Studio", "description": "x"}, taken_names=set(), allow_name="studio")
    async with app.state.pool.connection() as conn:
        with pytest.raises(pond_agents.AgentInvalid):
            await pond_agents.create(conn, signed_in["user_id"], fields, via="screen")
    other = (await client.post(f"{API}/agents", headers=H, json={"name": "Maker", "description": "Mine"})).json()
    rename = await client.put(f"{API}/agents/{other['agent']['id']}", headers=H,
                              json={"name": "Studio", "base_version": 1})
    assert rename.status_code == 422
    # the Studio agent itself stays editable under its name (a save, then Restore)
    edit = await client.put(f"{API}/agents/{a['id']}", headers=H,
                            json={"description": "Makes decks", "base_version": 1})
    assert edit.status_code == 200, edit.text
    assert edit.json()["agent"]["name"] == "Studio"
    back = await client.post(f"{API}/agents/{a['id']}/restore", headers=H, json={"version": 1})
    assert back.status_code == 200, back.text


async def test_add_hidden_when_not_set_up(app, client, signed_in, sandbox, clean):
    """The helper without the Studio set up: no Add Studio, and a tap is refused."""
    assert (await client.get(f"{API}/agents")).json()["studio"] == {"ready": False, "can_add": False, "words": None}
    r = await client.post(f"{API}/studio", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == studio.NOT_NOW
    assert await _one(app, "select 1 from pond_agents") is None


async def test_add_hidden_while_an_agent_is_called_studio(app, client, signed_in, sandbox_with_studio, clean):
    fields = pond_agents.check_fields({"name": "Studio", "description": "Old one", "tools": ["read_pond"]},
                                      taken_names=set(), allow_name="studio")
    async with app.state.pool.connection() as conn:
        await pond_agents.create(conn, signed_in["user_id"], fields, via="screen", allow_name="studio")
    await pond_agents.refresh(app.state.pool)
    assert (await client.get(f"{API}/agents")).json()["studio"] == {"ready": True, "can_add": False,
                                                                      "words": studio.NAMED}
    r = await client.post(f"{API}/studio", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == studio.NAMED


async def test_member_sees_no_studio_state(app, client, signed_in, sandbox_with_studio, clean):
    member = await insert_person(app, "member", "Member Studio")
    sign_in_as(client, member)
    r = await client.get(f"{API}/agents")
    assert r.status_code == 200 and "studio" not in r.json()
    assert (await client.post(f"{API}/studio", headers=H)).status_code == 403


async def test_reserved_name_keeps_the_registry_clash(app, signed_in, monkeypatch, clean):
    """Fix round 1 (Minor 2): allowing the reserved word skips only RESERVED; another main agent or integration
    called Studio is still a clash, for studio.add's check and for an agent keeping its name."""
    registry = app.state.registry
    real = registry.main_agents

    def with_hermes_studio(*a, **kw):
        return {**real(*a, **kw), "studio": ("hermes-test", "studio")}

    async with app.state.pool.connection() as conn:
        clean_taken = await pond_agents.taken_names(conn, registry, allow_name="studio")
        assert "studio" not in clean_taken and instance.orchestrator_tag() in clean_taken
        assert "studio" in await pond_agents.taken_names(conn, registry)
        pond_agents.check_fields({"name": "Studio", "description": "x"}, taken_names=clean_taken,
                                 allow_name="studio")
        monkeypatch.setattr(registry, "main_agents", with_hermes_studio)
        taken = await pond_agents.taken_names(conn, registry, allow_name="studio")
        assert "studio" in taken
        with pytest.raises(pond_agents.AgentInvalid, match="taken"):
            pond_agents.check_fields({"name": "Studio", "description": "x"}, taken_names=taken, allow_name="studio")


async def test_restore_brings_the_studio_name_back(app, client, signed_in, sandbox_with_studio, clean):
    """Fix round 1 (Minor 3): the Studio renamed to Maker can be restored (or undone) to "Studio", its own earlier
    name; another agent can never take the name by Restore, and not while a live agent has it."""
    a = (await client.post(f"{API}/studio", headers=H)).json()["agent"]
    r = await client.put(f"{API}/agents/{a['id']}", headers=H, json={"name": "Maker", "base_version": 1})
    assert r.status_code == 200, r.text
    assert r.json()["agent"]["name"] == "Maker"
    undo = await client.post(f"{API}/agents/{a['id']}/undo", headers=H, json={"version": 2})
    assert undo.status_code == 200, undo.text
    assert undo.json()["agent"]["name"] == "Studio"
    r = await client.put(f"{API}/agents/{a['id']}", headers=H, json={"name": "Maker", "base_version": 3})
    assert r.status_code == 200, r.text
    back = await client.post(f"{API}/agents/{a['id']}/restore", headers=H, json={"version": 1})
    assert back.status_code == 200, back.text
    assert back.json()["agent"]["name"] == "Studio"
    # another agent never had the name: its versions give it no way in
    other = (await client.post(f"{API}/agents", headers=H, json={"name": "Helper", "description": "x"})).json()
    hid = other["agent"]["id"]
    with pytest.raises(pond_agents.AgentInvalid):
        async with app.state.pool.connection() as conn:
            await pond_agents.save_version(conn, hid, signed_in["user_id"], pond_agents.check_fields(
                {"name": "Studio", "description": "x"}, taken_names=set()), base_version=1, via="screen")
    # while the Studio is live and named Studio, an agent whose own old version was "Studio" cannot restore it
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_agent_versions set name = 'Studio' where agent_id = %s and version = 1",
                           (uuid.UUID(hid),))
    assert (await client.get(f"{API}/agents/{a['id']}")).json()["agent"]["name"] == "Studio"
    clash = await client.post(f"{API}/agents/{hid}/restore", headers=H, json={"version": 1})
    assert clash.status_code == 409, clash.text
    assert "Studio" in clash.json()["detail"]


async def test_agents_listing_asks_the_helper_once(app, client, signed_in, sandbox_with_studio, clean, monkeypatch):
    """Fix round 1 (Minor 5): GET /agents and Add Studio ask the helper for its status once per request, and Add
    Studio asks before its lock and transaction."""
    from uacc import sandbox as sbx
    real, asked = sbx.status, []

    async def counted():
        asked.append(1)
        return await real()

    monkeypatch.setattr(sbx, "status", counted)
    r = await client.get(f"{API}/agents")
    assert r.json()["studio"]["can_add"] is True and r.json()["sandbox"] == {"ready": True}
    assert len(asked) == 1
    asked.clear()
    assert (await client.post(f"{API}/studio", headers=H)).status_code == 201
    assert len(asked) == 1


def test_studio_instructions_fit():
    text = (Path(studio.__file__).parent / "studio_instructions.md").read_text()
    assert 0 < len(text) <= 8000
    assert "deliver_file" in text and "make-a-deck" in text and "make-a-document" in text and "the orchestrator" in text
    from uacc import memvault
    assert not memvault.looks_secret(text)
    for word in ("image", "scope", "OAuth", "pptxgenjs", "Remotion", "system prompt", "container", "toolset", "MCP"):
        assert word not in text, word
    assert "Videos come later: if asked for one, say so plainly and offer a deck or document instead." in text
    assert "Never make a video" not in text


# --- a Studio turn's limits ----------------------------------------------------------------------------------------

async def test_studio_turn_gets_12_steps_and_300s(app, signed_in, studio_agent, sandbox_with_studio, fake_claude):
    out = await pond_turns.run_turn(app.state, studio_agent["id"], user_id=signed_in["user_id"],
                                    device_id=signed_in["device_id"], prompt="Make a deck", via="pond")
    assert out["error"] is None
    run = fake_claude.runs[-1]
    assert "deliver_file" in run["allowed"] and run["ctx"].pond.studio is True
    assert run["max_steps"] == studio.MAX_STEPS == 12 and run["sandbox_left_s"] == studio.SANDBOX_S == 300
    sp = run["system_prompt"]
    assert "120 seconds each, 5 minutes per answer" in sp
    assert ("- When a file is finished, hand it over with deliver_file. The owner gets it in Pond and in their Google "
            "Drive; never say it is saved before deliver_file answered.") in sp
    # an agent without the Studio: 8 and 240, the 3.9 sandbox line, no delivery line
    fields = pond_agents.check_fields({"name": "Chaser", "description": "Chases leads"}, taken_names=set())
    async with app.state.pool.connection() as conn:
        chaser = await pond_agents.create(conn, signed_in["user_id"], fields, via="screen")
    await pond_agents.refresh(app.state.pool)
    await pond_turns.run_turn(app.state, chaser["id"], user_id=signed_in["user_id"],
                              device_id=signed_in["device_id"], prompt="Who needs a call?", via="pond")
    run = fake_claude.runs[-1]
    assert "deliver_file" not in run["allowed"] and "run_command" in run["allowed"]
    assert run["max_steps"] == claude_code.MAX_STEPS == 8 and run["sandbox_left_s"] == 240
    assert "120 seconds each, 4 minutes per answer" in run["system_prompt"]
    assert "deliver_file" not in run["system_prompt"]


async def test_tools_server_takes_max_steps(tmp_path, monkeypatch):
    ran = []

    async def fake_call_tool(ctx, name, args):
        ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(agent_tools, "call_tool", fake_call_tool)
    budget = {"calls": 0, "capped": False}
    path = str(tmp_path / "tools.sock")
    server = await claude_code.start_tools_server(SimpleNamespace(steps=[]), path, budget, max_steps=12)
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        results = []
        for _ in range(13):
            writer.write(b'{"name": "agents_status", "args": {}}\n')
            await writer.drain()
            results.append(json.loads(await reader.readline()))
        writer.close()
    finally:
        await claude_code.stop_tools_server(server)
    assert len(ran) == 12 and results[-1] == {"error": claude_code.STEP_LIMIT} and budget["capped"] is True


async def test_one_turns_tool_calls_never_overlap(tmp_path, monkeypatch):
    """Carry-in check (Task 9 ruling): two calls of one turn on two connections at once run one after the other, so a
    run_command and a deliver_file of one turn never overlap (a wipe can only land between whole calls)."""
    running, overlaps, order = [0], [], []

    async def fake_call_tool(ctx, name, args):
        running[0] += 1
        overlaps.append(running[0])
        order.append(f"start {name}")
        await asyncio.sleep(0.05)
        order.append(f"end {name}")
        running[0] -= 1
        return {"ok": True}

    monkeypatch.setattr(agent_tools, "call_tool", fake_call_tool)
    path = str(tmp_path / "tools.sock")
    server = await claude_code.start_tools_server(SimpleNamespace(steps=[]), path, max_steps=12)

    async def one(name):
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(json.dumps({"name": name, "args": {}}).encode() + b"\n")
        await writer.drain()
        out = json.loads(await reader.readline())
        writer.close()
        return out

    try:
        results = await asyncio.gather(one("run_command"), one("deliver_file"))
    finally:
        await claude_code.stop_tools_server(server)
    assert results == [{"ok": True}, {"ok": True}]
    assert max(overlaps) == 1
    assert order[0].startswith("start") and order[1].startswith("end") and order[2].startswith("start")


# --- The orchestrator's card to the Studio, end to end
# ---------------------------------------------------------------------------

def _make_the_file(sandbox, agent_id, rel="out/a.pptx", data=PPTX):
    """The fake helper's docker run of the agent's command writes the file into its workspace (what node build.js
    would do in the real Studio)."""
    work = sandbox["env"].root / "work" / str(agent_id)

    def hook(argv):
        if argv[:2] == ["docker", "run"]:
            p = work / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        return None

    sandbox["docker"].hook = hook


async def _approve(client, app, card_id):
    from uacc import vault
    p = await _one(app, "select nonce_ciphertext from proposals where id = %s", uuid.UUID(str(card_id)))
    return await client.post(f"/api/v2/proposals/{card_id}/approve", headers=H,
                             json={"nonce": vault.decrypt(p["nonce_ciphertext"])})


async def _dispatch(app, task_id) -> dict:
    t = await _one(app, "select message_command_id from tasks where id = %s", uuid.UUID(str(task_id)))
    job = await _one(app, "select * from jobs where kind = 'send_message' and status in ('pending', 'claimed') "
                          "and payload->>'command_id' = %s order by id desc limit 1", str(t["message_command_id"]))
    await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
    await asyncio.gather(*list(worker._BACKGROUND))
    return await _one(app, "select * from message_commands where id = %s", t["message_command_id"])


BRIEF = ("Venture: NORTHWIND\nFile: deck\nAudience: Globex's buyers\nSlides: 1. The problem 2. Our answer\n"
         "Deadline: none given")


async def _studio_task(app, client, signed_in, studio_agent, sandbox, fake_claude, tainted=()):
    """The orchestrator's card to the Studio, approved; the Studio's (fake) turn runs a command that makes a.pptx
    through the fake helper and hands it over. Returns (task id, the delivery row)."""
    _make_the_file(sandbox, studio_agent["id"])
    fake_claude.calls = [("run_command", {"command": "node globex-pitch/build.js"}),
                         ("deliver_file", {"path": "out/a.pptx", "title": "Globex pitch", "kind": "deck",
                                           "venture": "northwind"})]
    fake_claude.text = "Made the Globex pitch deck for NORTHWIND."
    loki = await loki_ctx(app, signed_in)
    loki.tainted_by.extend(tainted)
    card = await agent_tools.message_agent(loki, {"agent": "Studio", "title": "Make a deck · NORTHWIND · Globex pitch",
                                                  "message": BRIEF})
    assert card.get("card"), card
    r = await _approve(client, app, card["card_id"])
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    cmd = await _dispatch(app, task_id)
    assert cmd["state"] == "acknowledged", cmd
    (run,) = fake_claude.runs
    assert run["max_steps"] == 12 and run["ctx"].via == "pond_task" and run["ctx"].pond.studio is True
    assert [s["tool"] for s in run["ctx"].steps] == ["run_command", "deliver_file"]
    assert all(s["ok"] for s in run["ctx"].steps), run["ctx"].steps
    rows = await _all(app, "select * from pond_deliveries where agent_id = %s", studio_agent["id"])
    assert len(rows) == 1 and rows[0]["owner_user_id"] == signed_in["user_id"]
    return task_id, rows[0]


async def _notices(app, delivery_id) -> list[dict]:
    return await _all(app, "select kind, title, body, link from notifications where link->>'delivery' = %s "
                           "order by id", str(delivery_id))


@pytest.mark.parametrize("tainted", [(), ("evidence", "history", "filing")])
async def test_orchestrator_card_to_studio_end_to_end(app, client, signed_in, studio_agent, sandbox_with_studio,
                                               fake_claude, connected_drive, google, tainted):
    """Also with the orchestrator's baseline labels on the card (evidence, history, filing: final review follow-up N1):
    they are not outside text, so the deck saves by itself and the Studio's files stay unmarked."""
    task_id, row = await _studio_task(app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude,
                                      tainted=tainted)
    p = await _one(app, "select p.taint_source from tasks t join proposals p on p.id = t.proposal_id "
                        "where t.id = %s", uuid.UUID(task_id))
    assert (p["taint_source"] or "") == ", ".join(tainted)
    (run,) = fake_claude.runs
    assert not [t for t in run["ctx"].tainted_by if t.startswith("instructions:")], run["ctx"].tainted_by
    assert await _one(app, "select 1 from pond_workspace_marks where agent_id = %s", studio_agent["id"]) is None
    assert row["marked"] is False and row["kind"] == "deck" and row["size"] == len(PPTX)
    await drive_save.drain()
    row = await _one(app, "select * from pond_deliveries where id = %s", row["id"])
    assert row["status"] == "saved", row["error"]
    f = google.drive_files[row["drive_file_id"]]
    assert bytes(f["data"]) == PPTX and f["name"].endswith(" - Globex pitch.pptx")
    folder = google.drive_files[f["parents"][0]]
    assert folder["name"] == "Decks" and google.drive_files[folder["parents"][0]]["name"] == "Pond"
    notes = await _notices(app, row["id"])
    assert [(n["kind"], n["body"]) for n in notes] == [("file_ready", "Saving to your Drive…"),
                                                       ("file_saved", "Saved to your Drive")]
    assert notes[-1]["title"] == "Your deck is ready: Globex pitch"
    # the task reports the Studio's answer, as any Pond agent's
    t = await _one(app, "select * from tasks where id = %s", uuid.UUID(task_id))
    assert t["execution_state"] == "completed_reported"
    assert t["full_reply"] == "Made the Globex pitch deck for NORTHWIND."
    reply = await _one(app, "select * from notifications where kind = 'agent_reply' and link->>'task_id' = %s",
                       task_id)
    assert reply is None or reply["title"] == "Studio replied"


@pytest.mark.parametrize("tainted", [("email",), ("agent:nova",), ("tracker",), ("session",),
                                     ("chat", "agent:nova"), ("evidence", "history", "agent:nova"),
                                     ("history", "document:agent:nova")])
async def test_marked_card_gives_marked_delivery(app, client, signed_in, studio_agent, sandbox_with_studio,
                                                  fake_claude, connected_drive, google, tainted):
    """The orchestrator read email (or another agent's reply, the tracker, an agent session, a Chat quote of an agent's
    reply), then made the Studio card: the Studio's turn is instructions:<each label>, and its delivery waits for the
    owner's tap (no Drive request). Final review C1: the card hop kept only the mark origins and dropped
    agent:/tracker/session/ chat, so a deck made from an outside agent's reply saved to Drive without the tap."""
    _, row = await _studio_task(app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude,
                                tainted=tainted)
    (run,) = fake_claude.runs
    passed = [label for label in tainted if label not in ("evidence", "history", "filing")]
    for label in passed:
        assert f"instructions:{label}" in run["ctx"].tainted_by, run["ctx"].tainted_by
    # the orchestrator's baseline labels are not passed on (follow-up N1)
    assert "instructions:evidence" not in run["ctx"].tainted_by and "instructions:history" not in run["ctx"].tainted_by
    # the workspace's durable mark keeps them too (the command ran with them)
    ws = await _one(app, "select labels from pond_workspace_marks where agent_id = %s", studio_agent["id"])
    assert ws and {f"instructions:{label}" for label in passed} <= set(ws["labels"]), ws
    assert row["marked"] is True and row["status"] == "ready"
    await drive_save.drain()
    assert (await _one(app, "select status from pond_deliveries where id = %s", row["id"]))["status"] == "ready"
    assert not [p for p in google.paths() if p.startswith("/upload/drive/")]
    notes = await _notices(app, row["id"])
    # a command ran with the email mark, so the agent's files are marked too (Task 7 fix round 1): both lines
    assert [n["body"].splitlines() for n in notes] == [["Made with outside text: tap to save it",
                                                        "Files from this agent wait for your tap until you clear its "
                                                        "files."]]


async def test_history_of_another_agents_reply_marks_a_later_turns_delivery(
        app, signed_in, studio_agent, sandbox_with_studio, fake_claude, connected_drive, google):
    """Final review C1, the history hop: Talk turn 1 read another agent's reply (agent:nova, tracker) and only
    answered; turn 2 in the same thread makes the file. Turn 2 carries history:<label>, its delivery waits for the
    owner's tap and nothing is uploaded; the workspace keeps the mark."""
    _make_the_file(sandbox_with_studio, studio_agent["id"])
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title, pond_agent_id) values (%s, 'hop', %s) returning id",
            (signed_in["user_id"], studio_agent["id"]))).fetchone())["id"]
        await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, answer, thread_id, pond_agent_id,
                   pond_version, tainted_by)
               values (%s, %s, 'test-model', 'what did Nova say?', 'Nova said: ...', %s, %s, %s, %s)""",
            (signed_in["user_id"], signed_in["device_id"], thread, studio_agent["id"], studio_agent["version"],
             [f"agent:{studio_agent['name'].lower()}", "agent:nova", "tracker"]))
    fake_claude.calls = [("run_command", {"command": "node build.js"}),
                         ("deliver_file", {"path": "out/a.pptx", "title": "Globex pitch", "kind": "deck",
                                           "venture": "northwind"})]
    fake_claude.text = "Made it."
    out = await pond_turns.run_turn(app.state, studio_agent["id"], user_id=signed_in["user_id"],
                                    device_id=signed_in["device_id"], prompt="make the deck from that",
                                    via=pond_turns.TALK_VIA, thread_id=thread)
    assert not out.get("error"), out
    (run,) = fake_claude.runs
    labels = run["ctx"].tainted_by
    assert "history:agent:nova" in labels and "history:tracker" in labels, labels
    assert f"history:agent:{studio_agent['name'].lower()}" not in labels  # its own name stays clean
    (row,) = await _all(app, "select id, marked, status from pond_deliveries where agent_id = %s", studio_agent["id"])
    assert row["marked"] is True and row["status"] == "ready"
    await drive_save.drain()
    assert (await _one(app, "select status from pond_deliveries where id = %s", row["id"]))["status"] == "ready"
    assert not [p for p in google.paths() if p.startswith("/upload/drive/")]
    ws = await _one(app, "select labels from pond_workspace_marks where agent_id = %s", studio_agent["id"])
    assert ws and {"history:agent:nova", "history:tracker"} <= set(ws["labels"]), ws


async def test_clean_history_leaves_a_later_turns_delivery_unmarked(
        app, signed_in, studio_agent, sandbox_with_studio, fake_claude, connected_drive, google):
    """The other side of the history hop: turn 1 read only its own sandbox; turn 2's file saves on its own."""
    _make_the_file(sandbox_with_studio, studio_agent["id"])
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title, pond_agent_id) values (%s, 'hop', %s) returning id",
            (signed_in["user_id"], studio_agent["id"]))).fetchone())["id"]
        await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, answer, thread_id, pond_agent_id,
                   pond_version, tainted_by)
               values (%s, %s, 'test-model', 'list the files', 'a.pptx', %s, %s, %s, %s)""",
            (signed_in["user_id"], signed_in["device_id"], thread, studio_agent["id"], studio_agent["version"],
             [f"agent:{studio_agent['name'].lower()}", "sandbox"]))
    fake_claude.calls = [("run_command", {"command": "node build.js"}),
                         ("deliver_file", {"path": "out/a.pptx", "title": "Globex pitch", "kind": "deck",
                                           "venture": "northwind"})]
    fake_claude.text = "Made it."
    out = await pond_turns.run_turn(app.state, studio_agent["id"], user_id=signed_in["user_id"],
                                    device_id=signed_in["device_id"], prompt="make the deck",
                                    via=pond_turns.TALK_VIA, thread_id=thread)
    assert not out.get("error"), out
    (row,) = await _all(app, "select marked from pond_deliveries where agent_id = %s", studio_agent["id"])
    assert row["marked"] is False


async def test_a_real_orchestrator_turn_with_evidence_and_history_briefs_the_studio_unmarked(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, connected_drive, google):
    """Final review follow-up N1, end to end: a task with a reply is in the orchestrator's snapshot (evidence) and the
    brief is the orchestrator's second turn in its thread (history). The card carries both baseline labels, and the
    Studio's deck still saves by itself."""
    import respx
    async with app.state.pool.connection() as conn:
        await conn.execute(
            """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, acceptance,
                                  execution_state, verification_status, result_excerpt)
               values (%s, 'hermes-test', 'wren', 'Check the Globex quote', 'Globex quote', '[]',
                       'completed_reported', 'review_required', 'The Globex quote is ready.')""",
            (signed_in["user_id"],))

    async def ask(question, thread_id=None):
        with respx.mock(assert_all_called=False) as router:
            router.route(host="hermes.test").respond(json={"data": [], "has_more": False})
            r = await client.post("/api/v2/orchestrator/ask", headers=H,
                                  json={"question": question, **({"thread_id": thread_id} if thread_id else {})})
        assert r.status_code == 200, r.text
        return r.json()["turn"]

    fake_claude.calls, fake_claude.text = [], "The Globex quote is ready."
    first = await ask("Where is the Globex quote?")
    fake_claude.calls = [("message_agent", {"agent": "Studio", "title": "Make a deck · NORTHWIND · Globex pitch",
                                            "message": BRIEF})]
    fake_claude.text = "The brief waits for your tap."
    second = await ask("Make the Globex pitch deck for NORTHWIND", first["thread_id"])
    (card,) = second["cards"]
    labels = (await _one(app, "select taint_source from proposals where id = %s",
                         uuid.UUID(card["id"])))["taint_source"].split(", ")
    assert "evidence" in labels and "history" in labels, labels

    _make_the_file(sandbox_with_studio, studio_agent["id"])
    fake_claude.calls = [("run_command", {"command": "node globex-pitch/build.js"}),
                         ("deliver_file", {"path": "out/a.pptx", "title": "Globex pitch", "kind": "deck",
                                           "venture": "northwind"})]
    fake_claude.text = "Made the Globex pitch deck for NORTHWIND."
    r = await _approve(client, app, card["id"])
    assert r.status_code == 200, r.text
    assert (await _dispatch(app, r.json()["task_id"]))["state"] == "acknowledged"
    (row,) = await _all(app, "select id, marked from pond_deliveries where agent_id = %s", studio_agent["id"])
    assert row["marked"] is False
    await drive_save.drain()
    assert (await _one(app, "select status from pond_deliveries where id = %s", row["id"]))["status"] == "saved"
    assert await _one(app, "select 1 from pond_workspace_marks where agent_id = %s", studio_agent["id"]) is None


async def _talk_delivery(app, signed_in, studio_agent, sandbox, fake_claude) -> dict:
    """One Talk turn of the Studio that makes a.pptx and hands it over: the delivery row."""
    _make_the_file(sandbox, studio_agent["id"])
    fake_claude.runs.clear()
    fake_claude.calls = [("run_command", {"command": "node build.js"}),
                         ("deliver_file", {"path": "out/a.pptx", "title": "Globex pitch", "kind": "deck",
                                           "venture": "northwind"})]
    out = await pond_turns.run_turn(app.state, studio_agent["id"], user_id=signed_in["user_id"],
                                    device_id=signed_in["device_id"], prompt="make the deck",
                                    via=pond_turns.TALK_VIA)
    assert not out.get("error"), out
    return (await _all(app, "select marked from pond_deliveries where agent_id = %s order by created_at desc",
                       studio_agent["id"]))[0]


@pytest.mark.parametrize("tainted,marks", [(("agent:nova",), True), (("evidence", "history"), False),
                                           (("tracker", "history"), True)])
async def test_agent_card_from_another_agents_reply_marks_the_studios_files(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, temp_master, tainted, marks):
    """Final review follow-up (durable records): a card that writes another agent's words into the Studio's own
    instructions marks the Studio's files when the owner approves it, so its next file waits for their tap. A card from
    the orchestrator's own context alone does not."""
    loki = await loki_ctx(app, signed_in)
    loki.tainted_by.extend(tainted)
    out = await agent_tools.call_tool(loki, "propose_agent_change",
                                      {"agent": "Studio", "instructions": "Use Nova's slide list for every deck."})
    assert out.get("card") is True, out
    assert (await _approve(client, app, out["card_id"])).status_code == 200
    ws = await _one(app, "select labels from pond_workspace_marks where agent_id = %s", studio_agent["id"])
    passed = {f"instructions:{t}" for t in tainted if t not in ("evidence", "history", "filing")}
    assert (set(ws["labels"]) if ws else set()) == passed
    row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
    assert row["marked"] is marks


@pytest.mark.parametrize("tainted,marks", [(("agent:nova",), True), (("evidence",), False)])
async def test_skill_card_from_another_agents_reply_marks_every_sandbox_agent_using_it(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, temp_master, tainted, marks):
    from uacc import skills
    async with app.state.pool.connection() as conn:
        sk = await skills.create(conn, signed_in["user_id"], skills.check_fields(
            {"name": "globex-style", "description": "Globex's deck style", "body": "1. Use blue."}), via="screen")
        cur = await pond_agents.current(conn, studio_agent["id"])
        await pond_agents.save_version(conn, studio_agent["id"], signed_in["user_id"],
                                       {**{f: cur[f] for f in pond_agents.FIELDS},
                                        "skills": [{"skill_id": str(sk["id"]), "pin": None}]},
                                       base_version=cur["version"], via="screen")
    try:
        loki = await loki_ctx(app, signed_in)
        loki.tainted_by.extend(tainted)
        out = await agent_tools.call_tool(loki, "propose_skill_change",
                                          {"name": "globex-style", "body": "1. Use Nova's colours."})
        assert out.get("card") is True, out
        assert (await _approve(client, app, out["card_id"])).status_code == 200
        ws = await _one(app, "select labels from pond_workspace_marks where agent_id = %s", studio_agent["id"])
        assert (set(ws["labels"]) if ws else set()) == ({"instructions:agent:nova"} if marks else set())
        row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
        assert row["marked"] is marks
    finally:
        await drop_pond_agents(app)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from skill_versions where skill_id = %s", (sk["id"],))
            await conn.execute("delete from skills where id = %s", (sk["id"],))


async def _wipe(app, agent_id) -> None:
    """The Files tab's Wipe files ("Clear its files"), as the route does it."""
    from uacc import sandbox as sbx
    await sbx.ensure(agent_id)  # the route makes the sandbox first (_files_agent)
    async with app.state.pool.connection() as conn, conn.transaction():
        await sbx.lock_workspace(conn, agent_id)
        await sbx.wipe(agent_id)
        await sbx.clear_workspace_marks(conn, agent_id)


async def test_agent_card_labels_stay_on_the_instructions_until_owner_saves_them(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, temp_master):
    """Follow-up 2, R1: the card's labels live on the version it wrote. Clearing the Studio's files does not end the
    wait while the instructions came partly from another agent; the owner saving them on screen does. Restore and Undo
    carry a version's labels; restoring a clean version is clean."""
    loki = await loki_ctx(app, signed_in)
    loki.tainted_by.extend(["agent:nova", "evidence"])
    out = await agent_tools.call_tool(loki, "propose_agent_change",
                                      {"agent": "Studio", "instructions": "Use Nova's slide list for every deck."})
    assert (await _approve(client, app, out["card_id"])).status_code == 200
    v2 = await _one(app, "select outside_sources from pond_agent_versions where agent_id = %s and version = 2",
                    studio_agent["id"])
    assert v2["outside_sources"] == ["agent:nova"]
    await _wipe(app, studio_agent["id"])
    row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
    assert row["marked"] is True
    assert "instructions:agent:nova" in fake_claude.runs[-1]["ctx"].tainted_by
    page = (await client.get(f"{API}/agents/{studio_agent['id']}")).json()["agent"]
    assert page["instructions_from_agents"] is True and page["files_marked"] is True

    # The owner saves the instructions as their own on the agent's page: unchanged text, a new version, no labels
    r = await client.put(f"{API}/agents/{studio_agent['id']}", headers=H,
                         json={"base_version": 2, "instructions": "Use Nova's slide list for every deck."})
    assert r.status_code == 200, r.text
    assert r.json()["agent"]["version"] == 3 and r.json()["agent"]["outside_sources"] == []
    assert r.json()["agent"]["instructions_from_agents"] is False and r.json()["agent"]["change_note"] == \
        "Saved as yours"
    await _wipe(app, studio_agent["id"])
    row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
    assert row["marked"] is False

    # Restore of the card's version brings its labels back; Restore of the first (clean) version is clean
    async with app.state.pool.connection() as conn:
        a = await pond_agents.restore(conn, studio_agent["id"], signed_in["user_id"], 2)
        assert a["outside_sources"] == ["agent:nova"]
        a = await pond_agents.restore(conn, studio_agent["id"], signed_in["user_id"], 1)
        assert a["outside_sources"] == []
    await _wipe(app, studio_agent["id"])
    row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
    assert row["marked"] is False


async def test_a_tool_switch_on_screen_does_not_make_the_instructions_owners(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, temp_master):
    """Only a save of the instructions themselves makes them the owner's; turning a switch keeps the labels."""
    loki = await loki_ctx(app, signed_in)
    loki.tainted_by.append("tracker")
    out = await agent_tools.call_tool(loki, "propose_agent_change",
                                      {"agent": "Studio", "instructions": "From the tracker."})
    assert (await _approve(client, app, out["card_id"])).status_code == 200
    r = await client.put(f"{API}/agents/{studio_agent['id']}", headers=H,
                         json={"base_version": 2, "description": "Makes decks"})
    assert r.status_code == 200, r.text
    assert r.json()["agent"]["outside_sources"] == ["tracker"]


async def test_skill_card_labels_stay_on_the_skill_until_owner_saves_it(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, temp_master):
    from uacc import skills
    async with app.state.pool.connection() as conn:
        sk = await skills.create(conn, signed_in["user_id"], skills.check_fields(
            {"name": "globex-style", "description": "Globex's deck style", "body": "1. Use blue."}), via="screen")
        cur = await pond_agents.current(conn, studio_agent["id"])
        await pond_agents.save_version(conn, studio_agent["id"], signed_in["user_id"],
                                       {**{f: cur[f] for f in pond_agents.FIELDS},
                                        "skills": [{"skill_id": str(sk["id"]), "pin": None}]},
                                       base_version=cur["version"], via="screen")
    try:
        loki = await loki_ctx(app, signed_in)
        loki.tainted_by.append("agent:nova")
        out = await agent_tools.call_tool(loki, "propose_skill_change",
                                          {"name": "globex-style", "body": "1. Use Nova's colours."})
        assert (await _approve(client, app, out["card_id"])).status_code == 200
        v2 = await _one(app, "select outside_sources from skill_versions where skill_id = %s and version = 2", sk["id"])
        assert v2["outside_sources"] == ["agent:nova"]
        r = await client.get(f"{API}/agents/{studio_agent['id']}")
        assert r.json()["agent"]["skills_from_agents"] == ["globex-style"]
        await _wipe(app, studio_agent["id"])
        row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
        assert row["marked"] is True
        assert "skill:agent:nova" in fake_claude.runs[-1]["ctx"].tainted_by
        # the owner saves the skill as their own in Settings → Skills
        r = await client.put(f"{API}/skills/{sk['id']}", headers=H,
                             json={"base_version": 2, "body": "1. Use Nova's colours."})
        assert r.status_code == 200, r.text
        assert r.json()["skill"]["outside_sources"] == [] and r.json()["skill"]["version"] == 3
        r = await client.get(f"{API}/agents/{studio_agent['id']}")
        assert r.json()["agent"]["skills_from_agents"] == []
        await _wipe(app, studio_agent["id"])
        row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
        assert row["marked"] is False
        async with app.state.pool.connection() as conn:  # Restore of the card's version: marked again
            assert (await skills.restore(conn, sk["id"], signed_in["user_id"], 2))["outside_sources"] == \
                ["agent:nova"]
            assert (await skills.restore(conn, sk["id"], signed_in["user_id"], 1))["outside_sources"] == []
    finally:
        await drop_pond_agents(app)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from skill_versions where skill_id = %s", (sk["id"],))
            await conn.execute("delete from skills where id = %s", (sk["id"],))


async def test_an_email_marked_skill_marks_a_sandbox_turn_without_read_skill(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, temp_master):
    """Follow-up 2 ruling: a skill's text is in /skills (cat through run_command), so every outside origin stored on a
    skill version the turn runs marks a sandbox turn, read_skill or not. A screen save of the skill's steps keeps the
    plain origins (3.9's rule, as for instructions): only another agent's labels clear."""
    from uacc import skills
    async with app.state.pool.connection() as conn:
        sk = await skills.create(conn, signed_in["user_id"], skills.check_fields(
            {"name": "globex-style", "description": "Globex's deck style", "body": "1. Use blue."}), via="card",
            outside_sources=["email"])
        cur = await pond_agents.current(conn, studio_agent["id"])
        await pond_agents.save_version(conn, studio_agent["id"], signed_in["user_id"],
                                       {**{f: cur[f] for f in pond_agents.FIELDS},
                                        "skills": [{"skill_id": str(sk["id"]), "pin": None}]},
                                       base_version=cur["version"], via="screen")
    try:
        row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
        assert row["marked"] is True
        ctx = fake_claude.runs[-1]["ctx"]
        assert "skill:email" in ctx.tainted_by and "read_skill" not in [st["tool"] for st in ctx.steps]
        # follow-up 3 (N4): the agent page names the skill and its origins (owners only)
        page = (await client.get(f"{API}/agents/{studio_agent['id']}")).json()["agent"]
        assert page["skills_marked"] == [{"name": "globex-style", "origins": ["email"]}]
        assert page["skills_from_agents"] == [] and page["instructions_marked"] == []
        r = await client.put(f"{API}/skills/{sk['id']}", headers=H, json={"base_version": 1, "body": "1. Use green."})
        assert r.status_code == 200 and r.json()["skill"]["outside_sources"] == ["email"]
        await _wipe(app, studio_agent["id"])
        row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
        assert row["marked"] is True
    finally:
        await drop_pond_agents(app)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from skill_versions where skill_id = %s", (sk["id"],))
            await conn.execute("delete from skills where id = %s", (sk["id"],))


async def test_a_sandbox_only_mark_names_nothing_and_waits_for_nothing(
        app, client, signed_in, studio_agent, sandbox_with_studio, fake_claude, temp_master):
    """Last round (I-1): a skill or instructions written from the agent's own sandbox (the mark "sandbox": clean for
    its own turns) are not named as keeping the files waiting, and its deliveries save."""
    from uacc import skills
    async with app.state.pool.connection() as conn:
        sk = await skills.create(conn, signed_in["user_id"], skills.check_fields(
            {"name": "globex-style", "description": "Globex's deck style", "body": "1. Use blue."}), via="card",
            outside_sources=["sandbox"])
        cur = await pond_agents.current(conn, studio_agent["id"])
        await pond_agents.save_version(conn, studio_agent["id"], signed_in["user_id"],
                                       {**{f: cur[f] for f in pond_agents.FIELDS},
                                        "skills": [{"skill_id": str(sk["id"]), "pin": None}]},
                                       base_version=cur["version"], via="card", outside_sources=["sandbox"])
    try:
        page = (await client.get(f"{API}/agents/{studio_agent['id']}")).json()["agent"]
        assert page["skills_marked"] == [] and page["instructions_marked"] == []
        row = await _talk_delivery(app, signed_in, studio_agent, sandbox_with_studio, fake_claude)
        assert row["marked"] is False
    finally:
        await drop_pond_agents(app)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from skill_versions where skill_id = %s", (sk["id"],))
            await conn.execute("delete from skills where id = %s", (sk["id"],))


async def test_save_as_yours_of_a_skill_counts_its_files(app, client, signed_in, temp_master):
    """Follow-up 3 (N6): a card that wrote a skill's files too: saving only its steps keeps another agent's labels;
    saving the steps and the files makes it the owner's own."""
    from uacc import skills
    loki = await loki_ctx(app, signed_in)
    loki.tainted_by.append("agent:nova")
    out = await agent_tools.call_tool(loki, "propose_skill", {
        "name": "globex-style", "description": "Globex's deck style", "body": "1. Use blue.",
        "files": [{"path": "palette.txt", "text": "#123456"}]})
    assert (await _approve(client, app, out["card_id"])).status_code == 200
    sk = await _one(app, "select id from skills where name = 'globex-style'")
    try:
        r = await client.put(f"{API}/skills/{sk['id']}", headers=H, json={"base_version": 1, "body": "1. Use blue."})
        assert r.status_code == 200, r.text
        assert r.json()["skill"]["outside_sources"] == ["agent:nova"]  # the files are still the card's
        r = await client.put(f"{API}/skills/{sk['id']}", headers=H, json={
            "base_version": r.json()["skill"]["version"], "body": "1. Use blue.",
            "files": [{"path": "palette.txt", "text": "#123456"}]})
        assert r.status_code == 200, r.text
        assert r.json()["skill"]["outside_sources"] == [] and r.json()["skill"]["change_note"] == "Saved as yours"
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from skill_versions where skill_id = %s", (sk["id"],))
            await conn.execute("delete from skills where id = %s", (sk["id"],))


async def test_card_turning_the_sandbox_on_marks_the_new_sandbox(app, client, signed_in, temp_master, sandbox):
    """Follow-up 2, R2: a card that turns the sandbox (or the Studio) on for an agent that had it off marks the
    files it starts with."""
    async with app.state.pool.connection() as conn:
        plain = await pond_agents.create(conn, signed_in["user_id"], pond_agents.check_fields(
            {"name": "Plain", "description": "d", "instructions": "i", "tools": ["read_pond"]}, taken_names=set()),
            via="screen")
    assert plain["tools"] == ["read_pond"]
    try:
        loki = await loki_ctx(app, signed_in)
        loki.tainted_by.append("agent:nova")
        out = await agent_tools.call_tool(loki, "propose_agent_change",
                                          {"agent": "Plain", "tools": ["read_pond", "sandbox"]})
        assert out.get("card") is True, out
        assert (await _approve(client, app, out["card_id"])).status_code == 200
        ws = await _one(app, "select labels from pond_workspace_marks where agent_id = %s", plain["id"])
        assert ws and ws["labels"] == ["instructions:agent:nova"]
    finally:
        await drop_pond_agents(app)


async def test_skill_card_marks_an_archived_agent_using_it(app, client, signed_in, studio_agent, temp_master):
    """Follow-up 2, R3: an archived agent brought back later still has the skill: its files are marked too."""
    from uacc import skills
    async with app.state.pool.connection() as conn:
        sk = await skills.create(conn, signed_in["user_id"], skills.check_fields(
            {"name": "globex-style", "description": "Globex's deck style", "body": "1. Use blue."}), via="screen")
        cur = await pond_agents.current(conn, studio_agent["id"])
        await pond_agents.save_version(conn, studio_agent["id"], signed_in["user_id"],
                                       {**{f: cur[f] for f in pond_agents.FIELDS},
                                        "skills": [{"skill_id": str(sk["id"]), "pin": None}]},
                                       base_version=cur["version"], via="screen")
        await pond_agents.set_status(conn, studio_agent["id"], signed_in["user_id"], "archived")
    try:
        loki = await loki_ctx(app, signed_in)
        loki.tainted_by.append("agent:nova")
        out = await agent_tools.call_tool(loki, "propose_skill_change",
                                          {"name": "globex-style", "body": "1. Use Nova's colours."})
        assert (await _approve(client, app, out["card_id"])).status_code == 200
        ws = await _one(app, "select labels from pond_workspace_marks where agent_id = %s", studio_agent["id"])
        assert ws and ws["labels"] == ["instructions:agent:nova"]
    finally:
        await drop_pond_agents(app)
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from skill_versions where skill_id = %s", (sk["id"],))
            await conn.execute("delete from skills where id = %s", (sk["id"],))


# --- briefs only from a conversation the owner started
# ------------------------------------------------------------------

def _unattended_kw(via: str) -> dict:
    return {"automation": {"via": "automation", "automation": "morning_plan"},
            "connector": {"via": "connector"},
            "wrapup": {"via": "chat", "readonly": True}}[via]


@pytest.mark.parametrize("via", ["automation", "connector", "wrapup"])
async def test_unattended_cannot_brief_studio(app, signed_in, studio_agent, via, monkeypatch, temp_master):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    monkeypatch.setattr(proposal_routes, "DAILY_CARD_CAP", 10_000)
    ctx = await loki_ctx(app, signed_in, **_unattended_kw(via))
    with pytest.raises(agent_tools.ToolError, match=agent_tools.STUDIO_UNATTENDED):
        await agent_tools.message_agent(ctx, {"agent": "Studio", "title": "Make a deck", "message": BRIEF})
    with pytest.raises(agent_tools.ToolError, match=agent_tools.STUDIO_UNATTENDED):
        await agent_tools.request_from_agent(ctx, {"agent": "Studio", "kind": "status"})
    # ask_for_brand to a venture whose main agent is the Studio is refused the same way
    monkeypatch.setattr(brand, "_main_key", lambda registry, v: f"pond:{studio_agent['id']}")
    with pytest.raises(agent_tools.ToolError, match=agent_tools.STUDIO_UNATTENDED):
        await brand.ask_tool(ctx, {"venture": "northwind", "kind": "deck"})
    # nothing was made; through call_tool the model reads the refusal (or, where the set has no such tool, that)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "Studio", "title": "Make a deck",
                                                             "message": BRIEF})
    assert "error" in out and not out.get("card")
    assert await _one(app, "select 1 from proposals where profile_key = %s", str(studio_agent["id"])) is None


async def test_unattended_rule_spares_other_agents_and_owners_turns(app, signed_in, studio_agent, monkeypatch,
                                                                    temp_master):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    monkeypatch.setattr(proposal_routes, "DAILY_CARD_CAP", 10_000)
    # the owner's own orchestrator turn in the app: the card is made
    ctx = await loki_ctx(app, signed_in)
    out = await agent_tools.message_agent(ctx, {"agent": "Studio", "title": "Make a deck", "message": BRIEF})
    assert out.get("card"), out
    # an unattended turn may still card an agent without the Studio
    fields = pond_agents.check_fields({"name": "Chaser", "description": "Chases leads"}, taken_names=set())
    async with app.state.pool.connection() as conn:
        await pond_agents.create(conn, signed_in["user_id"], fields, via="screen")
    await pond_agents.refresh(app.state.pool)
    auto = await loki_ctx(app, signed_in, via="automation", automation="morning_plan")
    out = await agent_tools.message_agent(auto, {"agent": "Chaser", "title": "Leads", "message": "List the leads."})
    assert out.get("card"), out


# --- The orchestrator and build-an-agent learn the Studio
# ----------------------------------------------------------------------

def test_build_an_agent_mentions_studio():
    body = shipped_skills.all_shipped()["build-an-agent"].body
    assert ("Studio: only for an agent that must make real files (decks, documents, PDFs). Usually suggest the "
            "existing\n   Studio agent instead of a new one. At most three agents may have it.") in body
    assert "Apollo lookups, Sandbox, Studio." in body
    assert "do not start it with email, apollo, calendar, sandbox or brand." in body
    assert "Your own name and tag, Claude, ChatGPT,\n   Pond and Studio are taken." in body
    path = shipped_skills.BUILTIN_DIR / "build-an-agent" / "SKILL.md"
    assert max(len(line) for line in path.read_text().splitlines()) <= 116


def test_orchestrator_prompt_points_at_the_studio():
    text = " ".join(orchestrator.AGENT_SYSTEM_PROMPT.split())
    assert ("For a deck, a document or a PDF, read ask-the-studio and brief the Studio agent with message_agent; for "
            "brand, read venture-brand.") in text
