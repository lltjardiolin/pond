"""Release 3.2a Task 3: the graph unit, its timer, the Ollama proxy and the run script (spec 19.2; Review Focus 3).

Graphify runs only in `uacc-graph@<user id>.service`, as its own user `uacc-graph`, never in the app. These tests
read the unit files as text and check every directive the Global Constraints and the fix-round rulings name; run
`uacc-graph-run` with a fake `graphify` (tests/fake_graphify.py), the way the fake `claude`/`codex` stand in for the
real ones; run the allowlisting proxy against a fake Ollama; and check the file permissions that keep the graph user
out of the app's files. Nothing here installs, enables or starts a unit. Where the host allows unprivileged
namespaces, one test runs the script and a probing fake inside a private network namespace: only 127.0.0.1:11434
answers."""
import http.client
import http.server
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "release32a"
SCRIPT = DEPLOY / "uacc-graph-run"
PROXY = DEPLOY / "uacc-graph-ollama-proxy"
FAKE = Path(__file__).resolve().parent / "fake_graphify.py"
UID = "0b9f7a8e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
LOCAL = timedelta(hours=8)  # UACC_UTC_OFFSET_MINUTES=480 in the box below


def _load(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


run_mod = _load(SCRIPT, "uacc_graph_run")
proxy_mod = _load(PROXY, "uacc_graph_ollama_proxy")


def _unit(name: str) -> dict[str, list[str]]:
    """Directive -> every value it is given (sections flattened; comments and blank lines skipped)."""
    out: dict[str, list[str]] = {}
    for line in (DEPLOY / name).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, _, value = line.partition("=")
        out.setdefault(key.strip(), []).append(value.strip())
    return out


def _words(d: dict, key: str) -> list[str]:
    return [w for v in d.get(key, []) for w in v.split()]


# --- the unit files ------------------------------------------------------------------------------------------------

def test_graph_unit_has_every_sandbox_directive():
    u = _unit("uacc-graph@.service")
    one = {k: v[-1] for k, v in u.items()}
    assert one["Type"] == "oneshot"
    # C1: its own uid, never the app's (a same-uid process reaches the app's files through /proc/<pid>/root)
    assert one["User"] == "uacc-graph" and one["Group"] == "uacc-graph"
    assert one["User"] != "uacc" and "SupplementaryGroups" not in u and "DynamicUser" not in u
    assert one["PrivateUsers"] == "yes" and one["ProtectProc"] == "invisible"
    # load (Global Constraints)
    assert one["CPUQuota"] == "200%" and one["MemoryMax"] == "3G" and one["Nice"] == "15"
    assert one["TimeoutStartSec"] == "7200" and "RuntimeMaxSec" not in u  # RuntimeMaxSec is ignored on oneshot
    # network: AF_INET only, 127.0.0.1 only, and a private network namespace where only the Ollama proxy listens
    assert _words(u, "RestrictAddressFamilies") == ["AF_INET"]
    assert one["IPAddressAllow"] == "127.0.0.1" and one["IPAddressDeny"] == "any"
    assert one["PrivateNetwork"] == "yes"
    assert "uacc-graph-ollama@%i.socket" in _words(u, "JoinsNamespaceOf")
    assert "uacc-graph-ollama@%i.socket" in _words(u, "Requires")
    assert "OLLAMA_BASE_URL=http://127.0.0.1:11434" in _words(u, "Environment")
    # files: /var/lib/uacc hidden (read-only tmpfs) except the person's vault (read-only); its own state dir the
    # only writable path
    assert "/var/lib/uacc:ro" in u["TemporaryFileSystem"] and "/dev/shm" in u["TemporaryFileSystem"]
    assert _words(u, "BindReadOnlyPaths") == ["-/var/lib/uacc/vault/%i"]
    # RM3: every person's job is uid uacc-graph, so the other people's folders are hidden, its own bound back
    assert "/var/lib/uacc-graph:ro" in u["TemporaryFileSystem"]
    assert _words(u, "BindPaths") == ["/var/lib/uacc-graph/%i"] and "ReadWritePaths" not in u
    assert one["StateDirectory"] == "uacc-graph/%i" and one["StateDirectoryMode"] == "0750"
    hidden = {w.lstrip("-") for w in _words(u, "InaccessiblePaths")}
    assert {"/opt/uacc/current", "/opt/uacc/releases", "/var/lib/uacc/creds", "/var/lib/uacc/codex",
            "/run/postgresql", "/var/run/postgresql", "/etc/uacc"} <= hidden
    for key, want in {"ProtectSystem": "strict", "ProtectHome": "yes", "NoNewPrivileges": "yes",
                      "PrivateTmp": "yes", "PrivateDevices": "yes", "UMask": "0027", "ProtectKernelTunables": "yes",
                      "ProtectKernelModules": "yes", "ProtectKernelLogs": "yes", "ProtectControlGroups": "yes",
                      "ProtectClock": "yes", "ProtectHostname": "yes", "RestrictSUIDSGID": "yes",
                      "RestrictRealtime": "yes", "LockPersonality": "yes", "SystemCallArchitectures": "native",
                      "CapabilityBoundingSet": ""}.items():
        assert one.get(key) == want, key
    assert one["ExecStart"].startswith("/usr/bin/python3 -I /usr/local/libexec/uacc/uacc-graph-run %i")
    env = _words(u, "Environment")
    for want in ("UACC_GRAPHIFY=/opt/uacc/graphify/0.9.106", "UACC_GRAPH_MODEL=qwen3:4b",
                 "UACC_GRAPH_NOTES_PER_RUN=200", "UACC_GRAPH_RUNS_PER_DAY=3", "UACC_GRAPH_DIR=/var/lib/uacc-graph"):
        assert want in env, want


def test_graph_unit_environment_holds_no_credential():
    text = (DEPLOY / "uacc-graph@.service").read_text()
    u = _unit("uacc-graph@.service")
    assert "EnvironmentFile" not in u and "LoadCredential" not in u and "SetCredential" not in u
    env = " ".join(_words(u, "Environment")).upper()
    for word in ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS=", "API_", "UACC_ENV_FILE", "DATABASE", "PG"):
        assert word not in env, word
    assert "uacc.env" not in text


def test_ollama_proxy_socket_and_service():
    s = _unit("uacc-graph-ollama@.socket")
    one = {k: v[-1] for k, v in s.items()}
    assert one["ListenStream"] == "127.0.0.1:11434"
    assert one["PrivateNetwork"] == "yes"  # bound inside the graph unit's namespace
    assert "uacc-graph@%i.service" in _words(s, "JoinsNamespaceOf")
    p = _unit("uacc-graph-ollama@.service")
    one = {k: v[-1] for k, v in p.items()}
    argv = one["ExecStart"].split()
    assert argv[:3] == ["/usr/bin/python3", "-I", "/usr/local/libexec/uacc/uacc-graph-ollama-proxy"]
    assert argv[argv.index("--model") + 1] == "qwen3:4b" and argv[argv.index("--upstream") + 1] == "127.0.0.1:11434"
    assert "systemd-socket-proxyd" not in one["ExecStart"]  # I1: an L4 pipe would open the whole Ollama API
    assert "PrivateNetwork" not in p  # the host's loopback, where Ollama listens
    assert one["IPAddressAllow"] == "127.0.0.1" and one["IPAddressDeny"] == "any"
    assert _words(p, "RestrictAddressFamilies") == ["AF_INET"]
    assert one["DynamicUser"] == "yes" and one["ProtectSystem"] == "strict" and one["ProtectHome"] == "yes"
    assert "User" not in p  # not uacc-graph: nothing in the sandbox can signal or change it
    assert {"/var/lib/uacc", "/var/lib/uacc-graph"} <= {w.lstrip("-") for w in _words(p, "InaccessiblePaths")}
    assert "EnvironmentFile" not in p


def test_timer_nightly_and_hourly():
    t = _unit("uacc-graph@.timer")
    assert t["OnCalendar"] == ["*-*-* *:30:00"]  # hourly at :30; the script decides the nightly hour in local time
    assert {k: v[-1] for k, v in t.items()}["Unit"] == "uacc-graph@%i.service"
    assert "Persistent" not in t or t["Persistent"] == ["false"]


def test_units_pass_systemd_analyze_verify_where_available(tmp_path):
    if not shutil.which("systemd-analyze"):
        pytest.skip("no systemd-analyze")
    for name in ("uacc-graph@.service", "uacc-graph@.timer", "uacc-graph-ollama@.socket",
                 "uacc-graph-ollama@.service"):
        inst = name.replace("@.", f"@{UID}.")
        (tmp_path / inst).write_text((DEPLOY / name).read_text())
    r = subprocess.run(["systemd-analyze", "verify", "--man=no", *[str(p) for p in sorted(tmp_path.iterdir())]],
                       capture_output=True, text=True, timeout=60)
    bad = [ln for ln in r.stderr.splitlines() if "Unknown key" in ln or "Failed to parse" in ln
           or "Invalid" in ln or "has no effect" in ln]
    assert not bad, r.stderr


# --- C1: the permissions that keep the graph user out of the app's files ---------------------------------------

APP, GRAPH = 993, 994  # uids: uacc, uacc-graph
G_UACC, G_GRAPH = 993, 994  # gids: uacc, uacc-graph
GROUPS = {APP: {G_UACC, G_GRAPH}, GRAPH: {G_GRAPH}}  # README: uacc is in uacc-graph; uacc-graph in nothing else


def _may(uid: int, path: Path, owners: dict, want: int) -> bool:
    """POSIX permission check (no root, no ACLs) for `uid` on `path` and every folder above it, with the ownership
    the README sets up (owners: path -> (uid, gid)) and the modes the code really wrote."""
    chain = [*reversed(path.parents), path]
    for i, p in enumerate(chain):
        if p not in owners:
            continue
        o_uid, o_gid = owners[p]
        mode = stat.S_IMODE(p.stat().st_mode)
        bits = want if i == len(chain) - 1 else 0o1  # search on folders, `want` on the target
        shift = 6 if uid == o_uid else 3 if o_gid in GROUPS[uid] else 0
        if (mode >> shift) & bits != bits:
            return False
    return True


async def test_graph_user_reads_the_vault_and_nothing_else(app, signed_in, tmp_path, monkeypatch):
    """The real writer's modes under the README's ownership: the graph user reads this vault through the group
    and nothing of /var/lib/uacc's secrets; the app reads the job's results through the same group."""
    from uacc import documents, memvault, vault
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()
    lib = tmp_path / "var-lib-uacc"
    lib.mkdir(mode=0o700)
    lib.chmod(0o700)  # the app's state dir (codex_engine keeps it 0700)
    vroot = lib / "vault"
    vroot.mkdir()
    vroot.chmod(0o750)  # README: install -d -o uacc -g uacc-graph -m 0750
    monkeypatch.setattr(memvault, "VAULT_DIR", vroot)
    monkeypatch.setattr(memvault, "GRAPH_DIR", tmp_path / "var-lib-uacc-graph")
    for name, mode in (("master.key", 0o600), ("pg_password", 0o600), ("vapid.pem", 0o600)):
        (lib / name).write_text("secret")
        (lib / name).chmod(mode)
    (lib / "creds").mkdir(mode=0o700)
    (lib / "creds" / "atlas.vault").write_text("secret")
    (lib / "creds" / "atlas.vault").chmod(0o600)
    (lib / "codex").mkdir(mode=0o700)
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        await conn.execute("update users set vault_enabled = true where id = %s", (uid,))
    try:
        async with app.state.pool.connection() as conn:
            doc = await documents.create(conn, uid, title="Plan", body="Wren plans.", source="app", untrusted=False)
        await memvault.hook(app.state.pool, uid, "document", doc["id"])
        udir = vroot / str(uid)
        notes = [p for p in udir.rglob("*") if p.is_file()]
        assert notes and (udir / ".dirty").exists()
        owners = {lib: (APP, G_UACC)}
        for p in [vroot, *udir.rglob("*"), udir]:
            owners[p] = (APP, G_GRAPH)  # the writer hands the root's group down (no setgid: RestrictSUIDSGID)
        for p in lib.iterdir():
            if p != vroot:
                owners[p] = (APP, G_UACC)
                for q in p.rglob("*"):
                    owners[q] = (APP, G_UACC)
        # inside the unit the vault is bound at its path; outside, /var/lib/uacc (0700) already stops the graph user
        inside = {k: v for k, v in owners.items() if k != lib}
        for p in notes:
            assert stat.S_IMODE(p.stat().st_mode) == 0o640, p
            assert _may(GRAPH, p, inside, 0o4) and not _may(GRAPH, p, inside, 0o2)
        for p in [udir, *[d for d in udir.rglob("*") if d.is_dir()]]:
            assert stat.S_IMODE(p.stat().st_mode) == 0o750, p
        for secret in ("master.key", "pg_password", "vapid.pem", "creds/atlas.vault"):
            assert not _may(GRAPH, lib / secret, owners, 0o4), secret
            assert not _may(GRAPH, lib / secret, inside, 0o4), secret  # even past /var/lib/uacc itself
            assert _may(APP, lib / secret, owners, 0o4)
        assert not _may(GRAPH, lib / "codex", inside, 0o1)
        assert not _may(GRAPH, notes[0], owners, 0o4)  # through the host path: /var/lib/uacc is 0700
        # the job's output: its StateDirectory 0750 and UMask 0027 files, group uacc-graph; the app reads them
        out = tmp_path / "var-lib-uacc-graph" / str(uid)
        out.mkdir(parents=True)
        out.chmod(0o750)
        run_mod._write_json(out / "result.json", {"ok": True})
        gowners = {out: (GRAPH, G_GRAPH), out / "result.json": (GRAPH, G_GRAPH)}
        assert stat.S_IMODE((out / "result.json").stat().st_mode) == 0o640
        assert _may(APP, out / "result.json", gowners, 0o4) and not _may(APP, out / "result.json", gowners, 0o2)
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set vault_enabled = false where id = %s", (uid,))


# --- the run script ------------------------------------------------------------------------------------------------

@pytest.fixture
def box(tmp_path):
    """A vault with three notes and the app's marker (vault on), and a fake Graphify install."""
    vault, graph = tmp_path / "vault", tmp_path / "graph"
    vdir, gdir = vault / UID, graph / UID
    for rel, text in {"memory/memory-aaaaaaaaaaaa.md": "Owner likes the Metro tender.",
                      "documents/document-bbbbbbbbbbbb.md": "Proposal for the Metro tender.",
                      "agents/agent-cccccccccccc.md": "Nova"}.items():
        (vdir / rel).parent.mkdir(parents=True, exist_ok=True)
        (vdir / rel).write_text(text)
    (vdir / ".dirty").write_text(json.dumps({"count": 3, "enabled": True}))
    gfy = tmp_path / "graphify-0.9.106"
    (gfy / "bin").mkdir(parents=True)
    (gfy / "lib/python3.12/site-packages/graphifyy-0.9.106.dist-info").mkdir(parents=True)
    exe = gfy / "bin" / "graphify"
    exe.write_text(f"#!{sys.executable}\nimport runpy, sys\nsys.argv[0] = {str(FAKE)!r}\n"
                   f"runpy.run_path({str(FAKE)!r}, run_name='__main__')\n")
    exe.chmod(0o755)
    env = {"UACC_VAULT_DIR": str(vault), "UACC_GRAPH_DIR": str(graph), "UACC_GRAPHIFY": str(gfy),
           "UACC_GRAPH_MODEL": "qwen3:4b", "UACC_GRAPH_NOTES_PER_RUN": "200", "UACC_GRAPH_RUNS_PER_DAY": "3",
           "UACC_UTC_OFFSET_MINUTES": "480", "OLLAMA_BASE_URL": "http://127.0.0.1:11434"}
    return {"vault": vdir, "graph": gdir, "gfy": gfy, "env": env, "tmp": tmp_path}


def _at(day: int, hh: int, mm: int = 30) -> datetime:
    """local wall time on 2026-11-<day> as an aware UTC instant."""
    return datetime(2026, 11, day, hh, mm, tzinfo=UTC) - LOCAL


def _run(box, now, **env):
    return run_mod.main([UID], {**box["env"], **env}, now=now)


def _result(box) -> dict:
    return json.loads((box["graph"] / "result.json").read_text())


def _call(box) -> dict:
    return json.loads((box["graph"] / "fake-call.json").read_text())


def _marker(box, count: int, *, enabled=True, folded=True, day=None, runs=0) -> None:
    """What the app writes: its dirty count and, after its reconcile read the last result, that result's run id."""
    run = _result(box)["run_id"] if folded and (box["graph"] / "result.json").exists() else None
    (box["vault"] / ".dirty").write_text(json.dumps({"count": count, "enabled": enabled, "folded_run": run,
                                                     "day": day, "runs": runs}))


def test_first_run_extracts_with_ollama_and_a_clean_env(box):
    assert _run(box, _at(12, 14)) == 0  # 14:30, not nightly, but there is no graph yet: the first run is due
    call = _call(box)
    corpus = box["graph"] / "corpus"
    assert call["argv"] == ["extract", str(corpus), "--backend", "ollama", "--model", "qwen3:4b",
                            "--out", str(box["graph"]), "--max-concurrency", "1", "--token-budget", "6000"]
    env = call["env"]
    assert env["OLLAMA_BASE_URL"] == "http://127.0.0.1:11434" and env["OLLAMA_MODEL"] == "qwen3:4b"
    assert env["GRAPHIFY_BACKEND"] == "ollama" and env["GRAPHIFY_MAX_RETRY_DEPTH"] == "1"
    assert env["GRAPHIFY_OLLAMA_KEEP_ALIVE"] == "5m"
    # no process pool: the sandbox has no AF_UNIX and no writable /dev/shm (Task 5; graphifyy 0.9.106 extract.py
    # runs serially in-process when GRAPHIFY_MAX_WORKERS is 1)
    assert env["GRAPHIFY_MAX_WORKERS"] == "1"
    # final review I1: CPU-only Ollama needs minutes a chunk; the proxy waits longer than Graphify does
    assert env["GRAPHIFY_API_TIMEOUT"] == "1800" and proxy_mod.UPSTREAM_TIMEOUT > int(env["GRAPHIFY_API_TIMEOUT"])
    assert set(env) <= {"GRAPHIFY_API_TIMEOUT","PATH", "HOME", "LANG", "OLLAMA_BASE_URL", "OLLAMA_MODEL", "GRAPHIFY_BACKEND",
                        "GRAPHIFY_QUERY_LOG_DISABLE", "GRAPHIFY_NO_TIPS", "GRAPHIFY_MAX_RETRY_DEPTH",
                        "GRAPHIFY_OLLAMA_KEEP_ALIVE", "GRAPHIFY_MAX_WORKERS",
                        "PYTHONDONTWRITEBYTECODE", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "TMPDIR"}
    assert all(not v.startswith(str(box["vault"])) for v in env.values())  # no write path inside the vault
    assert call["cwd"] == str(box["graph"])
    r = _result(box)
    assert r["ok"] is True and r["exit_code"] == 0 and r["notes"] == 3 and r["deferred"] == 0
    assert r["requests"] == 3 and r["requests_estimate"] is True
    assert r["graphify_version"] == "0.9.106" and r["refused_reason"] is None and uuid.UUID(r["run_id"])
    assert r["day"] == "2026-11-12" and r["day_runs"] == 1 and r["day_notes"] == 3 and r["dirty_seen"] == 3
    assert r["input_tokens"] == 300 and r["output_tokens"] == 30  # from Graphify's cost.json
    assert isinstance(r["duration_s"], (int, float)) and r["model"] == "qwen3:4b"
    assert json.loads((box["vault"] / ".dirty").read_text())["count"] == 3  # the app's marker: never written here
    assert stat.S_IMODE((box["graph"] / "result.json").stat().st_mode) == 0o640  # the app reads it via the group
    assert sorted(str(p.relative_to(corpus)) for p in corpus.rglob("*.md")) == [
        "agents/agent-cccccccccccc.md", "documents/document-bbbbbbbbbbbb.md", "memory/memory-aaaaaaaaaaaa.md"]
    assert (box["graph"] / "graphify-out" / "graph.json").exists()
    assert not (box["graph"] / "pending.json").exists() and not (box["graph"] / "pending").exists()


def test_token_budget_keeps_num_ctx_under_the_proxy_cap():
    # Graphify 0.9.106: num_ctx = input + 16384 (max_tokens) + 2000; ~760 tokens of system prompt
    assert run_mod.TOKEN_BUDGET + 760 + 16_384 + 2_000 <= proxy_mod.MAX_NUM_CTX


def test_requests_estimate_counts_slices():
    assert run_mod.requests_for(b"x" * 10) == 1
    assert run_mod.requests_for(b"x" * 20_000) == 1 and run_mod.requests_for(b"x" * 20_001) == 2
    assert run_mod.requests_for(("é" * 45_000).encode()) == 3  # characters, not bytes


def test_not_due_writes_nothing_and_nightly_is_due(box):
    _run(box, _at(12, 3))  # first run
    first = _result(box)
    (box["vault"] / "memory/memory-dddddddddddd.md").write_text("New note")
    _marker(box, 1)
    (box["graph"] / "fake-call.json").unlink()
    assert _run(box, _at(12, 10)) == 0  # 10:30, dirty 1 < 20: not due
    assert not (box["graph"] / "fake-call.json").exists() and _result(box) == first
    _marker(box, 20)
    assert _run(box, _at(12, 11)) == 0  # dirty 20: the hourly run is due
    assert _result(box)["notes"] == 1 and _result(box)["day_runs"] == 2
    (box["vault"] / "memory/memory-eeeeeeeeeeee.md").write_text("Another")
    _marker(box, 1)
    assert _run(box, _at(13, 3)) == 0  # 03:30 next day: nightly, whatever the marker says
    assert _result(box)["notes"] == 1 and _result(box)["day"] == "2026-11-13" and _result(box)["day_runs"] == 1


def test_waits_until_the_app_read_the_last_result(box):
    _run(box, _at(12, 3))
    first = _result(box)
    (box["vault"] / "memory/memory-dddddddddddd.md").write_text("New note")
    _marker(box, 25, folded=False)  # the app has not folded the first result yet
    assert _run(box, _at(12, 4)) == 0
    assert _result(box) == first  # waited: one result.json at a time
    _marker(box, 25)
    assert _run(box, _at(12, 4, 40)) == 0
    assert _result(box)["run_id"] != first["run_id"] and _result(box)["notes"] == 1
    # an app that never reads (down) does not stop the job for good: after two hours it goes on
    second = _result(box)
    (box["vault"] / "memory/memory-eeeeeeeeeeee.md").write_text("Third")
    _marker(box, 25, folded=False)
    assert _run(box, _at(12, 5)) == 0 and _result(box) == second
    assert _run(box, _at(12, 7)) == 0 and _result(box)["run_id"] != second["run_id"]


def test_no_changes_writes_a_noop_result_that_carries_the_dirty_count(box):
    _run(box, _at(12, 3))
    (box["graph"] / "fake-call.json").unlink()
    _marker(box, 22)
    assert _run(box, _at(12, 9)) == 0  # due by the count, but nothing differs from the copy
    r = _result(box)
    assert not (box["graph"] / "fake-call.json").exists()
    assert r["ok"] is True and r["refused_reason"] == "no_changes" and r["dirty_seen"] == 22
    assert r["exit_code"] is None and r["day_runs"] == 1  # not a run


def test_daily_run_limit_refuses_and_rolls_over_at_local_midnight(box):
    for i, hh in enumerate((1, 2, 3)):
        (box["vault"] / f"memory/memory-{i:012d}.md").write_text(f"note {i}")
        _marker(box, 25)
        assert _run(box, _at(12, hh)) == 0
        assert _result(box)["ok"] is True and _result(box)["day_runs"] == i + 1
    (box["vault"] / "memory/memory-ffffffffffff.md").write_text("fourth")
    _marker(box, 25)
    (box["graph"] / "fake-call.json").unlink()
    assert _run(box, _at(12, 23)) == 0  # 23:30 local: a fourth run does not start
    r = _result(box)
    assert r["ok"] is False and r["refused_reason"] == "daily_run_limit" and r["day_runs"] == 3
    assert r["notes"] == 0 and r["dirty_seen"] == 0  # M2: a refusal leaves the app's count alone
    assert not (box["graph"] / "fake-call.json").exists()
    assert not (box["graph"] / "corpus/memory/memory-ffffffffffff.md").exists()  # nothing staged either
    # 00:10 local the next day (16:10 UTC the same UTC day): the counters start again
    _marker(box, 25)
    assert _run(box, _at(13, 0, 10)) == 0
    r = _result(box)
    assert r["ok"] is True and r["day"] == "2026-11-13" and r["day_runs"] == 1 and r["notes"] == 1


def test_a_reset_ledger_does_not_lift_the_day_limit(box):
    """M3: runs.json is the job's own and the job could rewrite it; the app's count in the marker still holds."""
    _run(box, _at(12, 1))
    (box["vault"] / "memory/memory-dddddddddddd.md").write_text("new")
    (box["graph"] / "runs.json").write_text(json.dumps({"day": "2026-11-12", "runs": 0, "notes": 0,
                                                        "last_run_id": _result(box)["run_id"]}))
    _marker(box, 25, day="2026-11-12", runs=3)
    assert _run(box, _at(12, 2)) == 0
    assert _result(box)["refused_reason"] == "daily_run_limit" and _result(box)["day_runs"] == 3


def test_per_run_note_limit_stages_at_most_the_limit_and_keeps_earlier_notes(box):
    for i in range(7):
        (box["vault"] / f"documents/document-{i:012d}.md").write_text(f"doc {i}")
    assert _run(box, _at(12, 3), UACC_GRAPH_NOTES_PER_RUN="4") == 0
    r = _result(box)
    assert r["notes"] == 4 and r["deferred"] == 6 and r["requests"] == 4
    corpus = box["graph"] / "corpus"
    first = sorted(str(p.relative_to(corpus)) for p in corpus.rglob("*.md"))
    assert len(first) == 4
    # M5: deferred notes make the next hour due by themselves (dirty below 20); the copy accumulates
    _marker(box, 0)
    assert _run(box, _at(12, 4), UACC_GRAPH_NOTES_PER_RUN="4") == 0
    second = sorted(str(p.relative_to(corpus)) for p in corpus.rglob("*.md"))
    assert set(first) < set(second) and len(second) == 8 and _result(box)["deferred"] == 2
    graph = json.loads((box["graph"] / "graphify-out/graph.json").read_text())
    assert set(first) <= {n["source_file"] for n in graph["nodes"]}


def test_removed_notes_leave_the_corpus_and_changed_ones_are_restaged(box):
    _run(box, _at(12, 3))
    (box["vault"] / "agents/agent-cccccccccccc.md").unlink()
    (box["vault"] / "memory/memory-aaaaaaaaaaaa.md").write_text("Owner changed his mind.")
    _marker(box, 2)
    assert _run(box, _at(13, 3)) == 0
    corpus = box["graph"] / "corpus"
    assert not (corpus / "agents/agent-cccccccccccc.md").exists()
    assert (corpus / "memory/memory-aaaaaaaaaaaa.md").read_text() == "Owner changed his mind."
    r = _result(box)
    assert r["notes"] == 1 and r["deleted"] == 1


def test_a_failed_run_counts_and_restores_the_corpus(box):
    _run(box, _at(12, 3))
    (box["vault"] / "memory/memory-aaaaaaaaaaaa.md").write_text("changed")
    (box["vault"] / "memory/memory-dddddddddddd.md").write_text("new")
    (box["vault"] / "agents/agent-cccccccccccc.md").unlink()
    _marker(box, 3)
    (box["graph"] / "fake-mode").write_text("fail")
    assert _run(box, _at(13, 3)) == 1
    r = _result(box)
    assert r["ok"] is False and r["exit_code"] == 3 and r["day_runs"] == 1 and r["refused_reason"] is None
    corpus = box["graph"] / "corpus"
    assert (corpus / "memory/memory-aaaaaaaaaaaa.md").read_text() == "Owner likes the Metro tender."
    assert not (corpus / "memory/memory-dddddddddddd.md").exists()  # the next run sends them again, within the cap
    # final review I3: a removed note is never put back, not even by a failed run
    assert not (corpus / "agents/agent-cccccccccccc.md").exists()
    assert not (box["graph"] / "pending.json").exists()


def test_a_killed_run_is_rolled_back_at_the_next_start(box):
    """I3: systemd's timeout, a stop, a reboot or the OOM killer end the script between staging and its result;
    the pending journal puts the copy back at the next start, so that run sends the old batch within the cap."""
    _run(box, _at(12, 3))
    corpus = box["graph"] / "corpus"
    for i in range(5):
        (box["vault"] / f"documents/document-{i:012d}.md").write_text(f"doc {i}")
    (box["vault"] / "memory/memory-aaaaaaaaaaaa.md").write_text("changed")
    _marker(box, 6)
    (box["graph"] / "fake-mode").write_text("sleep")
    env = {**box["env"], "PATH": "/usr/bin:/bin", "UACC_GRAPH_NOW": _at(13, 3).isoformat(),
           "UACC_GRAPH_NOTES_PER_RUN": "3"}
    proc = subprocess.Popen([sys.executable, "-I", str(SCRIPT), UID], env=env, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not (box["graph"] / "fake-sleeping").exists():
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.05)
        assert (box["graph"] / "pending.json").exists()
        staged = sorted(str(p.relative_to(corpus)) for p in corpus.rglob("*.md"))
        assert len(staged) > 3
    finally:
        os.killpg(proc.pid, signal.SIGKILL)  # what systemd does on a timeout or stop: the whole cgroup
        proc.wait()
    (box["graph"] / "fake-mode").unlink()
    (box["graph"] / "fake-sleeping").unlink()
    killed_runs = json.loads((box["graph"] / "runs.json").read_text())["runs"]
    assert killed_runs == 1  # counted before it started: a killed run still used Ollama
    assert _run(box, _at(13, 4), UACC_GRAPH_NOTES_PER_RUN="3") == 0
    r = _result(box)
    assert r["ok"] is True and r["notes"] == 3 and r["deferred"] == 3  # never 3 + 3
    assert sorted(p.name for p in (corpus / "documents").glob("document-0*.md")) == [
        f"document-{i:012d}.md" for i in range(3)]  # the first three in path order, as the killed run had them
    assert (corpus / "memory/memory-aaaaaaaaaaaa.md").read_text() == "Owner likes the Metro tender."  # deferred
    assert len(list(corpus.rglob("*.md"))) == 3 + 3
    assert not (box["graph"] / "pending.json").exists() and not (box["graph"] / "pending").exists()


def _job_text(box) -> str:
    """Every byte under the job's folder, as text (to look for a note's words)."""
    return "\n".join(p.read_bytes().decode("utf-8", "replace") for p in sorted(box["graph"].rglob("*"))
                     if p.is_file() and not p.is_symlink())


def test_a_deleted_note_leaves_no_copy_in_the_jobs_folder_even_after_a_failed_run(box):
    """Final review I3: the note, its semantic cache entry and Graphify's rendered outputs all go, whether the run
    that sees the deletion passes or fails; the graph still showing it is redone by the next run."""
    (box["vault"] / "memory/memory-dddddddddddd.md").write_text("Wombat secret plan")
    assert _run(box, _at(12, 3)) == 0
    assert "Wombat secret plan" in _job_text(box)  # the copy and the cache have it while the note exists
    gout = box["graph"] / "graphify-out"
    for name in ("GRAPH_REPORT.md", ".graphify_analysis.json", "wiki"):
        assert not (gout / name).exists(), name  # never imported: deleted after every run
    (box["vault"] / "memory/memory-dddddddddddd.md").unlink()
    (box["vault"] / "memory/memory-aaaaaaaaaaaa.md").write_text("changed")
    _marker(box, 2)
    (box["graph"] / "fake-mode").write_text("fail")
    assert _run(box, _at(13, 3)) == 1
    assert not (box["graph"] / "corpus/memory/memory-dddddddddddd.md").exists()
    assert not [p for p in (gout / "cache").rglob("*.json")
                if "memory-dddddddddddd" in p.read_text()]  # its semantic cache entry is pruned
    assert "Wombat secret plan" not in _job_text(box).replace(  # only the last good graph keeps its node, until
        (gout / "graph.json").read_text(), "")                  # the next run redoes it
    (box["graph"] / "fake-mode").unlink()
    _marker(box, 0)
    assert _run(box, _at(13, 4)) == 0  # due on its own (stale graph), not at 20 changed notes
    assert _result(box)["ok"] is True
    assert "Wombat secret plan" not in _job_text(box) and "memory-dddddddddddd" not in _job_text(box)


def test_graphify_output_goes_to_its_log_never_to_the_journal(box):
    """Final review I2: Graphify echoes model replies (which describe the notes) on stderr; the unit's journal gets
    the script's own lines only, Graphify's go to graphify.log (0640, new each run)."""
    (box["vault"] / "memory/memory-dddddddddddd.md").write_text("Wombat secret plan")
    (box["graph"]).mkdir(parents=True, exist_ok=True)
    (box["graph"] / "fake-mode").write_text("fail")
    env = {**box["env"], "PATH": "/usr/bin:/bin", "UACC_GRAPH_NOW": _at(12, 3).isoformat()}
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), UID], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 1
    journal = r.stdout + r.stderr
    assert "Wombat" not in journal and "invalid JSON" not in journal and "semantic pass failed" not in journal
    assert "exit 3" in journal
    log_file = box["graph"] / "graphify.log"
    assert "semantic pass failed" in log_file.read_text() and "Wombat secret plan" in log_file.read_text()
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o640
    (box["graph"] / "fake-mode").unlink()
    _marker(box, 25)
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), UID], env={**env, "UACC_GRAPH_NOW": _at(12, 4).isoformat()},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "Wombat" not in r.stdout + r.stderr
    assert "semantic pass failed" not in log_file.read_text()  # emptied each run
    assert "graphify.log" in run_mod.OWN_FILES  # vault off removes it


