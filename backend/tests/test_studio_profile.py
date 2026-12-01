"""Release 3.10 Task 6: the helper's studio profile, Pond's side of it and the Studio tool group.

The helper runs over real temporary folders with Docker a recorder (`env`, `env_with_studio`, `docker`), Pond's
client talks to the fake helper (`sandbox`, `sandbox_with_studio`), Claude is `fake_claude`. No test reaches Docker,
Claude or the network."""
import base64
import json
import os

import pytest

from pond_sandbox import helper
from tests.fake_sandbox import STUDIO_IMAGE
from uacc import agent_tools, pond_agents, pond_turns, sandbox as sbx
from uacc.pond_agents import AgentConflict

PREFIX = "mkdir -p /workspace/.tmp && "


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(helper, "REMOVE_PAUSE_S", 0)


@pytest.fixture(autouse=True)
def no_real_sandbox(tmp_path, monkeypatch):
    """No sandbox unless a test asks for the fake helper (its fixture points SOCKET at it afterwards)."""
    monkeypatch.setattr(sbx, "SOCKET", tmp_path / "no-helper.sock")
    sbx.forget_ready()
    yield
    sbx.forget_ready()


def _value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def _envs(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]


# --- the helper ------------------------------------------------------------------------------------------------------

def test_studio_argv_differs_only_in_limits(env, agent, env_with_studio):
    d = helper.docker_argv(env, agent, "n", "x")
    s = helper.docker_argv(env_with_studio, agent, "n", "x", "studio")
    assert _value(s, "--memory") == "3g" and _value(s, "--memory-swap") == "3g" and _value(s, "--cpus") == "2"
    assert _value(s, "--pids-limit") == "1024" and _value(s, "--shm-size") == "256m"
    assert _value(s, "--tmpfs") == "/tmp:rw,nosuid,nodev,size=512m"
    assert _value(s, "--network") == "none" and "--read-only" in s and "--privileged" not in s
    assert [a for a in s if a.startswith("type=bind")] == [a for a in d if a.startswith("type=bind")]
    assert _value(s, "--user") == "10001:10001" and _value(s, "--cap-drop") == "ALL"
    assert _envs(s) == ["PATH=/opt/studio/py/bin:/usr/local/bin:/usr/bin:/bin", "HOME=/workspace", "LANG=C.UTF-8",
                        "TMPDIR=/workspace/.tmp", "NODE_PATH=/opt/studio/node_modules",
                        "PYTHONPATH=/opt/studio/py/lib/python3.11/site-packages"]
    assert STUDIO_IMAGE in s and env_with_studio.image not in s
    assert s[-3:] == ["/bin/sh", "-c", PREFIX + "x"]
    # exactly those differences: take them out of both and the rest is the same, in the same order
    changed = {"--memory", "--memory-swap", "--cpus", "--pids-limit", "--tmpfs", "--shm-size", "--env"}

    def rest(argv):
        out, skip = [], False
        for a in argv:
            if skip:
                skip = False
            elif a in changed:
                skip = True
            else:
                out.append(a)
        return out
    assert rest(d)[:-4] == rest(s)[:-4]
    assert rest(d)[-4:] == [env.image, "/bin/sh", "-c", "x"]
    assert rest(s)[-4:] == [STUDIO_IMAGE, "/bin/sh", "-c", PREFIX + "x"]
    # the default profile is 3.9's argv, unchanged
    assert helper.docker_argv(env_with_studio, agent, "n", "x", "default") == d


def test_exec_with_studio_profile_runs_the_studio_argv(env_with_studio, agent, docker):
    resp = helper.handle({"op": "exec", "agent": agent, "command": "echo hi", "timeout": 30, "profile": "studio"},
                         env_with_studio)
    assert resp["ok"] is True
    [argv] = docker.runs
    name = _value(argv, "--name")
    assert argv == helper.docker_argv(env_with_studio, agent, name, "echo hi", "studio")
    resp = helper.handle({"op": "exec", "agent": agent, "command": "echo hi", "timeout": 30}, env_with_studio)
    assert resp["ok"] is True and docker.runs[-1][-4] == env_with_studio.image  # no profile: the default


@pytest.mark.parametrize("profile", ["video", "", "STUDIO", 1, None, ["studio"], True])
def test_unknown_profile_bad_request(env_with_studio, agent, docker, profile):
    resp = helper.handle({"op": "exec", "agent": agent, "command": "echo", "timeout": 5, "profile": profile},
                         env_with_studio)
    assert resp == helper.refusal("bad_request")
    assert docker.runs == []


