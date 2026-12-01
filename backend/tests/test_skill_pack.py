"""Release 3.10 Tasks 2, 3 (and 5): the sales, marketing and presentation skills shipped with Pond, original text.

Each orchestrator skill is a SKILL.md in `build-an-agent`'s style: a "Use when the owner asks" description, 40 to 120
lines of plain numbered steps in three fixed sections (Steps, Tools, Waits for the owner's tap). Its first step settles
the venture and reads the venture-brand skill. The Tools section names exactly the tools the brief gives it, all in the
orchestrator's in-app set. Nothing in it says Pond sends, posts or shares, and no the owner-facing word is banned. Each
task extends PACK.

Release 3.10 Task 5: the presentation skills (PRESENT). pitch-deck, notes-to-slides and speaker-notes are the
orchestrator's and the agents'; ask-the-studio only the orchestrator's; make-a-deck and make-a-document only the agents'
(the Studio's), read by an agent from a brief, so their description says "Use when a brief asks" and their
tools are checked against the Pond agents' set plus deliver_file, and only their description against the
banned words. The Anthropic pptx and docx skills are imported unchanged (scripts/import_anthropic_skill.py), with their
licence.

Release 3.10 Task 2: the orchestrator's in-app turns (the app and the orchestrator's tag in Chat) may now save a
Document with save_document (source "loki", untrusted, the turn's marks); the connector, the unattended runs and a
session's wrap-up still never can."""
import hashlib
import importlib.util
import json
import re
import uuid
from pathlib import Path

import pytest

from uacc import agent_tools, shipped_skills, skills
from uacc.agent_loop import TurnResult
from uacc.orchestrator import Evidence

from .test_board import temp_master  # noqa: F401  (fixture: the provider key is sealed)
from .test_orchestrator_backup import _add

H = {"x-uacc-request": "1"}

SALES = ["discovery-call-prep", "first-touch-and-follow-up", "objection-handling", "proposal-write-up",
         "meeting-recap", "linkedin-outreach"]
MARKETING = ["social-posts", "campaign-plan", "landing-and-ad-copy", "newsletter", "case-study"]
PACK = SALES + MARKETING
PRESENT = ["pitch-deck", "notes-to-slides", "speaker-notes", "ask-the-studio", "make-a-deck", "make-a-document"]
AGENT_ONLY = ["make-a-deck", "make-a-document"]  # read by the Studio from a brief, never by the orchestrator
LOKI_SIDE = PACK + [n for n in PRESENT if n not in AGENT_ONLY]
FOR = {n: ["loki"] for n in PACK} | {"pitch-deck": ["loki", "agents"], "notes-to-slides": ["loki", "agents"],
                                    "speaker-notes": ["loki", "agents"], "ask-the-studio": ["loki"],
                                    "make-a-deck": ["agents"], "make-a-document": ["agents"]}
IMPORTED = ["pptx", "docx"]
COMMIT = "e4bb5d960d87126ff3b3a8af1a104b7db67560ba"

# The tools each skill's Tools section names (the briefs'), read_skill for the venture-brand skill in every one.
TOOLS = {
    "discovery-call-prep": {"list_leads", "apollo_search_people", "apollo_search_companies", "apollo_enrich",
                            "calendar_events", "search_email", "save_document"},
    "first-touch-and-follow-up": {"list_leads", "draft_email", "create_reminder", "send_email"},
    "objection-handling": {"search_documents", "read_document", "list_ideas"},
    "proposal-write-up": {"list_leads", "save_document"},
    "meeting-recap": {"read_document", "save_document", "draft_email", "send_email"},
    "linkedin-outreach": {"list_leads", "save_document"},
    "social-posts": {"save_document", "save_idea"},
    # Propose_weekly_plan stays the Friday run's; the owner adds the plan's items themselves
    "campaign-plan": {"save_document"},
    "landing-and-ad-copy": {"save_document"},
    "newsletter": {"save_document", "draft_email", "send_email"},
    "case-study": {"save_document"},
    "pitch-deck": {"list_leads", "save_document"},
    "notes-to-slides": {"search_documents", "read_document", "save_document"},
    "speaker-notes": {"search_documents", "read_document", "save_document"},
    "ask-the-studio": {"message_agent"},
    "make-a-deck": {"write_file", "run_command", "deliver_file"},
    "make-a-document": {"write_file", "run_command", "deliver_file"},
}
HEADINGS = ["## Steps", "## Tools", "## Waits for the owner's tap"]
SNAKE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
# the owner-facing words that never appear (Global Constraints, 3.9's list) and hype words (the tone pass)
BANNED = ["image", "scope", "oauth", "pptxgenjs", "remotion", "system prompt", "container", "toolset", "mcp",
          "leverage", "synergy", "unlock"]