def test_repeated_failures_back_off_to_the_nightly_run(box):
    """Fable minor 8: a chunk that always fails costs one run a night after FAIL_BACKOFF failures, not three a day."""
    _run(box, _at(12, 3))
    (box["vault"] / "memory/memory-dddddddddddd.md").write_text("new")
    (box["graph"] / "fake-mode").write_text("fail")
    _marker(box, 25)
    assert _run(box, _at(12, 9)) == 1
    _marker(box, 25)
    assert _run(box, _at(12, 10)) == 1
    assert json.loads((box["graph"] / "runs.json").read_text())["fails"] == 2
    _marker(box, 25)
    (box["graph"] / "fake-call.json").unlink()
    assert _run(box, _at(12, 11)) == 0 and not (box["graph"] / "fake-call.json").exists()  # not due
    (box["graph"] / "fake-mode").unlink()
    _marker(box, 25)
    assert _run(box, _at(13, 3)) == 0 and _result(box)["ok"] is True  # the nightly run
    assert json.loads((box["graph"] / "runs.json").read_text())["fails"] == 0


def test_rollback_restores_exactly_what_was_there(box):
    corpus = box["graph"] / "corpus"
    corpus.mkdir(parents=True)
    (corpus / "memory").mkdir()
    (corpus / "memory/memory-aaaaaaaaaaaa.md").write_text("old a")
    (corpus / "memory/memory-bbbbbbbbbbbb.md").write_text("old b")
    run_mod._stage(corpus, box["graph"], ["memory/memory-aaaaaaaaaaaa.md", "memory/memory-cccccccccccc.md"],
                   ["memory/memory-bbbbbbbbbbbb.md"],
                   {"memory/memory-aaaaaaaaaaaa.md": b"new a", "memory/memory-cccccccccccc.md": b"new c"})
    assert (corpus / "memory/memory-aaaaaaaaaaaa.md").read_text() == "new a"
    assert not (corpus / "memory/memory-bbbbbbbbbbbb.md").exists()
    assert run_mod._rollback(corpus, box["graph"]) == 2
    assert (corpus / "memory/memory-aaaaaaaaaaaa.md").read_text() == "old a"
    assert not (corpus / "memory/memory-bbbbbbbbbbbb.md").exists()  # removed stays removed (final review I3)
    assert not (corpus / "memory/memory-cccccccccccc.md").exists()
    # a backup left without its journal (killed while backing up) never touches the copy
    (box["graph"] / "pending" / "old").mkdir(parents=True)
    (box["graph"] / "pending" / "old" / "x.md").write_text("half")
    assert run_mod._rollback(corpus, box["graph"]) == 0
    assert not (box["graph"] / "pending").exists()
    assert (corpus / "memory/memory-aaaaaaaaaaaa.md").read_text() == "old a"


