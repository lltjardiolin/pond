"""Release 3.9 Task 4: the pond-sandbox helper (backend/pond_sandbox/helper.py).

The helper is the only thing that talks to Docker. These tests run its logic against real temporary folders, real
symlinks and FIFOs, with Docker and mount replaced by recorders (`env.docker`, `env.system`), so no test reaches
Docker or needs root. The real escape tests run on the server at deploy (Task 11).
"""
import base64
import fcntl
import json
import os
import uuid
from pathlib import Path

import pytest

from pond_sandbox import helper
from tests.fake_sandbox import FakeDocker, make_env


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(helper, "REMOVE_PAUSE_S", 0)


@pytest.fixture
def docker():
    return FakeDocker()


@pytest.fixture
def env(tmp_path, docker):
    return make_env(tmp_path / "srv", docker)


@pytest.fixture
def agent(env):
    a = str(uuid.uuid4())
    assert helper.handle({"op": "ensure", "agent": a}, env)["ok"] is True
    return a


def work(env, agent) -> Path:
    return env.root / "work" / agent


def refused(resp: dict, code: str) -> None:
    assert resp["ok"] is False, resp
    assert resp["error"] == code, resp
    assert resp["words"] == helper.words(code)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def call(env, **req):
    return helper.handle(req, env)


# --- paths never leave the workspace ----------------------------------------------------------------------------------

@pytest.mark.parametrize("rel", ["../x", "a/../../x", "/workspace/../etc/passwd", "/etc/passwd", "a\x00b", "x" * 1025])
def test_resolve_refuses_outside(env, agent, rel):
    with pytest.raises(helper.Refused) as e:
        helper.resolve(env, agent, rel)
    assert e.value.code == "outside"
    for op in ("read", "delete_path", "list"):
        refused(call(env, op=op, agent=agent, path=rel), "outside")
    refused(call(env, op="write", agent=agent, path=rel, data_b64=b64(b"x")), "outside")


def test_resolve_accepts_workspace_paths(env, agent):
    (work(env, agent) / "a").mkdir()
    for rel, name in [("a/f.txt", "f.txt"), ("/workspace/a/f.txt", "f.txt"), ("./a//f.txt", "f.txt"),
                      ("/workspace", "."), ("", ".")]:
        fd, got = helper.resolve(env, agent, rel)
        os.close(fd)
        assert got == name


def test_resolve_refuses_links_on_the_way_and_at_the_end(env, agent):
    w = work(env, agent)
    (w / "up").symlink_to("..")
    with pytest.raises(helper.Refused) as e:
        helper.resolve(env, agent, "up/x")
    assert e.value.code == "link"
    refused(call(env, op="write", agent=agent, path="up/x", data_b64=b64(b"x")), "link")
    assert not (w.parent / "x").exists()
    (w / "f").symlink_to("/etc/passwd")
    refused(call(env, op="read", agent=agent, path="f"), "link")
    refused(call(env, op="write", agent=agent, path="f", data_b64=b64(b"x")), "link")
    assert (w / "f").is_symlink()  # the link is not replaced, and /etc/passwd is never opened
    (w / "d").symlink_to("/etc")
    refused(call(env, op="list", agent=agent, path="d"), "link")
    refused(call(env, op="read", agent=agent, path="d/passwd"), "link")


