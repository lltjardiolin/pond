"""Release 3.9 Task 11: the pond-sandbox install files agree with the helper and with Pond.

These read the files under deploy/release39/pond-sandbox as text. Nothing here installs, runs Docker or needs root;
the real walls are proven on the server by escape_tests.py after install.
"""
import ast
import py_compile
import re
import subprocess
import sys
from pathlib import Path

import pytest

from uacc import config

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "deploy" / "release39" / "pond-sandbox"
HELPER = "/usr/local/lib/pond-sandbox/helper.py"

# Options that give the unit its own mount namespace. The helper loop-mounts each workspace image; a mount made
# inside such a namespace is invisible to dockerd and gone when the instance ends.
MOUNT_NAMESPACE_OPTIONS = ("ProtectSystem", "ProtectHome", "PrivateTmp", "ReadWritePaths", "ReadOnlyPaths",
                           "InaccessiblePaths", "PrivateMounts", "PrivateDevices", "ProtectKernelTunables",
                           "ProtectKernelModules", "ProtectKernelLogs", "ProtectControlGroups", "ProtectProc",
                           "ProcSubset", "BindPaths", "BindReadOnlyPaths", "TemporaryFileSystem", "RootDirectory",
                           "RootImage", "MountFlags", "PrivateUsers", "ProtectHostname")


def unit(name: str) -> dict[str, list[str]]:
    """Key -> every value it is given, comments and section headers skipped."""
    out: dict[str, list[str]] = {}
    for line in (FILES / name).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, _, value = line.partition("=")
        out.setdefault(key.strip(), []).append(value.strip())
    return out


def one(u: dict[str, list[str]], key: str) -> str:
    assert len(u.get(key, [])) == 1, f"{key} should be set exactly once"
    return u[key][0]


def test_socket_unit():
    s = unit("pond-sandbox.socket")
    assert one(s, "ListenStream") == str(config.Settings.model_fields["sandbox_socket"].default)
    assert one(s, "ListenStream") == "/run/pond-sandbox/pond-sandbox.sock"
    assert one(s, "SocketUser") == "root"
    assert one(s, "SocketGroup") == "pond-sandbox"
    assert one(s, "SocketMode") == "0660"
    assert one(s, "DirectoryMode") == "0755"
    assert one(s, "Accept") == "yes"
    assert one(s, "MaxConnections") == "8"


EXPECTED_SERVICE = {
    "User": "root",
    "ExecStart": f"/usr/bin/python3 -I {HELPER}",
    "StandardInput": "socket",
    "StandardOutput": "socket",
    "StandardError": "journal",
    "RuntimeMaxSec": "200",
    "NoNewPrivileges": "yes",
    "CapabilityBoundingSet": "CAP_SYS_ADMIN CAP_CHOWN CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH CAP_FOWNER",
    "RestrictAddressFamilies": "AF_UNIX",
    "IPAddressDeny": "any",
    "SystemCallArchitectures": "native",
    "LockPersonality": "yes",
    "RestrictRealtime": "yes",
    "RestrictSUIDSGID": "yes",
    "MemoryMax": "256M",
    "TasksMax": "128",
    "UMask": "0077",
}


def test_service_unit():
    s = unit("pond-sandbox@.service")
    for key, value in EXPECTED_SERVICE.items():
        assert one(s, key) == value, key
    assert one(s, "SyslogIdentifier") == "pond-sandbox"


@pytest.mark.parametrize("name", ["pond-sandbox@.service", "pond-sandbox-reap.service"])
def test_no_mount_namespace(name):
    s = unit(name)
    for key in MOUNT_NAMESPACE_OPTIONS:
        assert key not in s, f"{name} must not set {key}"
    assert "mount namespace" in (FILES / name).read_text(), "the unit says why no mount-namespace option is set"


