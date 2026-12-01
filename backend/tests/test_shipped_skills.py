"""Release 3.10 Task 1: skills shipped with Pond as a set.

Every folder under skills_builtin/ (and the deploy step's settings.shipped_skills_dir) with a SKILL.md and a
.pond.json sidecar is a read-only skill shipped with Pond. Its `for` list says who may have it: the orchestrator
("loki"), Pond agents ("agents") or both. Each owner's orchestrator has every "loki" one unless the owner switched it
off (build-an-agent never is); a member's orchestrator keeps 3.9's set. A Pond agent attaches an "agents" one by its
name, never pinned. A shipped name always wins over a database skill of the same name.

Each test that needs its own set points shipped_skills.BUILTIN_DIR at a temporary folder (with the real
build-an-agent copied in) and clears the cache."""
import json
import logging
import os
import shutil
import uuid

import pytest

from pond_sandbox import helper
from uacc import agent_tools, instance, pond_agents, shipped_skills, skills
from uacc.orchestrator import Evidence
from uacc.pond_agents import AgentInvalid
from uacc.skills import SkillConflict, SkillInvalid

from .conftest import drop_pond_agents
from .test_board import temp_master  # noqa: F401  (fixture: cards are sealed)
from .test_pond_cards import _approve
from .test_pond_cards import _loki as loki_turn  # an orchestrator turn with its thread and turn rows (cards use them)

API = "/api/v2/pond"
H = {"x-uacc-request": "1"}
KEY = "sk-ant-api03-" + "A" * 40
REPO_DIR = shipped_skills.BUILTIN_DIR


def _sidecar(**over) -> dict:
    return {"source": "pond", "license": "Pond", "version": "3.10.0", "attribution": "", "for": ["loki"], **over}


def make_skill(root, name, *, description="Use it when testing", body="1. Do it.", sidecar=None, files=None,
               md_name=None):
    """A shipped skill folder `root/name`: SKILL.md (front matter name `md_name` or the folder's), .pond.json (None:
    the default sidecar; False: none) and `files` {relative path: text or bytes}."""
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {md_name or name}\ndescription: {description}\n---\n{body}\n")
    if sidecar is not False:
        (d / ".pond.json").write_text(json.dumps(_sidecar() if sidecar is None else sidecar))
    for path, data in (files or {}).items():
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            (d / path).write_bytes(data)
        else:
            (d / path).write_text(data)
    return d


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    """A shipped set: the real build-an-agent, sales-x (the orchestrator only, one file), make-x (agents only, two
    files) and both-x (both)."""
    root = tmp_path / "skills_builtin"
    shutil.copytree(REPO_DIR / skills.BUILTIN, root / skills.BUILTIN)
    make_skill(root, "sales-x", description="Use before a sales call", files={"notes/a.md": "A note"})
    make_skill(root, "make-x", description="Use to make a deck", sidecar=_sidecar(**{"for": ["agents"]}),
               files={"ref/guide.md": "Guide", "LICENSE.txt": "Pond"})
    make_skill(root, "both-x", description="Use for both", sidecar=_sidecar(**{"for": ["loki", "agents"]}))
    monkeypatch.setattr(shipped_skills, "BUILTIN_DIR", root)
    shipped_skills.reset_cache()
    yield root
    shipped_skills.reset_cache()


async def _drop_skills(app) -> None:
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from loki_skills")
        await conn.execute("delete from loki_shipped_off")
        await conn.execute("delete from skill_versions")
        await conn.execute("delete from skills")


@pytest.fixture
async def clean(app):
    await drop_pond_agents(app)
    await _drop_skills(app)
    yield
    await drop_pond_agents(app)
    await _drop_skills(app)


# --- the loader ------------------------------------------------------------------------------------------------------

def test_loads_folder_with_sidecar(tmp_path):
    make_skill(tmp_path, "sales-x", files={"notes/a.md": "A note"})
    got = shipped_skills.load_dir(tmp_path)
    assert list(got) == ["sales-x"]
    s = got["sales-x"]
    assert s == shipped_skills.Shipped(
        name="sales-x", description="Use it when testing", body="1. Do it.",
        files=({"path": "notes/a.md", "text": "A note"},), source="pond", license="Pond", version="3.10.0",
        attribution="", for_=frozenset({"loki"}), removed=())
    # SKILL.md and the sidecar are not among its files
    assert [f["path"] for f in s.files] == ["notes/a.md"]


