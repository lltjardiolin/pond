"""Release 3.1 Task 1: the extraction child (uacc.extract) and its sandbox (uacc.attachments.extract_child).
Samples are generated in tests/samples.py; Review Focus 1 is the bad-file corpus at the end."""
import asyncio
import json
import os
import socket
import sys
import time
import zipfile

import pytest

from uacc import attachments, extract
from uacc.extract import Unreadable

from . import samples


# --- each kind extracts (in-process) -----------------------------------------------------------------------------

def test_pdf_text_and_pages():
    out = extract.run("pdf", samples.pdf(["First page text", "Second page text"]))
    assert "First page text" in out["text"] and "Second page text" in out["text"]
    assert out["pages"] == 2 and out["cut"] is False


def test_docx_body_and_header():
    out = extract.run("docx", samples.docx(["Para one", "Para two"], header="Letterhead"))
    assert out["text"].splitlines()[:3] == ["Letterhead", "Para one", "Para two"]
    assert out["cut"] is False


def test_xlsx_cached_values_only_tab_separated():
    data = samples.xlsx([[["Name", "Amount"], ["Rent", 1200]], [["Other", 7]]], formula=True)
    out = extract.run("xlsx", data)
    assert "Name\tAmount\t42" in out["text"]  # the formula's cached value
    assert "Rent\t1200" in out["text"] and "Other\t7" in out["text"]
    assert "SECRETFORMULA" not in out["text"]
    assert out["pages"] == 2 and out["rows"] == 3  # pages = sheets for XLSX


def test_plain_text_kinds():
    assert extract.run("txt", "﻿hello\r\nworld".encode("utf-8-sig"))["text"] == "hello\nworld"
    assert extract.run("txt", "café".encode("latin-1"))["text"] == "café"  # Latin-1 fallback
    assert extract.run("md", b"# Title\n\nbody")["text"].startswith("# Title")
    out = extract.run("csv", b"a,b\n1,2\n3,4\n")
    assert out["rows"] == 3 and "1,2" in out["text"]
    # control and bidi format characters are stripped
    assert extract.run("txt", "a\x07b‮c".encode())["text"] == "abc"


def test_images_header_only():
    assert extract.run("png", samples.png(1920, 1080)) == {"text": "", "cut": False, "width": 1920, "height": 1080}
    assert extract.run("jpg", samples.jpg(640, 480))["width"] == 640
    assert extract.run("jpg", samples.jpg(640, 480))["height"] == 480
    with pytest.raises(Unreadable, match="40 megapixels"):
        extract.run("png", samples.png(10_000, 5_000))  # 50 MP in a tiny file
    with pytest.raises(Unreadable):
        extract.run("png", b"\x89PNG\r\n\x1a\n" + b"\0" * 4)


def test_text_is_cut_at_60000():
    out = extract.run("txt", b"x" * 70_000)
    assert out["cut"] is True and len(out["text"]) == extract.TEXT_CHARS
    many = samples.docx(["word " * 2000] * 40, compression=zipfile.ZIP_STORED)
    out = extract.run("docx", many)
    assert out["cut"] is True and len(out["text"]) <= extract.TEXT_CHARS


# --- refusals (in-process) ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("make, reason", [
    (samples.macro_docx, extract.MACROS),
    (samples.embedded_docx, extract.MACROS),
    (samples.entity_docx, extract.DAMAGED),
    (samples.deep_docx, extract.DAMAGED),
    (samples.zip_bomb_docx, extract.TOO_BIG),
    (samples.lying_zip, extract.DAMAGED),
    (samples.traversal_zip, extract.DAMAGED),
])
def test_docx_refusals(make, reason):
    with pytest.raises(Unreadable) as exc:
        extract.run("docx", make())
    assert str(exc.value) == reason


def test_macro_content_type_alone_refuses():
    data = samples.docx(["x"], content_types=samples.CT_DOCM)
    with pytest.raises(Unreadable, match="macros"):
        extract.run("docx", data)


def test_pdf_refusals():
    with pytest.raises(Unreadable, match="password protected"):
        extract.run("pdf", samples.encrypted_pdf("open-sesame"))
    with pytest.raises(Unreadable):
        extract.run("pdf", samples.pdf(["Some text here"])[:60])  # truncated


def test_owner_password_only_pdf_is_read():
    out = extract.run("pdf", samples.encrypted_pdf("", text="Bank statement"))
    assert "Bank statement" in out["text"]