def test_reap_service_and_timer():
    s = unit("pond-sandbox-reap.service")
    assert one(s, "Type") == "oneshot"
    assert one(s, "User") == "root"
    assert one(s, "ExecStart") == f"/usr/bin/python3 -I {HELPER} --reap"
    assert one(s, "SyslogIdentifier") == "pond-sandbox"
    for key in ("NoNewPrivileges", "CapabilityBoundingSet", "RestrictAddressFamilies", "IPAddressDeny",
                "MemoryMax", "TasksMax", "UMask"):
        assert one(s, key) == EXPECTED_SERVICE[key], key
    t = unit("pond-sandbox-reap.timer")
    assert one(t, "Unit") == "pond-sandbox-reap.service"
    assert "OnBootSec" in t
    # from the end of the last run, not its start: a run skipped at boot (socket not up yet) does not stop later runs
    assert one(t, "OnUnitInactiveSec") == "10min" and "OnUnitActiveSec" not in t
    assert one(t, "WantedBy") == "timers.target"


def test_dockerfile():
    text = (FILES / "Dockerfile").read_text()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    words = [ln.split()[0].upper() for ln in lines if not ln.startswith(("&&", "|"))]
    assert "COPY" not in words and "ADD" not in words
    assert lines[0] == "ARG BASE" and lines[1] == "FROM ${BASE}"
    assert "USER 10001:10001" in lines
    assert "ENTRYPOINT []" in lines
    assert "WORKDIR /workspace" in lines
    assert lines[-1] == "USER 10001:10001"  # nothing after it runs as root
    assert "apt-get install -y --no-install-recommends python3 git jq ripgrep zip unzip file sqlite3 procps less" \
        in " ".join(text.split())
    assert "rm -rf /var/lib/apt/lists/*" in text
    assert text.count("apt-get install") == 1
    assert "@sha256:" in text  # the build refuses a BASE that is not pinned by digest


def test_config_example_matches_helper():
    import json

    from pond_sandbox import helper

    cfg = json.loads((FILES / "config.json.example").read_text())
    assert set(cfg) == {"image", "uacc_uid", "studio_image"}  # studio_image: Release 3.10, optional
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", cfg["image"])
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", cfg["studio_image"])
    assert isinstance(cfg["uacc_uid"], int)
    assert str(helper.CONFIG) == "/etc/pond-sandbox/config.json"
    assert str(helper.ROOT) == "/srv/pond-sandbox"


def test_escape_tests_compile_and_use_only_the_stdlib(tmp_path):
    path = FILES / "escape_tests.py"
    py_compile.compile(str(path), cfile=str(tmp_path / "escape_tests.pyc"), doraise=True)
    tree = ast.parse(path.read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            mods.add(node.module.split(".")[0])
    assert mods and mods <= set(sys.stdlib_module_names), mods - set(sys.stdlib_module_names)
    text = path.read_text()
    assert str(config.Settings.model_fields["sandbox_socket"].default) in text


def test_install_script():
    path = FILES / "install.sh"
    subprocess.run(["bash", "-n", str(path)], check=True)
    text = path.read_text()
    assert text.startswith("#!/bin/bash\n") and "set -Eeuo pipefail" in text
    assert HELPER in text
    assert "pond-sandbox:3.9.0" in text
    for sub in ("locks", "work", "images", "skills"):
        assert f"/srv/pond-sandbox/{sub}" in text
    assert "docker" in text and "id -nG uacc" in text  # refuses while uacc is in the docker group
    assert "runuser -u uacc -- test -w /var/run/docker.sock" in text  # ... or can write Docker's socket otherwise
    srv = [ln for ln in text.splitlines() if "/srv/pond-sandbox" in ln and ln.lstrip().startswith(("install", "chmod"))]
    assert srv and all(" 0700 " in ln for ln in srv), srv  # root only: never 0711 (a known UUID would be readable)
    assert "0711" not in text
    for name in ("pond-sandbox.socket", "pond-sandbox@.service", "pond-sandbox-reap.service",
                 "pond-sandbox-reap.timer"):
        assert name in text
        assert (FILES / name).is_file()