def test_sidecar_optional_keys_and_licences(tmp_path):
    make_skill(tmp_path, "pptx", sidecar=_sidecar(source="anthropics/skills", license="Apache-2.0",
                                                  attribution="© Anthropic, Apache License 2.0",
                                                  removed=["scripts/install.sh"], commit="a3f4098a", blobs=[],
                                                  **{"for": ["agents"]}))
    s = shipped_skills.load_dir(tmp_path)["pptx"]
    assert s.removed == ("scripts/install.sh",) and s.license == "Apache-2.0" and s.for_ == frozenset({"agents"})
    assert shipped_skills.LICENSES == ("Pond", "Apache-2.0") and shipped_skills.FOR_VALUES == ("loki", "agents")
    assert shipped_skills.BADGE == "Shipped with Pond"
    assert shipped_skills.load_dir(tmp_path / "missing") == {}


@pytest.mark.parametrize("breakage", ["no_sidecar", "name_mismatch", "extra_key", "binary_file", "symlink",
                                      "201_files", "key_in_text", "for_unknown", "bad_license", "bad_json",
                                      "too_many_bytes", "bad_name"])
def test_broken_skill_is_skipped_and_logged(tmp_path, caplog, breakage):
    folder = "Bad_Name" if breakage == "bad_name" else "broken-x"
    files, sidecar, md_name = {}, None, None
    if breakage == "no_sidecar":
        sidecar = False
    elif breakage == "name_mismatch":
        md_name = "other-name"
    elif breakage == "extra_key":
        sidecar = _sidecar(extra=1)
    elif breakage == "binary_file":
        files = {"img/logo.png": b"\x89PNG\r\n\x1a\n\xff\x00"}
    elif breakage == "201_files":
        files = {f"f/{i}.md": "x" for i in range(201)}
    elif breakage == "key_in_text":
        files = {"notes/a.md": f"use {KEY}"}
    elif breakage == "for_unknown":
        sidecar = _sidecar(**{"for": ["loki", "robots"]})
    elif breakage == "bad_license":
        sidecar = _sidecar(license="MIT")
    elif breakage == "too_many_bytes":
        files = {"big.md": "x" * (shipped_skills.SKILL_BYTES_MAX + 1)}
    d = make_skill(tmp_path, folder, sidecar=sidecar, files=files, md_name=md_name)
    if breakage == "symlink":
        os.symlink("/etc/passwd", d / "passwd")
    if breakage == "bad_json":
        (d / ".pond.json").write_text("{not json")
    make_skill(tmp_path, "good-x")
    with caplog.at_level(logging.ERROR, logger="uacc.shipped_skills"):
        got = shipped_skills.load_dir(tmp_path)
    assert list(got) == ["good-x"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and folder in errors[0].getMessage(), [r.getMessage() for r in errors]
    assert KEY not in caplog.text


def test_file_cap_counts_skill_md(tmp_path):
    """The helper counts SKILL.md among a skill's at most 200 files: 199 others load, 200 do not."""
    make_skill(tmp_path, "max-x", files={f"f/{i}.md": "x" for i in range(shipped_skills.SKILL_FILES_MAX - 1)})
    make_skill(tmp_path, "over-x", files={f"f/{i}.md": "x" for i in range(shipped_skills.SKILL_FILES_MAX)})
    got = shipped_skills.load_dir(tmp_path)
    assert list(got) == ["max-x"] and len(got["max-x"].files) == 199


def test_repo_skill_wins_over_deploy_dir(tmp_path, monkeypatch):
    repo, deploy = tmp_path / "repo", tmp_path / "deploy"
    make_skill(repo, "same-x", description="From the repo")
    make_skill(deploy, "same-x", description="From the deploy step")
    make_skill(deploy, "remote-x", description="Fetched at deploy")
    monkeypatch.setattr(shipped_skills, "BUILTIN_DIR", repo)
    monkeypatch.setattr(shipped_skills, "deploy_dir", lambda: deploy)
    shipped_skills.reset_cache()
    got = shipped_skills.all_shipped()
    assert got["same-x"].description == "From the repo" and got["remote-x"].description == "Fetched at deploy"
    assert shipped_skills.all_shipped() is got  # cached
    monkeypatch.setattr(shipped_skills, "deploy_dir", lambda: tmp_path / "none")
    shipped_skills.reset_cache()
    assert set(shipped_skills.all_shipped()) == {"same-x"}


def test_build_an_agent_has_sidecar_for_orchestrator_only():
    assert shipped_skills.BUILTIN_DIR == REPO_DIR and REPO_DIR.name == "skills_builtin"
    assert shipped_skills.all_shipped()["build-an-agent"].for_ == frozenset({"loki"})
    assert json.loads((REPO_DIR / "build-an-agent" / ".pond.json").read_text()) == {
        "source": "pond", "license": "Pond", "version": "3.10.0", "attribution": "", "for": ["loki"]}
    assert shipped_skills.for_agents("build-an-agent") is None
    assert [s.name for s in shipped_skills.for_loki()][:1] == ["build-an-agent"]


def test_for_orchestrator_and_for_agents(shipped):
    assert [s.name for s in shipped_skills.for_loki()] == ["build-an-agent", "both-x", "sales-x"]
    assert shipped_skills.for_agents("make-x").name == "make-x"
    assert shipped_skills.for_agents("both-x").name == "both-x"
    assert shipped_skills.for_agents("sales-x") is None and shipped_skills.for_agents("nope") is None


# --- the library screen ------------------------------------------------------------------------------------------------

async def test_listing_shipped_first_with_badge(app, client, signed_in, shipped, clean):
    r = await client.post(f"{API}/skills", headers=H, json={"name": "follow-up", "description": "Use after a call",
                                                            "body": "1. Chase."})
    assert r.status_code == 201, r.text
    r = await client.get(f"{API}/skills", headers=H)
    assert r.status_code == 200, r.text
    rows = r.json()["skills"]
    assert [x["name"] for x in rows] == ["build-an-agent", "both-x", "make-x", "sales-x", "follow-up"]
    assert all(x["shipped"] and x["builtin"] and x["badge"] == "Shipped with Pond" for x in rows[:4])
    sales = rows[3]
    assert sales == {"id": "sales-x", "name": "sales-x", "description": "Use before a sales call",
                     "version": "3.10.0", "builtin": True, "shipped": True, "badge": "Shipped with Pond",
                     "attribution": "", "license": "Pond", "for": ["loki"], "loki_on": True,
                     "outside_sources": [], "archived_at": None, "files": ["notes/a.md"], "changed_at": None}
    assert rows[2]["loki_on"] is None and rows[2]["for"] == ["agents"]  # not the orchestrator's
    assert rows[0]["loki_on"] is True
    db = rows[4]
    assert db["shipped"] is False and db["builtin"] is False and db["hidden_by_shipped"] is False
    assert r.json()["limit"]["used"] == 1  # shipped skills are not counted
    r = await client.get(f"{API}/skills/make-x", headers=H)
    assert r.status_code == 200, r.text
    one = r.json()["skill"]
    assert one["shipped"] is True and one["body"] == "1. Do it." and one["badge"] == "Shipped with Pond"
    assert sorted(f["path"] for f in one["files"]) == ["LICENSE.txt", "ref/guide.md"]
    for method, path, body in (("PUT", "skills/make-x", {"base_version": 1, "body": "x"}),
                               ("POST", "skills/make-x/restore", {"version": 1}),
                               ("POST", "skills/make-x/archive", {"archived": True}),
                               ("PUT", f"skills/{skills.BUILTIN}", {"base_version": 1, "body": "x"})):
        r = await client.request(method, f"{API}/{path}", headers=H, json=body)
        assert r.status_code == 409 and r.json()["detail"] == "Skills shipped with Pond cannot be changed.", path
    assert (await client.get(f"{API}/skills/nope-x", headers=H)).status_code == 404


async def test_hidden_database_skill_is_flagged(app, client, signed_in, shipped, clean):
    """A 3.9 database skill that already has a name now shipped keeps working by its id and is listed as hidden."""
    me = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        s = await skills.create(conn, me, skills.check_fields(
            {"name": "follow-up", "description": "Use after a call", "body": "1. Chase."}), via="screen")
        await conn.execute("update skills set name = 'sales-x' where id = %s", (s["id"],))  # as 3.9 left it
        rows = await skills.listing(conn, viewer_id=me)
        (hidden,) = [r for r in rows if not r["shipped"]]
        assert hidden["name"] == "sales-x" and hidden["hidden_by_shipped"] is True
        (got,) = await skills.resolve(conn, [{"skill_id": str(s["id"]), "pin": None}])
        assert got["missing"] is False and got["body"] == "1. Chase." and not got.get("shipped")


async def test_orchestrator_defaults_and_detach(app, client, signed_in, shipped, clean):
    me = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        s = await skills.create(conn, me, skills.check_fields(
            {"name": "follow-up", "description": "Use after a call", "body": "1. Chase."}), via="screen")
        await skills.set_loki_skills(conn, me, [{"skill_id": str(s["id"]), "pin": None}], me)
        got = await skills.loki_skills(conn, me)
    assert [x["name"] for x in got] == ["build-an-agent", "both-x", "sales-x", "follow-up"]
    assert got[2]["shipped"] is True and got[2]["files"] == [{"path": "notes/a.md", "text": "A note"}]
    r = await client.get(f"{API}/orchestrator/skills", headers=H)
    assert [x["name"] for x in r.json()["skills"]] == ["build-an-agent", "both-x", "sales-x", "follow-up"]
    r = await client.put(f"{API}/orchestrator/skills/shipped/sales-x", headers=H, json={"on": False})
    assert r.status_code == 200 and r.json() == {"ok": True}
    r = await client.get(f"{API}/orchestrator/skills", headers=H)
    assert [x["name"] for x in r.json()["skills"]] == ["build-an-agent", "both-x", "follow-up"]
    rows = (await client.get(f"{API}/skills", headers=H)).json()["skills"]
    assert {x["name"]: x["loki_on"] for x in rows if x["shipped"]} == {
        "build-an-agent": True, "both-x": True, "make-x": None, "sales-x": False}
    async with app.state.pool.connection() as conn:
        audits = await (await conn.execute(
            "select detail from audit_log where action = 'pond.loki_shipped' and actor_user_id = %s", (me,)
        )).fetchall()
    assert [a["detail"] for a in audits] == [{"name": "sales-x", "on": False}]
    r = await client.put(f"{API}/orchestrator/skills/shipped/{skills.BUILTIN}", headers=H, json={"on": False})
    assert r.status_code == 422 and r.json()["detail"] == "build-an-agent is always on."
    for name in ("make-x", "nope-x"):
        r = await client.put(f"{API}/orchestrator/skills/shipped/{name}", headers=H, json={"on": False})
        assert r.status_code == 422, name
    # the 3.9 screen sends back what it got: shipped rows in the list are left out, never stored
    r = await client.put(f"{API}/orchestrator/skills", headers=H, json={"skills": [
        {"skill_id": "both-x", "pin": None}, {"skill_id": "make-x", "pin": None},
        {"skill_id": str(s["id"]), "pin": None}]})
    assert r.status_code == 200, r.text
    r = await client.put(f"{API}/orchestrator/skills/shipped/sales-x", headers=H, json={"on": True})
    assert r.status_code == 200
    r = await client.get(f"{API}/orchestrator/skills", headers=H)
    assert [x["name"] for x in r.json()["skills"]] == ["build-an-agent", "both-x", "sales-x", "follow-up"]
    # the orchestrator's prompt lists them (R11's block)
    block = skills.skills_block(await _loki(app, me))
    assert '<skill name="sales-x">Use before a sales call</skill>' in block and "make-x" not in block


async def _loki(app, user_id):
    async with app.state.pool.connection() as conn:
        return await skills.loki_skills(conn, user_id)


async def test_member_orchestrator_keeps_39_set(app, member_signed_in, shipped, clean):
    me = member_signed_in["user_id"]
    assert [x["name"] for x in await _loki(app, me)] == ["build-an-agent"]
    ctx = _ctx(app, member_signed_in)
    r = await agent_tools.call_tool(ctx, "read_skill", {"name": "sales-x"})
    assert "error" in r
    r = await agent_tools.call_tool(ctx, "read_skill", {"name": skills.BUILTIN})
    assert r["skill"]["name"] == skills.BUILTIN
    out = await skills.list_tool(ctx, {})
    assert [x["name"] for x in out["skills"]] == ["build-an-agent"]


def _ctx(app, person):
    return agent_tools.TurnContext(pool=app.state.pool, registry=app.state.registry, hermes=None,
                                   user_id=person["user_id"], device_id=person["device_id"], thread_id=uuid.uuid4(),
                                   turn_id=uuid.uuid4(), evidence=Evidence())


async def test_owner_orchestrator_reads_shipped(app, signed_in, shipped, clean):
    ctx = _ctx(app, signed_in)
    r = await agent_tools.call_tool(ctx, "read_skill", {"name": "sales-x"})
    assert r["skill"] == {"name": "sales-x", "version": "3.10.0", "description": "Use before a sales call",
                          "body": "1. Do it.", "files": ["notes/a.md"]}
    r = await agent_tools.call_tool(ctx, "read_skill", {"name": "sales-x", "file": "notes/a.md"})
    assert r["text"] == "A note"
    assert "error" in await agent_tools.call_tool(ctx, "read_skill", {"name": "make-x"})  # agents only
    assert ctx.tainted_by == []
    out = await skills.list_tool(ctx, {})
    assert [x["name"] for x in out["skills"]] == ["build-an-agent", "both-x", "sales-x"]


# --- Pond agents attach shipped skills by name ----------------------------------------------------------------------

async def test_attach_shipped_to_agent_by_name(app, client, signed_in, shipped, clean, chaser):
    assert pond_agents.check_skill_refs([{"skill_id": "make-x", "pin": None}]) == [{"skill_id": "make-x", "pin": None}]
    assert pond_agents.check_skill_refs([{"skill_id": "make-x"}]) == [{"skill_id": "make-x", "pin": None}]
    with pytest.raises(AgentInvalid, match="^A skill shipped with Pond has no versions to pin.$"):
        pond_agents.check_skill_refs([{"skill_id": "make-x", "pin": 2}])
    with pytest.raises(AgentInvalid,
                       match=f"^sales-x is {instance.orchestrator()}'s own skill; it cannot be attached to an agent.$"):
        pond_agents.check_skill_refs([{"skill_id": "sales-x", "pin": None}])
    with pytest.raises(AgentInvalid, match=f"^build-an-agent is {instance.orchestrator()}'s own skill"):
        pond_agents.check_skill_refs([{"skill_id": "build-an-agent", "pin": None}])
    with pytest.raises(AgentInvalid, match="Each skill needs a skill id"):
        pond_agents.check_skill_refs([{"skill_id": "nope-x", "pin": None}])
    with pytest.raises(AgentInvalid, match="attached twice"):
        pond_agents.check_skill_refs([{"skill_id": "make-x"}, {"skill_id": "make-x"}])
    async with app.state.pool.connection() as conn:
        (got,) = await skills.resolve(conn, [{"skill_id": "make-x", "pin": None}])
        assert got["shipped"] is True and got["missing"] is False and got["name"] == "make-x"
        assert got["files"] == [{"path": "LICENSE.txt", "text": "Pond"}, {"path": "ref/guide.md", "text": "Guide"}]
        (gone,) = await skills.resolve(conn, [{"skill_id": "sales-x", "pin": None}])  # the orchestrator's only
        assert gone["missing"] is True
        await skills.check_attachable(conn, [{"skill_id": "make-x", "pin": None}])
        assert await pond_agents._skill_refs(conn, ["make-x", "both-x"]) == [
            {"skill_id": "make-x", "pin": None}, {"skill_id": "both-x", "pin": None}]
        assert await pond_agents.skill_names(conn, [{"skill_id": "make-x", "pin": None}]) == {"make-x": "make-x"}
    # an agent saved with a shipped name ref lists fine (no uuid cast of a name)
    r = await client.put(f"{API}/agents/{chaser['id']}", headers=H,
                         json={"base_version": chaser["version"], "skills": [{"skill_id": "make-x", "pin": None}]})
    assert r.status_code == 200, r.text
    assert r.json()["agent"]["skills"] == [{"skill_id": "make-x", "name": "make-x", "pin": None}]
    r = await client.get(f"{API}/agents", headers=H)
    assert r.status_code == 200, r.text
    (a,) = [x for x in r.json()["agents"] if x["id"] == str(chaser["id"])]
    assert a["skills"] == [{"skill_id": "make-x", "name": "make-x", "pin": None}]
    r = await client.put(f"{API}/agents/{chaser['id']}", headers=H,
                         json={"base_version": chaser["version"] + 1, "skills": [{"skill_id": "sales-x"}]})
    assert r.status_code == 422 and f"{instance.orchestrator()}'s own skill" in r.json()["detail"]


async def test_member_lists_agent_with_shipped_ref(app, client, signed_in, shipped, clean, chaser, member_signed_in):
    """GET /agents is a member route too: a shipped name ref never reaches a uuid cast there."""
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_agent_versions set skills = %s where agent_id = %s",
                           (json.dumps([{"skill_id": "make-x", "pin": None}]), chaser["id"]))
        venture = (await (await conn.execute(
            "insert into ventures (slug, title, position, agent_keys) values (%s, 'Chase', 97, %s) returning id",
            (f"chase-{uuid.uuid4().hex[:8]}", [f"pond:{chaser['id']}"]))).fetchone())["id"]
        await conn.execute("insert into user_ventures (user_id, venture_id) values (%s, %s)",
                           (member_signed_in["user_id"], venture))
    try:
        r = await client.get(f"{API}/agents", headers=H)
        assert r.status_code == 200, r.text
        assert [(a["name"], a["skills"]) for a in r.json()["agents"]] == [("Chaser", ["make-x"])]
        r = await client.get(f"{API}/agents/{chaser['id']}", headers=H)
        assert r.status_code == 200 and r.json()["agent"]["skills"] == ["make-x"]
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from user_ventures where venture_id = %s", (venture,))
            await conn.execute("update ventures set agent_keys = '{}' where id = %s", (venture,))
            await conn.execute("delete from ventures where id = %s", (venture,))