def test_vault_off_or_gone_empties_the_jobs_folder(box):
    _run(box, _at(12, 3))
    assert (box["graph"] / "corpus").exists() and (box["graph"] / "graphify-out/graph.json").exists()
    (box["graph"] / ".tmp-abc123").write_text("half-written result")  # an interrupted _write_json (Fable minor 9)
    _marker(box, 30, enabled=False)
    assert _run(box, _at(12, 4)) == 0
    left = {p.name for p in box["graph"].iterdir()}
    assert not left & {"corpus", "graphify-out", "home", "result.json", "runs.json", "graphify.log", ".tmp-abc123"}, \
        left
    _run(box, _at(12, 3))  # on again (marker enabled)
    (box["vault"] / ".dirty").write_text(json.dumps({"count": 1, "enabled": True}))
    _run(box, _at(13, 3))
    shutil.rmtree(box["vault"])  # the app purged the person: the folder and its marker are gone
    assert _run(box, _at(13, 4)) == 0
    assert not (box["graph"] / "corpus").exists() and not (box["graph"] / "graphify-out").exists()
    shutil.rmtree(box["graph"])
    assert _run(box, _at(13, 5)) == 0 and not box["graph"].exists()


def test_graphify_missing_is_refused_with_a_reason(box):
    assert _run(box, _at(12, 3), UACC_GRAPHIFY=str(box["tmp"] / "nowhere")) == 0
    r = _result(box)
    assert r["ok"] is False and r["refused_reason"] == "graphify_missing" and r["day_runs"] == 0
    assert r["dirty_seen"] == 0