SENDS = ["send the", "post it", "i will send", "i'll send", "pond sends", "pond posts", "pond shares",
         "sent for you", "posted for you"]
VENTURE_LINE = "For which venture: ORBIT, NORTHWIND or Contoso?"


def _skill(name):
    s = shipped_skills.all_shipped().get(name)
    assert s is not None, f"{name} is not shipped (or its folder is broken)"
    return s


def _section(body: str, heading: str) -> str:
    lines = body.splitlines()
    start = lines.index(heading) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:end])


def _first_step(body: str) -> str:
    steps = _section(body, "## Steps")
    m = re.search(r"^1\. .*?(?=^2\. )", steps, flags=re.S | re.M)
    assert m, "the Steps section has no step 1 and 2"
    return m.group(0)


@pytest.mark.parametrize("name", PACK + PRESENT)
def test_skill_shape(name):
    s = _skill(name)
    assert 40 <= len(s.body.splitlines()) <= 120, len(s.body.splitlines())
    opening = "Use when a brief asks" if name in AGENT_ONLY else "Use when the owner asks"
    assert s.description.startswith(opening) and len(s.description) <= 300
    assert [h for h in s.body.splitlines() if h.startswith("## ")] == HEADINGS
    assert s.for_ == frozenset(FOR[name]) and s.license == "Pond" and s.source == "pond" and s.version == "3.10.0"
    assert s.attribution == "" and s.files == ()
    skills.check_fields({"name": s.name, "description": s.description, "body": s.body, "files": []})  # no raise
    # the steps are numbered, in second person (no "I will ...", no "the orchestrator will ...")
    assert re.search(r"^1\. ", _section(s.body, "## Steps"), flags=re.M)
    assert not re.search(r"\bI will\b|\bLOKI will\b", s.body)


def test_sidecars_are_the_pond_shape():
    for name in PACK + PRESENT:
        meta = json.loads((shipped_skills.BUILTIN_DIR / name / ".pond.json").read_text())
        assert meta == {"source": "pond", "license": "Pond", "version": "3.10.0", "attribution": "",
                        "for": FOR[name]}, name


def _allowed(name) -> set[str]:
    """The tools a skill may name: the orchestrator's in-app set, the Pond agents' set as well for a skill both may
    have, and the Pond agents' set plus deliver_file (Task 7) for the Studio's own."""
    if name in AGENT_ONLY:
        return agent_tools.TOOLSETS["pond"] | {"deliver_file", "read_skill"}
    allowed = agent_tools.TOOLSETS["agent"] | {"read_skill"}
    return allowed & (agent_tools.TOOLSETS["pond"] | {"read_skill"}) if "agents" in FOR[name] else allowed


@pytest.mark.parametrize("name", PACK + PRESENT)
def test_tools_named_exist_for_orchestrator(name):
    s = _skill(name)
    allowed = _allowed(name)
    named = set(SNAKE.findall(_section(s.body, "## Tools")))
    assert named == TOOLS[name] | {"read_skill"}, named ^ (TOOLS[name] | {"read_skill"})
    # every tool the whole skill names is the orchestrator's (the Steps name no other), and none is an unattended-only
    # card
    everywhere = set(SNAKE.findall(s.body))
    assert everywhere <= allowed, everywhere - allowed
    assert everywhere <= named, everywhere - named
    assert not everywhere & agent_tools.PLAN_TOOLS


@pytest.mark.parametrize("name", PACK + PRESENT)
def test_no_send_post_or_banned_words(name):
    """An agent-only skill's steps may name what its commands use; its description, which the
    owner sees in the library, may not."""
    s = _skill(name)
    text = (s.description if name in AGENT_ONLY else f"{s.description}\n{s.body}").lower()
    assert not [w for w in BANNED if w in text]
    assert not [p for p in SENDS if p in text]
    assert not [p for p in SENDS if p in s.body.lower()]
    tap = _section(s.body, "## Waits for the owner's tap")
    assert tap.strip() and re.search(r"card|draft|tap", tap, flags=re.I)


