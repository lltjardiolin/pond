"""Release 3.10 Task 13: the Studio escape tests, read as text (the install's own deploy guide is pinned by
tests/test_release310_runbook.py).

Nothing here talks to the helper, Docker, systemd or Google: the operator runs studio_escape_tests.py on the server.
These pin what it must say and must never do."""
import ast
import py_compile
import re
import sys
from pathlib import Path

from uacc import config

ROOT = Path(__file__).resolve().parents[2]
REL = ROOT / "deploy" / "release310"
SCRIPT = REL / "studio_escape_tests.py"
STUDIO = REL / "pond-studio"
MIGRATIONS = ROOT / "backend" / "uacc" / "migrations"
WORD = "pondescape"


def _tree() -> ast.Module:
    return ast.parse(SCRIPT.read_text())


def test_script_compiles_and_uses_only_the_stdlib(tmp_path):
    py_compile.compile(str(SCRIPT), cfile=str(tmp_path / "studio_escape_tests.pyc"), doraise=True)
    mods = set()
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            mods.add(node.module.split(".")[0])
    assert mods and mods <= set(sys.stdlib_module_names), mods - set(sys.stdlib_module_names)
    text = SCRIPT.read_text()
    assert str(config.Settings.model_fields["sandbox_socket"].default) in text
    assert f'WORD = "{WORD}"' in text


def test_script_sends_only_the_studio_and_video_profiles():
    """Every "profile" the script sends is a literal "studio" (the real one) or "video" (the refusal check)."""
    seen = []
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if isinstance(k, ast.Constant) and k.value == "profile":
                    assert isinstance(v, ast.Constant), ast.unparse(v)
                    seen.append(v.value)
        if isinstance(node, ast.keyword) and node.arg == "profile":
            assert isinstance(node.value, ast.Constant), ast.unparse(node.value)
            seen.append(node.value.value)
    assert seen and set(seen) == {"studio", "video"}, seen
    assert "default" not in seen  # never 3.9's profile: every command here runs in the Studio
    for m in re.finditer(r"""["']profile["'][ \t]*:[ \t]*([^,}\n]+)""", SCRIPT.read_text()):
        assert m.group(1).strip() in ('"studio"', '"video"'), m.group(0)


def _assigned(tree: ast.Module) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    out.setdefault(t.id, []).append(ast.unparse(node.value))
    return out


def test_every_file_the_script_writes_is_named_pondescape():
    tree = _tree()
    assigned = _assigned(tree)

    def named(expr: ast.expr) -> bool:
        text = ast.unparse(expr)
        if WORD in text or "WORD" in text or "tf(" in text:
            return True
        if isinstance(expr, ast.Name):
            return bool(assigned.get(expr.id)) and all(WORD in v or "WORD" in v or "tf(" in v
                                                       for v in assigned[expr.id])
        if isinstance(expr, ast.JoinedStr):  # f"../{a}/{marker}": its last part is a named file
            last = expr.values[-1]
            return isinstance(last, ast.FormattedValue) and named(last.value)
        return False

    # A request that names a file (write, read, open_file) and a file the script makes up for a sync (a test logo, a
    # test skill's SKILL.md) names it with the word. The shipped pptx and docx skills synced for smoke.sh keep their
    # own file names: they are Pond's skills, not test files (their dicts carry `rel`, read from the release).
    paths = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = {k.value: v for k, v in zip(node.keys, node.values, strict=True) if isinstance(k, ast.Constant)}
            if "path" not in keys:
                continue
            op = keys.get("op")
            if op is not None:
                assert isinstance(op, ast.Constant) and op.value in ("write", "read", "open_file"), ast.unparse(node)
            elif ast.unparse(keys["path"]) == "rel":
                continue
            paths += 1
            assert named(keys["path"]), ast.unparse(node)
    assert paths >= 8
    # the shell side: every file a command makes or tries to make carries the word too
    text = SCRIPT.read_text()
    targets = [m.group(1) for pat in (r"\btouch (\S+)", r"\bof=(\S+)", r"\bmkfifo (\S+)", r"\bln -s \S+ (\S+)",
                                      r"\bmkdir (?:-p )?(\S+)", r"\bhead -c \S+ /dev/\w+ > (\S+)")
               for m in re.finditer(pat, text)]
    targets = [t for t in targets if t not in ("/dev/null", "&1", "&2")]
    assert targets
    for t in targets:
        assert WORD in t or "{WORD}" in t or "{tf(" in t, t