def test_studio_without_image_refused(env, agent, docker):
    resp = helper.handle({"op": "exec", "agent": agent, "command": "echo", "timeout": 5, "profile": "studio"}, env)
    assert resp == {"ok": False, "error": "bad_request", "words": "The Studio is not set up yet."}
    assert docker.runs == []
    with pytest.raises(helper.Refused):
        helper.docker_argv(env, agent, "n", "x", "studio")


def test_profile_only_on_exec(env_with_studio, agent):
    for req in ({"op": "read", "agent": agent, "path": "a", "profile": "studio"},
                {"op": "ensure", "agent": agent, "profile": "default"}):
        assert helper.handle(req, env_with_studio) == helper.refusal("bad_request")


def test_usage_reports_studio(env, env_with_studio):
    assert helper.handle({"op": "usage"}, env)["studio"] is False
    assert helper.handle({"op": "usage"}, env_with_studio)["studio"] is True


def test_load_env_reads_optional_studio_image(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(helper, "CONFIG", cfg)
    cfg.write_text(json.dumps({"image": "sha256:" + "1" * 64, "uacc_uid": 993}))
    assert helper.load_env().studio_image is None
    cfg.write_text(json.dumps({"image": "sha256:" + "1" * 64, "uacc_uid": 993, "studio_image": "sha256:" + "2" * 64}))
    assert helper.load_env().studio_image == "sha256:" + "2" * 64
    for bad in ("pond-studio:3.10.0", "sha256:" + "A" * 64, None, 5):
        cfg.write_text(json.dumps({"image": "sha256:" + "1" * 64, "uacc_uid": 993, "studio_image": bad}))
        with pytest.raises(ValueError):
            helper.load_env()


# --- a full brand sync fits (20 ventures, each a 2 MB logo) ---------------------------------------------------------

def _brand_sync(agent: str, ventures: int = 20, logo_bytes: int = helper.SKILL_BINARY_BYTES) -> dict:
    files = [{"path": "SKILL.md", "text": "# Venture brand\n"}]
    for n in range(ventures):
        files.append({"path": f"venture-{n}/brand.md", "text": f"# Venture {n}\nColours: #112233\n"})
        files.append({"path": f"venture-{n}/logo.png",
                      "data_b64": base64.b64encode(os.urandom(logo_bytes)).decode("ascii")})
    return {"op": "sync_skills", "agent": agent, "skills": [{"name": helper.BINARY_SKILL, "files": files}]}


def test_full_brand_sync_fits_the_request_limit(env, agent):
    """Task 4's concern: 20 logos of 2 MB are 53 MB in base64, over the 40 MB every other request may be. A
    sync_skills line may be up to LINE_BYTES_MAX (64 MiB); every other op stays at REQUEST_BYTES."""
    import socket
    import threading
    env.uacc_uid = os.getuid()
    line = json.dumps(_brand_sync(agent)).encode()
    assert helper.REQUEST_BYTES < len(line) < helper.LINE_BYTES_MAX
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    t = threading.Thread(target=lambda: theirs.sendall(line + b"\n"), daemon=True)
    t.start()
    try:
        helper.serve_connection(ours, env)
    finally:
        ours.close()
    t.join(30)
    data = b""
    while not data.endswith(b"\n"):
        chunk = theirs.recv(65536)
        if not chunk:
            break
        data += chunk
    theirs.close()
    assert json.loads(data) == {"ok": True, "skills": 1, "files": 41}
    logos = sorted((env.root / "skills" / agent / helper.BINARY_SKILL).glob("venture-*/logo.png"))
    assert len(logos) == 20 and all(p.stat().st_size == helper.SKILL_BINARY_BYTES for p in logos)


def test_only_sync_skills_may_be_long(env, agent):
    pad = "x" * (helper.REQUEST_BYTES + 10)
    long_write = json.dumps({"op": "write", "agent": agent, "path": "a", "data_b64": pad}).encode()
    assert helper.parse_request(long_write) is None
    assert helper.parse_request(json.dumps(_brand_sync(agent, ventures=1)).encode()) is not None
    assert helper.parse_request(b"x" * (helper.LINE_BYTES_MAX + 1)) is None


def test_logos_capped_per_sync(env, agent):
    req = _brand_sync(agent, ventures=21, logo_bytes=1000)  # 21 logos: one more than the 20 ventures a sync has
    resp = helper.handle(req, env)
    assert resp == {"ok": False, "error": "too_big", "words": helper.LOGOS_TOO_MANY}


# --- Pond's side ------------------------------------------------------------------------------------------------------

async def test_status_reports_studio(sandbox):
    st = await sbx.status()
    assert st["ready"] is True and st["studio"] is False
    sandbox["env"].studio_image = STUDIO_IMAGE
    assert (await sbx.status())["studio"] is True


async def test_status_without_helper_has_no_studio():
    st = await sbx.status()
    assert st["ready"] is False and st["studio"] is False
    assert sbx.STUDIO_NOT_SET_UP == "Studio not set up yet"


async def test_exec_command_sends_the_profile(sandbox_with_studio):
    docker = sandbox_with_studio["docker"]
    agent = "0b0b0b0b-0000-4000-8000-000000000001"
    await sbx.ensure(agent)
    await sbx.exec_command(agent, "echo hi", 10)
    await sbx.exec_command(agent, "echo hi", 10, profile="studio")
    assert docker.runs[0][-4] == "sha256:" + "0" * 64 and docker.runs[0][-1] == "echo hi"
    assert docker.runs[1][-4] == STUDIO_IMAGE and docker.runs[1][-1] == PREFIX + "echo hi"


async def _studio_agent(app, user_id, name: str = "Studio-one", tools=("studio",)) -> dict:
    fields = pond_agents.check_fields({"name": name, "description": "Makes decks", "instructions": "Make decks.",
                                       "tools": list(tools)}, taken_names=set())
    async with app.state.pool.connection() as conn:
        a = await pond_agents.create(conn, user_id, fields, via="screen")
    await pond_agents.refresh(app.state.pool)
    return a


async def _turn(app, person, agent, prompt="Make a deck"):
    return await pond_turns.run_turn(app.state, agent["id"], user_id=person["user_id"],
                                     device_id=person["device_id"], prompt=prompt, via="pond")


async def test_only_studio_agents_send_the_profile(app, signed_in, chaser, sandbox_with_studio, fake_claude):
    docker = sandbox_with_studio["docker"]
    fake_claude.calls = [("run_command", {"command": "echo hi"})]
    out = await _turn(app, signed_in, chaser)  # Chaser has no Studio: the slim image
    assert out["error"] is None
    assert docker.runs[-1][-4] == "sha256:" + "0" * 64 and docker.runs[-1][-1] == "echo hi"
    assert fake_claude.runs[-1]["ctx"].pond.studio is False
    studio = await _studio_agent(app, signed_in["user_id"])
    out = await _turn(app, signed_in, studio)
    assert out["error"] is None
    assert fake_claude.runs[-1]["ctx"].pond.studio is True
    assert "deliver_file" in fake_claude.runs[-1]["tool_names"]
    assert docker.runs[-1][-4] == STUDIO_IMAGE and docker.runs[-1][-1] == PREFIX + "echo hi"
    assert _value(docker.runs[-1], "--memory") == "3g"


async def test_studio_dropped_when_not_set_up(app, signed_in, chaser, sandbox, fake_claude):
    studio = await _studio_agent(app, signed_in["user_id"])
    fake_claude.calls = [("run_command", {"command": "echo hi"})]
    out = await _turn(app, signed_in, studio)
    assert out["error"] is None
    run = fake_claude.runs[-1]
    assert "deliver_file" not in run["tool_names"] and "run_command" in run["tool_names"]
    assert run["ctx"].pond.studio is False
    assert sandbox["docker"].runs[-1][-4] == "sha256:" + "0" * 64  # its commands run in the slim image
    async with app.state.pool.connection() as conn:
        a = await pond_agents.current(conn, studio["id"])
        assert "deliver_file" not in await pond_turns.effective_tools(conn, a, signed_in["user_id"], via="pond",
                                                                      settings=None)


async def test_studio_dropped_without_sandbox(app, signed_in, chaser, fake_claude):
    studio = await _studio_agent(app, signed_in["user_id"])
    async with app.state.pool.connection() as conn:
        a = await pond_agents.current(conn, studio["id"])
        tools = await pond_turns.effective_tools(conn, a, signed_in["user_id"], via="pond", settings=None)
    assert not tools & (agent_tools.SANDBOX_TOOLS | agent_tools.STUDIO_TOOLS)


async def test_studio_group_implies_sandbox_and_cap_three(app, signed_in, chaser):
    uid = signed_in["user_id"]
    fields = pond_agents.check_fields({"name": "Maker", "description": "d", "instructions": "i",
                                       "tools": ["studio"]}, taken_names=set())
    assert fields["tools"] == ["sandbox", "studio"]
    assert pond_agents.GROUP_LABELS["studio"] == "Studio" and pond_agents.STUDIO_MAX == 3
    assert agent_tools.POND_GROUP_TOOLS["studio"] == ("deliver_file",)
    assert not hasattr(pond_agents, "GROUP_HINTS")  # The hint lives on the screen
    made = [await _studio_agent(app, uid, f"Studio-{n}") for n in range(3)]
    full = "Three agents have the Studio already. Turn it off on one first."
    async with app.state.pool.connection() as conn:
        with pytest.raises(AgentConflict) as e:  # create
            await pond_agents.create(conn, uid, {**fields, "name": "Studio-4"}, via="screen")
        assert e.value.words == full
        plain = await pond_agents.create(conn, uid, pond_agents.check_fields(
            {"name": "Plain", "description": "d", "instructions": "i"}, taken_names=set()), via="screen")
        with pytest.raises(AgentConflict) as e:  # save
            await pond_agents.save_version(conn, plain["id"], uid, {**fields, "name": "Plain"}, base_version=1,
                                           via="screen")
        assert e.value.words == full
        # an agent that has the Studio already saves other changes freely
        kept = await pond_agents.save_version(conn, made[0]["id"], uid, {**fields, "name": "Studio-0",
                                                                         "description": "Makes slides"},
                                              base_version=1, via="screen")
        assert kept["version"] == 2
        # restore: Studio-1 turns it off (v2), a fourth takes the slot, restoring v1 of Studio-1 is refused
        off = {**fields, "name": "Studio-1", "tools": ["sandbox"]}
        await pond_agents.save_version(conn, made[1]["id"], uid, off, base_version=1, via="screen")
        await pond_agents.save_version(conn, plain["id"], uid, {**fields, "name": "Plain"}, base_version=1,
                                       via="screen")
        with pytest.raises(AgentConflict) as e:
            await pond_agents.restore(conn, made[1]["id"], uid, 1)
        assert e.value.words == full
        # un-archive: archive Studio-2, give its slot to Studio-1, bringing Studio-2 back is refused
        await pond_agents.set_status(conn, made[2]["id"], uid, "archived")
        assert (await pond_agents.restore(conn, made[1]["id"], uid, 1))["tools"] == ["sandbox", "studio"]
        with pytest.raises(AgentConflict) as e:
            await pond_agents.set_status(conn, made[2]["id"], uid, "active")
        assert e.value.words == full


async def test_save_turning_studio_on_and_set_status_never_deadlock(app, signed_in, chaser):
    """Final review I3: save_version took the agent's row lock and then (via _studio_room) the writers' lock, while
    set_status takes the writers' lock and then the row lock. A save turning the Studio on while someone pauses the
    same agent deadlocked. Now every writer takes the writers' lock first: the save waits, the pause goes through,
    then the save."""
    import asyncio

    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        plain = await pond_agents.create(conn, uid, pond_agents.check_fields(
            {"name": "Plain", "description": "d", "instructions": "i"}, taken_names=set()), via="screen")
    fields = pond_agents.check_fields({"name": "Plain", "description": "d", "instructions": "i",
                                       "tools": ["studio"]}, taken_names=set())
    async with app.state.pool.connection() as b, app.state.pool.connection() as a:
        a_pid = a.info.backend_pid
        async with b.transaction():
            await pond_agents._limit_lock(b)  # set_status's first step, held while the save starts
            save = asyncio.create_task(pond_agents.save_version(a, plain["id"], uid, fields, base_version=1,
                                                                via="screen"))
            for _ in range(250):
                row = await (await b.execute("select wait_event_type from pg_stat_activity where pid = %s",
                                             (a_pid,))).fetchone()
                if row and row["wait_event_type"] == "Lock":
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("the save never waited for a lock")
            paused = await pond_agents.set_status(b, plain["id"], uid, "paused")  # the rest of set_status
            assert paused["status"] == "paused"
        saved = await asyncio.wait_for(save, 10)
    assert saved["tools"] == ["sandbox", "studio"] and saved["status"] == "paused"
