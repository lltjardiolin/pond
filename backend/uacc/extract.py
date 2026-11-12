"""Release 3.1: text extraction from a Chat attachment, run as a sandboxed child process.

The parent (uacc.attachments) runs this file as `python -I -P <this file> <kind>` with an empty environment, the
file on stdin, its own session and a 20 s wall-clock timeout. Before reading its input, main() sets its own
resource limits (512 MB address space, 2 CPU seconds, no file writes, no core dumps, 64 descriptors) and a Landlock
sandbox (read-only access to the standard library and the venv's site-packages, nothing else on the filesystem, no
TCP bind or connect; skipped with "sandbox": false where the kernel lacks Landlock) and a seccomp-bpf filter that
makes socket, socketpair, connect, bind, accept/accept4 and io_uring fail with EPERM (any other architecture is
killed); if the filter cannot be installed the file is not read at all. It writes one JSON object:
    {"ok": true, "text": ..., "cut": bool, "pages"?: n, "rows"?: n, "width"?: n, "height"?: n, "sandbox": bool}
    {"ok": false, "error": "<one of REASONS>", "sandbox": bool}

Only the standard library and pypdf are imported (this file must not import uacc: the production venv does not
install the project, and -I keeps the working directory and PYTHONPATH off sys.path). Nothing here opens a network
connection, follows a link, reads a relationship part or runs embedded content. Every input is hostile:
- ZIP (DOCX/XLSX): 2,000 members, 50 MB per member, 200 MB in total, compression ratio 100 (on members over 1 MiB
  and on the archive total once it is over 1 MiB), no absolute or `..`
  names; reads are bounded, so a member that lies about its size is cut off at the cap. Macros (vbaProject.bin, a
  macro-enabled content type) and embedded objects (embeddings/, oleObject) refuse the whole file.
- XML: any DOCTYPE or ENTITY declaration refuses the part (no entity expansion at all), non-UTF-8 XML is refused,
  nesting deeper than 256 is refused; parsing is streamed and elements are cleared as they end.
- PDF: pypdf, text only; encrypted with a user password = "password protected" (owner-password-only files are
  read); at most 300 pages.
- XLSX: cached values only (formulas are never read), 50 sheets x 5,000 rows, 200 columns.
- PNG/JPG: only the header is parsed, for the dimensions (40 megapixels max).
- Text: 60,000 characters per file; past that the result is cut.
"""
import io
import json
import os
import re
import sys
import unicodedata
import zipfile
from xml.etree.ElementTree import ParseError, XMLPullParser

KINDS = ("pdf", "docx", "txt", "md", "csv", "xlsx", "png", "jpg")
TEXT_CHARS = 60_000
PDF_PAGES = 300
XLSX_SHEETS = 50
XLSX_ROWS = 5_000
XLSX_COLS = 200
ZIP_MEMBERS = 2_000
ZIP_MEMBER_BYTES = 50 * 1024 * 1024
ZIP_TOTAL_BYTES = 200 * 1024 * 1024
ZIP_RATIO = 100
XML_DEPTH = 256
MAX_PIXELS = 40_000_000
INPUT_BYTES = 10 * 1024 * 1024

ZIP_RATIO_FLOOR = 1024 * 1024  # the ratio is checked only on members (and archives) bigger than this
# the child's own limits, set by main() before it reads anything (uacc.attachments re-exports them)
CHILD_AS_BYTES = 512 * 1024 * 1024
CHILD_CPU_S = 2
CHILD_NOFILE = 64

MACROS = "contains macros or embedded files"
NO_TEXT = "no readable text"
DAMAGED = "damaged or not a valid file"
TOO_BIG = "too big"
PASSWORD = "password protected"
EMPTY = "empty file"
IMAGE_TOO_LARGE = "image too large (over 40 megapixels)"
UNSUPPORTED = "this file type is not supported"
COULD_NOT = "could not be read"
TOOK_TOO_LONG = "took too long"
# Every reason a chip can show. The parent keeps a child's error only when it is one of these, so a child that
# misbehaved cannot put free text on a chip or into a prompt.
REASONS = frozenset({MACROS, NO_TEXT, DAMAGED, TOO_BIG, PASSWORD, EMPTY, IMAGE_TOO_LARGE, UNSUPPORTED, COULD_NOT,
                     TOOK_TOO_LONG})