@pytest.mark.parametrize("name", LOKI_SIDE)
def test_starts_with_the_venture(name):
    first = _first_step(_skill(name).body)
    assert "venture" in first and VENTURE_LINE in first and "ventures Pond lists" in first
    step2 = re.search(r"^2\. (.*)$", _section(_skill(name).body, "## Steps"), flags=re.M).group(1)
    assert "Read the venture-brand skill and follow it for the voice." in step2


@pytest.mark.parametrize("name", MARKETING)
def test_says_only_when_owner_asks(name):
    body = _skill(name).body
    assert "Only when the owner asks." in body
    assert not re.search(r"\b(every (day|week|morning|monday|friday)|daily|weekly at|each morning)\b", body.lower())


def test_marketing_specifics():
    posts = _skill("social-posts").body
    assert "LinkedIn posts · <venture> · <topic>" in posts and "Posts · <venture> · <topic>" in posts
    assert "3 to 5 posts" in _skill("social-posts").description and "save_idea, once per post" in posts
    assert "4-week calendar" in _skill("campaign-plan").body and "weekly plan" in _skill("campaign-plan").body
    ads = _skill("landing-and-ad-copy").body
    assert all(size in ads for size in ("1200×628", "1080×1080", "1080×1920"))
    news = _skill("newsletter").body
    assert "three subject lines" in news.lower() and "If a mail account is on" in news
    case = _skill("case-study").body
    assert "ask-the-studio" in case and "quote placeholder" in case.lower()
    assert "ask-the-studio" in _skill("proposal-write-up").body


DRAFTING = ["first-touch-and-follow-up", "meeting-recap", "newsletter"]


@pytest.mark.parametrize("name", DRAFTING)
def test_drafts_say_how_they_go_out(name):
    """Fix round 1: a draft_email draft is only a saved row; the Send card exists only once send_email is called."""
    body = _skill(name).body
    assert "MD:" in body and "send_email" in body and "ready" in body
    assert "in the owner's drafts" not in body and "opens it" not in body


def test_skill_text_matches_the_tools():
    """Fix round 1: what the tools really return or take."""
    prep = _skill("discovery-call-prep").body
    assert "how many guests" in prep and "who else is invited" not in prep
    assert "scan" in prep.lower()
    assert " in Chat" not in _skill("objection-handling").body + _skill("objection-handling").description
    ladder = _skill("first-touch-and-follow-up").body
    assert "working days" not in ladder and all(f"in {n} days" in ladder for n in (3, 10, 24))
    assert ladder.count("MD:") >= 2 and "last contact" in ladder
    assert "Idea card" not in _skill("social-posts").body


async def test_orchestrator_turn_lists_and_reads_a_sales_skill(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    seen = {}

    async def run(ctx):
        seen["read"] = await agent_tools.call_tool(ctx, "read_skill", {"name": "discovery-call-prep"})
        seen["taint"] = list(ctx.tainted_by)
        return TurnResult("Prep note ready.", "end_turn", {"input_tokens": 10, "output_tokens": 5,
                                                           "cost_usd": 0.01}, ctx.steps)
    engines["script"]["claude-opus-5-5"] = run
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Prep my call with Globex"})
    assert r.status_code == 200, r.text
    prompt = engines["calls"][-1]["prompt"]
    block = prompt[prompt.index("<skills>"):prompt.index("</skills>")]
    assert "discovery-call-prep" in block and "build-an-agent" in block
    # Task 5: the orchestrator's presentation skills are listed, the Studio's own never
    assert '<skill name="ask-the-studio">' in block and '<skill name="pitch-deck">' in block
    assert not [n for n in ("make-a-deck", "make-a-document", "pptx", "docx") if f'<skill name="{n}">' in block]
    s = _skill("discovery-call-prep")
    assert seen["read"]["skill"]["body"] == s.body and seen["read"]["skill"]["name"] == "discovery-call-prep"
    assert "<untrusted" not in seen["read"]["skill"]["body"] and seen["taint"] == []


# --- The orchestrator saves a Document
# ------------------------------------------------------------------

def test_save_document_stays_in_chat_and_pond_and_the_rest_stays_chats():
    """The unattended, connector and wrap-up sets are pinned in tests/test_claude_code.py."""
    assert "save_document" in agent_tools.TOOLSETS["chat"] and "save_document" in agent_tools.TOOLSETS["pond"]
    assert not {"pending_cards", "read_attachment"} & agent_tools.TOOLSETS["agent"]


def _loki_ctx(app, person, **over):
    return agent_tools.TurnContext(pool=app.state.pool, registry=app.state.registry, hermes=None,
                                   user_id=person["user_id"], device_id=person["device_id"], thread_id=uuid.uuid4(),
                                   turn_id=None, evidence=Evidence(), **over)


async def _doc(app, doc_id):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute("select source, untrusted, outside_sources, user_id from documents "
                                         "where id = %s", (doc_id,))).fetchone()