async def test_attach_skill_card_by_shipped_name(app, client, signed_in, shipped, clean, chaser, temp_master,
                                                monkeypatch):
    from uacc.api import proposal_routes
    monkeypatch.setattr(proposal_routes, "DAILY_CARD_CAP", 10_000)
    ctx = await loki_turn(app, signed_in)
    out = await agent_tools.call_tool(ctx, "attach_skill", {"agent": "Chaser", "skill": "make-x"})
    assert "error" not in out, out
    async with app.state.pool.connection() as conn:
        card = await (await conn.execute(
            "select id, payload from proposals where kind = 'pond_agent' order by created_at desc limit 1")).fetchone()
    assert card["payload"]["fields"]["skill_id"] == "make-x"
    r = await _approve(client, app, card["id"])
    assert r.status_code == 200, r.text
    async with app.state.pool.connection() as conn:
        assert (await pond_agents.current(conn, chaser["id"]))["skills"] == [{"skill_id": "make-x", "pin": None}]
    out = await agent_tools.call_tool(ctx, "attach_skill", {"agent": "Chaser", "skill": "make-x", "pin": 2})
    assert out == {"error": "A skill shipped with Pond has no versions to pin."}
    out = await agent_tools.call_tool(ctx, "attach_skill", {"agent": "Chaser", "skill": "sales-x"})
    assert out == {"error": f"sales-x is {instance.orchestrator()}'s own skill; it cannot be attached to an agent."}
    out = await agent_tools.call_tool(ctx, "attach_skill", {"agent": "The orchestrator", "skill": "sales-x"})
    assert "error" in out