def test_compression_ratio_only_bites_above_1_mib():
    small = samples.repetitive_docx()
    assert len(small) < 10_000  # a few KB on disk, well over 100:1 inside
    assert "quick brown fox" in extract.run("docx", small)["text"]
    with pytest.raises(Unreadable, match="too big"):
        extract.run("docx", samples.zip_bomb_docx())  # one member over 1 MiB at a huge ratio
    with pytest.raises(Unreadable, match="too big"):
        extract.run("docx", samples.many_small_bombs())  # every member small, the archive total is the bomb


def test_big_plain_text_is_cut_before_cleaning():
    t0 = time.process_time()
    out = extract.run("txt", ("abc\u202e" * 1_500_000).encode())  # 9 MB, every 4th character stripped
    assert out["cut"] is True and len(out["text"]) == extract.TEXT_CHARS and "\u202e" not in out["text"]
    assert time.process_time() - t0 < 0.5


def test_zip_member_cap():
    many = samples.zip_of({"[Content_Types].xml": samples.CT_DOCX, **{f"m{i}": "x" for i in range(2001)}})
    with pytest.raises(Unreadable, match="too big"):
        extract.run("docx", many)


def test_sniff_magic_bytes():
    assert attachments.sniff("pdf", samples.pdf())
    assert attachments.sniff("docx", samples.docx())
    assert attachments.sniff("png", samples.png()) and attachments.sniff("jpg", samples.jpg())
    assert attachments.sniff("txt", b"plain words")
    assert not attachments.sniff("txt", samples.pdf())  # a PDF named .txt
    assert not attachments.sniff("pdf", b"not a pdf")
    assert not attachments.sniff("png", samples.jpg())
    assert not attachments.sniff("csv", b"a\x00b")
    assert not attachments.sniff("md", samples.docx())  # a ZIP named .md
    assert not attachments.sniff("docx", samples.zip_of({"a.txt": "plain zip"}))  # any ZIP named .docx
    assert not attachments.sniff("docx", samples.xlsx())  # a workbook named .docx
    assert not attachments.sniff("xlsx", samples.docx())
    assert attachments.sniff("xlsx", samples.xlsx())


# --- the child process -------------------------------------------------------------------------------------------

async def test_child_reads_each_kind():
    cases = {"pdf": samples.pdf(["Child PDF"]), "docx": samples.docx(["Child DOCX"]), "txt": b"Child TXT",
             "md": b"# Child MD", "csv": b"a,b\n1,2", "xlsx": samples.xlsx(), "png": samples.png(), "jpg": samples.jpg()}
    for kind, data in cases.items():
        out = await attachments.extract_child(kind, data)
        assert out["status"] == "read", (kind, out)
    out = await attachments.extract_child("pdf", samples.pdf(["Child PDF"]))
    assert "Child PDF" in out["text"] and out["pages"] == 1


async def test_review_focus_1_bad_corpus_ends_unreadable_within_timeout():
    corpus = [("docx", samples.zip_bomb_docx()), ("docx", samples.entity_docx()), ("docx", samples.deep_docx()),
              ("pdf", samples.pdf(["Truncated"])[:70]), ("docx", samples.macro_docx()), ("docx", samples.lying_zip()),
              ("pdf", b"%PDF-1.4\n" + b"1 0 obj << /Kids [1 0 R] /Type /Pages >> endobj\n" * 50)]
    for kind, data in corpus:
        t0 = time.monotonic()
        out = await attachments.extract_child(kind, data)
        assert out["status"] == "unreadable", (kind, out)
        assert out["error"] and len(out["error"]) <= 80
        assert time.monotonic() - t0 < attachments.CHILD_TIMEOUT_S


async def test_child_cut_status():
    out = await attachments.extract_child("txt", b"y" * 70_000)
    assert out["status"] == "cut" and len(out["text"]) == extract.TEXT_CHARS


def _child(monkeypatch, tmp_path, run_body: str):
    """The real extract.main() (own rlimits, Landlock, JSON out) with extract.run replaced by `run_body`, so the
    sandbox is exercised exactly as the app starts it."""
    path = tmp_path / "child.py"
    path.write_text(
        "import importlib.util, json, os, socket, sys\n"
        f"spec = importlib.util.spec_from_file_location('extract', {str(attachments.EXTRACT_FILE)!r})\n"
        "extract = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(extract)\n"
        "def run(kind, data):\n" + "".join(f"    {line}\n" for line in run_body.splitlines()) +
        "extract.run = run\nextract.main()\n")
    monkeypatch.setattr(attachments, "child_argv", lambda kind: [sys.executable, "-I", "-P", str(path), kind])