async def test_orchestrator_saves_a_document_untrusted_with_its_marks(app, signed_in):
    ctx = _loki_ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "save_document", {"title": f"Prep {uuid.uuid4().hex[:6]}", "body": "x"})
    assert out["saved"].startswith("D:"), out
    assert await _doc(app, out["saved"][2:]) == {"source": "loki", "untrusted": True, "outside_sources": [],
                                                 "user_id": signed_in["user_id"]}
    ctx = _loki_ctx(app, signed_in, via="chat", email=True, tainted_by=["email"])
    out = await agent_tools.call_tool(ctx, "save_document", {"title": f"Recap {uuid.uuid4().hex[:6]}", "body": "y"})
    assert (await _doc(app, out["saved"][2:]))["outside_sources"] == ["email"]


@pytest.mark.parametrize("via", ["connector", "automation"])
async def test_save_document_refused_for_connector_and_unattended(app, signed_in, via):
    ctx = _loki_ctx(app, signed_in, via=via)
    assert "error" in await agent_tools.call_tool(ctx, "save_document", {"title": "x", "body": "y"})
    with pytest.raises(agent_tools.ToolError):  # the handler refuses too, called directly
        await agent_tools.save_document(ctx, {"title": "x", "body": "y"})
    ctx = _loki_ctx(app, signed_in, readonly=True, via="chat")
    assert "error" in await agent_tools.call_tool(ctx, "save_document", {"title": "x", "body": "y"})


async def test_orchestrator_saves_no_document_while_apollo_results_show(app, signed_in):
    """A Document outlives the 24-hour Apollo purge, as a reminder or a memory note would."""
    ctx = _loki_ctx(app, signed_in, tainted_by=["apollo"])
    out = await agent_tools.call_tool(ctx, "save_document", {"title": "Apollo prep", "body": "Rosa Lim, CFO"})
    assert out == {"error": agent_tools.APOLLO_NO_DOCUMENT}


# --- Task 5: the presentation skills and the file-making skills ---------------------------------------------------

def test_presentation_specifics():
    pitch = _skill("pitch-deck")
    assert "6 to 12 slides" in pitch.description + pitch.body and "one message per slide" in pitch.body.lower()
    assert all(w in pitch.body.lower() for w in ("the problem", "the offer", "proof", "price", "next step"))
    assert "ask-the-studio" in pitch.body
    assert "ask-the-studio" in _skill("notes-to-slides").body
    notes = _skill("speaker-notes").body
    assert "one paragraph per slide" in notes.lower() and "seconds" in notes and "talk length" in notes.lower()


def test_ask_the_studio_brief_lines():
    body = shipped_skills.all_shipped()["ask-the-studio"].body
    for label in ("Venture:", "File:", "Audience:", "Deadline:", "Slides:", "Outline:"):
        assert label in body
    assert "deck, document, or deck and PDF" in body and "message_agent" in body and "Studio" in body
    assert "Video comes in a later release." in body
    assert "ask the owner" in body and VENTURE_LINE in body