async def test_db_skill_cannot_take_a_shipped_name(app, client, signed_in, shipped, clean):
    me = signed_in["user_id"]
    words = "A skill shipped with Pond is already called sales-x. Pick another name."
    async with app.state.pool.connection() as conn:
        with pytest.raises(SkillConflict) as e:
            await skills.create(conn, me, skills.check_fields(
                {"name": "sales-x", "description": "Use it", "body": "1. x"}), via="screen")
        assert e.value.words == words
        s = await skills.create(conn, me, skills.check_fields(
            {"name": "follow-up", "description": "Use it", "body": "1. x"}), via="screen")
        with pytest.raises(SkillConflict) as e:
            await skills.save_version(conn, s["id"], me, skills.check_fields(
                {"name": "sales-x", "description": "Use it", "body": "1. x"}), base_version=1, via="screen")
        assert e.value.words == words
    r = await client.post(f"{API}/skills", headers=H, json={"name": "make-x", "description": "d", "body": "b"})
    assert r.status_code == 409 and r.json()["detail"] == words.replace("sales-x", "make-x")
    ctx = _ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "propose_skill", {"name": "sales-x", "description": "d", "body": "b"})
    assert "error" in out and "shipped with Pond" in out["error"]


# --- a Pond agent's turn ---------------------------------------------------------------------------------------------