class Unreadable(Exception):
    """The file cannot be read; the message is the short reason shown on the chip ("Couldn't read: <reason>")."""


# --- text helpers -------------------------------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def clean(text: str) -> str:
    """Line endings normalised; control characters (except tab and newline) and format characters such as the
    right-to-left override removed."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cf")


class _Text:
    """Collects text up to TEXT_CHARS; `full` once the cap is reached (the caller stops and the result is cut)."""

    def __init__(self):
        self.parts: list[str] = []
        self.size = 0
        self.cut = False

    @property
    def full(self) -> bool:
        return self.cut

    def add(self, s: str) -> None:
        if self.cut or not s:
            return
        room = TEXT_CHARS - self.size
        if len(s) > room:
            s = s[:room]
            self.cut = True
        self.parts.append(s)
        self.size += len(s)

    def value(self) -> str:
        out = clean("".join(self.parts))
        out = re.sub(r"\n{3,}", "\n\n", out).strip()
        return out[:TEXT_CHARS]


# --- plain text ---------------------------------------------------------------------------------------------------

def decode_text(data: bytes) -> str:
    """UTF-8 (a BOM is allowed), else Latin-1."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _plain(kind: str, data: bytes) -> dict:
    if b"\x00" in data:
        raise Unreadable(DAMAGED)
    raw = decode_text(data)
    # cut before cleaning: clean() costs per character and only the first 60,000 survive anyway (the margin covers
    # control characters that clean() removes)
    text = clean(raw[:TEXT_CHARS * 2])
    cut = len(raw) > TEXT_CHARS * 2 or len(text) > TEXT_CHARS
    text = text[:TEXT_CHARS]
    if not text.strip():
        raise Unreadable(EMPTY)
    out = {"text": text, "cut": cut}
    if kind == "csv":
        out["rows"] = sum(1 for line in text.split("\n") if line.strip())
    return out


# --- ZIP containers -----------------------------------------------------------------------------------------------

def open_zip(data: bytes) -> zipfile.ZipFile:
    """The archive after the container checks; raises Unreadable on any of them."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError, OSError):
        raise Unreadable(DAMAGED) from None
    if len(infos) > ZIP_MEMBERS:
        raise Unreadable(TOO_BIG)
    total = packed = 0
    for info in infos:
        name = info.filename
        parts = name.replace("\\", "/").split("/")
        if name.startswith(("/", "\\")) or ".." in parts or re.match(r"^[A-Za-z]:", name) or "\x00" in name:
            raise Unreadable(DAMAGED)
        low = name.lower()
        if low.endswith("vbaproject.bin") or "embeddings/" in low or "oleobject" in low or "activex" in low:
            raise Unreadable(MACROS)
        if info.flag_bits & 0x1:  # an encrypted member
            raise Unreadable(PASSWORD)
        if info.file_size > ZIP_MEMBER_BYTES:
            raise Unreadable(TOO_BIG)
        # Repetitive Office XML easily passes 100:1 on small parts, so the ratio applies only above 1 MiB (smaller
        # parts are bounded by the caps and the bounded reads anyway)
        if info.file_size > ZIP_RATIO_FLOOR and (info.compress_size == 0
                                                 or info.file_size / info.compress_size > ZIP_RATIO):
            raise Unreadable(TOO_BIG)
        total += info.file_size
        packed += info.compress_size
        if total > ZIP_TOTAL_BYTES:
            raise Unreadable(TOO_BIG)
    if total > ZIP_RATIO_FLOOR and (packed == 0 or total / packed > ZIP_RATIO):
        raise Unreadable(TOO_BIG)
    return zf


def read_member(zf: zipfile.ZipFile, name: str) -> bytes:
    """A member's bytes, bounded: a member that inflates past its declared size or the cap is refused."""
    info = zf.getinfo(name)
    limit = min(info.file_size, ZIP_MEMBER_BYTES)
    try:
        with zf.open(info) as f:
            out = f.read(limit + 1)
    except (zipfile.BadZipFile, NotImplementedError, ValueError, EOFError, OSError, RuntimeError):
        raise Unreadable(DAMAGED) from None
    if len(out) > limit:
        raise Unreadable(TOO_BIG)
    return out


def _content_types(zf: zipfile.ZipFile) -> bytes:
    names = {i.filename for i in zf.infolist()}
    if "[Content_Types].xml" not in names:
        raise Unreadable(DAMAGED)
    ct = read_member(zf, "[Content_Types].xml")
    if b"macroenabled" in ct.lower() or b"vbaproject" in ct.lower() or b"oleobject" in ct.lower():
        raise Unreadable(MACROS)
    return ct