@pytest.mark.parametrize("name", AGENT_ONLY)
def test_make_a_file_names_offline_paths(name):
    body = shipped_skills.all_shipped()[name].body
    assert "deliver_file" in body and "UserInstallation=file:///workspace/.tmp/lo" in body
    assert "npm install" not in body.replace("no `npm install`", "")
    assert "venture-brand skill once" in _first_step(body) and "/workspace/out/" in body
    step2 = re.search(r"^2\. .*?(?=^3\. )", _section(body, "## Steps"), flags=re.S | re.M).group(0)
    assert "/skills/venture-brand/<slug>/brand.md" in step2.replace("cat\n   ", "cat ") and "run_command" in step2
    # Release 3.10 Task 6: the same command lists the venture's own folder, so the logo is seen, not guessed
    assert "`ls /skills/venture-brand/ /skills/venture-brand/<slug>/ && cat" in step2
    # fix round 1: the happy path leaves room for one fix in the Studio's 12 tool calls
    assert "You have 12 actions" in body and "use 7 when nothing goes" in body and "for one fix" in body
    steps = re.split(r"^(?=\d+\. )", _section(body, "## Steps"), flags=re.M)
    calls = [s for s in steps if re.search(r"\(read_skill\)|\(run_command\)|with write_file|with deliver_file", s)]
    assert len(calls) == 5  # venture-brand, brand folder, build.js, the one build command, deliver_file
    assert len(calls) + 1 + 1 <= 8  # + reading this skill, + a second deliver_file for the PDF
    assert "list_files" not in body
    kind = "pptx" if name == "make-a-deck" else "docx"
    assert f"/opt/studio/py/bin/python /skills/{kind}/scripts/office/soffice.py -env:UserInstallation" in body
    assert "only when a fault needs it" in body
    assert "--headless --convert-to pdf --outdir out" in body and "NODE_PATH" in body
    assert "pdftoppm -png -r 50 -f 1 -l 3" in body and "#2F6FEB" in body and "Inter" in body
    assert "never download" in body.lower() or "no network" in body.lower()


def test_make_a_deck_names_offline_paths():
    body = shipped_skills.all_shipped()["make-a-deck"].body
    assert "deliver_file" in body and "UserInstallation=file:///workspace/.tmp/lo" in body and "npm install" not in \
        body.replace("no `npm install`", "")
    assert 'require("pptxgenjs")' in body and "16:9" in body and "speaker notes" in body.lower()
    assert "/opt/studio/py/bin/python /skills/pptx/scripts/office/validate.py" in body
    assert "Playwright" in body and "html2pptx" in body  # what differs from the imported pptx skill
    assert "scripts/thumbnail.py" in body  # fix round 1: kept in the import, and named
    doc = shipped_skills.all_shipped()["make-a-document"].body
    assert 'require("docx")' in doc and "/opt/studio/py/bin/python /skills/docx/scripts/office/validate.py" in doc
    assert ".docx" in doc and "Writer" in doc


def test_agents_only_skills_not_on_orchestrator():
    on_loki = {s.name for s in shipped_skills.for_loki()}
    assert not {"make-a-deck", "make-a-document", "pptx", "docx"} & on_loki
    assert {"pitch-deck", "notes-to-slides", "speaker-notes", "ask-the-studio"} <= on_loki
    for name in ("make-a-deck", "make-a-document", "pptx", "docx", "pitch-deck", "speaker-notes"):
        assert shipped_skills.for_agents(name) is not None, name
    assert shipped_skills.for_agents("ask-the-studio") is None


@pytest.mark.parametrize("name", IMPORTED)
def test_imported_verbatim_with_licence(name):
    s = shipped_skills.all_shipped()[name]
    side = json.loads((shipped_skills.BUILTIN_DIR / name / ".pond.json").read_text())
    assert side["license"] == "Apache-2.0" and side["commit"] == COMMIT
    assert side["source"] == f"https://github.com/anthropics/skills/tree/{COMMIT}/skills/{name}"
    assert side["version"] == COMMIT[:7] and side["for"] == ["agents"]
    assert side["attribution"] == "From Anthropic's skills, © Anthropic, Apache License 2.0"
    folder = shipped_skills.BUILTIN_DIR / name
    on_disk = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} - {".pond.json"}
    assert on_disk == set(side["blobs"])  # nothing added, nothing left over
    for path, blob in side["blobs"].items():   # every kept file, SKILL.md and LICENSE.txt included
        data = (folder / path).read_bytes()
        assert hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == blob
    assert "LICENSE.txt" in side["blobs"] and "SKILL.md" in side["blobs"]
    assert not set(side["removed"]) & set(side["blobs"]) and "LICENSE.txt" not in side["removed"]
    assert s.license == "Apache-2.0" and s.for_ == frozenset({"agents"}) and s.removed == tuple(side["removed"])
    assert len(s.files) + 1 == len(side["blobs"]) <= shipped_skills.SKILL_FILES_MAX
    assert {f["path"] for f in s.files} == set(side["blobs"]) - {"SKILL.md"}


