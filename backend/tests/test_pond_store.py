"""Release 3.9 Task 1: the Pond agents store (pond_agents.py) and migration 054. Every saved change is a new version;
names are one word, unique among live agents; no key ever lands in an agent; at most 20 agents active or paused."""
from datetime import timedelta

import pytest

from uacc import memvault, pond_agents
from uacc.pond_agents import AgentConflict, AgentInvalid

from .conftest import drop_pond_agents

GOOD = {"name": "Chaser", "description": "Chases leads after a call", "instructions": "Chase leads three days after."}


@pytest.fixture
async def clean(app):
    """No Pond agent left by an earlier test (the schema lives for the whole run)."""
    await drop_pond_agents(app)
    yield
    await drop_pond_agents(app)


def _fields(**over) -> dict:
    return pond_agents.check_fields({**GOOD, **over}, taken_names=set())


async def _create(app, user_id, **over) -> dict:
    async with app.state.pool.connection() as conn:
        return await pond_agents.create(conn, user_id, _fields(**over), via="screen")


def test_looks_secret_matches_filter_body():
    assert memvault.looks_secret("ANTHROPIC_API_KEY=sk-ant-abc123456789")
    assert not memvault.looks_secret("Chase leads three days after a call")
    for text in ("ANTHROPIC_API_KEY=sk-ant-abc123456789", "password: hunter22", "Chase leads"):
        assert memvault.looks_secret(text) == (memvault.filter_body(text, [])[1] == "secret")


def test_check_fields_defaults_and_limits():
    out = pond_agents.check_fields({"name": "  Chaser ", "description": "Chases\x07 leads"}, taken_names=set())
    assert out == {"name": "Chaser", "description": "Chases leads", "instructions": "", "model": "claude-sonnet-5-5",
                   "tools": ["read_pond", "sandbox", "save"], "skills": []}
    assert _fields(instructions="Line one\n\tline two\x00")["instructions"] == "Line one\n\tline two"
    assert _fields(tools=["save", "calendar", "save"])["tools"] == ["calendar", "save"]
    sid = "11111111-1111-1111-1111-111111111111"
    assert _fields(skills=[{"skill_id": sid, "pin": 2}])["skills"] == [{"skill_id": sid, "pin": 2}]
    assert _fields(skills=[{"skill_id": sid}])["skills"] == [{"skill_id": sid, "pin": None}]
    assert len(_fields(description="d" * 200)["description"]) == 200
    assert len(_fields(instructions="i" * 8000)["instructions"]) == 8000
    for bad in ({"description": "d" * 201}, {"description": "   "}, {"instructions": "i" * 8001}, {"model": "gpt-5"},
                {"tools": ["read_pond", "launch_missiles"]}, {"tools": "save"},
                {"skills": [{"skill_id": sid}, {"skill_id": sid, "pin": 1}]}, {"skills": [{"skill_id": "nope"}]},
                {"skills": [{"skill_id": sid, "pin": 0}]},
                {"skills": [{"skill_id": f"11111111-1111-1111-1111-{n:012d}"} for n in range(21)]}):
        with pytest.raises(AgentInvalid):
            _fields(**bad)


@pytest.mark.parametrize("name", ["Lead chaser", "a", "Orchestrator", "atlas", "Pond", "Sandbox-bot", "email-helper",
                                  "x" * 41, "1st"])
def test_bad_names_refused(name):
    with pytest.raises(AgentInvalid):
        pond_agents.check_fields({**GOOD, "name": name}, taken_names={"atlas"})


def test_good_names_accepted():
    for name in ("Chaser", "Lead-Chaser", "ab", "x" * 40, "R2d2"):
        assert pond_agents.check_fields({**GOOD, "name": name}, taken_names={"atlas"})["name"] == name


def test_key_in_instructions_refused():
    for field in ("instructions", "description", "name"):
        with pytest.raises(AgentInvalid) as e:
            _fields(**{field: "Use ANTHROPIC_API_KEY=sk-ant-abc123456789"})
        assert str(e.value) == pond_agents.KEY_REFUSED == "Remove the key first — use Settings → Connections"


def test_widening_names_the_groups_turned_on():
    assert pond_agents.widening(["read_pond"], ["read_pond", "calendar", "reminders"]) == {"calendar"}
    assert pond_agents.widening(["read_email"], ["read_email"]) == set()


async def test_taken_names(app, signed_in, clean):
    a = await _create(app, signed_in["user_id"])
    async with app.state.pool.connection() as conn:
        taken = await pond_agents.taken_names(conn, app.state.registry)
        assert {"chaser", "orchestrator", "pond", "atlas", "wren", "test"} <= taken
        assert "chaser" not in await pond_agents.taken_names(conn, app.state.registry, except_id=a["id"])