_DECL = re.compile(rb"<!\s*(doctype|entity)", re.I)


def iter_xml(data: bytes):
    """(event, element, depth) for each start/end of a part, streamed. A DOCTYPE or ENTITY declaration, a UTF-16/32
    part, nesting past XML_DEPTH or malformed XML refuses the file. An element must not be used after its end."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in data:
        raise Unreadable(DAMAGED)
    if _DECL.search(data):
        raise Unreadable(DAMAGED)
    parser = XMLPullParser(events=("start", "end"))
    depth = 0
    step = 1 << 16
    try:
        for i in range(0, len(data) or 1, step):
            parser.feed(data[i:i + step])
            for event, el in parser.read_events():
                if event == "start":
                    depth += 1
                    if depth > XML_DEPTH:
                        raise Unreadable(DAMAGED)
                    yield event, el, depth
                else:
                    yield event, el, depth
                    depth -= 1
                    el.clear()
        parser.close()
        for event, el in parser.read_events():
            yield event, el, depth
    except ParseError:
        raise Unreadable(DAMAGED) from None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


# --- DOCX ---------------------------------------------------------------------------------------------------------

def _docx_part(data: bytes, out: _Text) -> None:
    for event, el, _depth in iter_xml(data):
        if out.full:
            return
        if event != "end":
            continue
        tag = _local(el.tag)
        if tag == "t":
            out.add(el.text or "")
        elif tag == "tab":
            out.add("\t")
        elif tag in ("br", "cr"):
            out.add("\n")
        elif tag == "p":
            out.add("\n")


def _docx(data: bytes) -> dict:
    zf = open_zip(data)
    _content_types(zf)
    names = [i.filename for i in zf.infolist()]
    if "word/document.xml" not in names:
        raise Unreadable(DAMAGED)

    def num(n):
        m = re.search(r"(\d+)\.xml$", n)
        return int(m.group(1)) if m else 0
    headers = sorted((n for n in names if re.fullmatch(r"word/header\d*\.xml", n)), key=num)
    footers = sorted((n for n in names if re.fullmatch(r"word/footer\d*\.xml", n)), key=num)
    out = _Text()
    for name in headers:
        _docx_part(read_member(zf, name), out)
    _docx_part(read_member(zf, "word/document.xml"), out)
    for name in footers:
        _docx_part(read_member(zf, name), out)
    text = out.value()
    if not text:
        raise Unreadable(NO_TEXT)
    return {"text": text, "cut": out.cut}


# --- XLSX ---------------------------------------------------------------------------------------------------------

def _shared_strings(data: bytes) -> list[str]:
    strings: list[str] = []
    buf: list[str] = []
    size = 0
    in_rph = 0
    for event, el, _depth in iter_xml(data):
        tag = _local(el.tag)
        if tag == "rPh":  # phonetic runs are not part of the value
            in_rph += 1 if event == "start" else -1
            continue
        if event != "end":
            continue
        if tag == "t" and not in_rph:
            s = el.text or ""
            buf.append(s)
            size += len(s)
        elif tag == "si":
            strings.append("".join(buf)[:TEXT_CHARS])
            buf = []
        if size > ZIP_MEMBER_BYTES:
            raise Unreadable(TOO_BIG)
    return strings


_REF = re.compile(r"^([A-Z]{1,3})\d+$")


def _col(ref: str | None, fallback: int) -> int:
    m = _REF.match(ref or "")
    if not m:
        return fallback
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _sheet(data: bytes, strings: list[str], out: _Text, cut: list[bool]) -> int:
    """Append one sheet's rows (tab-separated cached values); returns the number of rows read."""
    rows = 0
    row: dict[int, str] = {}
    cell_type, cell_ref, value, inline = None, None, None, []
    next_col = 0
    for event, el, _depth in iter_xml(data):
        if out.full:
            break
        tag = _local(el.tag)
        if event == "start":
            if tag == "c":
                cell_type, cell_ref, value, inline = el.get("t"), el.get("r"), None, []
            elif tag == "row":
                row, next_col = {}, 0
            continue
        if tag == "v":
            value = el.text or ""
        elif tag == "t":
            inline.append(el.text or "")
        elif tag == "c":
            if cell_type == "s":
                try:
                    text = strings[int(value)] if value is not None else ""
                except (ValueError, IndexError):
                    text = ""
            elif cell_type == "inlineStr":
                text = "".join(inline)
            elif cell_type == "b":
                text = "TRUE" if value == "1" else "FALSE" if value == "0" else (value or "")
            else:  # n, str (a formula's cached string), e (error), d: the cached value; a formula is never read
                text = value or ""
            col = _col(cell_ref, next_col)
            next_col = col + 1
            if col >= XLSX_COLS:
                cut[0] = True
            elif text:
                row[col] = text.replace("\t", " ").replace("\n", " ")
        elif tag == "row":
            if rows >= XLSX_ROWS:
                cut[0] = True
                break
            if row:
                width = max(row) + 1
                out.add("\t".join(row.get(i, "") for i in range(width)) + "\n")
                rows += 1
    return rows