# --- the import script, offline (a fake gh) ------------------------------------------------------------------------

def _script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "import_anthropic_skill.py"
    spec = importlib.util.spec_from_file_location("import_anthropic_skill", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_repo(files: dict[str, bytes], commit: str):
    import base64
    sha = {p: hashlib.sha1(b"blob %d\0" % len(d) + d).hexdigest() for p, d in files.items()}
    calls = []

    def gh(path):
        calls.append(path)
        if path == f"repos/anthropics/skills/commits/{commit}":
            return {"sha": commit}
        if path == f"repos/anthropics/skills/git/trees/{commit}?recursive=1":
            return {"truncated": False, "tree": [{"path": p, "type": "blob", "sha": s, "size": len(files[p])}
                                                 for p, s in sha.items()] + [{"path": "skills", "type": "tree"}]}
        for p, s in sha.items():
            if path == f"repos/anthropics/skills/git/blobs/{s}":
                return {"sha": s, "encoding": "base64", "content": base64.b64encode(files[p]).decode()}
        raise AssertionError(path)
    return gh, sha, calls


def test_import_script_writes_bytes_drops_removed_and_the_sidecar(tmp_path):
    mod = _script()
    commit = "a" * 40
    files = {"skills/demo/SKILL.md": b"---\nname: demo\ndescription: d\n---\nbody\n",
             "skills/demo/LICENSE.txt": b"Apache\r\n", "skills/demo/scripts/net.py": b"import urllib\n",
             "skills/demo/scripts/x.py": b"\xef\xbb\xbfprint(1)\n", "skills/other/SKILL.md": b"no"}
    gh, sha, _ = _fake_repo(files, commit)
    dest = tmp_path / "demo"
    side = mod.import_skill("demo", commit, dest, gh=gh, remove={"scripts/net.py": "needs the network"})
    assert (dest / "scripts" / "x.py").read_bytes() == files["skills/demo/scripts/x.py"]
    assert (dest / "LICENSE.txt").read_bytes() == b"Apache\r\n" and not (dest / "scripts" / "net.py").exists()
    assert not (dest / "other").exists()
    assert json.loads((dest / ".pond.json").read_text()) == side == {
        "source": f"https://github.com/anthropics/skills/tree/{commit}/skills/demo", "license": "Apache-2.0",
        "version": "aaaaaaa", "attribution": "From Anthropic's skills, © Anthropic, Apache License 2.0",
        "for": ["agents"], "commit": commit, "removed": ["scripts/net.py"],
        "blobs": {"LICENSE.txt": sha["skills/demo/LICENSE.txt"], "SKILL.md": sha["skills/demo/SKILL.md"],
                  "scripts/x.py": sha["skills/demo/scripts/x.py"]}}


def test_import_script_refuses_what_it_must(tmp_path):
    mod = _script()
    commit = "b" * 40
    files = {"skills/demo/SKILL.md": b"x", "skills/demo/LICENSE.txt": b"l"}
    gh, sha, _ = _fake_repo(files, commit)
    with pytest.raises(mod.ImportRefused, match="LICENSE.txt"):
        mod.import_skill("demo", commit, tmp_path / "a", gh=gh, remove={"LICENSE.txt": "no"})
    with pytest.raises(mod.ImportRefused, match="not in the folder"):
        mod.import_skill("demo", commit, tmp_path / "b", gh=gh, remove={"gone.py": "no"})
    with pytest.raises(mod.ImportRefused, match="commit"):
        mod.import_skill("demo", "main", tmp_path / "c", gh=gh, remove={})
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "old").write_text("x")
    with pytest.raises(mod.ImportRefused, match="not empty"):
        mod.import_skill("demo", commit, tmp_path / "d", gh=gh, remove={})

    def bad_blob(path):  # a blob whose bytes are not its sha
        out = gh(path)
        if "/git/blobs/" in path:
            out = dict(out, content="eHh4")
        return out
    with pytest.raises(mod.ImportRefused, match="do not match"):
        mod.import_skill("demo", commit, tmp_path / "e", gh=bad_blob, remove={})
    assert not (tmp_path / "e").exists() or not any((tmp_path / "e").iterdir())