def _raw(monkeypatch, tmp_path, code: str):
    """A child that is not our extractor at all (garbage output, odd exits)."""
    path = tmp_path / "raw.py"
    path.write_text(code)
    monkeypatch.setattr(attachments, "child_argv", lambda kind: [sys.executable, "-I", "-P", str(path), kind])


async def test_child_wall_clock_timeout(monkeypatch, tmp_path):
    _child(monkeypatch, tmp_path, "import time\ntime.sleep(60)")
    monkeypatch.setattr(attachments, "CHILD_TIMEOUT_S", 1)
    t0 = time.monotonic()
    out = await attachments.extract_child("txt", b"x")
    assert out["status"] == "unreadable" and out["error"] == "took too long"
    assert time.monotonic() - t0 < 5


async def test_child_cpu_limit(monkeypatch, tmp_path):
    _child(monkeypatch, tmp_path, "while True:\n    pass")
    t0 = time.monotonic()
    out = await attachments.extract_child("txt", b"x")
    assert out["status"] == "unreadable" and out["error"] == "took too long"
    assert time.monotonic() - t0 < 10  # killed by RLIMIT_CPU (2 s), well before the 20 s wall clock


async def test_child_memory_limit(monkeypatch, tmp_path):
    _child(monkeypatch, tmp_path, "b = bytearray(1024 * 1024 * 1024)\nreturn {'text': 'big', 'cut': False}")
    out = await attachments.extract_child("txt", b"x")
    assert out["status"] == "unreadable" and out["error"] == "too big"


PROBE = """import resource, tempfile
seen = {'env': dict(os.environ), 'isolated': sys.flags.isolated, 'safe_path': sys.flags.safe_path,
        'as': resource.getrlimit(resource.RLIMIT_AS)[0], 'cpu': resource.getrlimit(resource.RLIMIT_CPU)[0],
        'fsize': resource.getrlimit(resource.RLIMIT_FSIZE)[0], 'sid': os.getsid(0) == os.getpid()}
def attempt(name, fn):
    try:
        fn()
        seen[name] = 'allowed'
    except OSError as exc:
        seen[name] = 'denied'
secret, port, home, unix_path = data.decode().split('|')
attempt('secret', lambda: open(secret).read())
attempt('secret_dir', lambda: os.listdir(os.path.dirname(secret)))
attempt('etc', lambda: open('/etc/hostname').read())
attempt('home', lambda: os.listdir(home))
attempt('write', lambda: open(os.path.join(os.path.dirname(secret), 'new'), 'w'))
attempt('connect', lambda: socket.create_connection(('127.0.0.1', int(port)), timeout=2).close())
def bind():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    s.listen()
    s.close()
attempt('bind', bind)
def unix():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(unix_path)
    s.close()
attempt('unix', unix)
attempt('udp', lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).close())
attempt('socketpair', lambda: [x.close() for x in socket.socketpair()])
import tomllib  # the standard library stays readable
seen['stdlib'] = 'allowed'
return {'text': json.dumps(seen), 'cut': False}"""


async def _probe(monkeypatch, tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "master.key").write_text("TOP-SECRET")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    unix_path = str(tmp_path / "db.sock")  # stands in for PostgreSQL's peer-auth socket and the OpenClaw socket
    unix_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    unix_listener.bind(unix_path)
    unix_listener.listen()
    try:
        _child(monkeypatch, tmp_path, PROBE)
        monkeypatch.setenv("UACC_SECRET_PROBE", "leak")
        payload = (f"{secrets / 'master.key'}|{listener.getsockname()[1]}|{os.path.expanduser('~')}|"
                   f"{unix_path}").encode()
        out = await attachments.extract_child("txt", payload)
    finally:
        listener.close()
        unix_listener.close()
    assert out["status"] == "read", out
    return json.loads(out["text"])