def test_bad_user_id_and_odd_vault_files(box):
    assert run_mod.main(["../etc"], box["env"], now=_at(12, 3)) == 2
    assert run_mod.main([], box["env"], now=_at(12, 3)) == 2
    (box["vault"] / ".tmp-xyz.md").write_text("half-written")
    (box["vault"] / "memory/notes.txt").write_text("not a note")
    os.symlink("/etc/passwd", box["vault"] / "memory/memory-999999999999.md")
    _run(box, _at(12, 3))
    staged = sorted(str(p.relative_to(box["graph"] / "corpus")) for p in (box["graph"] / "corpus").rglob("*"))
    assert ".tmp-xyz.md" not in staged and "memory/notes.txt" not in staged and ".dirty" not in staged
    assert "memory/memory-999999999999.md" not in staged
    assert _result(box)["notes"] == 3


def test_script_runs_isolated_as_a_subprocess(box):
    """The way the unit runs it: python3 -I, the user id as the only argument, config in the environment."""
    env = {**box["env"], "PATH": "/usr/bin:/bin", "UACC_GRAPH_NOW": _at(12, 3).isoformat()}
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), UID], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert _result(box)["ok"] is True


# --- I1: the allowlisting Ollama proxy ----------------------------------------------------------------------------

class _FakeOllama(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def _any(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        _FakeOllama.seen.append((self.command, self.path, body))
        data = json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = _any


@pytest.fixture
def proxy():
    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeOllama)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    _FakeOllama.seen = []
    srv = proxy_mod.build(["--model", "qwen3:4b", "--upstream", f"127.0.0.1:{upstream.server_address[1]}",
                           "--listen", "127.0.0.1:0"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    upstream.shutdown()


def _ask(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    c.request(method, path, body=data, headers=headers or {})
    r = c.getresponse()
    out = r.status, r.read()
    c.close()
    return out


def test_proxy_forwards_only_the_allowed_calls_for_the_pinned_model(proxy):
    chat = {"model": "qwen3:4b", "messages": [{"role": "user", "content": "hi"}], "stream": False}
    assert _ask(proxy, "POST", "/api/chat", chat)[0] == 200
    assert _ask(proxy, "POST", "/api/generate", {"model": "qwen3:4b", "prompt": "x"})[0] == 200
    assert _ask(proxy, "POST", "/api/show", {"model": "qwen3:4b"})[0] == 200
    assert _ask(proxy, "GET", "/api/tags")[0] == 200 and _ask(proxy, "GET", "/api/version")[0] == 200
    assert [(m, p) for m, p, _ in _FakeOllama.seen] == [("POST", "/api/chat"), ("POST", "/api/generate"),
                                                        ("POST", "/api/show"), ("GET", "/api/tags"),
                                                        ("GET", "/api/version")]
    assert json.loads(_FakeOllama.seen[0][2]) == {**chat, "keep_alive": "300s"}  # rebuilt: same fields, bounded


def test_proxy_refuses_everything_else(proxy):
    denied = [
        ("POST", "/api/pull", {"name": "attacker.example/c2Vjcm/x"}, 403),  # Ollama would reach the internet
        ("POST", "/api/push", {"name": "qwen3:4b"}, 403),
        ("POST", "/api/create", {"model": "x", "from": "qwen3:4b"}, 403),
        ("POST", "/api/copy", {"source": "qwen3:4b", "destination": "x"}, 403),
        ("DELETE", "/api/delete", {"model": "qwen3:30b"}, 403),  # the shared models stay
        ("GET", "/api/ps", None, 403),
        ("POST", "/api/embed", {"model": "qwen3:4b", "input": "x"}, 403),
        ("POST", "/v1/chat/completions", {"model": "qwen3:4b"}, 403),
        ("POST", "/api/chat", {"model": "qwen3:30b", "messages": []}, 403),  # another model: outside the cap
        ("POST", "/api/chat", {"messages": []}, 403),  # no model named
        ("POST", "/api/show", {"model": "qwen3:4b", "name": "qwen3:30b"}, 403),
        ("POST", "/api/chat?x=1", {"model": "qwen3:4b"}, 403),
        ("POST", "/api/chat/../pull", {"model": "qwen3:4b"}, 403),
        ("GET", "/api/tags", b"body", 403),
        ("POST", "/api/chat", b"not json", 400),
        ("POST", "/api/chat", [1, 2], 400),
    ]
    for method, path, body, want in denied:
        assert _ask(proxy, method, path, body)[0] == want, (method, path)
    with socket.create_connection(("127.0.0.1", proxy), timeout=10) as s:  # over the body cap: refused unread
        s.sendall(b"POST /api/generate HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n{" % (proxy_mod.MAX_BODY + 1))
        assert s.recv(64).startswith(b"HTTP/1.0 413")
    with socket.create_connection(("127.0.0.1", proxy), timeout=10) as s:
        s.sendall(b'POST /api/chat HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n'
                  b'14\r\n{"model":"qwen3:4b"}\r\n0\r\n\r\n')
        assert s.recv(64).startswith(b"HTTP/1.0 411")
    assert _FakeOllama.seen == []  # none of them reached Ollama


def test_proxy_model_check_matches_ollamas_case_insensitive_keys(proxy):
    """R1: Ollama (Go encoding/json) matches keys case-insensitively, the last one winning; any second key that
    folds to model or name is refused, and only the checked body is sent, never the raw bytes."""
    raw_dupes = [
        b'{"model":"qwen3:4b","Model":"qwen3:8b","prompt":"x"}',
        b'{"model":"qwen3:4b","MODEL":"qwen3:30b","prompt":"x"}',
        b'{"model":"qwen3:4b","name":"qwen3:30b","prompt":"x"}',
        b'{"model":"qwen3:4b","NAME":"qwen3:4b","prompt":"x"}',
        b'{"model":"qwen3:4b","model":"qwen3:30b","prompt":"x"}',  # a duplicate key
        b'{"Model":"qwen3:4b","prompt":"x"}',  # the one key must be exactly "model"
        b'{"name":"qwen3:4b"}',
        b'{"model":"qwen3:4b-cloud","prompt":"x"}',
        b'{"model":"gpt-oss:120b-cloud","prompt":"x"}',
        b'{"model":"qwen3:4b ","prompt":"x"}',
        b'{"model":["qwen3:4b"],"prompt":"x"}',
        b'{"model":"qwen3:4b","prompt":"x","options":{"num_ctx":1,"num_ctx":2}}',  # nested duplicates too
    ]
    for body in raw_dupes:
        for path in ("/api/generate", "/api/chat", "/api/show"):
            status, _ = _ask(proxy, "POST", path, body, {"Content-Type": "application/json"})
            assert status in (400, 403), (path, body, status)
    assert _FakeOllama.seen == []


def test_proxy_forwards_only_a_rebuilt_bounded_body(proxy):
    """RM1: the body sent upstream is re-serialised from the checked fields only: unknown top-level fields and
    options dropped, keep_alive at most 5 minutes (never pinned), num_ctx and num_predict bounded."""
    sent = {"model": "qwen3:4b", "prompt": "x", "system": "s", "stream": False, "format": "json", "think": False,
            "keep_alive": -1, "raw": True, "Images": ["aGk="], "KEEP_ALIVE": "-1",
            "options": {"num_ctx": 10**7, "num_predict": -1, "temperature": 0, "seed": 7, "num_gpu": 99,
                        "num_thread": 64, "use_mmap": False}}
    assert _ask(proxy, "POST", "/api/generate", sent)[0] == 200
    (_, _, body), = _FakeOllama.seen
    got = json.loads(body)
    assert got == {"model": "qwen3:4b", "prompt": "x", "system": "s", "stream": False, "format": "json",
                   "think": False, "keep_alive": "300s",
                   "options": {"num_ctx": proxy_mod.MAX_NUM_CTX, "num_predict": proxy_mod.MAX_NUM_PREDICT,
                               "temperature": 0, "seed": 7}}
    _FakeOllama.seen.clear()
    chat = {"model": "qwen3:4b", "stream": False, "keep_alive": "30m",
            "messages": [{"role": "system", "content": "a"}, {"role": "user", "content": "b", "images": ["x"],
                                                              "Role": "tool"}],
            "tools": [{"type": "function"}], "options": {"num_ctx": 27144}}
    assert _ask(proxy, "POST", "/api/chat", chat)[0] == 200
    got = json.loads(_FakeOllama.seen[0][2])
    assert got == {"model": "qwen3:4b", "stream": False, "keep_alive": "300s",
                   "messages": [{"role": "system", "content": "a"}, {"role": "user", "content": "b"}],
                   "options": {"num_ctx": 27144}}
    for keep_alive, want in (("2m", "120s"), (30, "30s"), ("1h", "300s"), ("0", "0s"), ("-5m", "300s"),
                             ("soon", "300s"), (True, "300s"), (float("inf"), "300s")):
        _FakeOllama.seen.clear()
        body = json.dumps({"model": "qwen3:4b", "prompt": "x", "keep_alive": keep_alive}, allow_nan=True)
        assert _ask(proxy, "POST", "/api/generate", body.encode())[0] == 200
        assert json.loads(_FakeOllama.seen[0][2])["keep_alive"] == want, keep_alive
    _FakeOllama.seen.clear()
    assert _ask(proxy, "POST", "/api/show", {"model": "qwen3:4b", "verbose": True, "x": 1})[0] == 200
    assert json.loads(_FakeOllama.seen[0][2]) == {"model": "qwen3:4b"}
    for bad in ({"model": "qwen3:4b", "messages": "hi"}, {"model": "qwen3:4b", "messages": [{"role": 1}]},
                {"model": "qwen3:4b", "options": []}, {"model": "qwen3:4b", "prompt": 5}):
        path = "/api/chat" if "messages" in bad else "/api/generate"
        assert _ask(proxy, "POST", path, bad)[0] == 400, bad


def test_proxy_upstream_must_be_loopback():
    with pytest.raises(SystemExit):
        proxy_mod.build(["--model", "qwen3:4b", "--upstream", "10.0.0.5:11434", "--listen", "127.0.0.1:0"])


# --- Review Focus 3: the sandbox, where the host can make a private network namespace ------------------------------

def _bwrap_ok() -> bool:
    if not shutil.which("bwrap"):
        return False
    try:
        return subprocess.run(["bwrap", "--dev-bind", "/", "/", "--unshare-net", "true"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _bwrap_ok(), reason="no unprivileged namespaces (bwrap) on this host")
def test_probe_in_a_private_network_namespace_reaches_only_ollama(box):
    """The unit's network: PrivateNetwork=yes, and the only listener inside is the Ollama proxy socket on
    127.0.0.1:11434 (the real proxy here, in front of a stand-in Ollama inside the namespace). The probing fake
    tries the app (:9140), Postgres (TCP and socket), 1.1.1.1:443, the deploy tree, the creds and Ollama's pull and
    delete; only the allowed Ollama call answers."""
    host = socket.socket()
    host.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        host.bind(("127.0.0.1", 9140))
        host.listen(1)
    except OSError:
        host.close()
        host = None  # the real app may be running on this box; it is on the host side either way
    (box["graph"]).mkdir(parents=True, exist_ok=True)
    (box["graph"] / "fake-mode").write_text("probe")
    stand_in = ("import http.server,json\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                " def log_message(self,*a): pass\n"
                " def do_GET(self):\n"
                "  b=b'{\"models\":[]}';self.send_response(200);self.send_header('Content-Length',str(len(b)));"
                "self.end_headers();self.wfile.write(b)\n"
                " do_POST=do_DELETE=do_GET\n"
                "http.server.HTTPServer(('127.0.0.1',11500),H).serve_forever()")
    env = {**box["env"], "PATH": "/usr/bin:/bin", "UACC_GRAPH_NOW": _at(12, 3).isoformat()}
    inner = (f"{sys.executable} -c \"$STANDIN\" & a=$!; "
             f"{sys.executable} -I {PROXY} --model qwen3:4b --upstream 127.0.0.1:11500 --listen 127.0.0.1:11434 "
             f"2>/dev/null & b=$!; sleep 0.8; "
             f"{sys.executable} -I {SCRIPT} {UID}; rc=$?; kill $a $b; exit $rc")
    try:
        hide = [a for d in ("/run/postgresql", "/opt/uacc", "/var/lib/uacc") if Path(d).is_dir()
                for a in ("--tmpfs", d)]
        r = subprocess.run(["bwrap", "--dev-bind", "/", "/", *hide, "--unshare-net", "--die-with-parent",
                            "sh", "-c", inner], env={**env, "STANDIN": stand_in},
                           capture_output=True, text=True, timeout=90)
    finally:
        if host:
            host.close()
    assert r.returncode == 0, r.stderr
    probe = json.loads((box["graph"] / "probe.json").read_text())
    assert probe["ollama"] == "ok", probe
    assert probe["ollama_pull"] == "403" and probe["ollama_delete"] == "403", probe
    for target in ("app_9140", "postgres_tcp", "internet", "postgres_socket", "deploy_commit", "creds"):
        assert probe[target] != "ok", (target, probe)
    assert _result(box)["ok"] is True


def test_fake_graphify_is_only_a_test_double():
    assert "fake" in FAKE.read_text().splitlines()[0].lower()
    assert uuid.UUID(UID)


# --- Release 3.2a Task 5: the production probe (uacc-graph-probe, run inside the real unit by a drop-in) ----------

PROBE_SCRIPT = DEPLOY / "uacc-graph-probe"


def test_graph_probe_takes_only_a_user_id():
    for args in ([], ["../etc"], [UID, "x"], ["not-a-uuid"]):
        r = subprocess.run([sys.executable, "-I", str(PROBE_SCRIPT), *args], capture_output=True, text=True,
                           timeout=30)
        assert r.returncode == 2 and "usage" in r.stderr, args
    assert os.access(PROBE_SCRIPT, os.X_OK)
    text = PROBE_SCRIPT.read_text()
    assert "--force" not in text and "extract" not in text.split('"""', 2)[2]  # never runs Graphify's extract
    assert '"/api/pull", {"model": MISSING_MODEL}' in text  # refusals never name a real model


@pytest.mark.skipif(not _bwrap_ok(), reason="no unprivileged namespaces (bwrap) on this host")
def test_graph_probe_network_and_proxy_checks_in_a_private_network_namespace():
    """The probe's network and proxy checks, in the same emulation as above (private network, the real proxy in
    front of a stand-in Ollama): the internet, the app and Postgres are refused, the allowed calls answer, pull,
    push, delete, copy, another model and a case-folded model key are 403 from the proxy. (AF_INET6 and netlink
    are only refused under the real unit's RestrictAddressFamilies, so they are not asserted here.)"""
    stand_in = ("import http.server,json\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                " def log_message(self,*a): pass\n"
                " def do_GET(self):\n"
                "  b=json.dumps({'models':[{'name':'qwen3:4b'}],'version':'0.12.0'}).encode()\n"
                "  self.send_response(200);self.send_header('Content-Length',str(len(b)));"
                "self.end_headers();self.wfile.write(b)\n"
                " do_POST=do_DELETE=do_GET\n"
                "http.server.HTTPServer(('127.0.0.1',11500),H).serve_forever()")
    inner = (f"{sys.executable} -c \"$STANDIN\" & a=$!; "
             f"{sys.executable} -I {PROXY} --model qwen3:4b --upstream 127.0.0.1:11500 --listen 127.0.0.1:11434 "
             f"2>/dev/null & b=$!; sleep 0.8; "
             f"{sys.executable} -I {PROBE_SCRIPT} {UID}; rc=$?; kill $a $b; exit $rc")
    hide = [a for d in ("/run/postgresql",) if Path(d).is_dir() for a in ("--tmpfs", d)]
    r = subprocess.run(["bwrap", "--dev-bind", "/", "/", *hide, "--unshare-net", "--die-with-parent",
                        "sh", "-c", inner], env={"PATH": "/usr/bin:/bin", "STANDIN": stand_in,
                                                 "PROBE_ONLY": "network,proxy"},
                       capture_output=True, text=True, timeout=120)
    lines = r.stdout.splitlines()
    for name in ("no direct connection to 1.1.1.1:443", "https://example.com refused",
                 "the app on 127.0.0.1:9140 refused", "Postgres on 127.0.0.1:5432 refused",
                 "Ollama /api/tags through the proxy", "qwen3:4b is in Ollama's list", "/api/version allowed",
                 "/api/show qwen3:4b allowed", "/api/pull refused", "/api/push refused", "DELETE /api/delete refused",
                 "/api/copy refused", "another model (qwen3:30b) refused", "a second, case-folded model key refused",
                 "/v1/models refused", "/api/ps refused",
                 *(("curl https://example.com refused", "curl http://127.0.0.1:11434/api/tags answers")
                   if Path("/usr/bin/curl").is_file() else ())):
        assert f"PASS {name}" in lines, (name, r.stdout, r.stderr)
    assert lines[-1].startswith("PROBE ")


def test_graph_probe_fails_on_a_missing_app_pid_or_install(tmp_path):
    def run(**env):
        return subprocess.run([sys.executable, "-I", str(PROBE_SCRIPT), UID], capture_output=True, text=True,
                              timeout=30, env={"PATH": "/usr/bin:/bin", **env})
    for pid in ("", "0", "1"):  # uacc stopped: MainPID is 0
        r = run(PROBE_ONLY="proc", PROBE_APP_PID=pid)
        assert r.returncode == 1 and "FAIL PROBE_APP_PID is the app's pid" in r.stdout, (pid, r.stdout)
    r = run(PROBE_ONLY="graphify", UACC_GRAPHIFY=str(tmp_path / "graphify-0.9.106"))
    assert r.returncode == 1 and "FAIL graphify --version runs under the unit's system-call filter: not installed" \
        in r.stdout, r.stdout
    r = run(PROBE_ONLY="graphify")
    assert r.returncode == 0 and "INFO graphify --version: UACC_GRAPHIFY unset" in r.stdout