def test_link_swapped_in_after_check_is_not_followed(env, agent, monkeypatch, tmp_path):
    w = work(env, agent)
    (w / "d").mkdir()
    (w / "d" / "f").write_text("inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("SECRET")
    real_open = os.open

    def swap_then_open(path, flags, mode=0o777, *, dir_fd=None):
        if path == "d" and dir_fd is not None and not (w / "d").is_symlink():  # a racing command swaps the folder
            os.rename(w / "d", w / "d-old")
            os.symlink(outside, w / "d")
        return real_open(path, flags, mode, dir_fd=dir_fd)
    monkeypatch.setattr(helper.os, "open", swap_then_open)
    refused(call(env, op="read", agent=agent, path="d/f"), "link")
    refused(call(env, op="write", agent=agent, path="d/f", data_b64=b64(b"x")), "link")
    assert (outside / "f").read_text() == "SECRET"

    # the last part swapped for a link between the check and the open: O_NOFOLLOW refuses it
    monkeypatch.setattr(helper.os, "open", real_open)
    (w / "g").write_text("inside")

    def swap_last(path, flags, mode=0o777, *, dir_fd=None):
        if path == "g" and dir_fd is not None and not (w / "g").is_symlink():
            os.unlink(w / "g")
            os.symlink(outside / "f", w / "g")
        return real_open(path, flags, mode, dir_fd=dir_fd)
    monkeypatch.setattr(helper.os, "lstat", lambda *a, **k: os.stat_result((0o100644,) + (0,) * 9))
    monkeypatch.setattr(helper.os, "open", swap_last)
    refused(call(env, op="read", agent=agent, path="g"), "link")


def test_folder_resolved_once_is_used_even_if_swapped_later(env, agent, monkeypatch, tmp_path):
    """Once a folder is opened, its descriptor is used: swapping the folder afterwards changes nothing."""
    w = work(env, agent)
    (w / "d").mkdir()
    (w / "d" / "f").write_text("inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("SECRET")
    real_open = os.open

    def swap_after(path, flags, mode=0o777, *, dir_fd=None):
        if path == "f" and dir_fd is not None and not (w / "d").is_symlink():
            os.rename(w / "d", w / "d-old")
            os.symlink(outside, w / "d")
        return real_open(path, flags, mode, dir_fd=dir_fd)
    monkeypatch.setattr(helper.os, "open", swap_after)
    resp = call(env, op="read", agent=agent, path="d/f")
    assert resp["ok"] is True
    assert base64.b64decode(resp["data_b64"]) == b"inside"


def test_read_refuses_fifo_and_big(env, agent):
    w = work(env, agent)
    os.mkfifo(w / "pipe")
    refused(call(env, op="read", agent=agent, path="pipe"), "not_file")  # at once: never blocks on the FIFO
    (w / "sub").mkdir()
    refused(call(env, op="read", agent=agent, path="sub"), "not_file")
    refused(call(env, op="read", agent=agent, path="/workspace"), "not_file")
    with open(w / "big", "wb") as f:
        f.truncate(26 * 2**20)
    refused(call(env, op="read", agent=agent, path="big"), "too_big")
    refused(call(env, op="read", agent=agent, path="missing"), "not_found")
    refused(call(env, op="read", agent=agent, path="missing/f"), "not_found")
    (w / "plain").write_text("x")
    refused(call(env, op="read", agent=agent, path="plain/f"), "not_found")


def test_read_write_list_delete_round_trip(env, agent):
    data = bytes(range(256)) * 10
    resp = call(env, op="write", agent=agent, path="notes/day/one.bin", data_b64=b64(data))
    assert resp == {"ok": True, "size": len(data)}
    resp = call(env, op="read", agent=agent, path="/workspace/notes/day/one.bin")
    assert resp["ok"] and base64.b64decode(resp["data_b64"]) == data and resp["size"] == len(data)
    assert call(env, op="write", agent=agent, path="notes/day/one.bin", data_b64=b64(b"new"))["size"] == 3
    assert (work(env, agent) / "notes/day/one.bin").read_bytes() == b"new"
    (work(env, agent) / "notes" / "ln").symlink_to("/etc")
    os.mkfifo(work(env, agent) / "notes" / "p")
    resp = call(env, op="list", agent=agent, path="notes")
    assert resp["ok"] and resp["cut"] is False
    by_name = {e["name"]: e for e in resp["entries"]}
    assert {n: e["type"] for n, e in by_name.items()} == {"day": "dir", "ln": "link", "p": "other"}
    assert set(by_name["day"]) == {"name", "type", "size", "modified"}
    listed = call(env, op="list", agent=agent, path="notes/day")["entries"]
    assert [(e["name"], e["type"], e["size"]) for e in listed] == [("one.bin", "file", 3)]
    assert [e["name"] for e in call(env, op="list", agent=agent, path="")["entries"]] == ["notes"]
    assert call(env, op="list", agent=agent, path="notes/day/one.bin") == {
        "ok": False, "error": "not_found", "words": "That is not a folder."}
    assert call(env, op="delete_path", agent=agent, path="notes/ln") == {"ok": True}
    assert Path("/etc").is_dir()  # deleting a link removes the link only
    assert call(env, op="delete_path", agent=agent, path="notes") == {"ok": True}
    assert list(work(env, agent).iterdir()) == []
    refused(call(env, op="delete_path", agent=agent, path="notes"), "not_found")
    assert call(env, op="delete_path", agent=agent, path="/workspace")["error"] == "bad_request"
    assert work(env, agent).is_dir()


def test_delete_folder_does_not_follow_links_inside(env, agent, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    w = work(env, agent)
    (w / "d").mkdir()
    (w / "d" / "ln").symlink_to(outside)
    assert call(env, op="delete_path", agent=agent, path="d") == {"ok": True}
    assert (outside / "keep").read_text() == "keep"


def test_list_is_cut_at_the_limit(env, agent, monkeypatch):
    monkeypatch.setattr(helper, "LIST_MAX", 3)
    for i in range(5):
        (work(env, agent) / f"f{i}").write_text("x")
    resp = call(env, op="list", agent=agent, path="")
    assert resp["cut"] is True and [e["name"] for e in resp["entries"]] == ["f0", "f1", "f2"]


def test_write_refuses_big_and_bad_base64(env, agent):
    refused(call(env, op="write", agent=agent, path="f", data_b64=b64(b"x" * (25 * 2**20 + 1))), "too_big")
    refused(call(env, op="write", agent=agent, path="f", data_b64="not base64!"), "bad_request")
    refused(call(env, op="write", agent=agent, path="/workspace", data_b64=b64(b"x")), "not_file")
    (work(env, agent) / "dir").mkdir()
    refused(call(env, op="write", agent=agent, path="dir", data_b64=b64(b"x")), "not_file")
    assert sorted(p.name for p in work(env, agent).iterdir()) == ["dir"]  # no temp file left behind


# --- Docker is run one fixed way -------------------------------------------------------------------------------------

def test_docker_argv_is_fixed(env, agent):
    argv = helper.docker_argv(env, agent, "pond-sbx-x", "echo hi")
    assert argv[argv.index("--network") + 1] == "none" and "--read-only" in argv and "--privileged" not in argv
    assert argv[argv.index("--user") + 1] == "10001:10001" and argv[-3:] == ["/bin/sh", "-c", "echo hi"]
    assert [a for a in argv if a.startswith("type=bind")] == [
        f"type=bind,source={env.root}/work/{agent},target=/workspace",
        f"type=bind,source={env.root}/skills/{agent},target=/skills,readonly"]
    assert argv == [
        "docker", "run", "--rm", "--name", "pond-sbx-x", "--pull", "never", "--network", "none", "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
        "--mount", f"type=bind,source={env.root}/work/{agent},target=/workspace",
        "--mount", f"type=bind,source={env.root}/skills/{agent},target=/skills,readonly",
        "--workdir", "/workspace", "--user", "10001:10001", "--cap-drop", "ALL", "--security-opt",
        "no-new-privileges", "--pids-limit", "256", "--memory", "1g", "--memory-swap", "1g", "--cpus", "1",
        "--ulimit", "nofile=1024:1024", "--init", "--log-driver", "none", "--hostname", "pond-sandbox",
        "--env", "PATH=/usr/local/bin:/usr/bin:/bin", "--env", "HOME=/workspace", "--env", "LANG=C.UTF-8",
        env.image, "/bin/sh", "-c", "echo hi"]


def test_exec_runs_the_fixed_argv(env, agent, docker):
    resp = call(env, op="exec", agent=agent, command="echo hi", timeout=30)
    assert resp["ok"] is True
    assert (resp["exit_code"], resp["output"], resp["truncated"], resp["timed_out"]) == (0, "ok\n", False, False)
    assert isinstance(resp["seconds"], float)
    [argv] = docker.runs
    assert docker.calls[0][:3] == ["docker", "ps", "-a"]  # stale containers are looked for first
    name = argv[argv.index("--name") + 1]
    assert name.startswith(f"pond-sbx-{agent[:8]}-") and len(name) == len(f"pond-sbx-{agent[:8]}-") + 8
    assert argv == helper.docker_argv(env, agent, name, "echo hi")
    assert docker.timeouts[docker.calls.index(argv)] == 30


def test_request_cannot_pass_mount_image_user_or_network(env, agent, docker):
    base = {"op": "exec", "agent": agent, "command": "id", "timeout": 10}
    for key in ("image", "mount", "user", "network", "privileged", "env"):
        refused(helper.handle({**base, key: "x"}, env), "bad_request")
    for op in ("run", "shell", "../exec", "", None, 3, ["exec"], {"x": 1}):
        refused(helper.handle({"op": op, "agent": agent}, env), "bad_request")
    refused(helper.handle({"agent": agent}, env), "bad_request")
    refused(helper.handle({"op": "read", "agent": agent}, env), "bad_request")  # path is required
    refused(helper.handle({**base, "timeout": 121}, env), "bad_request")
    refused(helper.handle({**base, "timeout": 0}, env), "bad_request")
    refused(helper.handle({**base, "timeout": True}, env), "bad_request")
    refused(helper.handle({**base, "command": ""}, env), "bad_request")
    refused(helper.handle({**base, "command": "x" * 8001}, env), "bad_request")
    refused(helper.handle({**base, "command": "a\x00b"}, env), "bad_request")
    refused(helper.handle({**base, "command": ["id"]}, env), "bad_request")
    refused(helper.handle(["exec"], env), "bad_request")
    assert docker.calls == []


def test_agent_must_be_known_uuid(env):
    for raw in ("../../etc", "ABC", "", None, 7, str(uuid.uuid4()), "{" + str(uuid.uuid4()) + "}",
                str(uuid.uuid4()).replace("-", "")):
        for op in ("exec", "read", "list", "wipe", "usage"):
            req = {"op": op, "agent": raw}
            if op == "exec":
                req |= {"command": "id", "timeout": 5}
            if op in ("read", "list"):
                req["path"] = "x"
            refused(helper.handle(req, env), "agent")
    for raw in ("../../etc", "ABC", None):
        refused(helper.handle({"op": "ensure", "agent": raw}, env), "agent")
    assert list((env.root / "work").iterdir()) == []
    with pytest.raises(helper.Refused):
        helper.check_agent("../x")
    a = str(uuid.uuid4())
    assert helper.check_agent(a.upper()) == a


def test_ensure_is_idempotent_and_creates_folders(env):
    a = str(uuid.uuid4())
    assert helper.handle({"op": "ensure", "agent": a}, env) == {"ok": True, "created": True}
    assert helper.handle({"op": "ensure", "agent": a}, env) == {"ok": True, "created": False}
    assert (env.root / "work" / a).is_dir() and (env.root / "skills" / a).is_dir()
    assert env.system.calls == []  # mount=False: no image, no mkfs, no mount


def test_ensure_with_mount_makes_a_sparse_image_and_remounts_after_reboot(tmp_path, docker, monkeypatch):
    env = make_env(tmp_path / "srv", docker, mount=True)
    mounted = env.system.mounted
    monkeypatch.setattr(helper, "is_mounted", lambda p: str(p) in mounted)
    a = str(uuid.uuid4())
    assert helper.handle({"op": "ensure", "agent": a}, env) == {"ok": True, "created": True}
    img, wdir = env.root / "images" / f"{a}.img", env.root / "work" / a
    assert img.stat().st_size == helper.WORKSPACE_BYTES and img.stat().st_blocks * 512 < 2**20  # sparse
    assert env.system.calls == [
        ["mkfs.ext4", "-q", "-F", "-m", "0", "-E", "root_owner=10001:10001", str(img)],
        ["mount", "-o", "loop,nosuid,nodev,discard", str(img), str(wdir)]]
    mounted.clear()  # a reboot
    env.system.calls.clear()
    assert helper.handle({"op": "list", "agent": a, "path": ""}, env)["ok"] is True
    assert env.system.calls == [["mount", "-o", "loop,nosuid,nodev,discard", str(img), str(wdir)]]
    assert helper.handle({"op": "wipe", "agent": a}, env) == {"ok": True}
    assert env.system.calls[-1] == ["umount", str(wdir)]
    assert not img.exists() and not wdir.exists()


def test_never_works_on_an_unmounted_workspace(tmp_path, docker, monkeypatch):
    """With mount on, a mount that did not take refuses the op: nothing lands on the server's own disk."""
    env = make_env(tmp_path / "srv", docker, mount=True)
    env.system = lambda argv: None
    monkeypatch.setattr(helper, "is_mounted", lambda p: False)
    a = str(uuid.uuid4())
    refused(helper.handle({"op": "ensure", "agent": a}, env), "docker")
    (env.root / "work" / a).mkdir(exist_ok=True)
    (env.root / "skills" / a).mkdir(exist_ok=True)
    refused(helper.handle({"op": "write", "agent": a, "path": "f", "data_b64": b64(b"x")}, env), "docker")
    refused(helper.handle({"op": "exec", "agent": a, "command": "id", "timeout": 5}, env), "docker")
    assert not (env.root / "work" / a / "f").exists() and docker.calls == []


def test_mkfs_failure_leaves_no_image(tmp_path, docker, monkeypatch):
    env = make_env(tmp_path / "srv", docker, mount=True)

    def system(argv):
        raise OSError("mkfs failed")
    env.system = system
    a = str(uuid.uuid4())
    refused(helper.handle({"op": "ensure", "agent": a}, env), "docker")
    assert list((env.root / "images").iterdir()) == []


# --- caps ------------------------------------------------------------------------------------------------------------

def test_caps_and_disk_floor(env, agent, docker):
    env.free_bytes = lambda: int(1.9 * 2**30)
    for req in ({"op": "exec", "agent": agent, "command": "id", "timeout": 5},
                {"op": "write", "agent": agent, "path": "f", "data_b64": b64(b"x")},
                {"op": "ensure", "agent": str(uuid.uuid4())}):
        resp = helper.handle(req, env)
        refused(resp, "disk_low")
        assert resp["words"] == ("The server is low on disk space, so sandboxes take no new work. "
                                 "Ask the server's admin to clear space.")
    assert helper.handle({"op": "ensure", "agent": agent}, env)["ok"] is True  # a known one still opens
    assert helper.handle({"op": "list", "agent": agent, "path": ""}, env)["ok"] is True
    env.free_bytes = lambda: 100 * 2**30
    with open(work(env, agent) / "big", "wb") as f:
        f.truncate(501 * 2**20)
    resp = helper.handle({"op": "exec", "agent": agent, "command": "id", "timeout": 5}, env)
    refused(resp, "workspace_full")
    assert resp["words"] == "This agent's files are full (500 MB). Delete some first."
    refused(helper.handle({"op": "write", "agent": agent, "path": "f", "data_b64": b64(b"x")}, env),
            "workspace_full")
    assert docker.calls == []
    assert helper.handle({"op": "delete_path", "agent": agent, "path": "big"}, env)["ok"] is True
    with open(work(env, agent) / "almost", "wb") as f:
        f.truncate(500 * 2**20 - 10)
    refused(helper.handle({"op": "write", "agent": agent, "path": "f", "data_b64": b64(b"x" * 11)}, env),
            "workspace_full")  # the write itself would pass the cap
    assert helper.handle({"op": "write", "agent": agent, "path": "f", "data_b64": b64(b"x" * 10)}, env)["ok"]


def test_total_cap_counts_every_workspace_and_skills(env, agent):
    other = str(uuid.uuid4())
    assert helper.handle({"op": "ensure", "agent": other}, env)["ok"]
    with open(env.root / "skills" / other / "big", "wb") as f:
        f.truncate(3 * 2**30)
    resp = helper.handle({"op": "exec", "agent": agent, "command": "id", "timeout": 5}, env)
    refused(resp, "total_full")
    assert resp["words"] == "All sandboxes together are full (3 GB). Delete files or wipe an agent."
    refused(helper.handle({"op": "ensure", "agent": str(uuid.uuid4())}, env), "total_full")
    env.free_bytes = lambda: 0
    refused(helper.handle({"op": "exec", "agent": agent, "command": "id", "timeout": 5}, env), "disk_low")  # first


def test_usage_reports_totals_and_each_agent(env, agent):
    other = str(uuid.uuid4())
    helper.handle({"op": "ensure", "agent": other}, env)
    (work(env, agent) / "a").write_bytes(b"x" * 1000)
    (env.root / "skills" / other / "s").write_bytes(b"y" * 300)
    resp = helper.handle({"op": "usage"}, env)
    assert resp["ok"] is True
    assert resp["total_bytes"] == 1300 and resp["free_bytes"] == 100 * 2**30
    assert resp["agents"] == {agent: 1000, other: 0}
    assert "workspace_bytes" not in resp
    assert resp["caps"] == {"workspace_bytes": 500 * 2**20, "total_bytes": 3 * 2**30, "free_min_bytes": 2 * 2**30,
                            "exec_timeout_max": 120, "output_bytes": 64 * 1024, "file_bytes": 25 * 2**20}
    one = helper.handle({"op": "usage", "agent": agent}, env)
    assert one["workspace_bytes"] == 1000 and one["agents"] == resp["agents"]


def test_exec_timeout_and_output_cap(env, agent, docker):
    docker.script["sleep 999"] = (137, b"x" * 100_000, True)
    resp = call(env, op="exec", agent=agent, command="sleep 999", timeout=120)
    assert resp["ok"] is True and resp["timed_out"] is True and resp["truncated"] is True
    assert len(resp["output"].encode()) == 64 * 1024
    name = docker.runs[0][docker.runs[0].index("--name") + 1]
    after = docker.calls[docker.calls.index(docker.runs[0]) + 1:]
    inspect = ["docker", "inspect", "--type", "container", "--format", "{{.Id}}", name]
    assert after == [["docker", "rm", "-f", name], inspect, ["docker", "rm", "-f", name], inspect]
    assert docker.containers == set()
    docker.script["big"] = (0, b"y" * (64 * 1024), False)
    resp = call(env, op="exec", agent=agent, command="big", timeout=5)
    assert resp["truncated"] is False and len(resp["output"]) == 64 * 1024 and len(docker.runs) == 2


def test_docker_that_cannot_start_is_refused(env, agent, docker):
    docker.script["id"] = (125, b"docker: Error response from daemon\n", False)
    refused(call(env, op="exec", agent=agent, command="id", timeout=5), "docker")


def test_exec_waits_for_a_slot_then_is_busy(env, agent, monkeypatch):
    monkeypatch.setattr(helper, "SLOT_WAIT_S", 0.3)
    env.run.mkdir(parents=True, exist_ok=True)
    held = []
    for i in range(helper.EXEC_SLOTS):
        fd = os.open(env.run / f"slot-{i}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        held.append(fd)
    try:
        refused(call(env, op="exec", agent=agent, command="id", timeout=5), "busy")
    finally:
        for fd in held:
            os.close(fd)
    assert call(env, op="exec", agent=agent, command="id", timeout=5)["ok"] is True


def test_wipe_waits_for_a_running_command(env, agent, monkeypatch):
    monkeypatch.setattr(helper, "SLOT_WAIT_S", 0.3)
    fd = os.open(env.root / "locks" / f"{agent}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)  # a command holds the agent's lock shared
    try:
        refused(call(env, op="wipe", agent=agent), "busy")
    finally:
        os.close(fd)
    assert work(env, agent).is_dir()


# --- wipe and skills -------------------------------------------------------------------------------------------------

def test_wipe_removes_everything_and_forgets(env, agent):
    assert call(env, op="write", agent=agent, path="d/f", data_b64=b64(b"x"))["ok"]
    assert call(env, op="sync_skills", agent=agent,
                skills=[{"name": "s", "files": [{"path": "SKILL.md", "text": "hi"}]}])["ok"]
    assert call(env, op="wipe", agent=agent) == {"ok": True}
    assert not work(env, agent).exists() and not (env.root / "skills" / agent).exists()
    assert list((env.root / "images").iterdir()) == []
    refused(call(env, op="list", agent=agent, path=""), "agent")
    refused(call(env, op="wipe", agent=agent), "agent")
    assert agent not in call(env, op="usage")["agents"]
    assert call(env, op="ensure", agent=agent) == {"ok": True, "created": True}  # starts empty again
    assert list(work(env, agent).iterdir()) == []


def test_sync_skills_replaces_tree_read_only_paths(env, agent):
    skills = [{"name": "chase-leads", "files": [{"path": "SKILL.md", "text": "# Chase"},
                                               {"path": "refs/template.md", "text": "Dear {name}"}]},
              {"name": "summarize", "files": [{"path": "SKILL.md", "text": "# Sum"}]}]
    assert call(env, op="sync_skills", agent=agent, skills=skills) == {"ok": True, "skills": 2, "files": 3}
    sdir = env.root / "skills" / agent
    assert (sdir / "chase-leads" / "refs" / "template.md").read_text() == "Dear {name}"
    assert (sdir / "chase-leads" / "SKILL.md").stat().st_mode & 0o777 == 0o644
    assert call(env, op="sync_skills", agent=agent,
                skills=[{"name": "summarize", "files": [{"path": "SKILL.md", "text": "# Sum 2"}]}])["ok"]
    assert sorted(p.name for p in sdir.iterdir()) == ["summarize"]  # replaced, not merged
    assert (sdir / "summarize" / "SKILL.md").read_text() == "# Sum 2"
    assert sorted(p.name for p in (env.root / "skills").iterdir()) == [agent]  # no temp tree left
    for bad in ("../x", "/etc/x", "a/../../x", "a\x00b", "", "a//b", "./a", "refs/"):
        refused(call(env, op="sync_skills", agent=agent,
                     skills=[{"name": "summarize", "files": [{"path": bad, "text": "x"}]}]), "outside")
    for bad_skill in ({"name": "../x", "files": []}, {"name": "Up", "files": []}, {"name": "s"},
                      {"name": "s", "files": [], "extra": 1}, {"name": "s", "files": [{"path": "a"}]},
                      {"name": "s", "files": [{"path": "a", "text": 3}]}):
        refused(call(env, op="sync_skills", agent=agent, skills=[bad_skill]), "bad_request")
    refused(call(env, op="sync_skills", agent=agent, skills=[
        {"name": "s", "files": [{"path": "a", "text": "1"}]}, {"name": "s", "files": []}]), "bad_request")
    refused(call(env, op="sync_skills", agent=agent, skills=[
        {"name": "s", "files": [{"path": "a", "text": "1"}, {"path": "a", "text": "2"}]}]), "bad_request")
    assert (sdir / "summarize" / "SKILL.md").read_text() == "# Sum 2"  # a refused sync changes nothing
    assert sorted(p.name for p in (env.root / "skills").iterdir()) == [agent]


# --- the journal -----------------------------------------------------------------------------------------------------

def test_stderr_log_has_no_command_text(env, agent, capfd):
    capfd.readouterr()
    secret_command = "echo very-private-words-here"
    call(env, op="exec", agent=agent, command=secret_command, timeout=5)
    call(env, op="write", agent=agent, path="f", data_b64=b64(b"private-file-content"))
    call(env, op="read", agent=agent, path="f")
    call(env, op="delete_path", agent=agent, path="f")
    call(env, op="read", agent=agent, path="../etc/passwd")
    err = capfd.readouterr().err
    assert "very-private-words-here" not in err and "private-file-content" not in err
    assert b64(b"private-file-content") not in err
    lines = [json.loads(line) for line in err.splitlines()]
    assert [(r["op"], r["outcome"]) for r in lines] == [
        ("exec", "ok"), ("write", "ok"), ("read", "ok"), ("delete_path", "ok"), ("read", "outside")]
    assert all(set(r) == {"op", "agent", "outcome", "seconds", "command_chars"} for r in lines)
    assert lines[0]["command_chars"] == len(secret_command) and lines[1]["command_chars"] is None
    assert all(r["agent"] == agent for r in lines)


def test_helper_imports_nothing_from_uacc():
    src = Path(helper.__file__).read_text()
    assert "uacc" not in [line.split()[1].split(".")[0] for line in src.splitlines()
                          if line.startswith(("import ", "from "))]


# --- the fake helper -------------------------------------------------------------------------------------------------

async def test_fake_helper_speaks_the_protocol(sandbox):
    import asyncio
    a = str(uuid.uuid4())

    async def one(req) -> dict:
        reader, writer = await asyncio.open_unix_connection(str(sandbox["socket"]))
        writer.write(json.dumps(req).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
        rest = await reader.read()
        writer.close()
        assert line.endswith(b"\n") and rest == b""  # one JSON line back, then the connection ends
        return json.loads(line)

    assert await one({"op": "ensure", "agent": a}) == {"ok": True, "created": True}
    sandbox["docker"].script["echo hi"] = (0, b"hi\n", False)
    resp = await one({"op": "exec", "agent": a, "command": "echo hi", "timeout": 5})
    assert resp["ok"] and resp["output"] == "hi\n"
    refused(await one({"op": "read", "agent": a, "path": "../x"}), "outside")
    sandbox["env"].free_bytes = lambda: 0
    refused(await one({"op": "exec", "agent": a, "command": "id", "timeout": 5}), "disk_low")
    reader, writer = await asyncio.open_unix_connection(str(sandbox["socket"]))
    writer.write(b"not json\n")
    await writer.drain()
    refused(json.loads(await reader.readline()), "bad_request")
    writer.close()


# --- fix round 1: no container outlives its command ------------------------------------------------------------------

def _run_name(docker) -> str:
    argv = docker.runs[-1]
    return argv[argv.index("--name") + 1]


def test_timeout_before_the_container_exists_still_removes_it(env, agent, docker):
    """The killed CLI had not created the container yet at the first rm -f; it appears afterwards."""
    docker.script["sleep 999"] = (137, b"", True)
    late = {"done": False}

    def hook(argv):
        if argv[1] == "run" and argv[-1] == "sleep 999":
            return 137, b"", True  # timed out, and no container yet
        if argv[1] == "rm" and not late["done"]:
            late["done"] = True
            docker.containers.add(argv[-1])  # created just after this rm -f looked
            return 1, f"Error response from daemon: No such container: {argv[-1]}\n".encode(), False
        return None
    docker.hook = hook
    resp = call(env, op="exec", agent=agent, command="sleep 999", timeout=5)
    assert resp["ok"] and resp["timed_out"] is True
    assert docker.containers == set()


def test_rm_failing_at_first_is_retried_until_confirmed(env, agent, docker):
    docker.script["sleep 999"] = (137, b"", True)
    fails = {"left": 3}

    def hook(argv):
        if argv[1] == "rm" and fails["left"]:
            fails["left"] -= 1
            return 1, b"Error response from daemon: cannot remove container: busy\n", False
        return None
    docker.hook = hook
    assert call(env, op="exec", agent=agent, command="sleep 999", timeout=5)["timed_out"] is True
    assert docker.containers == set()
    assert sum(c[1] == "rm" for c in docker.calls) == 5  # 3 failed, then removed, then once more to confirm


def test_container_never_confirmed_gone_blocks_new_work(env, agent, docker, capfd):
    docker.script["sleep 999"] = (137, b"", True)
    docker.hook = lambda argv: (1, b"Error: daemon not answering\n", False) if argv[1] == "rm" else None
    capfd.readouterr()
    assert call(env, op="exec", agent=agent, command="sleep 999", timeout=5)["timed_out"] is True
    err = capfd.readouterr().err
    assert '"alarm": "container_left"' in err and "sleep 999" not in err
    assert len(docker.containers) == 1
    runs = len(docker.runs)
    refused(call(env, op="exec", agent=agent, command="id", timeout=5), "busy")
    refused(call(env, op="wipe", agent=agent), "busy")
    assert len(docker.runs) == runs and work(env, agent).is_dir()  # not started, not unmounted under it
    docker.hook = None  # Docker answers again: the next exec reaps it first
    assert call(env, op="exec", agent=agent, command="id", timeout=5)["ok"] is True
    assert docker.containers == set()


def test_stale_containers_are_reaped_but_live_ones_kept(env, agent, docker):
    env.run.mkdir(parents=True, exist_ok=True)
    docker.containers |= {"pond-sbx-deadbeef-00000000", "pond-sbx-live0000-11111111", "other-container"}
    (env.run / "slot-1.name").write_text("pond-sbx-live0000-11111111")
    fd = os.open(env.run / "slot-1.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another helper is running that one right now
    (env.run / "slot-0.name").write_text("pond-sbx-deadbeef-00000000")  # its slot is free: stale
    try:
        assert call(env, op="exec", agent=agent, command="id", timeout=5)["ok"] is True
    finally:
        os.close(fd)
    assert docker.containers == {"pond-sbx-live0000-11111111", "other-container"}
    docker.containers.add("pond-sbx-cafecafe-22222222")  # its helper died mid-command
    assert call(env, op="wipe", agent=agent) == {"ok": True}
    # slot 1 was released above, so its container is stale now too; only the non-Pond one is left alone
    assert docker.containers == {"other-container"}


def test_docker_that_cannot_list_containers_takes_no_new_work(env, agent, docker):
    docker.hook = lambda argv: (1, b"Cannot connect to the Docker daemon\n", False) if argv[1] == "ps" else None
    refused(call(env, op="exec", agent=agent, command="id", timeout=5), "busy")
    assert docker.runs == []


def test_exec_rechecks_caps_and_mount_after_waiting(tmp_path, docker, monkeypatch):
    env = make_env(tmp_path / "srv", docker, mount=True)
    monkeypatch.setattr(helper, "is_mounted", lambda p: str(p) in env.system.mounted)
    monkeypatch.setattr(helper, "workspace_used", lambda env, agent: 0)  # the fake mount has no filesystem
    monkeypatch.setattr(helper.os, "statvfs", lambda p: os.statvfs_result((4096,) * 2 + (10**6,) * 8))
    a = str(uuid.uuid4())
    assert helper.handle({"op": "ensure", "agent": a}, env)["ok"]
    frees = iter([100 * 2**30, 1 * 2**30])  # plenty before the slot wait, low after it
    env.free_bytes = lambda: next(frees)
    refused(helper.handle({"op": "exec", "agent": a, "command": "id", "timeout": 5}, env), "disk_low")
    assert docker.runs == []

    def unmount_while_waiting():
        env.system.mounted.clear()  # e.g. unmounted by hand while this exec waited for a slot
        return 100 * 2**30
    env.free_bytes = unmount_while_waiting
    monkeypatch.setattr(helper, "_ready", lambda env, agent: None)
    refused(helper.handle({"op": "exec", "agent": a, "command": "id", "timeout": 5}, env), "docker")
    assert docker.runs == []


# --- fix round 1: removing a tree never follows a link ---------------------------------------------------------------

def test_delete_folder_swapped_for_a_link_mid_walk(env, agent, monkeypatch, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    w = work(env, agent)
    (w / "d" / "sub").mkdir(parents=True)
    (w / "d" / "sub" / "f").write_text("x")
    real_open = os.open

    def swap(path, flags, mode=0o777, *, dir_fd=None):
        if path == "sub" and dir_fd is not None and not (w / "d" / "sub").is_symlink():
            os.rename(w / "d" / "sub", tmp_path / "moved")  # a racing command moves it away...
            os.symlink(outside, w / "d" / "sub")  # ...and puts a link to the host in its place
        return real_open(path, flags, mode, dir_fd=dir_fd)
    monkeypatch.setattr(helper.os, "open", swap)
    assert call(env, op="delete_path", agent=agent, path="d") == {"ok": True}
    assert (outside / "keep").read_text() == "keep" and not (w / "d").exists()


def test_rmtree_at_unlinks_links_fifos_and_files_without_opening(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    t = tmp_path / "t"
    (t / "a" / "b").mkdir(parents=True)
    (t / "a" / "b" / "f").write_text("x")
    (t / "a" / "ln").symlink_to(outside)
    (t / "a" / "lnf").symlink_to(outside / "keep")
    os.mkfifo(t / "a" / "pipe")
    helper.rmtree_path(t)
    assert not t.exists() and (outside / "keep").read_text() == "keep"
    helper.rmtree_path(t)  # gone already: nothing to do


def test_wipe_does_not_follow_links_in_the_workspace(env, agent, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (work(env, agent) / "ln").symlink_to(outside)
    (work(env, agent) / "d").mkdir()
    (work(env, agent) / "d" / "ln2").symlink_to(outside)
    assert call(env, op="wipe", agent=agent) == {"ok": True}
    assert (outside / "keep").read_text() == "keep" and not work(env, agent).exists()


# --- fix round 1: skills are swapped one sync at a time, never under a running command -------------------------------

SKILL = [{"name": "s", "files": [{"path": "SKILL.md", "text": "one"}]}]


def test_sync_skills_waits_for_running_commands(env, agent, monkeypatch):
    monkeypatch.setattr(helper, "SLOT_WAIT_S", 0.3)
    assert call(env, op="sync_skills", agent=agent, skills=SKILL)["ok"]
    fd = os.open(env.root / "locks" / f"{agent}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)  # a command is running, its /skills is this folder
    try:
        refused(call(env, op="sync_skills", agent=agent,
                     skills=[{"name": "t", "files": [{"path": "SKILL.md", "text": "two"}]}]), "busy")
    finally:
        os.close(fd)
    assert (env.root / "skills" / agent / "s" / "SKILL.md").read_text() == "one"
    assert sorted(p.name for p in (env.root / "skills").iterdir()) == [agent]


def test_sync_skills_failed_swap_keeps_old_and_leaves_nothing(env, agent, monkeypatch):
    assert call(env, op="sync_skills", agent=agent, skills=SKILL)["ok"]
    real_rename = os.rename

    def rename(src, dst, *a, **k):
        if str(dst) == str(env.root / "skills" / agent) and ".new-" in str(src):
            raise OSError(5, "I/O error")
        return real_rename(src, dst, *a, **k)
    monkeypatch.setattr(helper.os, "rename", rename)
    assert call(env, op="sync_skills", agent=agent,
                skills=[{"name": "t", "files": [{"path": "SKILL.md", "text": "two"}]}])["ok"] is False
    assert (env.root / "skills" / agent / "s" / "SKILL.md").read_text() == "one"
    assert sorted(p.name for p in (env.root / "skills").iterdir()) == [agent]


def test_skill_leftovers_are_cleaned_by_sync_and_wipe(env, agent):
    base = env.root / "skills"
    (base / f".{agent}.new-dead").mkdir()
    (base / f".{agent}.new-dead" / "big").write_bytes(b"x" * 1000)
    assert call(env, op="usage")["total_bytes"] == 1000  # counted while it lies there
    assert call(env, op="sync_skills", agent=agent, skills=SKILL)["ok"]
    assert sorted(p.name for p in base.iterdir()) == [agent]
    (base / f".{agent}.old-dead").mkdir()
    assert call(env, op="wipe", agent=agent) == {"ok": True}
    assert list(base.iterdir()) == []


# --- fix round 1: the request line -----------------------------------------------------------------------------------

def test_parse_request_refuses_deep_nesting_and_non_objects():
    assert helper.parse_request(b"[" * 200_000) is None
    assert helper.parse_request(b'{"a": ' * 100_000) is None
    assert helper.parse_request(b"[1]") is None and helper.parse_request(b"nope") is None
    assert helper.parse_request(None) is None
    assert helper.parse_request(b'{"op": "usage"}') == {"op": "usage"}


def _connection(env, payload_writer):
    import socket
    import threading
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    t = threading.Thread(target=payload_writer, args=(theirs,), daemon=True)
    t.start()
    try:
        helper.serve_connection(ours, env)
    finally:
        ours.close()
    t.join(5)
    return theirs


def _answer(sock) -> dict:
    data = b""
    while not data.endswith(b"\n"):
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    sock.close()
    return json.loads(data)


def test_serve_connection_answers_one_line(env):
    env.uacc_uid = os.getuid()
    theirs = _connection(env, lambda s: s.sendall(b'{"op": "usage"}\n'))
    resp = _answer(theirs)
    assert resp["ok"] is True and "caps" in resp
    theirs = _connection(env, lambda s: s.sendall(b"[" * 200_000 + b"\n"))
    refused(_answer(theirs), "bad_request")


def test_serve_connection_checks_the_peer(env):
    env.uacc_uid = os.getuid() + 12345
    theirs = _connection(env, lambda s: s.sendall(b'{"op": "usage"}\n'))
    refused(_answer(theirs), "forbidden")


def test_request_read_has_one_deadline(env, monkeypatch):
    import time
    monkeypatch.setattr(helper, "READ_TIMEOUT_S", 0.5)
    env.uacc_uid = os.getuid()

    def trickle(s):
        for _ in range(30):  # a byte every 0.1 s: each recv is quick, the whole line never comes
            try:
                s.sendall(b" ")
            except OSError:
                return
            time.sleep(0.1)
    started = time.monotonic()
    theirs = _connection(env, trickle)
    assert time.monotonic() - started < 2
    refused(_answer(theirs), "bad_request")


# --- fix round 1: the real runner ------------------------------------------------------------------------------------

def test_run_docker_caps_output_and_times_out():
    code, out, timed_out = helper.run_docker(["sh", "-c", "head -c 300000 /dev/zero; exit 3"], 10)
    assert (code, len(out), timed_out) == (3, 64 * 1024 + 1, False)
    code, out, timed_out = helper.run_docker(["sh", "-c", "echo hi; exec sleep 5"], 0.3)
    assert timed_out is True and out == b"hi\n"


# --- the reap-only mode (Task 11: run by pond-sandbox-reap.timer) -----------------------------------------------------

def test_reap_mode_removes_stale_keeps_live_and_others(env, docker, monkeypatch, capfd):
    env.run.mkdir(parents=True, exist_ok=True)
    docker.containers |= {"pond-sbx-deadbeef-00000000", "pond-sbx-live0000-11111111", "other-container"}
    (env.run / "slot-1.name").write_text("pond-sbx-live0000-11111111")
    fd = os.open(env.run / "slot-1.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # a running exec: its container is never touched by the timer
    monkeypatch.setattr(helper, "load_env", lambda: env)
    capfd.readouterr()
    try:
        assert helper.main(["--reap"]) == 0
    finally:
        os.close(fd)
    assert docker.containers == {"pond-sbx-live0000-11111111", "other-container"}
    assert not docker.runs
    lines = [json.loads(ln) for ln in capfd.readouterr().err.splitlines()]
    assert lines[-1]["op"] == "reap" and lines[-1]["outcome"] == "ok"


def test_reap_mode_alarms_and_fails_when_a_container_stays(env, docker, monkeypatch, capfd):
    docker.containers.add("pond-sbx-deadbeef-00000000")
    docker.hook = lambda argv: (1, b"Error: daemon not answering\n", False) if argv[1] == "rm" else None
    monkeypatch.setattr(helper, "load_env", lambda: env)
    capfd.readouterr()
    assert helper.main(["--reap"]) == 1  # the unit fails: `systemctl --failed` shows it
    err = capfd.readouterr().err
    assert '"alarm": "container_left"' in err
    assert json.loads(err.splitlines()[-1])["outcome"] == "failed"
    docker.hook = lambda argv: (1, b"Cannot connect to the Docker daemon\n", False) if argv[1] == "ps" else None
    assert helper.main(["--reap"]) == 1
    assert '"alarm": "docker ps failed"' in capfd.readouterr().err


def test_main_refuses_unknown_arguments(monkeypatch, capfd):
    monkeypatch.setattr(helper, "load_env", lambda: pytest.fail("must not load the config"))
    assert helper.main(["--reap", "x"]) == 2
    assert helper.main(["--help"]) == 2