def _assert_sandboxed(seen):
    assert "UACC_SECRET_PROBE" not in seen["env"] and set(seen["env"]) <= {"LC_CTYPE"}
    assert seen["isolated"] == 1 and seen["safe_path"] is True
    assert seen["as"] == attachments.CHILD_AS_BYTES and seen["cpu"] == attachments.CHILD_CPU_S
    assert seen["fsize"] == 0 and seen["sid"] is True
    # Landlock (this kernel has it): no file outside the interpreter's own, no TCP
    assert seen["secret"] == seen["secret_dir"] == seen["etc"] == seen["home"] == seen["write"] == "denied", seen
    assert seen["connect"] == seen["bind"] == "denied", seen
    # seccomp: no socket of any kind, so no Unix socket either (Landlock ABI 4 does not cover those)
    assert seen["unix"] == seen["udp"] == seen["socketpair"] == "denied", seen
    assert seen["stdlib"] == "allowed"


async def test_child_environment_limits_and_landlock(monkeypatch, tmp_path):
    _assert_sandboxed(await _probe(monkeypatch, tmp_path))


def test_child_sandbox_under_uvloop(monkeypatch, tmp_path):
    """Production runs uvicorn on uvloop, whose subprocess path (start_new_session, fds) differs from asyncio's."""
    import uvloop
    _assert_sandboxed(uvloop.run(_probe(monkeypatch, tmp_path)))
    monkeypatch.undo()  # the real extractor from here on

    async def corpus():
        assert (await attachments.extract_child("pdf", samples.pdf(["On uvloop"])))["status"] == "read"
        assert (await attachments.extract_child("docx", samples.docx(["On uvloop"])))["status"] == "read"
        assert (await attachments.extract_child("xlsx", samples.xlsx()))["status"] == "read"
        assert (await attachments.extract_child("docx", samples.zip_bomb_docx()))["status"] == "unreadable"
    uvloop.run(corpus())


async def test_real_extractor_reports_the_sandbox(monkeypatch):
    seen = {}
    real = attachments.json.loads

    def spy(raw):
        out = real(raw)
        seen.update(out)
        return out
    monkeypatch.setattr(attachments.json, "loads", spy)
    await attachments.extract_child("txt", b"hello")
    assert seen["sandbox"] is True and seen["seccomp"] is True


async def test_seccomp_failure_fails_closed(monkeypatch, tmp_path):
    path = tmp_path / "child.py"
    path.write_text(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('extract', {str(attachments.EXTRACT_FILE)!r})\n"
        "extract = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(extract)\n"
        "def broken():\n    raise OSError('no seccomp here')\n"
        "def run(kind, data):\n    return {'text': 'read without the filter', 'cut': False}\n"
        "extract.install_seccomp = broken\nextract.run = run\nextract.main()\n")
    monkeypatch.setattr(attachments, "child_argv", lambda kind: [sys.executable, "-I", "-P", str(path), kind])
    out = await attachments.extract_child("txt", b"x")
    assert out["status"] == "unreadable" and out["error"] == "could not be read" and out["text"] == ""


def _bpf(prog, arch, nr):
    """A tiny classic-BPF interpreter for the filter's four instruction kinds."""
    acc, pc = 0, 0
    while True:
        code, jt, jf, k = prog[pc]
        if code == 0x20:
            acc = arch if k == 4 else nr
            pc += 1
        elif code == 0x15:
            pc += 1 + (jt if acc == k else jf)
        elif code == 0x35:
            pc += 1 + (jt if acc >= k else jf)
        else:
            return k


def test_seccomp_program():
    prog = extract.seccomp_program()
    x86 = 0xC000003E
    for nr in (41, 42, 43, 49, 53, 288, 425, 426, 427):  # socket, connect, accept, bind, socketpair, accept4, io_uring
        assert _bpf(prog, x86, nr) == 0x00050001  # EPERM
    for nr in (0, 1, 3, 9, 60, 231, 257):  # read, write, close, mmap, exit, exit_group, openat
        assert _bpf(prog, x86, nr) == 0x7FFF0000
    assert _bpf(prog, 0x40000003, 0) == 0x80000000  # i386: killed
    assert _bpf(prog, x86, 0x40000000 + 41) == 0x80000000  # x32: killed


def test_seccomp_also_denies_signals_tracing_and_namespaces():
    """Task 1 review R-2: kill, tkill, ptrace, unshare, setns and mount return EPERM; tgkill (abort) still runs."""
    prog = extract.seccomp_program()
    x86 = 0xC000003E
    for nr in (62, 200, 101, 272, 308, 165):
        assert nr in extract.DENIED_SYSCALLS
        assert _bpf(prog, x86, nr) == 0x00050001
    assert _bpf(prog, x86, 234) == 0x7FFF0000  # tgkill
    for nr in (41, 42, 43, 49, 53, 288, 425, 426, 427):
        assert _bpf(prog, x86, nr) == 0x00050001