async def test_pond_turn_reads_only_attached_shipped(app, signed_in, shipped, clean, chaser, sandbox, fake_claude):
    from uacc import pond_turns
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_agent_versions set skills = %s where agent_id = %s",
                           (json.dumps([{"skill_id": "make-x", "pin": None}]), chaser["id"]))
    fake_claude.calls = [("read_skill", {"name": "make-x"}), ("read_skill", {"name": "make-x", "file": "ref/guide.md"}),
                         ("read_skill", {"name": "both-x"}), ("read_skill", {"name": "sales-x"})]
    out = await pond_turns.run_turn(app.state, chaser["id"], user_id=signed_in["user_id"],
                                    device_id=signed_in["device_id"], prompt="Make a deck", via="pond")
    run = fake_claude.runs[-1]
    assert '<skill name="make-x">Use to make a deck</skill>' in run["system_prompt"]
    assert "both-x" not in run["system_prompt"] and "sales-x" not in run["system_prompt"]
    assert [s["ok"] for s in out["steps"]] == [True, True, False, False]
    assert out["steps"][2]["summary"] == "error: That skill is not attached to Chaser."
    sdir = sandbox["env"].root / "skills" / str(chaser["id"]) / "make-x"
    assert (sdir / "ref" / "guide.md").read_text() == "Guide" and (sdir / "SKILL.md").exists()
    assert not (sdir / ".pond.json").exists()