async def test_create_and_versions(app, signed_in, clean):
    uid = signed_in["user_id"]
    a = await _create(app, uid)
    assert (a["version"], a["status"], a["change_note"], a["via"]) == (1, "active", "Created", "screen")
    assert a["tools"] == ["read_pond", "sandbox", "save"] and a["model"] == "claude-sonnet-5-5"
    secret_words = "Only on Tuesdays, never Fridays."
    async with app.state.pool.connection() as conn:
        b = await pond_agents.save_version(conn, a["id"], uid, _fields(instructions=secret_words), base_version=1,
                                           via="screen")
        assert (b["version"], b["change_note"], b["instructions"]) == (2, "How it works", secret_words)
        with pytest.raises(AgentConflict) as e:
            await pond_agents.save_version(conn, a["id"], uid, _fields(model="claude-opus-5-5"), base_version=1,
                                           via="screen")
        assert e.value.words == "The agent changed since you opened it (now version 2). Reload and try again."
        c = await pond_agents.save_version(conn, a["id"], uid, _fields(instructions=secret_words, tools=["save"],
                                                                       model="claude-opus-5-5"),
                                           base_version=2, via="card", outside_sources=["email"])
        assert (c["version"], c["change_note"], c["via"]) == (3, "Model, Tools", "card")
        assert c["outside_sources"] == ["email"]
        same = await pond_agents.save_version(conn, a["id"], uid, _fields(instructions=secret_words, tools=["save"],
                                                                          model="claude-opus-5-5"),
                                              base_version=3, via="screen")
        assert same["version"] == 3  # nothing changed: no new version
        vs = await pond_agents.versions(conn, a["id"])
        assert [v["version"] for v in vs] == [3, 2, 1]
        assert {v["changed_by_name"] for v in vs} == {"Owner"}
        assert vs[2]["change_note"] == "Created"
        rows = await (await conn.execute(
            "select action, detail from audit_log where detail->>'agent_id' = %s order by id",
            (str(a["id"]),))).fetchall()
        assert [r["action"] for r in rows] == ["pond.agent_created", "pond.agent_changed", "pond.agent_changed"]
        assert rows[1]["detail"] == {"agent_id": str(a["id"]), "version": 2, "fields": ["instructions"],
                                     "via": "screen"}
        assert all(secret_words not in str(r["detail"]) and GOOD["instructions"] not in str(r["detail"])
                   for r in rows)
        listed = await pond_agents.listing(conn)
        assert [(x["id"], x["version"], x["name"]) for x in listed] == [(a["id"], 3, "Chaser")]
        assert await pond_agents.current(conn, "00000000-0000-0000-0000-000000000000") is None


async def test_twenty_agent_limit_and_archive_frees_a_slot(app, signed_in, clean):
    uid = signed_in["user_id"]
    made = [await _create(app, uid, name=f"Agent-{n}") for n in range(20)]
    async with app.state.pool.connection() as conn:
        await pond_agents.set_status(conn, made[0]["id"], uid, "paused")  # paused still counts
        with pytest.raises(AgentConflict) as e:
            await pond_agents.create(conn, uid, _fields(name="Extra"), via="screen")
        assert e.value.words == "Pond has 20 agents already. Archive one first."
        archived = await pond_agents.set_status(conn, made[1]["id"], uid, "archived")
        assert archived["status"] == "archived" and archived["archived_at"] is not None
        assert (await pond_agents.create(conn, uid, _fields(name="Extra"), via="screen"))["version"] == 1
        with pytest.raises(AgentConflict):  # un-archiving re-checks the limit
            await pond_agents.set_status(conn, made[1]["id"], uid, "active")
        with pytest.raises(AgentInvalid):
            await pond_agents.set_status(conn, made[2]["id"], uid, "deleted")
        statuses = await (await conn.execute(
            "select detail from audit_log where action = 'pond.agent_status' and detail->>'agent_id' = %s",
            (str(made[1]["id"]),))).fetchall()
        assert statuses[-1]["detail"]["fields"] == ["status"]