def _xlsx(data: bytes) -> dict:
    zf = open_zip(data)
    _content_types(zf)
    names = [i.filename for i in zf.infolist()]
    sheets = sorted((n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                    key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
    if not sheets:
        raise Unreadable(DAMAGED)
    cut = [False]
    if len(sheets) > XLSX_SHEETS:
        sheets, cut[0] = sheets[:XLSX_SHEETS], True
    strings = _shared_strings(read_member(zf, "xl/sharedStrings.xml")) if "xl/sharedStrings.xml" in names else []
    out = _Text()
    total = 0
    read = 0
    for i, name in enumerate(sheets, 1):
        if out.full:
            break
        out.add(f"## Sheet {i}\n")
        total += _sheet(read_member(zf, name), strings, out, cut)
        read += 1
        out.add("\n")
    text = out.value()
    if total == 0:
        raise Unreadable(NO_TEXT)
    return {"text": text, "cut": out.cut or cut[0] or read < len(sheets), "pages": len(sheets), "rows": total}


# --- PDF ----------------------------------------------------------------------------------------------------------

def _pdf(data: bytes) -> dict:
    try:
        from pypdf import PasswordType, PdfReader
        from pypdf.errors import PyPdfError
    except ImportError:  # pragma: no cover - the venv always has it
        raise Unreadable(COULD_NOT) from None
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        # an owner-password-only PDF opens with the empty user password; anything else is password protected
        if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
            raise Unreadable(PASSWORD)
        pages = len(reader.pages)
        out = _Text()
        cut = pages > PDF_PAGES
        for i in range(min(pages, PDF_PAGES)):
            if out.full:
                break
            out.add((reader.pages[i].extract_text() or "") + "\n\n")
    except Unreadable:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, EOFError,
            RecursionError, ZeroDivisionError, UnicodeError, AssertionError, zipfile.BadZipFile, NotImplementedError):
        raise Unreadable(DAMAGED) from None
    text = out.value()
    if not text:
        raise Unreadable(NO_TEXT)
    return {"text": text, "cut": cut or out.cut, "pages": pages}


# --- images -------------------------------------------------------------------------------------------------------

def image_size(kind: str, data: bytes) -> tuple[int, int]:
    """(width, height) from a PNG IHDR or a JPEG SOF segment; raises Unreadable on a damaged header."""
    if kind == "png":
        if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
            raise Unreadable(DAMAGED)
        w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    else:
        if not data.startswith(b"\xff\xd8\xff"):
            raise Unreadable(DAMAGED)
        i, w, h = 2, 0, 0
        while i + 4 <= len(data):
            if data[i] != 0xFF:
                raise Unreadable(DAMAGED)
            marker = data[i + 1]
            if marker == 0xFF:  # fill byte
                i += 1
                continue
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            if marker in (0xD9, 0xDA):  # end of image / start of scan before any frame header
                break
            seg = int.from_bytes(data[i + 2:i + 4], "big")
            if seg < 2:
                raise Unreadable(DAMAGED)
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 9 > len(data):
                    raise Unreadable(DAMAGED)
                h, w = int.from_bytes(data[i + 5:i + 7], "big"), int.from_bytes(data[i + 7:i + 9], "big")
                break
            i += 2 + seg
    if w <= 0 or h <= 0:
        raise Unreadable(DAMAGED)
    if w * h > MAX_PIXELS:
        raise Unreadable(IMAGE_TOO_LARGE)
    return w, h


def _image(kind: str, data: bytes) -> dict:
    w, h = image_size(kind, data)
    return {"text": "", "cut": False, "width": w, "height": h}


# --- entry points -------------------------------------------------------------------------------------------------

def run(kind: str, data: bytes) -> dict:
    """{text, cut, pages?, rows?, width?, height?} for one file (in-process; the app always uses the child).
    Raises Unreadable with the reason shown on the chip. For XLSX `pages` is the number of sheets."""
    if kind not in KINDS:
        raise Unreadable(UNSUPPORTED)
    if len(data) > INPUT_BYTES:
        raise Unreadable(TOO_BIG)
    if kind in ("txt", "md", "csv"):
        return _plain(kind, data)
    if kind == "docx":
        return _docx(data)
    if kind == "xlsx":
        return _xlsx(data)
    if kind == "pdf":
        return _pdf(data)
    return _image(kind, data)


# --- the child's own sandbox --------------------------------------------------------------------------------------

def apply_limits() -> None:
    """The child's resource limits, set by itself before it reads its input (no Python runs between the parent's
    fork and exec): 512 MB of address space, 2 CPU seconds, no file writes, no core dumps, 64 descriptors."""
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (CHILD_AS_BYTES, CHILD_AS_BYTES))
    # SIGXCPU at the soft limit (reported as "took too long"), SIGKILL one second later if it is ever caught
    resource.setrlimit(resource.RLIMIT_CPU, (CHILD_CPU_S, CHILD_CPU_S + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (CHILD_NOFILE, CHILD_NOFILE))


# Landlock (Linux 5.13+; TCP rules from ABI 4, Linux 6.7). The syscall numbers are the same on every architecture.
_SYS_CREATE_RULESET, _SYS_ADD_RULE, _SYS_RESTRICT_SELF = 444, 445, 446
_PR_SET_NO_NEW_PRIVS = 38
_FS_READ_FILE, _FS_READ_DIR = 1 << 2, 1 << 3
_FS_ALL = {1: (1 << 13) - 1, 2: (1 << 14) - 1, 3: (1 << 15) - 1, 4: (1 << 15) - 1}  # ABI 5+: (1 << 16) - 1
_NET_ALL = (1 << 0) | (1 << 1)  # bind and connect TCP
_RULE_PATH_BENEATH = 1


def read_roots() -> list[str]:
    """What the interpreter still needs to read after the sandbox is on: the standard library (with lib-dynload)
    and the venv's site-packages (pypdf). Nothing else: not the app, its secrets, /etc or a home directory."""
    import sysconfig
    paths = sysconfig.get_paths()
    roots = {paths[k] for k in ("stdlib", "platstdlib", "purelib", "platlib") if paths.get(k)}
    return sorted({os.path.realpath(p) for p in roots if os.path.isdir(p)})


def sandbox() -> bool:
    """Restrict this process with Landlock: read-only access to read_roots(), no other file access at all (no
    write, no create, no execute), and no TCP bind or connect. Returns False when the kernel has no Landlock; the
    rlimits still hold then and the parent logs it once."""
    import ctypes
    import struct
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = libc.syscall(_SYS_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(1))  # the ABI version
    if abi < 1:
        return False
    fs_all = _FS_ALL.get(abi, (1 << 16) - 1)
    if abi >= 4:
        attr = struct.pack("=QQ", fs_all, _NET_ALL)
    else:
        attr = struct.pack("=Q", fs_all)
    buf = ctypes.create_string_buffer(attr, len(attr))
    ruleset = libc.syscall(_SYS_CREATE_RULESET, buf, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if ruleset < 0:
        return False
    try:
        for root in read_roots():
            fd = os.open(root, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = ctypes.create_string_buffer(struct.pack("=Qi", _FS_READ_FILE | _FS_READ_DIR, fd), 12)
                if libc.syscall(_SYS_ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(_RULE_PATH_BENEATH), rule,
                                ctypes.c_uint32(0)) != 0:
                    raise OSError(ctypes.get_errno(), "landlock_add_rule")
            finally:
                os.close(fd)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl")
        if libc.syscall(_SYS_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0)) != 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    finally:
        os.close(ruleset)
    return True


# seccomp-bpf: the socket family of system calls (and io_uring, which can connect without them) fail with EPERM,
# so the child cannot reach the database's Unix socket (peer auth as uacc), the OpenClaw socket or anything else.
_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER = 22, 2
_AUDIT_ARCH_X86_64 = 0xC000003E
_X32_SYSCALL_BIT = 0x40000000
_SECCOMP_RET_KILL_PROCESS, _SECCOMP_RET_ERRNO, _SECCOMP_RET_ALLOW = 0x80000000, 0x00050000, 0x7FFF0000
_EPERM = 1
# x86_64: socket, connect, accept, bind, socketpair, accept4, io_uring_setup, io_uring_enter, io_uring_register;
# and (Task 1 review R-2) kill, tkill, ptrace, unshare, setns, mount: the child signals, traces or re-namespaces
# nothing. tgkill (234) stays allowed: abort() signals the child itself with it.
DENIED_SYSCALLS = (41, 42, 43, 49, 53, 288, 425, 426, 427, 62, 200, 101, 272, 308, 165)
_BPF_LD_W_ABS, _BPF_JEQ_K, _BPF_JGE_K, _BPF_RET_K = 0x20, 0x15, 0x35, 0x06


def seccomp_program() -> list[tuple[int, int, int, int]]:
    """The filter as (code, jt, jf, k): kill on any architecture but x86_64 (and on x32 calls), EPERM for
    DENIED_SYSCALLS, allow the rest."""
    n = len(DENIED_SYSCALLS)
    allow, deny, kill = 4 + n, 5 + n, 6 + n  # instruction indexes of the three returns
    prog = [(_BPF_LD_W_ABS, 0, 0, 4),                                  # 0: seccomp_data.arch
            (_BPF_JEQ_K, 0, kill - 2, _AUDIT_ARCH_X86_64),             # 1
            (_BPF_LD_W_ABS, 0, 0, 0),                                  # 2: seccomp_data.nr
            (_BPF_JGE_K, kill - 4, 0, _X32_SYSCALL_BIT)]               # 3
    for i, nr in enumerate(DENIED_SYSCALLS):
        at = 4 + i
        prog.append((_BPF_JEQ_K, deny - (at + 1), 0, nr))
    prog += [(_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW), (_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | _EPERM),
             (_BPF_RET_K, 0, 0, _SECCOMP_RET_KILL_PROCESS)]
    assert len(prog) == kill + 1 and allow == len(prog) - 3
    return prog


def install_seccomp() -> None:
    """Install the filter; raises OSError when it cannot be installed (the caller then refuses to extract)."""
    import ctypes
    import platform
    if platform.machine() != "x86_64":
        raise OSError("seccomp filter is built for x86_64 only")

    class SockFilter(ctypes.Structure):
        _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8), ("jf", ctypes.c_uint8),
                    ("k", ctypes.c_uint32)]

    class SockFprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(SockFilter))]

    prog = seccomp_program()
    filters = (SockFilter * len(prog))(*[SockFilter(*ins) for ins in prog])
    fprog = SockFprog(len(prog), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, None, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS)")
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.cast(ctypes.byref(fprog), ctypes.c_void_p), 0,
                  0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_SECCOMP)")