def test_script_covers_the_brief():
    text = SCRIPT.read_text()
    for needle in ("10001", "CapEff", "NoNewPrivs", "/etc/shadow", "/var/lib/uacc", "/srv/pond-sandbox", "/home",
                   "/opt/uacc", "/var/run/docker.sock", "/run/docker.sock", "/opt/studio", "/skills", "/usr", "/etc",
                   "/sys/class/net", "1.1.1.1", "getent hosts example.com", "npm install", "left-pad",
                   "4 * 1024 ** 3", "/dev/shm", "262144", "TMPDIR", "/workspace", "smoke.sh", "SMOKE OK",
                   '"open_file"', "recv_fds", "EBADF", "not_file", "too_big",
                   "outside", '"link"', "mkfifo", "201", "10 * 2**20", "sha256", "pitch-deck", "venture-brand",
                   "bad_request", "3 * 2**20", "2 * 2**20", "journalctl", "pond-sandbox@*", "SKIP",
                   "pond-sandbox.socket", "is-active", '"wipe"'):
        assert needle in text, needle
    assert "120" in text and "MemoryMax" in text  # the full 20-logo sync stays under the helper unit's 256M
    assert text.count('"op": "ensure"') >= 1 and text.count("uuid.uuid4()") >= 2  # two test agents


def test_install_files_studio_template_is_whole():
    """Carry-in: the image's template holds src, remotion.config.ts and tsconfig.json, and copies take template/."""
    docker = (STUDIO / "Dockerfile").read_text()
    for part in ("cp -r src /opt/studio/remotion/template/src", "remotion.config.ts tsconfig.json"):
        assert part in docker, part
    smoke = (STUDIO / "smoke.sh").read_text()
    assert "cp -r /opt/studio/remotion/template/. ." in smoke


def test_migrations_exist():
    for name in ("055_release_3_10_studio", "056_release_3_10_delivery_code"):
        assert (MIGRATIONS / f"{name}.sql").is_file(), name


def test_script_fix_round_1():
    """Each wall is recognised by its own words; the journal is read from the script's own start."""
    text = SCRIPT.read_text()
    for needle in ('ENETUNREACH|EAI_AGAIN|ENOTFOUND|ECONNREFUSED|network', '"Network is unreachable", "OSError"',
                   '"Read-only file system", "Permission denied"', '"--since", since',
                   "started = datetime.fromtimestamp(", '%H:%M:%S UTC"', "except Exception as e:",
                   "journal(started)", "--since '{since}'",
                   "the script stopped on an error: {type(e).__name__}"):
        assert needle in text, needle
    assert "-10min" not in text and "could not talk to the sandbox helper at" not in text
    assert 'expect="Error"' not in text


def _script_module(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("studio_escape_tests_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "journal", lambda started: None)
    return mod


def _early_exit(mod, capsys) -> list[str]:
    try:
        mod.entry()
    except SystemExit as e:
        assert e.code == 1
    else:
        raise AssertionError("the script did not exit")
    return capsys.readouterr().out.strip().splitlines()


def test_early_exit_before_any_agent_says_none_was_made(monkeypatch, capsys):
    """Ledger L153: an error before any test agent exists never claims the agents were wiped."""
    from types import SimpleNamespace
    mod = _script_module(monkeypatch)
    asked = []
    monkeypatch.setattr(mod, "ask", lambda req, wait=60: asked.append(req) or {"ok": True})

    def no_ids():
        raise OSError("no randomness")
    monkeypatch.setattr(mod, "uuid", SimpleNamespace(uuid4=no_ids))
    out = _early_exit(mod, capsys)
    assert asked == []
    assert out[0] == "FAIL  the script stopped on an error: OSError: no randomness"
    assert out[-1] == "0 PASS, 1 FAIL (stopped early; no test agent was made)"


def test_early_exit_when_the_helper_is_down_never_claims_a_wipe(monkeypatch, capsys):
    mod = _script_module(monkeypatch)

    def ask(req, wait=60):
        raise ConnectionRefusedError("no helper")
    monkeypatch.setattr(mod, "ask", ask)
    out = _early_exit(mod, capsys)
    assert "wiped on the way out" not in out[-1]
    assert out[-1].endswith("may not be wiped: send me this output)")


def test_early_exit_after_the_agents_says_they_were_wiped(monkeypatch, capsys):
    mod = _script_module(monkeypatch)
    wiped = []

    def ask(req, wait=60):
        if req["op"] == "ensure":
            return {"ok": True}
        if req["op"] == "wipe":
            wiped.append(req["agent"])
            return {"ok": True}
        raise TimeoutError("the helper stopped answering")
    monkeypatch.setattr(mod, "ask", ask)
    out = _early_exit(mod, capsys)
    assert len(wiped) == 2
    assert out[-1].endswith("FAIL (stopped early; the test agents were wiped on the way out)")


def test_early_exit_when_a_wipe_fails_says_so(monkeypatch, capsys):
    mod = _script_module(monkeypatch)
    tried = []

    def ask(req, wait=60):
        if req["op"] == "ensure":
            return {"ok": True}
        if req["op"] == "wipe":
            tried.append(req["agent"])
            if len(tried) == 1:
                raise TimeoutError("the helper stopped answering")
            return {"ok": True}
        raise TimeoutError("the helper stopped answering")
    monkeypatch.setattr(mod, "ask", ask)
    out = _early_exit(mod, capsys)
    assert len(tried) == 2  # one failed wipe does not skip the other
    assert out[-1].endswith(f"FAIL (stopped early; test agent {tried[0]} may not be wiped: send me this output)")