async def test_restore_and_undo_make_new_versions(app, signed_in, second_owner, clean):
    uid = signed_in["user_id"]
    a = await _create(app, uid)
    async with app.state.pool.connection() as conn:
        await pond_agents.save_version(conn, a["id"], uid, _fields(description="Version two"), base_version=1,
                                       via="screen")
        r = await pond_agents.restore(conn, a["id"], uid, 1)
        assert (r["version"], r["description"], r["via"], r["change_note"]) == (3, GOOD["description"], "restore",
                                                                                "Restored version 1")
        with pytest.raises(AgentInvalid):
            await pond_agents.restore(conn, a["id"], uid, 9)
        at = r["changed_at"]
        with pytest.raises(AgentConflict) as e:  # too late
            await pond_agents.undo(conn, a["id"], uid, 3, at + timedelta(seconds=16))
        assert e.value.words == "Too late to undo; restore an older version instead."
        with pytest.raises(AgentConflict):  # another owner
            await pond_agents.undo(conn, a["id"], second_owner["user_id"], 3, at + timedelta(seconds=5))
        u = await pond_agents.undo(conn, a["id"], uid, 3, at + timedelta(seconds=5))
        assert (u["version"], u["description"], u["via"], u["change_note"]) == (4, "Version two", "undo",
                                                                                "Undid version 3")
        with pytest.raises(AgentConflict):  # version 3 is no longer current
            await pond_agents.undo(conn, a["id"], uid, 3, at + timedelta(seconds=6))
        assert [v["version"] for v in await pond_agents.versions(conn, a["id"])] == [4, 3, 2, 1]


async def test_name_unique_among_live_agents_case_insensitive(app, signed_in, clean):
    uid = signed_in["user_id"]
    old = await _create(app, uid, name="Chaser")
    async with app.state.pool.connection() as conn:
        with pytest.raises(AgentConflict):
            await pond_agents.create(conn, uid, _fields(name="chaser"), via="screen")
        await pond_agents.set_status(conn, old["id"], uid, "archived")
        taken = await pond_agents.taken_names(conn, app.state.registry)
        assert "chaser" not in taken
        new = await pond_agents.create(conn, uid, pond_agents.check_fields({**GOOD, "name": "chaser"},
                                                                           taken_names=taken), via="screen")
        with pytest.raises(AgentConflict) as e:
            await pond_agents.set_status(conn, old["id"], uid, "active")
        assert "chaser" in e.value.words
        assert (await pond_agents.current(conn, old["id"]))["status"] == "archived"
        other = await pond_agents.create(conn, uid, _fields(name="Other"), via="screen")
        with pytest.raises(AgentConflict):  # a rename onto a live name
            await pond_agents.save_version(conn, other["id"], uid, _fields(name="CHASER"), base_version=1,
                                           via="screen")
        renamed = await pond_agents.save_version(conn, new["id"], uid, _fields(name="Chaser"), base_version=1,
                                                 via="screen")  # its own name in another case
        assert (renamed["name"], renamed["change_note"]) == ("Chaser", "Name")


async def test_migration_widens_the_checks(app):
    async with app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select conname, pg_get_constraintdef(oid) as def from pg_constraint
               where conname in ('message_commands_mode_check', 'documents_source_check',
                                 'document_versions_source_check', 'proposals_kind_check')""")).fetchall()
        defs = {r["conname"]: r["def"] for r in rows}
        assert "'pond'" in defs["message_commands_mode_check"]
        assert "'pond'" in defs["documents_source_check"] and "'pond'" in defs["document_versions_source_check"]
        assert "'pond_agent'" in defs["proposals_kind_check"] and "'pond_skill'" in defs["proposals_kind_check"]
        assert "'calendar_share'" in defs["proposals_kind_check"]
        cols = {(r["table_name"], r["column_name"]) for r in await (await conn.execute(
            """select table_name, column_name from information_schema.columns
               where table_name in ('orchestrator_threads', 'orchestrator_turns')""")).fetchall()}
        assert {("orchestrator_threads", "pond_agent_id"), ("orchestrator_threads", "pond_session_key"),
                ("orchestrator_turns", "pond_agent_id"), ("orchestrator_turns", "pond_version")} <= cols


def test_tool_groups_are_shared_with_agent_tools():
    from uacc import agent_tools, documents
    assert pond_agents.TOOL_GROUPS is agent_tools.POND_GROUP_TOOLS
    assert list(pond_agents.TOOL_GROUPS) == ["read_pond", "save", "reminders", "leads_ideas", "read_email",
                                             "draft_email", "calendar", "apollo", "sandbox"]
    assert set(pond_agents.GROUP_LABELS) == set(pond_agents.TOOL_GROUPS)
    assert pond_agents.TOOL_GROUPS["apollo"] == tuple(sorted(agent_tools.APOLLO_TOOLS))
    assert "pond" in documents.SOURCES and agent_tools.SOURCE_NAMES["pond"] == "a Pond agent"
    # every group but the sandbox (its tools come in Task 5) maps to tools that exist today
    assert all(t in agent_tools.TOOLS for g, ts in pond_agents.TOOL_GROUPS.items() if g != "sandbox" for t in ts)