def _preload() -> None:
    """Import what extraction needs before the sandbox closes (pypdf and its submodules)."""
    try:
        import pypdf  # noqa: F401
        from pypdf import PasswordType, PdfReader  # noqa: F401
        from pypdf.errors import PyPdfError  # noqa: F401
    except ImportError:  # pragma: no cover
        pass


def main() -> None:
    apply_limits()
    _preload()
    try:
        sandboxed = sandbox()
    except OSError:
        sandboxed = False
    try:
        install_seccomp()
    except (OSError, AttributeError, ValueError):
        # no unsandboxed extraction: without the socket filter the file is not read at all (fail closed)
        sys.stdout.write(json.dumps({"ok": False, "error": COULD_NOT, "sandbox": sandboxed, "seccomp": False}))
        sys.stdout.flush()
        return
    kind = sys.argv[1] if len(sys.argv) > 1 else ""
    data = sys.stdin.buffer.read(INPUT_BYTES + 1)
    try:
        out = {"ok": True, **run(kind, data)}
    except Unreadable as exc:
        out = {"ok": False, "error": str(exc)}
    except MemoryError:
        out = {"ok": False, "error": TOO_BIG}
    except RecursionError:
        out = {"ok": False, "error": DAMAGED}
    except Exception:
        out = {"ok": False, "error": COULD_NOT}
    out["sandbox"] = sandboxed
    out["seccomp"] = True
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
