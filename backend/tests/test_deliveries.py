"""Release 3.10 Task 7: files out of the sandbox.

The helper's `open_file` hands Pond the file's read-only descriptor (SCM_RIGHTS) with its size and SHA-256, never its
bytes; `deliver_file` (a Studio turn's tool) checks the kind by extension and magic, stores a pond_deliveries row
(marked when the turn read outside or another agent's text), audits pond.deliver and tells the owner. The Files tab
lists deliveries, downloads them and previews PDFs and videos inline. The helper runs over real temporary folders;
Pond's client talks to the fake helper (tests/fake_sandbox.py), which passes descriptors as the real one does. No test
reaches Docker, Claude or the network."""
import fcntl
import hashlib
import json
import os
import socket
import stat
import threading
import uuid
from datetime import timedelta

import pytest

from pond_sandbox import helper
from uacc import agent_tools, calendar_google, deliveries, pond_agents, push, sandbox as sbx, timeutil

from .conftest import insert_person, sign_in_as, studio_turn_ctx

H = {"x-uacc-request": "1"}
KEY = "sk-ant-api03-" + "A" * 40
PPTX = b"PK\x03\x04" + b"\x14\x00" + b"p" * 200
PDF = b"%PDF-1.7\n" + b"z" * 200
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"m" * 200


def _work(env, agent: str):
    return env.root / "work" / str(agent)


def _put(sandbox, agent_id, rel: str, data: bytes):
    p = _work(sandbox["env"], agent_id) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


async def _ensure(agent_id):
    await sbx.ensure(agent_id)


async def _rows(app, agent_id):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute("select * from pond_deliveries where agent_id = %s order by created_at",
                                         (agent_id,))).fetchall()