# --- the helper, the taint prefixes, the migration -------------------------------------------------------------------

def test_helper_allows_200_files_per_skill(env, agent):
    assert helper.SKILL_FILES_MAX == shipped_skills.SKILL_FILES_MAX == 200
    files = [{"path": "SKILL.md", "text": "# S"}, *({"path": f"f/{i}.md", "text": "x"} for i in range(199))]
    r = helper.handle({"op": "sync_skills", "agent": agent, "skills": [{"name": "big", "files": files}]}, env)
    assert r == {"ok": True, "skills": 1, "files": 200}
    files.append({"path": "f/199.md", "text": "x"})
    r = helper.handle({"op": "sync_skills", "agent": agent, "skills": [{"name": "big", "files": files}]}, env)
    assert r["ok"] is False and r["error"] == "bad_request"


def test_agent_name_cannot_start_with_brand():
    assert "brand" in pond_agents.TAINT_PREFIXES
    with pytest.raises(AgentInvalid, match="^The name cannot start with email, apollo, calendar, sandbox or brand.$"):
        pond_agents.check_fields({"name": "Brandon", "description": "d", "instructions": "i"}, taken_names=set())


async def test_migration_055_tables_granted(app):
    async with app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select table_name, privilege_type from information_schema.role_table_grants
               where grantee = 'uacc_app' and table_name in ('loki_shipped_off', 'venture_brand_notes',
                     'pond_deliveries', 'drive_folders', 'pond_renders')""")).fetchall()
        got = {(r["table_name"], r["privilege_type"]) for r in rows}
        for t in ("loki_shipped_off", "venture_brand_notes", "pond_deliveries", "drive_folders", "pond_renders"):
            assert {(t, p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")} <= got, t
        cols = {(r["table_name"], r["column_name"]) for r in await (await conn.execute(
            """select table_name, column_name from information_schema.columns
               where (table_name, column_name) in (('calendar_connections', 'scopes'),
                     ('calendar_oauth_states', 'wants_drive'), ('tasks', 'brand_venture_id'))""")).fetchall()}
        assert cols == {("calendar_connections", "scopes"), ("calendar_oauth_states", "wants_drive"),
                        ("tasks", "brand_venture_id")}
        checks = {r["conname"]: r["def"] for r in await (await conn.execute(
            """select conname, pg_get_constraintdef(oid) as def from pg_constraint
               where conname in ('notifications_kind_check', 'proposals_kind_check')""")).fetchall()}
        assert all(k in checks["notifications_kind_check"] for k in ("file_ready", "file_saved", "file_wait",
                                                                     "board_change"))
        assert "brand_note" in checks["proposals_kind_check"] and "pond_skill" in checks["proposals_kind_check"]
        comment = await (await conn.execute(
            "select obj_description('calendar_connections'::regclass) as c")).fetchone()
        assert comment["c"] == "The person's Google connection (Calendar and, from 3.10, Drive)."


async def test_orchestrator_shipped_route_owner_only(client, member_signed_in):
    r = await client.put(f"{API}/orchestrator/skills/shipped/sales-x", headers=H, json={"on": False})
    assert r.status_code == 403


async def test_read_skill_reads_the_real_pptx_whole_and_big_files_in_parts(app, signed_in, studio_agent):
    """Last round (A3): read_skill has its own result allowance and numbered parts, so nothing is cut. The shipped
    pptx skill (over 27,000 characters) comes whole in one call (the Studio has 12); a file over one part comes as
    "part N of M" with the next part named, every part within the allowance and the parts together the whole file."""
    import json

    from uacc import agent_tools, shipped_skills
    from .conftest import studio_turn_ctx
    agent = {**studio_agent, "skills": [{"skill_id": "pptx", "pin": None}]}
    ctx = await studio_turn_ctx(app, signed_in, agent)
    ctx.pond.tools = ctx.pond.tools | {"read_skill"}  # offered with an attached skill (pond_turns.effective_tools)
    pptx = shipped_skills.all_shipped()["pptx"]
    assert len(pptx.body) > 27_000
    out = await agent_tools.call_tool(ctx, "read_skill", {"name": "pptx"})
    assert "truncated" not in out, str(out)[:200]
    assert "skill" in out, out
    assert out["skill"]["body"] == pptx.body and "part" not in out
    big = max(pptx.files, key=lambda f: len(f["text"]))
    assert len(big["text"]) > 200_000
    first = await agent_tools.call_tool(ctx, "read_skill", {"name": "pptx", "file": big["path"]})
    assert "truncated" not in first and first["part"] == 1 and first["parts"] > 1
    assert first["next"] == {"name": "pptx", "file": big["path"], "part": 2}
    texts = [first["text"]]
    for n in range(2, first["parts"] + 1):
        part = await agent_tools.call_tool(ctx, "read_skill", {"name": "pptx", "file": big["path"], "part": n})
        assert "truncated" not in part and part["part"] == n
        assert len(json.dumps(part, ensure_ascii=False)) <= agent_tools.TOOL_RESULT_CHARS["read_skill"]
        texts.append(part["text"])
    assert part["next"] is None
    assert "".join(texts) == big["text"]
    out = await agent_tools.call_tool(ctx, "read_skill", {"name": "pptx", "file": big["path"],
                                                          "part": first["parts"] + 1})
    assert out["error"] == f"The file has {first['parts']} parts."
