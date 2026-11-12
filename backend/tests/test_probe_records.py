"""Release 3.1 Task 9: the shared probe-record helpers (probe_records)."""
import json
import logging
import os
import sys

from uacc import probe_records


def test_fingerprint_survives_an_empty_sys_executable(monkeypatch):
    """Review M-9: sys.executable may be "" (documented); replacing "" would insert the placeholder everywhere."""
    shape = {"argv": ["-P", "-m", "uacc.mcp_bridge"]}
    before = probe_records.fingerprint(shape)
    monkeypatch.setattr(sys, "executable", "")
    assert probe_records.fingerprint(shape) == probe_records.fingerprint(shape)
    assert probe_records.fingerprint(shape) == before  # the shape had no python path in it either way


async def test_identity_follows_a_build_swapped_in_with_the_same_mtime_and_size(tmp_path):
    """Review M-10: the cache is keyed on inode as well as mtime and size, so `cp -p`-style swaps are seen."""
    cli = tmp_path / "cli"
    cli.write_bytes(b"build-1")
    first = await probe_records.file_identity(cli)
    st = cli.stat()
    new = tmp_path / "cli.new"
    new.write_bytes(b"build-2")  # same size
    os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(new, cli)
    assert cli.stat().st_mtime_ns == st.st_mtime_ns and cli.stat().st_size == st.st_size
    second = await probe_records.file_identity(cli)
    assert second["sha256"] != first["sha256"] and second["sha256"] == probe_records.sha256(str(cli))


def test_mismatch_names_why_a_record_does_not_count():
    binary = {"path": "/opt/cli", "sha256": "a" * 64}
    record = {"version": "1.0", "binary": binary, "tools": ["x", "y"], "lockdown": "L"}
    ok = dict(version="1.0", binary=binary, tools={"y", "x"}, lockdown="L")
    assert probe_records.mismatch(record, **ok) is None and probe_records.matches(record, **ok)
    assert probe_records.mismatch(None, **ok) == "no recorded probe PASS"
    assert "version" in probe_records.mismatch(record, **ok | {"version": "1.1"})
    assert "build" in probe_records.mismatch(record, **ok | {"binary": {"path": "/opt/cli", "sha256": "b" * 64}})
    assert "build" in probe_records.mismatch(record, **ok | {"binary": {"path": "/opt/cli", "sha256": None}})
    assert "tool set" in probe_records.mismatch(record, **ok | {"tools": {"x"}})
    assert "lock-down" in probe_records.mismatch(record, **ok | {"lockdown": "M"})
    assert "lock-down" in probe_records.mismatch({k: v for k, v in record.items() if k != "lockdown"}, **ok)
    # the version is optional (Claude: the CLI's version is not known without running it; sha256 decides)
    no_version = {k: v for k, v in ok.items() if k != "version"}
    assert probe_records.mismatch(record, **no_version) is None
    assert "version" in probe_records.mismatch(record, **ok | {"version": None})


def test_a_record_with_a_foreign_owner_or_loose_mode_is_ignored_with_a_reason(tmp_path, monkeypatch, caplog):
    """Review M-11: a file restored by root (or opened up) is ignored whole, and the log says why."""
    path = tmp_path / "rec.json"
    probe_records.write(path, "k", {"version": "1"})
    assert probe_records.read(path) == {"k": {"version": "1"}}
    path.chmod(0o640)
    with caplog.at_level(logging.WARNING, logger="uacc.probe_records"):
        assert probe_records.read(path) == {}
    assert "mode 0o640" in caplog.text and str(path) in caplog.text
    path.chmod(0o600)
    caplog.clear()
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1)
    with caplog.at_level(logging.WARNING, logger="uacc.probe_records"):
        assert probe_records.read(path) == {}
    assert f"owner uid {real}" in caplog.text
    assert json.loads(path.read_text())["sets"]["k"]["version"] == "1"  # ignored, never rewritten


def test_warn_once_logs_each_reason_once(caplog):
    log = logging.getLogger("uacc.test_probe_records")
    with caplog.at_level(logging.WARNING, logger="uacc.test_probe_records"):
        for _ in range(3):
            probe_records.warn_once(log, "feature-a", "reason 1", "detail")
        probe_records.warn_once(log, "feature-a", "reason 2", "detail")
        probe_records.warn_once(log, "feature-a", None, "")  # back on: nothing logged, and the next off logs again
        probe_records.warn_once(log, "feature-a", "reason 1", "detail")
    assert [r.getMessage().count("reason 1") for r in caplog.records] == [1, 0, 1]