async def test_child_cannot_signal_or_trace_another_process(monkeypatch, tmp_path):
    """The real filter in a child: kill(2) on another process and unshare(2) fail with EPERM."""
    path = tmp_path / "child.py"
    path.write_text(
        "import importlib.util, json, os, sys, ctypes\n"
        f"spec = importlib.util.spec_from_file_location('extract', {str(attachments.EXTRACT_FILE)!r})\n"
        "extract = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(extract)\n"
        "def run(kind, data):\n"
        "    out = {}\n"
        "    try:\n        os.kill(int(data), 0)\n        out['kill'] = 'allowed'\n"
        "    except PermissionError:\n        out['kill'] = 'denied'\n"
        "    except OSError as e:\n        out['kill'] = str(e)\n"
        "    libc = ctypes.CDLL(None, use_errno=True)\n"
        "    out['unshare'] = 'denied' if libc.unshare(0) != 0 and ctypes.get_errno() == 1 else 'allowed'\n"
        "    return {'text': json.dumps(out), 'cut': False}\n"
        "extract.run = run\nextract.main()\n")
    monkeypatch.setattr(attachments, "child_argv", lambda kind: [sys.executable, "-I", "-P", str(path), kind])
    out = await attachments.extract_child("txt", str(os.getpid()).encode())
    assert out["status"] == "read", out
    assert json.loads(out["text"]) == {"kill": "denied", "unshare": "denied"}


async def test_no_seccomp_logs_once(monkeypatch, tmp_path, caplog):
    """Task 1 review R-1: a child reporting seccomp false is unreadable and logged once, like Landlock."""
    _raw(monkeypatch, tmp_path, "import json\nprint(json.dumps({'ok': False, 'error': 'could not be read', "
                                "'sandbox': True, 'seccomp': False}))\n")
    monkeypatch.setattr(attachments, "_no_seccomp_logged", False)
    with caplog.at_level("WARNING", logger="uacc.attachments"):
        assert (await attachments.extract_child("txt", b"x"))["status"] == "unreadable"
        assert (await attachments.extract_child("txt", b"x"))["status"] == "unreadable"
    assert sum("seccomp" in r.message for r in caplog.records) == 1


async def test_no_landlock_logs_once_and_still_extracts(monkeypatch, tmp_path, caplog):
    _raw(monkeypatch, tmp_path, "import json\nprint(json.dumps({'ok': True, 'text': 'x', 'cut': False, "
                                "'sandbox': False}))\n")
    monkeypatch.setattr(attachments, "_no_sandbox_logged", False)
    with caplog.at_level("WARNING", logger="uacc.attachments"):
        assert (await attachments.extract_child("txt", b"x"))["status"] == "read"
        assert (await attachments.extract_child("txt", b"x"))["status"] == "read"
    assert sum("Landlock" in r.message for r in caplog.records) == 1


async def test_child_garbage_output_is_unreadable(monkeypatch, tmp_path):
    _raw(monkeypatch, tmp_path, "print('not json')\n")
    assert (await attachments.extract_child("txt", b"x"))["status"] == "unreadable"
    _raw(monkeypatch, tmp_path, "import sys\nsys.exit(3)\n")
    assert (await attachments.extract_child("txt", b"x"))["status"] == "unreadable"


async def test_child_error_text_is_whitelisted(monkeypatch, tmp_path):
    _raw(monkeypatch, tmp_path, "import json\nprint(json.dumps({'ok': False, 'error': 'master key: TOP-SECRET'}))\n")
    assert (await attachments.extract_child("txt", b"x"))["error"] == "could not be read"
    _raw(monkeypatch, tmp_path, "import json\nprint(json.dumps({'ok': False, 'error': 'password protected'}))\n")
    assert (await attachments.extract_child("txt", b"x"))["error"] == "password protected"


def test_real_child_argv_runs_the_file_isolated():
    argv = attachments.child_argv("pdf")
    assert argv[:3] == [sys.executable, "-I", "-P"] and argv[3].endswith("uacc/extract.py") and argv[4] == "pdf"


async def test_child_does_not_block_the_loop():
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1
    t = asyncio.create_task(ticker())
    await attachments.extract_child("pdf", samples.pdf(["x"]))
    t.cancel()
    assert ticks > 0