async def _one(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def _deliver(ctx, path="out/a.pptx", title="Globex pitch", kind="deck", venture="northwind"):
    return await agent_tools.call_tool(ctx, "deliver_file", {"path": path, "title": title, "kind": kind,
                                                             "venture": venture})


@pytest.fixture(autouse=True)
async def no_brand_notes(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from venture_brand_notes")
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from venture_brand_notes")
        # 3.10's notice kinds: an older migration's check (test_route_roles re-runs one) must still hold
        await conn.execute("delete from notifications where kind in ('file_ready', 'file_saved', 'file_wait')")


# --- the helper: open_file ------------------------------------------------------------------------------------------

def _open(env, agent, path):
    return helper.handle({"op": "open_file", "agent": agent, "path": path}, env)


@pytest.mark.parametrize("rel,code", [("../x.pptx", "outside"), ("link.pptx", "link"), ("dir", "not_file"),
                                      ("fifo.pdf", "not_file"), ("big.mp4", "too_big"), ("lnkdir/a.pdf", "link"),
                                      ("/etc/passwd", "outside"), ("missing.pdf", "not_found"), ("", "not_file")])
def test_open_file_refusals(env, agent, rel, code, tmp_path):
    w = _work(env, agent)
    outside = tmp_path / "secret.pptx"
    outside.write_bytes(PPTX)
    os.symlink(outside, w / "link.pptx")
    (w / "dir").mkdir()
    os.mkfifo(w / "fifo.pdf")
    with open(w / "big.mp4", "wb") as f:
        f.truncate(201 * 2**20)  # sparse
    os.symlink(tmp_path, w / "lnkdir")
    (tmp_path / "a.pdf").write_bytes(PDF)
    resp = _open(env, agent, rel)
    assert resp["ok"] is False and resp["error"] == code, resp
    assert "_fd" not in resp
    if code == "too_big":
        assert resp["words"] == "That file is too big (200 MB at most)."


def test_open_file_is_an_op_with_fixed_keys(env, agent):
    assert helper.OPS["open_file"] == (frozenset({"agent", "path"}), frozenset())
    assert helper.OPEN_BYTES == 200 * 2**20
    resp = helper.handle({"op": "open_file", "agent": agent, "path": "a", "profile": "studio"}, env)
    assert resp == helper.refusal("bad_request")


def _serve_pair(env, request: dict):
    """serve_connection over a real socketpair: (answer, fds) as Pond's client reads them."""
    env.uacc_uid = os.getuid()
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    t = threading.Thread(target=lambda: helper.serve_connection(ours, env), daemon=True)
    try:
        theirs.sendall(json.dumps(request).encode() + b"\n")
        t.start()
        resp, fds = sbx._read_fd_answer(theirs)
    finally:
        t.join(30)
        ours.close()
        theirs.close()
    return resp, fds


def test_open_file_passes_readonly_fd_with_hash(env, agent):
    data = os.urandom(10 * 2**20)
    (_work(env, agent) / "out").mkdir()
    (_work(env, agent) / "out" / "deck.pptx").write_bytes(data)
    resp, fds = _serve_pair(env, {"op": "open_file", "agent": agent, "path": "/workspace/out/deck.pptx"})
    assert resp == {"ok": True, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert len(fds) == 1
    fd = fds[0]
    try:
        st = os.fstat(fd)
        assert stat.S_ISREG(st.st_mode) and st.st_size == 10 * 2**20
        assert fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
        assert os.lseek(fd, 0, os.SEEK_CUR) == 0  # handed over at the start
        with pytest.raises(OSError) as e:
            os.write(fd, b"x")
        assert e.value.errno == 9  # EBADF
        opened = sbx._check_opened(resp, fds)
        assert opened.size == len(data) and opened.sha256 == resp["sha256"] and opened.fd == fd
    finally:
        os.close(fd)


def test_refusal_passes_no_fd(env, agent):
    resp, fds = _serve_pair(env, {"op": "open_file", "agent": agent, "path": "missing.pdf"})
    assert resp["ok"] is False and resp["error"] == "not_found" and fds == []


def test_serve_closes_its_fd_also_when_sending_fails(env, agent, monkeypatch):
    (_work(env, agent) / "a.pdf").write_bytes(PDF)
    closed = []
    real_close = os.close
    monkeypatch.setattr(helper.os, "close", lambda fd: (closed.append(fd), real_close(fd)))

    def boom(*a, **kw):
        raise BrokenPipeError()
    monkeypatch.setattr(helper.socket, "send_fds", boom)
    env.uacc_uid = os.getuid()
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    theirs.sendall(json.dumps({"op": "open_file", "agent": agent, "path": "a.pdf"}).encode() + b"\n")
    try:
        with pytest.raises(BrokenPipeError):
            helper.serve_connection(ours, env)
    finally:
        ours.close()
        theirs.close()
    left = [fd for fd in closed if fd > 2]
    assert left, "the helper closes the descriptor it opened"
    for fd in left[-1:]:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_helper_log_has_no_path_or_fd(env, agent, capfd):
    (_work(env, agent) / "pondescape-secret-name.pdf").write_bytes(PDF)
    resp = _open(env, agent, "pondescape-secret-name.pdf")
    try:
        err = capfd.readouterr().err
        assert "pondescape" not in err and "_fd" not in err and "sha256" not in err
        assert json.loads(err.strip().splitlines()[-1]) == {"op": "open_file", "agent": agent, "outcome": "ok",
                                                            "seconds": json.loads(err.strip().splitlines()[-1])[
                                                                "seconds"], "command_chars": None}
    finally:
        os.close(resp["_fd"])


# --- Pond's client: sandbox.open_file -------------------------------------------------------------------------------

async def test_client_open_file_over_the_fake(sandbox):
    agent = str(uuid.uuid4())
    await _ensure(agent)
    data = PDF * 100
    _put(sandbox, agent, "out/a.pdf", data)
    opened = await sbx.open_file(agent, "out/a.pdf")
    try:
        assert opened.size == len(data) and opened.sha256 == hashlib.sha256(data).hexdigest()
        assert os.pread(opened.fd, 5, 0) == b"%PDF-"
        assert not os.get_inheritable(opened.fd)  # never reaches a program Pond starts
    finally:
        os.close(opened.fd)
    with pytest.raises(sbx.SandboxError) as e:
        await sbx.open_file(agent, "out/missing.pdf")
    assert e.value.code == "not_found"


def test_client_refuses_a_bad_descriptor(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"abc")
    ok = {"ok": True, "size": 3, "sha256": "0" * 64}
    rw = os.open(f, os.O_RDWR)
    with pytest.raises(sbx.SandboxError) as e:
        sbx._check_opened(ok, [rw])
    assert e.value.code == "no_answer"
    with pytest.raises(OSError):
        os.fstat(rw)  # closed
    with pytest.raises(sbx.SandboxError):
        sbx._check_opened(ok, [])
    a, b = os.open(f, os.O_RDONLY), os.open(f, os.O_RDONLY)
    with pytest.raises(sbx.SandboxError):
        sbx._check_opened(ok, [a, b])  # exactly one
    for fd in (a, b):
        with pytest.raises(OSError):
            os.fstat(fd)
    ro = os.open(f, os.O_RDONLY)
    with pytest.raises(sbx.SandboxError) as e:
        sbx._check_opened({**ok, "size": 4}, [ro])  # not the size it hashed: the file changed meanwhile
    assert e.value.code == "changed" and e.value.words == deliveries.CHANGED_BEFORE
    with pytest.raises(OSError):
        os.fstat(ro)
    d = os.open(tmp_path, os.O_RDONLY)
    with pytest.raises(sbx.SandboxError):
        sbx._check_opened(ok, [d])  # not a regular file
    with pytest.raises(sbx.SandboxError) as e:
        sbx._check_opened({"ok": False, "error": "link", "words": "Links are not followed."}, [])
    assert e.value.code == "link" and e.value.words == "Links are not followed."


async def test_stream_checks_the_hash_before_and_after(sandbox):
    agent = str(uuid.uuid4())
    await _ensure(agent)
    data = os.urandom(3 * 2**20 + 5)
    p = _put(sandbox, agent, "out/v.mp4", data)
    got = b"".join([c async for c in deliveries.stream(agent, "out/v.mp4", hashlib.sha256(data).hexdigest())])
    assert got == data
    with pytest.raises(deliveries.FileChanged) as e:  # changed after it was hashed at delivery
        async for _ in deliveries.stream(agent, "out/v.mp4", "0" * 64):
            raise AssertionError("no byte goes before the hash is checked")
    assert e.value.when == "before"
    chunks = []
    with pytest.raises(deliveries.FileChanged) as e:
        async for c in deliveries.stream(agent, "out/v.mp4", hashlib.sha256(data).hexdigest()):
            if not chunks:
                with open(p, "r+b") as f:  # a racing command rewrites the file in place while Pond reads it
                    f.seek(2 * 2**20)
                    f.write(b"X" * 100)
            chunks.append(c)
    assert e.value.when == "during"


# --- the marking rule ----------------------------------------------------------------------------------------------

def test_marked_rules():
    dm = deliveries.delivery_marked
    assert not dm(["agent:studio", "sandbox", "history:sandbox"], "studio", venture_note_outside=False)
    assert not dm(["agent:studio", "instructions:sandbox"], "Studio", venture_note_outside=False)
    for label in ("skill:sandbox", "document:sandbox", "memory:sandbox", "lead:sandbox", "history:instructions:sandbox"):
        assert not dm(["agent:studio", label], "studio", venture_note_outside=False), label
    for label in ("brand:sandbox", "agent:nova:sandbox", "email:sandbox", "nobody:sandbox"):
        assert dm(["agent:studio", label], "studio", venture_note_outside=False), label
    assert dm(["agent:studio"], "studio", venture_note_outside=False, workspace_marked=True)
    for label in ("email", "history:calendar", "instruction:brand", "instructions:brand", "skill:email",
                  "agent:nova", "brand:northwind", "tracker", "session:wren", "sessions:wren", "apollo",
                  "calendar:" + str(uuid.uuid4()), 'document "Plan" (Wren)', "memory graph (graph-derived labels)",
                  "channels", "pond-agent:email"):
        assert dm(["agent:studio", label], "studio", venture_note_outside=False), label
    assert dm(["agent:studio"], "studio", venture_note_outside=True)


# --- deliver_file ---------------------------------------------------------------------------------------------------

async def test_deliver_file_checks_magic_and_extension(app, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PDF)
    _put(sandbox_with_studio, aid, "out/a.txt", PPTX)
    _put(sandbox_with_studio, aid, "out/real.pptx", PPTX)
    assert (await _deliver(studio_ctx, "out/a.pptx"))["error"] == deliveries.NOT_A_FILE
    assert (await _deliver(studio_ctx, "out/a.txt"))["error"] == deliveries.NOT_A_FILE
    assert (await _deliver(studio_ctx, "out/real.pptx", kind="pdf"))["error"] == deliveries.NOT_A_FILE
    assert await _rows(app, aid) == []
    out = await _deliver(studio_ctx, "/workspace/out/real.pptx")
    d = out["delivered"]
    assert d["title"] == "Globex pitch" and d["kind"] == "deck" and d["size"] == len(PPTX)
    assert d["status"] == "ready" and d["marked"] is False
    [row] = await _rows(app, aid)
    assert str(row["id"]) == d["id"] and row["path"] == "/workspace/out/real.pptx"
    assert row["sha256"] == hashlib.sha256(PPTX).digest() and row["owner_user_id"] == signed_in["user_id"]
    assert row["turn_id"] == studio_ctx.turn_id and row["task_id"] is None
    v = await _one(app, "select id from ventures where slug = 'northwind'")
    assert row["venture_id"] == v["id"]
    assert studio_ctx.steps[-1]["summary"] == f"delivered deck {d['id']}"


async def test_deliver_pdf_and_video_magic(app, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pdf", PDF)
    _put(sandbox_with_studio, aid, "out/a.mp4", MP4)
    _put(sandbox_with_studio, aid, "out/b.mp4", b"ftyp" + b"0" * 50)  # ftyp not at offset 4
    _put(sandbox_with_studio, aid, "out/a.docx", PPTX)
    assert "delivered" in await _deliver(studio_ctx, "out/a.pdf", kind="pdf")
    assert "delivered" in await _deliver(studio_ctx, "out/a.mp4", kind="video")
    assert "delivered" in await _deliver(studio_ctx, "out/a.docx", kind="document")
    assert (await _deliver(studio_ctx, "out/b.mp4", kind="video"))["error"] == deliveries.NOT_A_FILE


async def test_deliver_refusals_from_the_sandbox(app, signed_in, sandbox_with_studio, studio_ctx, tmp_path):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    w = _work(sandbox_with_studio["env"], aid)
    (tmp_path / "x.pptx").write_bytes(PPTX)
    os.symlink(tmp_path / "x.pptx", w / "link.pptx")
    os.mkfifo(w / "fifo.pdf")
    (w / "dir.pptx").mkdir()
    with open(w / "big.mp4", "wb") as f:
        f.truncate(201 * 2**20)
    assert (await _deliver(studio_ctx, "../x.pptx"))["error"] == helper.WORDS["outside"]
    assert (await _deliver(studio_ctx, "link.pptx"))["error"] == helper.WORDS["link"]
    assert (await _deliver(studio_ctx, "fifo.pdf", kind="pdf"))["error"] == helper.WORDS["not_file"]
    assert (await _deliver(studio_ctx, "dir.pptx"))["error"] == helper.WORDS["not_file"]
    assert (await _deliver(studio_ctx, "big.mp4", kind="video"))["error"] == "That file is too big (200 MB at most)."
    assert await _rows(app, aid) == []


@pytest.mark.parametrize("title,want", [("a/b", "a/b"), ("..", ".."), ("x\x00y", "xy"), ("‮evil", "evil"),
                                        ("  two   words \t", "two words"), ('say "hi"', 'say "hi"'),
                                        ("é", "é"), ("a​b⁦c", "abc"), ("x\x1b[31m", "x[31m")])
def test_clean_title(title, want):
    assert deliveries.clean_title(title) == want


@pytest.mark.parametrize("title", [" " * 3, "\x00‮", "x" * 121, "y" * 300, KEY, f"deck {KEY}"])
def test_clean_title_refuses(title):
    with pytest.raises(agent_tools.ToolError) as e:
        deliveries.clean_title(title)
    if "sk-ant" in title:
        assert str(e.value) == pond_agents.KEY_REFUSED


@pytest.mark.parametrize("title", ["a/b", "..", "x\x00y", "‮evil", " " * 3, "x" * 121, "z" * 300])
async def test_title_cleaned_or_refused(app, signed_in, sandbox_with_studio, studio_ctx, title):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    out = await _deliver(studio_ctx, title=title)
    rows = await _rows(app, aid)
    if "error" in out:
        assert rows == []
    else:
        [row] = rows
        t = row["title"]
        assert 1 <= len(t) <= 120 and "\x00" not in t and "‮" not in t and t == t.strip()
        name = deliveries.file_name(t, "deck")
        assert "/" not in name and "\\" not in name and '"' not in name and not name.startswith(".")
        assert name.endswith(".pptx")


def test_file_name():
    assert deliveries.file_name("Globex pitch", "deck") == "Globex pitch.pptx"
    assert deliveries.file_name("..", "pdf") == "file.pdf"
    assert deliveries.file_name('a/b\\c"d\'', "video") == "a_b_c_d_.mp4"
    assert deliveries.file_name("Q3 plan v1.2", "document") == "Q3 plan v1.2.docx"
    assert len(deliveries.file_name("x" * 120, "deck")) <= 85


async def test_title_with_key_refused(app, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    out = await _deliver(studio_ctx, title=f"deck {KEY}"[:120])
    assert out["error"] == pond_agents.KEY_REFUSED
    assert await _rows(app, aid) == []
    assert KEY not in json.dumps(studio_ctx.steps)  # the step keeps no argument after a key refusal
    out = await _deliver(studio_ctx, path=f"out/{KEY}.pptx")
    assert out["error"] == pond_agents.KEY_REFUSED and KEY not in json.dumps(studio_ctx.steps)


async def test_member_turn_cannot_deliver(app, signed_in, sandbox_with_studio, studio_agent):
    member = await insert_person(app, "member", "Member Studio")
    ctx = await studio_turn_ctx(app, member, studio_agent)
    await _ensure(studio_agent["id"])
    _put(sandbox_with_studio, studio_agent["id"], "out/a.pptx", PPTX)
    assert (await _deliver(ctx))["error"] == deliveries.OWNERS_ONLY == "Only an owner's work makes files."
    assert await _rows(app, studio_agent["id"]) == []


async def test_unknown_venture_refused(app, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    out = await _deliver(studio_ctx, venture="Nowhere Inc")
    assert out["error"].startswith("There is no venture called Nowhere Inc")
    out = await _deliver(studio_ctx, venture=KEY)
    assert out["error"] == pond_agents.KEY_REFUSED
    assert await _rows(app, aid) == []


async def test_twenty_per_day(app, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    async with app.state.pool.connection() as conn:
        for n in range(19):
            await conn.execute(
                """insert into pond_deliveries (agent_id, owner_user_id, path, title, kind, size, sha256, marked)
                   values (%s, %s, 'out/a.pptx', 'old', 'deck', 1, %s, false)""",
                (aid, signed_in["user_id"], b"\x00" * 32))
        # yesterday in local does not count
        await conn.execute(
            """insert into pond_deliveries (agent_id, owner_user_id, path, title, kind, size, sha256, marked,
                   created_at) values (%s, %s, 'out/a.pptx', 'old', 'deck', 1, %s, false, %s)""",
            (aid, signed_in["user_id"], b"\x00" * 32, timeutil.local_midnight() - timedelta(seconds=1)))
    assert "delivered" in await _deliver(studio_ctx)  # the 20th today
    assert (await _deliver(studio_ctx))["error"] == deliveries.TOO_MANY
    assert deliveries.TOO_MANY == "This agent handed over 20 files today already. Try again tomorrow."
    assert len(await _rows(app, aid)) == 21


async def test_marked_delivery(app, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    studio_ctx.tainted_by += ["sandbox", "history:sandbox"]
    assert (await _deliver(studio_ctx))["delivered"]["marked"] is False
    studio_ctx.pond.synced_marks = frozenset({"brand:orbit"})  # another venture's agent-written note was synced
    assert (await _deliver(studio_ctx))["delivered"]["marked"] is True
    studio_ctx.pond.synced_marks = frozenset()
    studio_ctx.tainted_by.append("tracker")
    assert (await _deliver(studio_ctx))["delivered"]["marked"] is True
    studio_ctx.tainted_by.remove("tracker")
    v = await _one(app, "select id from ventures where slug = 'northwind'")
    async with app.state.pool.connection() as conn:
        await conn.execute("insert into venture_brand_notes (venture_id, text, outside_sources) values "
                           "(%s, 'Bold.', '{brand}')", (v["id"],))
    assert (await _deliver(studio_ctx))["delivered"]["marked"] is True  # rule (c): the venture's note is an agent's
    assert [r["marked"] for r in await _rows(app, aid)] == [False, True, True, True]


async def test_on_delivered_only_for_unmarked(app, signed_in, sandbox_with_studio, studio_ctx, connected_drive,
                                              monkeypatch):
    seen = []
    monkeypatch.setattr(deliveries, "on_delivered", seen.append)
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    first = (await _deliver(studio_ctx))["delivered"]
    studio_ctx.tainted_by.append("email")
    await _deliver(studio_ctx)
    assert seen == [uuid.UUID(first["id"])]
    async with app.state.pool.connection() as conn:  # Task 9: no Drive, no save started (catch_up does it later)
        await conn.execute("update calendar_connections set scopes = %s where user_id = %s",
                           (list(calendar_google.CALENDAR_SCOPES), signed_in["user_id"]))
    studio_ctx.tainted_by.remove("email")
    await _deliver(studio_ctx)
    assert seen == [uuid.UUID(first["id"])]


async def test_not_studio_turn_refused(app, signed_in, sandbox_with_studio, studio_agent):
    ctx = await studio_turn_ctx(app, signed_in, studio_agent, studio=False)
    await _ensure(studio_agent["id"])
    _put(sandbox_with_studio, studio_agent["id"], "out/a.pptx", PPTX)
    assert (await _deliver(ctx))["error"] == deliveries.NOT_STUDIO
    assert await _rows(app, studio_agent["id"]) == []


async def test_not_offered_outside_studio_turns(app, signed_in, chaser, sandbox, fake_claude, ctx):
    from uacc import pond_turns
    fake_claude.calls = [("deliver_file", {"path": "a.pptx", "title": "t", "kind": "deck", "venture": "northwind"})]
    out = await pond_turns.run_turn(app.state, chaser["id"], user_id=signed_in["user_id"],
                                    device_id=signed_in["device_id"], prompt="Make a deck", via="pond")
    assert out["error"] is None
    run = fake_claude.runs[-1]
    assert "deliver_file" not in run["tool_names"]
    assert run["ctx"].steps[-1]["ok"] is False  # refused: not this turn's tool
    for name, tools in agent_tools.TOOLSETS.items():
        assert ("deliver_file" in tools) == (name == "pond"), name
    assert "deliver_file" in agent_tools.POND_ONLY_TOOLS
    r = await agent_tools.call_tool(ctx, "deliver_file", {"path": "a.pptx", "title": "t", "kind": "deck",
                                                          "venture": "northwind"})
    assert "error" in r  # an orchestrator turn never runs it


async def test_notice_and_push_kind_only(app, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from push_outbox where user_id = %s", (signed_in["user_id"],))
        await conn.execute("""insert into push_subscriptions (user_id, device_id, endpoint, p256dh, auth)
                              values (%s, %s, %s, 'k', 'a')""",
                           (signed_in["user_id"], signed_in["device_id"], f"https://push.example/{uuid.uuid4()}"))
    d = (await _deliver(studio_ctx, title="Globex pitch"))["delivered"]
    n = await _one(app, "select * from notifications where dedupe_key = %s", f"file_ready:{d['id']}")
    assert n["kind"] == "file_ready" and n["user_id"] == signed_in["user_id"]
    # Task 9 (F10): no Drive connected, so not "Saving to your Drive…" but what Drive needs
    assert n["title"] == "Your deck is ready: Globex pitch" and n["body"] == "Connect Drive to save"
    assert n["link"] == {"screen": "agents", "pond": str(aid), "tab": "files", "delivery": d["id"]}
    outbox = await _one(app, "select * from push_outbox where user_id = %s", signed_in["user_id"])
    assert outbox["kind"] == "file_ready" and set(outbox) == {"id", "user_id", "kind", "created_at", "sent_at"}
    a = await _one(app, "select * from audit_log where action = 'pond.deliver' and target = %s", d["id"])
    assert set(a["detail"]) == {"agent_id", "delivery_id", "path", "size", "sha256", "kind", "venture_id", "marked"}
    assert a["detail"]["sha256"] == hashlib.sha256(PPTX).hexdigest() and a["detail"]["path"] == "out/a.pptx"
    assert "Globex" not in json.dumps(a["detail"])
    studio_ctx.tainted_by.append("email")
    d = (await _deliver(studio_ctx, title="Second"))["delivered"]
    n = await _one(app, "select * from notifications where dedupe_key = %s", f"file_ready:{d['id']}")
    assert n["body"] == deliveries.WAIT_TAP == "Made with outside text: tap to save it"
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from push_subscriptions where user_id = %s", (signed_in["user_id"],))
        await conn.execute("delete from push_outbox where user_id = %s", (signed_in["user_id"],))


def test_push_kinds():
    for k in ("file_ready", "file_saved", "file_wait"):
        assert k in push.PUSH_KINDS
        assert push.deep_link({k}) == "/#agents"
    assert push.summary({"file_ready": 1}) == "1 new: 1 file ready"
    assert push.summary({"file_saved": 2}) == "2 new: 2 files saved"
    assert push.summary({"file_wait": 3}) == "3 new: 3 files waiting"


# --- the routes -----------------------------------------------------------------------------------------------------

async def test_preview_of_a_delivery_checks_its_hash(app, client, signed_in, sandbox_with_studio, studio_ctx):
    """Task 12 fix round 1: a delivery's preview is checked against the row's SHA-256, as Download is."""
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/p.pdf", PDF)
    d = (await _deliver(studio_ctx, path="out/p.pdf", kind="pdf"))["delivered"]
    base = f"/api/v2/pond/agents/{aid}/files/preview"
    r = await client.get(base, params={"path": "out/p.pdf", "delivery": d["id"]})
    assert r.status_code == 200 and r.content == PDF and r.headers["content-type"] == "application/pdf"
    r = await client.get(base, params={"path": "out/other.pdf", "delivery": d["id"]})  # not that delivery's file
    assert r.status_code == 404
    r = await client.get(base, params={"path": "out/p.pdf", "delivery": str(uuid.uuid4())})
    assert r.status_code == 404
    _put(sandbox_with_studio, aid, "out/p.pdf", PDF + b"changed")
    r = await client.get(base, params={"path": "out/p.pdf", "delivery": d["id"]})
    assert r.status_code == 409 and r.json()["detail"] == {"message": deliveries.CHANGED_BEFORE}
    r = await client.get(base, params={"path": "out/p.pdf"})  # a plain preview of the agent's files is not checked
    assert r.status_code == 200


async def test_preview_and_download_routes(app, client, signed_in, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pdf", PDF)
    _put(sandbox_with_studio, aid, "out/a.mp4", MP4)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    _put(sandbox_with_studio, aid, "out/fake.pdf", b"<html><script>alert(1)</script>")
    base = f"/api/v2/pond/agents/{aid}/files/preview"
    r = await client.get(base, params={"path": "out/a.pdf"})
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["x-content-type-options"] == "nosniff"
    r = await client.get(base, params={"path": "out/a.mp4"})
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4" and r.content == MP4
    for path in ("out/a.pptx", "out/fake.pdf"):
        r = await client.get(base, params={"path": path})
        assert r.status_code == 415 and r.json()["detail"] == {"message": deliveries.PREVIEW_ONLY}
    assert deliveries.PREVIEW_ONLY == "Only PDFs and videos open here; download the rest."
    r = await client.get(base, params={"path": "out/missing.pdf"})
    assert r.status_code == 409 and r.json()["detail"] == {"message": helper.WORDS["not_found"]}
    r = await client.get(base, params={"path": f"out/{KEY}.pdf"})
    assert r.status_code == 422

    d = (await _deliver(studio_ctx, path="out/a.pptx", title='Globex "pitch"/Q3'))["delivered"]
    r = await client.get(f"/api/v2/pond/agents/{aid}/deliveries")
    assert r.status_code == 200
    [row] = r.json()["deliveries"]
    assert r.json()["drive"] in ("ok", "connect", "reconnect")  # Task 12: the viewer's Drive, for the row's line
    assert row["turn_id"] == (str(studio_ctx.turn_id) if studio_ctx.turn_id else None)
    assert row["id"] == d["id"] and row["title"] == 'Globex "pitch"/Q3' and row["can_save"] is False
    assert row["status"] == "ready" and row["kind"] == "deck" and row["venture"] == "NORTHWIND"
    r = await client.get(f"/api/v2/pond/deliveries/{d['id']}/download")
    assert r.status_code == 200 and r.content == PPTX
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith('attachment; filename="Globex _pitch__Q3.pptx"')
    assert (await client.get(f"/api/v2/pond/deliveries/{uuid.uuid4()}/download")).status_code == 404
    # the file changed since it was handed over: no byte goes
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX + b"more")
    r = await client.get(f"/api/v2/pond/deliveries/{d['id']}/download")
    assert r.status_code == 409 and r.json()["detail"] == {"message": deliveries.CHANGED_BEFORE}

    member = await insert_person(app, "member", "Member Files")
    sign_in_as(client, member)
    for url in (f"{base}?path=out/a.pdf", f"/api/v2/pond/agents/{aid}/deliveries",
                f"/api/v2/pond/deliveries/{d['id']}/download"):
        assert (await client.get(url)).status_code == 403, url


# --- final review I1: one byte range for the iPhone's video player ------------------------------------------------

async def test_preview_without_range_is_200_and_says_it_takes_ranges(app, client, signed_in, sandbox_with_studio,
                                                                     studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.mp4", MP4)
    r = await client.get(f"/api/v2/pond/agents/{aid}/files/preview", params={"path": "out/a.mp4"})
    assert r.status_code == 200 and r.content == MP4
    assert r.headers["accept-ranges"] == "bytes" and "content-range" not in r.headers


@pytest.mark.parametrize("header,first,last", [("bytes=0-1", 0, 1), ("bytes=5-", 5, len(MP4) - 1),
                                               ("bytes=10-19", 10, 19), ("bytes=-7", len(MP4) - 7, len(MP4) - 1),
                                               ("bytes=200-99999", 200, len(MP4) - 1)])
async def test_preview_range_is_206(app, client, signed_in, sandbox_with_studio, studio_ctx, header, first, last):
    """iOS Safari asks for bytes=0-1 first and plays a video only from 206 answers."""
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.mp4", MP4)
    d = (await _deliver(studio_ctx, path="out/a.mp4", kind="video"))["delivered"]
    r = await client.get(f"/api/v2/pond/agents/{aid}/files/preview",
                         params={"path": "out/a.mp4", "delivery": d["id"]}, headers={"range": header})
    assert r.status_code == 206, r.text
    assert r.content == MP4[first:last + 1]
    assert r.headers["content-range"] == f"bytes {first}-{last}/{len(MP4)}"
    assert r.headers["content-length"] == str(last - first + 1)
    assert r.headers["accept-ranges"] == "bytes" and r.headers["content-type"] == "video/mp4"
    assert r.headers["content-disposition"].startswith("inline") and r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("header", ["bytes=0-1,4-5", f"bytes={len(MP4)}-", "bytes=9-3", "bytes=abc", "bytes=-0",
                                    "bytes=-"])
async def test_preview_bad_range_is_416(app, client, signed_in, sandbox_with_studio, studio_ctx, header):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.mp4", MP4)
    r = await client.get(f"/api/v2/pond/agents/{aid}/files/preview", params={"path": "out/a.mp4"},
                         headers={"range": header})
    assert r.status_code == 416, r.text
    assert r.headers["content-range"] == f"bytes */{len(MP4)}"
    assert r.json()["detail"] == {"message": "That part of the file is not there."}


async def test_preview_range_checks_the_hash_and_the_kind(app, client, signed_in, sandbox_with_studio, studio_ctx,
                                                          monkeypatch):
    """A range of a delivery that changed since it was handed over is 409 before any byte; a range of a file that is
    not a PDF or a video is 415; a range never leaves the descriptor open."""
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.mp4", MP4)
    _put(sandbox_with_studio, aid, "out/fake.mp4", b"<html>" + b"x" * 50)
    d = (await _deliver(studio_ctx, path="out/a.mp4", kind="video"))["delivered"]
    closed = []
    real_close = os.close
    monkeypatch.setattr(os, "close", lambda fd: (closed.append(fd), real_close(fd))[1])
    base = f"/api/v2/pond/agents/{aid}/files/preview"
    r = await client.get(base, params={"path": "out/fake.mp4"}, headers={"range": "bytes=0-1"})
    assert r.status_code == 415
    _put(sandbox_with_studio, aid, "out/a.mp4", MP4 + b"changed")
    r = await client.get(base, params={"path": "out/a.mp4", "delivery": d["id"]}, headers={"range": "bytes=0-1"})
    assert r.status_code == 409 and r.json()["detail"] == {"message": deliveries.CHANGED_BEFORE}
    r = await client.get(base, params={"path": "out/a.mp4"}, headers={"range": "bytes=3-9"})
    assert r.status_code == 206 and r.content == (MP4 + b"changed")[3:10]
    assert len(closed) >= 3


def test_parse_range():
    assert deliveries.parse_range(None, 10) is None
    assert deliveries.parse_range("items=0-1", 10) is None  # not bytes: the whole file
    assert deliveries.parse_range("bytes=0-0", 10) == (0, 0)
    assert deliveries.parse_range(" bytes = 2-4 ", 10) == (2, 4)
    for bad in ("bytes=", "bytes=1-2,3-4", "bytes=10-", "bytes=x-1", "bytes=-0"):
        with pytest.raises(deliveries.BadRange):
            deliveries.parse_range(bad, 10)


async def test_drive_link_only_for_its_owner(app, client, signed_in, second_owner, sandbox_with_studio, studio_ctx):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    d = (await _deliver(studio_ctx))["delivered"]
    studio_ctx.tainted_by.append("email")
    marked = (await _deliver(studio_ctx, title="Marked"))["delivered"]
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_deliveries set status = 'saved', drive_link = 'https://drive.example/x' "
                           "where id = %s", (d["id"],))
    r = await client.get(f"/api/v2/pond/agents/{aid}/deliveries")
    mine = {x["id"]: x for x in r.json()["deliveries"]}
    assert mine[d["id"]]["drive_link"] == "https://drive.example/x" and mine[d["id"]]["can_save"] is False
    assert mine[marked["id"]]["can_save"] is True and mine[marked["id"]]["marked"] is True
    assert r.json()["deliveries"][0]["id"] == marked["id"]  # newest first
    sign_in_as(client, second_owner)
    r = await client.get(f"/api/v2/pond/agents/{aid}/deliveries")
    theirs = {x["id"]: x for x in r.json()["deliveries"]}
    assert set(theirs) == {d["id"], marked["id"]}  # owners see every delivery
    assert theirs[d["id"]]["drive_link"] is None and theirs[marked["id"]]["can_save"] is False
    r = await client.get(f"/api/v2/pond/deliveries/{d['id']}/download")
    assert r.status_code == 200  # any owner may download
    async with app.state.pool.connection() as conn:
        got = await deliveries.get_owned(conn, uuid.UUID(d["id"]), second_owner["user_id"])
        assert got["drive_link"] is None
        assert (await deliveries.get_owned(conn, uuid.UUID(d["id"]), signed_in["user_id"]))["drive_link"]


# --- fix round 1: the workspace's own mark, the owner's brand note, a change during the download
# -------------------------

async def _marks(app, agent_id):
    async with app.state.pool.connection() as conn:
        return await sbx.workspace_marks(conn, agent_id)


@pytest.mark.parametrize("label", ["email", "agent:nova", "tracker"])
async def test_outside_text_written_in_an_earlier_thread_marks_later_deliveries(
        app, client, signed_in, sandbox_with_studio, studio_agent, label):
    aid = studio_agent["id"]
    await _ensure(aid)
    a = await studio_turn_ctx(app, signed_in, studio_agent)  # thread A read outside text, then wrote a file
    a.tainted_by.append(label)
    out = await agent_tools.call_tool(a, "write_file", {"path": "out/notes.md", "text": "copy"})
    assert "error" not in out, out
    assert await _marks(app, aid) == [label]
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    b = await studio_turn_ctx(app, signed_in, studio_agent)  # thread B is clean
    assert b.thread_id != a.thread_id
    d = (await _deliver(b))["delivered"]
    assert d["marked"] is True and deliveries.WORKSPACE_WAIT in d["waits"]
    assert deliveries.WORKSPACE_WAIT == "Files from this agent wait for your tap until you clear its files."
    n = await _one(app, "select body from notifications where dedupe_key = %s", f"file_ready:{d['id']}")
    assert n["body"] == f"{deliveries.WAIT_TAP}\n{deliveries.WORKSPACE_WAIT}"
    r = await client.post(f"/api/v2/pond/agents/{aid}/files/wipe", headers=H)  # the owner clears its files
    assert r.status_code == 200, r.text
    assert await _marks(app, aid) == []
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    c = await studio_turn_ctx(app, signed_in, studio_agent)
    d = (await _deliver(c))["delivered"]
    assert d["marked"] is False and "waits" not in d


async def test_run_and_edit_mark_the_workspace(app, signed_in, sandbox_with_studio, studio_agent):
    aid = studio_agent["id"]
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/n.md", b"old text")
    ctx = await studio_turn_ctx(app, signed_in, studio_agent)
    ctx.tainted_by.append("history:email")
    assert "error" not in await agent_tools.call_tool(ctx, "run_command", {"command": "echo hi"})
    assert await _marks(app, aid) == ["history:email"]
    ctx.tainted_by.append("session:wren")
    assert "error" not in await agent_tools.call_tool(ctx, "edit_file", {"path": "out/n.md", "old_text": "old",
                                                                         "new_text": "new"})
    assert await _marks(app, aid) == ["history:email", "session:wren"]  # a union


async def test_clean_history_never_marks_the_workspace(app, signed_in, sandbox_with_studio, studio_agent):
    aid = studio_agent["id"]
    await _ensure(aid)
    ctx = await studio_turn_ctx(app, signed_in, studio_agent)
    ctx.tainted_by += ["sandbox", "history:sandbox", "instructions:sandbox", "skill:sandbox"]
    assert "error" not in await agent_tools.call_tool(ctx, "write_file", {"path": "out/n.md", "text": "x"})
    assert "error" not in await agent_tools.call_tool(ctx, "run_command", {"command": "echo hi"})
    assert await _marks(app, aid) == []
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    assert (await _deliver(ctx))["delivered"]["marked"] is False


async def test_owners_brand_note_leaves_the_delivery_unmarked(app, signed_in, sandbox_with_studio, studio_ctx):
    """Review Focus 1: the owner's own note (no outside sources), read in a turn that only ran commands."""
    from uacc import brand
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    v = await _one(app, "select id from ventures where slug = 'northwind'")
    async with app.state.pool.connection() as conn:
        await brand.save_note(conn, v["id"], "Voice: plain and warm.", signed_in["user_id"], via="screen")
    studio_ctx.tainted_by.append("sandbox")
    note = await agent_tools.call_tool(studio_ctx, "read_brand_note", {"venture": "northwind"})
    assert note["note"] == "Voice: plain and warm." and note["written_by"] == "Owner"
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    d = (await _deliver(studio_ctx))["delivered"]
    assert d["marked"] is False and "waits" not in d


async def test_download_cut_when_the_file_changes_during_it(app, client, signed_in, sandbox_with_studio, studio_ctx,
                                                            monkeypatch):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    data = os.urandom(3 * deliveries.CHUNK + 7)
    p = _put(sandbox_with_studio, aid, "out/v.mp4", data)
    _put(sandbox_with_studio, aid, "out/v.mp4", MP4 + data)
    whole = MP4 + data
    d = (await _deliver(studio_ctx, path="out/v.mp4", kind="video"))["delivered"]
    real, calls = deliveries._read, []

    def racing(fd, n):
        calls.append(n)
        if len(calls) == 2:  # a command rewrites the file in place while Pond streams it
            with open(p, "r+b") as f:
                f.seek(3 * deliveries.CHUNK)
                f.write(b"X" * 7)
        return real(fd, n)
    monkeypatch.setattr(deliveries, "_read", racing)
    got = bytearray()
    with pytest.raises(Exception):
        async with client.stream("GET", f"/api/v2/pond/deliveries/{d['id']}/download") as r:
            assert r.status_code == 200 and "content-length" not in r.headers
            async for chunk in r.aiter_bytes():
                got.extend(chunk)
    assert len(got) < len(whole)  # the last chunk was held back: never the whole changed file
    a = await _one(app, """select outcome, detail from audit_log where action = 'sandbox.download'
                           and detail->>'delivery_id' = %s and outcome = 'failed'""", d["id"])
    assert a["detail"]["error"] == "changed_during" and "title" not in a["detail"]
    monkeypatch.setattr(deliveries, "_read", real)
    _put(sandbox_with_studio, aid, "out/v.mp4", whole)
    r = await client.get(f"/api/v2/pond/deliveries/{d['id']}/download")
    assert r.status_code == 200 and r.content == whole and "content-length" not in r.headers


async def test_stream_closes_the_fd_only_after_its_read(sandbox, monkeypatch):
    """Fix round 1: a stream cancelled mid-read closes its descriptor when the read ends, never while it runs."""
    import asyncio
    agent = str(uuid.uuid4())
    await _ensure(agent)
    _put(sandbox, agent, "out/a.pdf", PDF * 10)
    started, release, closed_while_reading = threading.Event(), threading.Event(), []
    real_read, real_close = deliveries._read, os.close
    reading = {"fd": None}

    def slow(fd, n):
        reading["fd"] = fd
        started.set()
        release.wait(10)
        try:
            return real_read(fd, n)
        finally:
            reading["fd"] = None
    monkeypatch.setattr(deliveries, "_read", slow)

    def watch_close(fd):
        if fd == reading["fd"]:
            closed_while_reading.append(fd)
        return real_close(fd)
    monkeypatch.setattr(deliveries.os, "close", watch_close)
    gen = deliveries.stream(agent, "out/a.pdf", None)
    task = asyncio.ensure_future(gen.__anext__())
    await asyncio.to_thread(started.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    for _ in range(100):
        if reading["fd"] is None:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert closed_while_reading == []


def test_passed_on_labels_drop_orchestrators_baseline_only():
    """Final review follow-up N1: what a card or a thread passes on to a Pond turn. The orchestrator's baseline labels
    (evidence, history, filing) are not outside text; another agent, the tracker, a session, Chat, a document and
    every outside origin are."""
    assert sbx.passed_on_labels("evidence, history, filing", "Studio") == []
    assert sbx.passed_on_labels(["History", " evidence "], "Studio") == []
    assert sbx.passed_on_labels("evidence, history:email, agent:nova, tracker, session, chat, document:agent:x",
                                "Studio") == ["history:email", "agent:nova", "tracker", "session", "chat",
                                              "document:agent:x"]
    assert sbx.passed_on_labels(["agent:studio", "sandbox", "history:sandbox", "history"], "Studio") == []
    assert sbx.passed_on_labels("", "Studio") == []