def test_import_script_leaves_no_half_written_folder(tmp_path):
    """Fix round 1: the files go into a folder next to dest, renamed into place only once all are written."""
    mod = _script()
    commit = "c" * 40
    tmp_path = tmp_path / "skills"  # a folder of its own (the test's tmp_path holds other fixtures' files)
    tmp_path.mkdir()
    # "scripts" is a file and also a folder: the second write fails after the first one landed
    files = {"skills/demo/SKILL.md": b"s", "skills/demo/LICENSE.txt": b"l", "skills/demo/scripts": b"f",
             "skills/demo/scripts/x.py": b"x"}
    gh, _, _ = _fake_repo(files, commit)
    with pytest.raises(OSError):
        mod.import_skill("demo", commit, tmp_path / "demo", gh=gh, remove={})
    assert list(tmp_path.iterdir()) == []  # no dest, no work folder left
    (tmp_path / "ok").mkdir()  # an empty dest is filled
    gh, _, _ = _fake_repo({"skills/demo/SKILL.md": b"s", "skills/demo/LICENSE.txt": b"l"}, commit)
    mod.import_skill("demo", commit, tmp_path / "ok", gh=gh, remove={})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["ok"]
    assert sorted(p.name for p in (tmp_path / "ok").iterdir()) == [".pond.json", "LICENSE.txt", "SKILL.md"]


def test_import_script_remove_lists_are_decided():
    mod = _script()
    assert set(mod.REMOVE) == set(IMPORTED)
    for name in IMPORTED:
        side = json.loads((shipped_skills.BUILTIN_DIR / name / ".pond.json").read_text())
        assert side["removed"] == sorted(mod.REMOVE[name])
        assert all(reason.strip() for reason in mod.REMOVE[name].values())


def test_repo_folders_are_read_once_and_others_every_time(tmp_path):
    """The loader keeps a repo folder whose files are unchanged across reset_cache (the imports are ~3 MB to check);
    a folder anywhere else is read again every time."""
    first = shipped_skills.all_shipped()["pptx"]
    shipped_skills.reset_cache()
    assert shipped_skills.all_shipped()["pptx"] is first
    folder = tmp_path / "demo"
    folder.mkdir()
    (folder / ".pond.json").write_text(json.dumps({"source": "pond", "license": "Pond", "version": "1",
                                                   "attribution": "", "for": ["agents"]}))
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: one\n---\nsteps a\n")
    assert shipped_skills.load_dir(tmp_path)["demo"].body.strip() == "steps a"
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: one\n---\nsteps b\n")  # same size
    assert shipped_skills.load_dir(tmp_path)["demo"].body.strip() == "steps b"


def test_a_memoised_repo_folder_refreshes_on_a_same_size_edit(tmp_path, monkeypatch):
    """Fix round 1: a folder the loader keeps (the repo's) is read again when any byte changes, even with the same
    size in the same clock tick, and kept while nothing changes."""
    monkeypatch.setattr(shipped_skills, "_REPO_DIR", tmp_path)
    monkeypatch.setattr(shipped_skills, "_loaded", {})
    folder = tmp_path / "demo"
    folder.mkdir()
    (folder / ".pond.json").write_text(json.dumps({"source": "pond", "license": "Pond", "version": "1",
                                                   "attribution": "", "for": ["agents"]}))
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: one\n---\nsteps a\n")
    (folder / "notes.md").write_text("first")
    one = shipped_skills.load_dir(tmp_path)["demo"]
    assert shipped_skills.load_dir(tmp_path)["demo"] is one  # kept
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: one\n---\nsteps b\n")  # same size
    two = shipped_skills.load_dir(tmp_path)["demo"]
    assert two is not one and two.body.strip() == "steps b"
    (folder / "notes.md").write_text("again")  # a same-size edit of another file
    three = shipped_skills.load_dir(tmp_path)["demo"]
    assert three is not two and three.files == ({"path": "notes.md", "text": "again"},)
    (folder / "notes.md").write_text("sk-ant-api03-" + "x" * 40)  # broken now: skipped, and not kept
    assert "demo" not in shipped_skills.load_dir(tmp_path)
    assert folder not in shipped_skills._loaded or shipped_skills._loaded[folder][1] is three
