"""Email (spec 14.5): accounts over IMAP/SMTP with app passwords, a 10-minute sync, needs-reply triage and VIPs.

Safety rules kept here:
- TLS only, certificates verified: IMAPS (implicit TLS) for IMAP; SMTPS (implicit TLS) or STARTTLS for SMTP. A server
  that does not offer STARTTLS is refused before any password is sent. Nothing ever goes out in plaintext.
- The app password exists in plaintext only in memory for one connection (`Conn.password`, hidden from repr). It is
  never returned, logged, audited or put in an error text (`safe_error` maps errors to fixed sentences and scrubs it).
- Reading never changes the mailbox: folders are opened with EXAMINE (read-only) and every body fetch is BODY.PEEK.
- Attachments are never fetched: BODYSTRUCTURE gives their names and sizes; only one text part per message is
  fetched (text/plain, else text/html converted to text locally without any network access), capped at 64 KB.
- Mail content is untrusted data (it taints an orchestrator turn in Task 4); this module only stores and triages it.

Sending (Task 4, "Sending" section below): `check_send` validates an email (strict addresses, no CR/LF in any header,
caps), `send(conn, to, cc, bcc, subject, body, in_reply_to, references)` sends it once over SMTP and raises
`SendFailed` (nothing went out) or `SendUncertain` (it may have gone out; never retried), `record_sent` stores the
app's own copy as the owner's reply until the Sent folder sync replaces it.
"""
import asyncio
import base64
import contextlib
import email
import email.message
import email.policy
import email.utils
import hashlib
import imaplib
import json
import logging
import quopri
import re
import smtplib
import socket
import ssl
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.header import decode_header, make_header
from html.parser import HTMLParser
from uuid import UUID

import psycopg

from . import catchup, mail_presets, vault, worker
from .timeutil import LOCAL_TZ

log = logging.getLogger("uacc.mail")

SYNC_EVERY_S = 600          # default; Settings.mail_sync_seconds overrides
FETCH_DAYS = 14             # INBOX and Sent: last 14 days
KEEP_DAYS = 30              # stored mail is purged after 30 days
BODY_CAP = 64 * 1024        # stored body_text, UTF-8 bytes
HEADER_CAP = 64 * 1024      # fetched header section (a hostile header block is cut, not fetched whole)
FETCH_CAP = 192 * 1024      # encoded bytes fetched for the one text part (base64 / HTML overhead)
MAX_NEW_PER_FOLDER = 500    # newest first; the rest wait for the next sync
TIMEOUT_S = 30.0            # every socket operation
VIP_NOTIFY_WINDOW = timedelta(hours=24)  # older VIP mail found on a first sync does not ring the phone
SENT_FALLBACKS = ("[Gmail]/Sent Mail", "[Google Mail]/Sent Mail", "Sent", "INBOX.Sent", "Sent Items",
                  "Sent Messages", "INBOX/Sent")
CA_FILE: str | None = None  # tests point this at their own CA; production uses the system store


class MailOff(Exception):
    """Email is turned off on this server (Settings.email_enabled)."""


# ---------------------------------------------------------------------------------------------------------------
# Connections

@dataclass
class Conn:
    """Holds the plaintext app password: never log, serialise (asdict/astuple/json) or compare it."""
    address: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    smtp_security: str  # 'ssl' | 'starttls'
    username: str
    password: str = field(repr=False)


def tls_context() -> ssl.SSLContext:
    """Certificate and hostname verification on, TLS 1.2 or later."""
    ctx = ssl.create_default_context(cafile=CA_FILE)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def account_conn(row: dict) -> Conn:
    """Connection settings for a stored account (decrypts the app password into memory)."""
    try:
        password = vault.decrypt(bytes(row["password_ciphertext"]))
    except RuntimeError:
        raise MailError("the stored app password cannot be decrypted; add the account again") from None
    return Conn(row["address"], row["imap_host"], row["imap_port"], row["smtp_host"], row["smtp_port"],
                row["smtp_security"], row["username"], password)


class MailError(Exception):
    """An error whose text is already safe to show and store."""


def safe_error(exc: BaseException, password: str | None = None) -> str:
    """A short, fixed sentence for an error: never the password, never raw server text that could echo it."""
    if isinstance(exc, MailError):
        text = str(exc)
    elif isinstance(exc, ssl.SSLCertVerificationError):
        text = "the server's TLS certificate could not be verified"
    elif isinstance(exc, ssl.SSLError):
        text = "TLS failed (the server must support TLS)"
    elif isinstance(exc, (socket.timeout, TimeoutError)):
        text = "the server did not answer in time"
    elif isinstance(exc, ConnectionRefusedError):
        text = "connection refused"
    elif isinstance(exc, socket.gaierror):
        text = "server name not found"
    elif isinstance(exc, smtplib.SMTPAuthenticationError):
        text = "SMTP sign-in refused (check the address and app password)"
    elif isinstance(exc, smtplib.SMTPNotSupportedError):
        text = "the SMTP server does not support what is needed (STARTTLS or AUTH)"
    elif isinstance(exc, smtplib.SMTPException):
        text = "SMTP error"
    elif isinstance(exc, imaplib.IMAP4.abort):
        text = "the IMAP connection was closed unexpectedly"
    elif isinstance(exc, imaplib.IMAP4.error):
        text = "IMAP error"
    elif isinstance(exc, OSError):
        text = "network error"
    else:
        text = f"unexpected error ({type(exc).__name__})"
    if password and password in text:
        text = text.replace(password, "***")
    return text[:300]


def imap_connect(c: Conn) -> imaplib.IMAP4_SSL:
    """A signed-in IMAP client over implicit TLS (certificate verified)."""
    imap = imaplib.IMAP4_SSL(c.imap_host, c.imap_port, ssl_context=tls_context(), timeout=TIMEOUT_S)
    try:
        try:
            imap.login(c.username, c.password)
        except imaplib.IMAP4.abort:
            raise  # the connection dropped: not a wrong password (safe_error has the sentence)
        except imaplib.IMAP4.error:
            raise MailError("IMAP sign-in refused (check the address and app password)") from None
        return imap
    except BaseException:
        with contextlib.suppress(Exception):
            imap.shutdown()
        raise


def smtp_connect(c: Conn) -> smtplib.SMTP:
    """A signed-in SMTP client over TLS: SMTPS, or STARTTLS that the server must offer (never plaintext AUTH)."""
    ctx = tls_context()
    if c.smtp_security == "ssl":
        smtp = smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, context=ctx, timeout=TIMEOUT_S)
    elif c.smtp_security == "starttls":
        smtp = smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=TIMEOUT_S)
    else:
        raise MailError("unknown SMTP security")
    try:
        smtp.ehlo()
        if c.smtp_security == "starttls":
            if not smtp.has_extn("starttls"):
                raise MailError("the SMTP server does not offer STARTTLS; refusing to sign in without TLS")
            smtp.starttls(context=ctx)
            smtp.ehlo()
        # One sign-in attempt with one mechanism (smtplib.login would retry each mechanism, i.e. several failed
        # sign-ins per wrong password, which providers count toward a lockout).
        mechs = smtp.esmtp_features.get("auth", "").upper().split()
        mech = "PLAIN" if "PLAIN" in mechs else "LOGIN" if "LOGIN" in mechs else None
        if mech is None:
            raise MailError("the SMTP server offers no password sign-in")
        smtp.user, smtp.password = c.username, c.password
        try:
            smtp.auth(mech, getattr(smtp, f"auth_{mech.lower()}"), initial_response_ok=True)
        except smtplib.SMTPAuthenticationError:
            raise MailError("SMTP sign-in refused (check the address and app password)") from None
        return smtp
    except BaseException:
        with contextlib.suppress(Exception):
            smtp.close()
        raise


@contextlib.contextmanager
def smtp_session(c: Conn):
    """`with mail.smtp_session(conn) as s: s.send_message(msg)` (blocking: run it in asyncio.to_thread)."""
    smtp = smtp_connect(c)
    try:
        yield smtp
    finally:
        with contextlib.suppress(Exception):
            smtp.quit()
        with contextlib.suppress(Exception):
            smtp.close()


def _check_imap(c: Conn) -> None:
    imap = imap_connect(c)
    with contextlib.suppress(Exception):
        imap.logout()


def _check_smtp(c: Conn) -> None:
    with smtp_session(c):
        pass


def check_connection(c: Conn) -> dict:
    """Blocking: a real sign-in to IMAP and to SMTP (nothing is sent)."""
    out = {}
    for name, fn in (("imap", _check_imap), ("smtp", _check_smtp)):
        try:
            fn(c)
            out[name], out[f"{name}_detail"] = "ok", None
        except Exception as exc:  # noqa: BLE001 - every failure becomes a fixed, safe sentence
            out[name], out[f"{name}_detail"] = "error", safe_error(exc, c.password)
    return out


async def test_connection(c: Conn, provider: str | None = None) -> dict:
    """{imap: ok|error, smtp: ok|error, imap_detail, smtp_detail, note} (real sign-ins, no send)."""
    out = await asyncio.to_thread(check_connection, c)
    note = mail_presets.PRESETS.get(provider or "", {}).get("note")
    out["note"] = note if note and "error" in (out["imap"], out["smtp"]) else None
    return out


test_connection.__test__ = False  # not a pytest test when imported into a test module


# ---------------------------------------------------------------------------------------------------------------
# IMAP response parsing (FETCH, LIST): a small tokenizer over imaplib's data lists

_LIT_END = re.compile(rb"\{(\d+)\}$")


class _Lit(bytes):
    """A literal's bytes (kept apart from atoms)."""


def _tokens(data: list) -> list:
    out: list = []
    for item in data:
        if isinstance(item, tuple):
            head, lit = item[0], item[1]
            out.extend(_tokenize(_LIT_END.sub(b"", head.rstrip())))
            out.append(_Lit(lit))
        elif isinstance(item, (bytes, bytearray)):
            out.extend(_tokenize(bytes(item)))
    return out


def _tokenize(b: bytes) -> list:
    toks: list = []
    i, n = 0, len(b)
    while i < n:
        ch = b[i:i + 1]
        if ch in (b" ", b"\r", b"\n", b"\t"):
            i += 1
        elif ch in (b"(", b")"):
            toks.append(ch.decode())
            i += 1
        elif ch == b'"':
            i += 1
            buf = bytearray()
            while i < n and b[i:i + 1] != b'"':
                if b[i:i + 1] == b"\\" and i + 1 < n:
                    i += 1
                buf += b[i:i + 1]
                i += 1
            i += 1
            toks.append(_Lit(bytes(buf)))
        else:
            start, depth = i, 0
            while i < n:
                c = b[i:i + 1]
                if c == b"[":
                    depth += 1
                elif c == b"]":
                    depth = max(0, depth - 1)
                elif depth == 0 and c in (b" ", b"(", b")", b'"', b"\r", b"\n"):
                    break
                i += 1
            toks.append(b[start:i].decode("ascii", "replace"))
    return toks


def _parse_values(toks: list) -> list:
    """Tokens -> nested Python values: list, str (atom), None (NIL), bytes (string/literal)."""
    pos = 0

    def one():
        nonlocal pos
        t = toks[pos]
        pos += 1
        if t == "(":
            items = []
            while pos < len(toks) and toks[pos] != ")":
                items.append(one())
            pos += 1
            return items
        if isinstance(t, _Lit):
            return bytes(t)
        if isinstance(t, str) and t.upper() == "NIL":
            return None
        return t

    out = []
    while pos < len(toks):
        if toks[pos] == ")":  # stray closer
            pos += 1
            continue
        out.append(one())
    return out


def parse_fetch(data: list) -> list[dict]:
    """imaplib FETCH data -> [{"UID": "5", "BODYSTRUCTURE": [...], "BODY[HEADER]": b"...", ...}]."""
    vals = _parse_values(_tokens(data))
    out = []
    for v in vals:
        if isinstance(v, list):
            d = {}
            for k, val in zip(v[0::2], v[1::2]):
                if isinstance(k, str):
                    d[k.upper()] = val
            if "UID" in d:
                out.append(d)
    return out


def parse_list(data: list) -> list[tuple[list[str], str]]:
    """LIST data -> [(flags, raw name)]."""
    out = []
    for item in data:
        if item is None:
            continue
        vals = _parse_values(_tokens([item]))
        if len(vals) >= 3 and isinstance(vals[0], list):
            name = vals[2]
            name = name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name)
            out.append(([str(f) for f in vals[0] if isinstance(f, str)], name))
    return out


def _s(v) -> str:
    if v is None:
        return ""
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)


def _params(v) -> dict:
    if not isinstance(v, list):
        return {}
    return {_s(k).lower(): _s(val) for k, val in zip(v[0::2], v[1::2])}


def _decode_words(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001
        return value


def _param_name(params: dict) -> str | None:
    for key in ("filename", "name"):
        if params.get(key):
            return _decode_words(params[key])
    for key in ("filename*", "name*"):  # RFC 2231
        if params.get(key):
            try:
                return email.utils.collapse_rfc2231_value(email.utils.decode_rfc2231(params[key]))
            except Exception:  # noqa: BLE001
                return params[key]
    return None


@dataclass
class Part:
    number: str
    type: str
    subtype: str
    params: dict
    encoding: str
    size: int
    disposition: str | None
    filename: str | None


def walk_structure(bs, prefix: str = "") -> list[Part]:
    """Leaf parts of a BODYSTRUCTURE with their IMAP part numbers (a message/rfc822 part is a leaf)."""
    if not isinstance(bs, list) or not bs:
        return []
    if isinstance(bs[0], list):  # multipart: children first, then the subtype
        parts: list[Part] = []
        i = 0
        while i < len(bs) and isinstance(bs[i], list):
            parts.extend(walk_structure(bs[i], f"{prefix}{i + 1}."))
            i += 1
        return parts
    number = prefix[:-1] if prefix else "1"
    mtype, subtype = _s(bs[0]).lower(), _s(bs[1]).lower() if len(bs) > 1 else ""
    params = _params(bs[2]) if len(bs) > 2 else {}
    encoding = _s(bs[5]).lower() if len(bs) > 5 else ""
    try:
        size = int(_s(bs[6])) if len(bs) > 6 else 0
    except ValueError:
        size = 0
    # extension data starts after the basic fields: text has `lines`; message/rfc822 has envelope, body, lines
    ext = 8 if mtype == "text" else 10 if (mtype, subtype) == ("message", "rfc822") else 7
    disposition, dparams = None, {}
    if len(bs) > ext + 1 and isinstance(bs[ext + 1], list) and bs[ext + 1]:
        disposition = _s(bs[ext + 1][0]).lower()
        dparams = _params(bs[ext + 1][1]) if len(bs[ext + 1]) > 1 else {}
    filename = _param_name(dparams) or _param_name(params)
    return [Part(number, mtype, subtype, params, encoding, size, disposition, filename)]


def choose_parts(parts: list[Part]) -> tuple[Part | None, list[dict]]:
    """(the one text part to fetch, [{name, size}] attachments). Attachments are listed, never fetched."""
    def is_attachment(p: Part) -> bool:
        return p.disposition == "attachment" or bool(p.filename) or p.type not in ("text",)

    body = next((p for p in parts if (p.type, p.subtype) == ("text", "plain") and not is_attachment(p)), None)
    if body is None:
        body = next((p for p in parts if (p.type, p.subtype) == ("text", "html") and not is_attachment(p)), None)
    atts = []
    for p in parts:
        if p is body or not is_attachment(p):
            continue
        size = p.size * 3 // 4 if p.encoding == "base64" else p.size  # decoded size, approximately
        atts.append({"name": clean(p.filename or f"{p.type}/{p.subtype}")[:255], "size": size})
    return body, atts


def decode_part(raw: bytes, part: Part) -> str:
    """Encoded bytes of a (possibly truncated) part -> text."""
    if part.encoding == "base64":
        compact = re.sub(rb"[^A-Za-z0-9+/=]", b"", raw)
        compact = compact[: len(compact) // 4 * 4]
        try:
            data = base64.b64decode(compact)
        except ValueError:
            data = b""
    elif part.encoding == "quoted-printable":
        data = quopri.decodestring(raw)
    else:
        data = raw
    charset = part.params.get("charset") or "utf-8"
    try:
        return data.decode(charset, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


# ---------------------------------------------------------------------------------------------------------------
# HTML -> text (html.parser only: nothing is fetched, no links followed, no images loaded)

class _Text(HTMLParser):
    SKIP = {"script", "style", "head", "title", "noscript", "template", "svg"}
    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote", "hr",
             "section", "article", "header", "footer", "ul", "ol", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
        if tag == "li":
            self.out.append("- ")

    def handle_startendtag(self, tag, attrs):
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    p = _Text()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - malformed HTML: whatever text was gathered
        pass
    text = "".join(p.out)
    lines = [re.sub(r"[ \t \r\f\v]+", " ", ln).strip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def clean(text: str) -> str:
    """No NUL (PostgreSQL text) or other C0 controls except tab/newline."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)


def cap_bytes(text: str, cap: int = BODY_CAP) -> str:
    b = text.encode("utf-8")
    return text if len(b) <= cap else b[:cap].decode("utf-8", "ignore")


# ---------------------------------------------------------------------------------------------------------------
# Headers, people vs bulk, threads

_NOREPLY = re.compile(r"(^|[._+-])(no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|bounces?|"
                      r"notifications?|newsletters?|mailer)([._+-]|$)", re.I)
_MSGID = re.compile(r"<[^<>\s]+>")
_SUBJ_PREFIX = re.compile(r"^\s*((re|fw|fwd|aw|sv|wg)\s*(\[\d+\])?\s*:\s*)+", re.I)


def norm(col: str) -> str:
    """SQL form of norm_addr for a column (lower case, +tag dropped)."""
    return (f"lower(split_part(split_part({col}, '@', 1), '+', 1) || '@' || split_part({col}, '@', 2))")


def norm_addr(addr: str) -> str:
    """Lower case, '+tag' dropped: the comparison form of an address."""
    addr = (addr or "").strip().lower()
    if "@" not in addr:
        return addr
    local, domain = addr.rsplit("@", 1)
    return f"{local.split('+', 1)[0]}@{domain}"


def is_noreply(addr: str) -> bool:
    return bool(_NOREPLY.search((addr or "").split("@", 1)[0]))


def is_bulk(headers, from_addr: str) -> bool:
    """Not from a person: no-reply senders, mailing lists (List-Id, List-Unsubscribe), Precedence bulk/list/junk,
    auto-generated mail (Auto-Submitted)."""
    if is_noreply(from_addr):
        return True
    if headers.get("List-Id") or headers.get("List-Unsubscribe") or headers.get("List-Post"):
        return True
    if str(headers.get("Precedence", "")).strip().lower() in ("bulk", "list", "junk"):
        return True
    auto = str(headers.get("Auto-Submitted", "")).strip().lower()
    if auto and auto != "no":
        return True
    return bool(headers.get("X-Autoreply") or headers.get("X-Autorespond"))


def norm_subject(subject: str) -> str:
    return re.sub(r"\s+", " ", _SUBJ_PREFIX.sub("", subject or "")).strip().lower()


def msg_ids(value: str | None) -> list[str]:
    """Message-IDs from a header, cleaned (no NUL or controls: untrusted text) and capped at 998 characters."""
    return [clean(i)[:998] for i in _MSGID.findall(value or "")[:100]]


def thread_root(message_id: str | None, in_reply_to: str | None, refs: list[str], subject: str) -> str:
    """References (its first id) -> In-Reply-To -> Message-ID; a reply with none of them, or a message without a
    Message-ID, falls back to its subject."""
    if refs:
        return refs[0]
    if in_reply_to:
        return in_reply_to
    if message_id and not _SUBJ_PREFIX.match(subject or ""):
        return message_id
    return "subject:" + norm_subject(subject)


def thread_key(account_id, root: str) -> str:
    """Opaque, URL-safe and unique per account (the same mail in two accounts makes two threads)."""
    return hashlib.sha256(f"{account_id}\n{root}".encode()).hexdigest()[:32]


def _addresses(values) -> list[tuple[str, str]]:
    return [(name, addr) for name, addr in email.utils.getaddresses([str(v) for v in values]) if addr]


def _date(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _internaldate(value) -> datetime | None:
    try:
        return datetime.strptime(_s(value), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None


def parse_message(item: dict, body_raw: bytes | None, part: Part | None, attachments: list[dict]) -> dict:
    """One fetched message -> the fields we store."""
    header_bytes = next((v for k, v in item.items() if k.startswith("BODY[HEADER") and isinstance(v, bytes)), b"")
    headers = email.message_from_bytes(header_bytes, policy=email.policy.default)

    def h(name):
        try:
            v = headers.get(name)
            return str(v) if v is not None else None
        except Exception:  # noqa: BLE001 - a malformed header is skipped
            return None

    def addrs(name):
        try:
            return _addresses(headers.get_all(name, []))
        except Exception:  # noqa: BLE001
            return []

    frm = addrs("From")
    from_name, from_addr = frm[0] if frm else ("", "")
    message_id = (msg_ids(h("Message-ID")) or [None])[0]
    in_reply_to = (msg_ids(h("In-Reply-To")) or [None])[0]
    refs = msg_ids(h("References"))
    subject = clean(h("Subject") or "")[:998]
    sent_at = _date(h("Date")) or _internaldate(item.get("INTERNALDATE"))
    internal = _internaldate(item.get("INTERNALDATE"))
    if sent_at and internal and sent_at > internal + timedelta(days=1):  # a sender clock far in the future
        sent_at = internal
    body = ""
    if part is not None and body_raw:
        text = decode_part(body_raw, part)
        body = html_to_text(text) if part.subtype == "html" else text
    safe_headers = {k: h(k) for k in ("List-Id", "List-Unsubscribe", "List-Post", "Precedence", "Auto-Submitted",
                                      "X-Autoreply", "X-Autorespond")}
    return {
        "uid": int(item["UID"]),
        "message_id": message_id[:998] if message_id else None,
        "in_reply_to": in_reply_to[:998] if in_reply_to else None,
        "refs": [r[:998] for r in refs],
        "subject": subject,
        "from_addr": clean(from_addr.lower())[:320],
        "from_name": clean(from_name)[:200],
        "to_addrs": [clean(a.lower())[:320] for _, a in addrs("To")][:100],
        "cc_addrs": [clean(a.lower())[:320] for _, a in addrs("Cc")][:100],
        "bcc_addrs": [clean(a.lower())[:320] for _, a in addrs("Bcc")][:100],
        "sent_at": sent_at,
        "body_text": cap_bytes(clean(body)),
        "attachments": attachments,
        "is_bulk": is_bulk({k: v for k, v in safe_headers.items() if v}, from_addr),
    }


# ---------------------------------------------------------------------------------------------------------------
# Fetching (blocking; called in asyncio.to_thread)

def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def find_sent(imap) -> str | None:
    """The Sent folder: SPECIAL-USE \\Sent, else the usual provider names."""
    typ, data = imap.list()
    if typ != "OK":
        return None
    boxes = parse_list(data)
    for flags, name in boxes:
        if any(f.lower() == "\\sent" for f in flags):
            return name
    by_lower = {name.lower(): name for _, name in boxes}
    for fallback in SENT_FALLBACKS:
        if fallback.lower() in by_lower:
            return by_lower[fallback.lower()]
    return None


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _since(now: datetime) -> str:
    """IMAP date (English month names whatever the process locale)."""
    d = (now - timedelta(days=FETCH_DAYS)).date()
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


def _uidvalidity(imap) -> int | None:
    with contextlib.suppress(Exception):
        typ, data = imap.response("UIDVALIDITY")
        if data and data[-1] is not None:
            return int(data[-1])
    return None


def fetch_folder(imap, mailbox: str, now: datetime, known: set[int], seen: tuple[str, int] | None = None) -> dict:
    """New messages of the last 14 days in one folder (read-only; bodies peeked; attachments never fetched).
    {"messages", "mailbox", "uidvalidity", "reset"}: when the mailbox (name, UIDVALIDITY) is not the one `seen` at
    the last sync, its UIDs name other messages: every UID is new again and `reset` tells the store phase to drop
    the cached copies. A message whose body cannot be fetched is left out (fetched again next sync), never stored
    without its text."""
    typ, _ = imap.select(_quote(mailbox), readonly=True)  # EXAMINE
    if typ != "OK":
        raise MailError("a mail folder could not be opened")
    validity = _uidvalidity(imap)
    reset = seen is not None and validity is not None and tuple(seen) != (mailbox, validity)
    if reset:
        known = set()
    typ, data = imap.uid("SEARCH", None, "SINCE", _since(now))
    if typ != "OK":
        raise MailError("IMAP search failed")
    uids = sorted({int(u) for chunk in data if chunk for u in chunk.split()} - known, reverse=True)
    uids = uids[:MAX_NEW_PER_FOLDER]
    out, missing = [], 0
    for i in range(0, len(uids), 50):
        chunk = ",".join(str(u) for u in uids[i:i + 50])
        typ, data = imap.uid("FETCH", chunk, f"(UID INTERNALDATE BODYSTRUCTURE BODY.PEEK[HEADER]<0.{HEADER_CAP}>)")
        if typ != "OK":
            raise MailError("IMAP fetch failed")
        for item in parse_fetch(data):
            parts = walk_structure(item.get("BODYSTRUCTURE"))
            part, atts = choose_parts(parts)
            raw = None
            if part is not None:
                typ, bdata = imap.uid("FETCH", item["UID"], f"(BODY.PEEK[{part.number}]<0.{FETCH_CAP}>)")
                if typ == "OK":
                    got = parse_fetch(bdata)
                    if got:
                        raw = next((v for k, v in got[0].items() if k.startswith("BODY[")
                                    and isinstance(v, bytes)), None)
                if raw is None:  # NO/BAD or no body in the answer: not stored, so the next sync tries again
                    missing += 1
                    continue
            out.append(parse_message(item, raw, part, atts))
    if missing:
        log.warning("mail: %d message bodies could not be fetched in one folder; retried next sync", missing)
    return {"messages": out, "mailbox": mailbox, "uidvalidity": validity, "reset": reset}


def fetch_account(c: Conn, now: datetime, known: dict[str, set[int]],
                  seen: dict[str, tuple[str, int]] | None = None) -> dict:
    """{"inbox": [...], "sent": [...], "sent_folder_found": bool, "mailboxes": {folder: fetch_folder meta}}: new
    messages; no Sent folder -> sent is []."""
    seen = seen or {}
    imap = imap_connect(c)
    try:
        boxes = {"inbox": fetch_folder(imap, "INBOX", now, known.get("inbox", set()), seen.get("inbox"))}
        sent = find_sent(imap)
        if sent:
            boxes["sent"] = fetch_folder(imap, sent, now, known.get("sent", set()), seen.get("sent"))
        return {"inbox": boxes["inbox"]["messages"], "sent": boxes["sent"]["messages"] if sent else [],
                "sent_folder_found": sent is not None,
                "mailboxes": {f: {k: v for k, v in b.items() if k != "messages"} for f, b in boxes.items()}}
    finally:
        with contextlib.suppress(Exception):
            imap.logout()


# ---------------------------------------------------------------------------------------------------------------
# Store

ACCOUNT_COLS = ("id, user_id, address, provider, imap_host, imap_port, smtp_host, smtp_port, smtp_security, "
                "username, created_at, last_sync_at, last_error, sent_folder_found")


def account_out(row: dict) -> dict:
    """An account as routes show it: never the password or its ciphertext."""
    preset = mail_presets.PRESETS.get(row["provider"], {})
    return {"id": str(row["id"]), "address": row["address"], "provider": row["provider"],
            "provider_label": preset.get("label", row["provider"]), "imap_host": row["imap_host"],
            "imap_port": row["imap_port"], "smtp_host": row["smtp_host"], "smtp_port": row["smtp_port"],
            "smtp_security": row["smtp_security"], "username": row["username"],
            "created_at": row["created_at"].isoformat(),
            "last_sync_at": row["last_sync_at"].isoformat() if row["last_sync_at"] else None,
            "last_error": row["last_error"], "note": preset.get("note")}


async def list_accounts(conn, user_id: UUID) -> list[dict]:
    return await (await conn.execute(f"select {ACCOUNT_COLS} from mail_accounts where user_id = %s "
                                     "order by created_at, address", (user_id,))).fetchall()


async def get_account(conn, user_id: UUID, account_id: UUID, *, secret: bool = False) -> dict | None:
    cols = ACCOUNT_COLS + (", password_ciphertext" if secret else "")
    return await (await conn.execute(f"select {cols} from mail_accounts where id = %s and user_id = %s",
                                     (account_id, user_id))).fetchone()


async def create_account(conn, user_id: UUID, c: Conn, provider: str) -> dict:
    row = await (await conn.execute(
        f"""insert into mail_accounts (user_id, address, provider, imap_host, imap_port, smtp_host, smtp_port,
                                       smtp_security, username, password_ciphertext)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (user_id, address) do nothing returning {ACCOUNT_COLS}""",
        (user_id, c.address, provider, c.imap_host, c.imap_port, c.smtp_host, c.smtp_port, c.smtp_security,
         c.username, vault.encrypt(c.password)))).fetchone()
    return row


async def delete_account(conn, user_id: UUID, account_id: UUID) -> bool:
    row = await (await conn.execute("delete from mail_accounts where id = %s and user_id = %s returning id",
                                    (account_id, user_id))).fetchone()
    return row is not None


async def add_contacts(conn, account_id, addresses, at: datetime) -> None:
    """Remember addresses this account has written to (first time kept)."""
    addrs = sorted({norm_addr(a) for a in addresses if a and "@" in a})
    for a in addrs:
        await conn.execute(
            """insert into mail_contacts (account_id, address, first_sent_at) values (%s, %s, %s)
               on conflict (account_id, address) do update
                   set first_sent_at = least(mail_contacts.first_sent_at, excluded.first_sent_at)""",
            (account_id, a, at))


async def is_known_contact(conn, account_id, address: str) -> bool:
    """False = "New address" on a Send card (Task 4)."""
    row = await (await conn.execute("select 1 from mail_contacts where account_id = %s and address = %s",
                                    (account_id, norm_addr(address)))).fetchone()
    return row is not None


async def _insert_message(conn, account: dict, folder: str, m: dict) -> bool:
    root = thread_root(m["message_id"], m["in_reply_to"], m["refs"], m["subject"])
    row = await (await conn.execute(
        """insert into mail_messages (account_id, uid, folder, message_id, in_reply_to, refs, thread_key,
                                      from_addr, from_name, to_addrs, cc_addrs, subject, sent_at, body_text,
                                      attachments, is_bulk)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
           on conflict (account_id, folder, uid) do nothing returning id""",
        (account["id"], m["uid"], folder, m["message_id"], m["in_reply_to"], m["refs"],
         thread_key(account["id"], root), m["from_addr"], m["from_name"], m["to_addrs"], m["cc_addrs"],
         m["subject"], m["sent_at"], m["body_text"], _json(m["attachments"]), m["is_bulk"]))).fetchone()
    if row is None:
        return False
    await save_fingerprint(conn, row["id"], folder, m["body_text"])
    return True


async def _store(conn, account: dict, folder: str, msgs: list[dict], now: datetime) -> int:
    """Each message in its own savepoint: one that the database refuses is skipped (and logged), not the rest."""
    n = 0
    for m in msgs:
        try:
            async with conn.transaction():
                stored_at = None
                if folder == "sent" and m.get("message_id"):
                    # the server's own copy of a mail the app sent replaces the local placeholder (record_sent),
                    # keeping its stored time (the forward rule orders the owner's own text by it)
                    gone = await (await conn.execute(
                        "delete from mail_messages where account_id = %s and folder = 'sent' and uid < 0 "
                        "and message_id = %s returning created_at", (account["id"], m["message_id"]))).fetchall()
                    stored_at = min((r["created_at"] for r in gone), default=None)
                if not await _insert_message(conn, account, folder, m):
                    continue
                if stored_at is not None:
                    await conn.execute("update mail_messages set created_at = %s where account_id = %s and "
                                       "folder = 'sent' and uid = %s", (stored_at, account["id"], m["uid"]))
                if folder == "sent":
                    await add_contacts(conn, account["id"],
                                       m["to_addrs"] + m["cc_addrs"] + m.get("bcc_addrs", []), m["sent_at"] or now)
        except psycopg.Error as exc:
            log.warning("mail message skipped (account %s, %s uid %s): %s", account["id"], folder, m["uid"],
                        type(exc).__name__)
            continue
        n += 1
    return n


def _json(v) -> str:
    return json.dumps(v)


def _me(account: dict) -> set[str]:
    me = {norm_addr(account["address"])}
    if "@" in (account.get("username") or ""):
        me.add(norm_addr(account["username"]))
    return me


SAME_MESSAGE_WINDOW = timedelta(minutes=5)


def same_message(a: dict, b: dict) -> bool:
    """Two stored copies of one message (e.g. a self-Cc in INBOX and the Sent copy): same Message-ID, both dated
    within 5 minutes of each other, same To (normalised). A replayed Message-ID with a new Date or other recipients
    is a different message."""
    if not a.get("message_id") or a["message_id"] != b.get("message_id"):
        return False
    if a.get("sent_at") is None or b.get("sent_at") is None:
        return False
    if abs(a["sent_at"] - b["sent_at"]) > SAME_MESSAGE_WINDOW:
        return False
    return {norm_addr(x) for x in a.get("to_addrs") or []} == {norm_addr(x) for x in b.get("to_addrs") or []}


async def from_me_rule(conn, account: dict):
    """-> fn(message row) -> bool. The Sent folder is the signal that the owner wrote (plan: "Sent folder read to know
    whether the owner replied"). An INBOX message with From = the account counts as their only when the same Message-ID is
    in Sent as the same message (`same_message`: a self-Cc'd copy); a forged From: owner@..., or a replayed
    Message-ID of an older sent mail, is not. An account without any Sent folder falls
    back to From alone."""
    me = _me(account)
    trust_from = account.get("sent_folder_found") is False
    sent: dict[str, list[dict]] = {}
    for r in await (await conn.execute(
            """select message_id, sent_at, to_addrs from mail_messages
               where account_id = %s and folder = 'sent' and message_id is not null""",
            (account["id"],))).fetchall():
        sent.setdefault(r["message_id"], []).append(r)

    def from_me(m) -> bool:
        if m["folder"] == "sent":
            return True
        if norm_addr(m["from_addr"]) not in me:
            return False
        return trust_from or any(same_message(m, s_) for s_ in sent.get(m.get("message_id") or "", []))

    def forged(m) -> bool:
        """From = the account, but not confirmed by Sent: ignored by the triage rule (neither a reply by the owner nor a
        new question), so it can neither close nor hide a thread."""
        return m["folder"] != "sent" and norm_addr(m["from_addr"]) in me and not from_me(m)

    from_me.forged = forged
    return from_me


async def recompute(conn, account: dict) -> None:
    """Group messages into threads (References / In-Reply-To / Message-ID, subject fallback) and apply the
    needs-reply rule (spec 14.5): the last message is from someone else, addressed to the account in To (not only
    Cc), from a person (not no-reply, lists or bulk), and the account has not written later in the thread."""
    rows = await (await conn.execute(
        """select id, folder, message_id, in_reply_to, refs, thread_key, from_addr, to_addrs, subject, sent_at,
                  created_at, is_bulk from mail_messages where account_id = %s""", (account["id"],))).fetchall()
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def when(r):
        return r["sent_at"] or r["created_at"]

    rows.sort(key=lambda r: (when(r), r["id"]))
    # A Message-ID belongs to one message: the Sent copy if there is one, else the earliest. Another row may join
    # through that id only when it is a copy of the same message (a replayed id must not merge two threads).
    owner: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: (r["folder"] != "sent", when(r), r["id"])):
        if r["message_id"]:
            owner.setdefault(r["message_id"], r)
    subject_root: dict[str, str] = {}
    for r in rows:
        root = thread_root(r["message_id"], r["in_reply_to"], r["refs"] or [], r["subject"])
        node = f"m:{r['id']}"
        union(root, node)
        mid = r["message_id"]
        own_id = [mid] if mid and (owner[mid] is r or same_message(owner[mid], r)) else []
        for other in own_id + ([r["in_reply_to"]] if r["in_reply_to"] else []) + list(r["refs"] or []):
            union(root, other)
        if not root.startswith("subject:"):
            subject_root.setdefault(norm_subject(r["subject"]), root)
    for r in rows:  # replies without any ids join the earliest thread with the same subject
        root = thread_root(r["message_id"], r["in_reply_to"], r["refs"] or [], r["subject"])
        if root.startswith("subject:") and root[8:] in subject_root and root[8:]:
            union(subject_root[root[8:]], root)

    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(find(f"m:{r['id']}"), []).append(r)
    me = _me(account)
    from_me = await from_me_rule(conn, account)
    threads = []
    for members in groups.values():
        members.sort(key=lambda r: (when(r), r["id"]))
        first = members[0]
        key = thread_key(account["id"], thread_root(first["message_id"], first["in_reply_to"], first["refs"] or [],
                                                    first["subject"]))
        for m in members:
            if m["thread_key"] != key:
                await conn.execute("update mail_messages set thread_key = %s where id = %s", (key, m["id"]))

        # automated mail (out-of-office, ticket acks, anything bulk) never changes the state of a conversation:
        # the rule looks at the newest message that is not bulk (all bulk -> the newest one, which then fails it)
        human = [m for m in members if (not m["is_bulk"] or from_me(m)) and not from_me.forged(m)]
        mine = [when(m) for m in members if from_me(m)]
        others = [when(m) for m in human if not from_me(m)]
        last = human[-1] if human else members[-1]
        needs = (not from_me(last) and bool(me & {norm_addr(a) for a in last["to_addrs"] or []})
                 and not last["is_bulk"])
        threads.append((key, needs, max(others) if others else None, max(mine) if mine else None))
    for key, needs, other_at, me_at in threads:
        await conn.execute(
            """insert into mail_threads (account_id, thread_key, needs_reply, last_from_other_at, last_from_me_at)
               values (%s, %s, %s, %s, %s)
               on conflict (account_id, thread_key) do update set
                   needs_reply = excluded.needs_reply,
                   -- "No reply needed" holds until someone writes again
                   no_reply_needed = case when excluded.last_from_other_at >
                                                coalesce(mail_threads.last_from_other_at, '-infinity')
                                          then false else mail_threads.no_reply_needed end,
                   last_from_other_at = excluded.last_from_other_at,
                   last_from_me_at = excluded.last_from_me_at""",
            (account["id"], key, needs, other_at, me_at))
    await conn.execute("delete from mail_threads where account_id = %s and not (thread_key = any(%s))",
                       (account["id"], [t[0] for t in threads]))


async def _notify_vips(conn, account: dict, now: datetime) -> int:
    """One `mail_vip` notification per new VIP message that needs a reply (dedupe on the message)."""
    rows = await (await conn.execute(
        f"""select t.thread_key, m.id as message_id, m.from_addr from mail_threads t
           join lateral (select id, from_addr from mail_messages
                         where account_id = t.account_id and thread_key = t.thread_key
                         -- the message the rule used: newest from someone else that is not bulk
                         order by (is_bulk or folder = 'sent' or {norm('from_addr')} = %s),
                                  coalesce(sent_at, created_at) desc, id desc
                         limit 1) m on true
           where t.account_id = %s and t.needs_reply and not t.no_reply_needed and t.last_from_other_at > %s""",
        (norm_addr(account["address"]), account["id"], now - VIP_NOTIFY_WINDOW))).fetchall()
    if not rows:
        return 0
    vips = await vip_set(conn, account["user_id"])
    n = 0
    for r in rows:
        if norm_addr(r["from_addr"]) not in vips:
            continue
        await worker.notify(conn, account["user_id"], "mail_vip", "A VIP email needs a reply",
                            f"From {r['from_addr']} to {account['address']}",
                            {"mail_thread": r["thread_key"], "account_id": str(account["id"])},
                            f"mail_vip:{account['id']}:{r['message_id']}")
        n += 1
    return n


def lock_key(account_id) -> int:
    """The advisory-lock key of one account's sync (a signed 64-bit int)."""
    return int.from_bytes(hashlib.sha256(f"uacc.mail.sync:{account_id}".encode()).digest()[:8], "big",
                          signed=True)


ALREADY_RUNNING = "a sync of this account is already running"


async def sync_account(pool, account_id: UUID, now: datetime) -> dict:
    """Fetch new mail for one account. A failure is stored in last_error (safe text), never raised. One sync per
    account at a time (session advisory lock, try-lock: a second one returns ALREADY_RUNNING and fetches nothing)."""
    async with pool.connection() as lock_conn:
        got = (await (await lock_conn.execute("select pg_try_advisory_lock(%s) as ok",
                                              (lock_key(account_id),))).fetchone())["ok"]
        await lock_conn.commit()
        if not got:
            return {"ok": False, "error": ALREADY_RUNNING}
        try:
            return await _sync_locked(pool, account_id, now)
        finally:
            with contextlib.suppress(Exception):
                await lock_conn.execute("select pg_advisory_unlock(%s)", (lock_key(account_id),))
                await lock_conn.commit()


async def _sync_locked(pool, account_id: UUID, now: datetime) -> dict:
    async with pool.connection() as conn:
        account = await (await conn.execute(f"select {ACCOUNT_COLS}, password_ciphertext from mail_accounts "
                                            "where id = %s", (account_id,))).fetchone()
        if account is None:
            return {"ok": False, "error": "account not found"}
        known_rows = await (await conn.execute("select folder, uid from mail_messages where account_id = %s",
                                               (account_id,))).fetchall()
        seen = {r["folder"]: (r["mailbox"], r["uidvalidity"]) for r in await (await conn.execute(
            "select folder, mailbox, uidvalidity from mail_mailboxes where account_id = %s", (account_id,))).fetchall()}
    known: dict[str, set[int]] = {"inbox": set(), "sent": set()}
    for r in known_rows:
        known[r["folder"]].add(r["uid"])
    password = None
    try:
        c = account_conn(account)
        password = c.password
        fetched = await asyncio.to_thread(fetch_account, c, now, known, seen)
        async with pool.connection() as conn, conn.transaction():
            # the row is held for the store phase: a delete waits, and an account deleted meanwhile is not an error
            if await (await conn.execute("select 1 from mail_accounts where id = %s for share",
                                         (account_id,))).fetchone() is None:
                return {"ok": False, "error": "the account was removed during the sync"}
            account = {**account, "sent_folder_found": fetched.get("sent_folder_found", True)}
            await conn.execute("update mail_accounts set sent_folder_found = %s where id = %s",
                               (account["sent_folder_found"], account_id))
            for folder, box in (fetched.get("mailboxes") or {}).items():
                if box.get("reset"):  # UIDVALIDITY (or the Sent folder) changed: the cached UIDs are stale
                    await conn.execute("delete from mail_messages where account_id = %s and folder = %s and uid > 0",
                                       (account_id, folder))
                    log.warning("mail: %s of account %s changed (UIDVALIDITY); its copies are fetched again",
                                folder, account_id)
                if box.get("uidvalidity") is not None:
                    await conn.execute(
                        """insert into mail_mailboxes (account_id, folder, mailbox, uidvalidity) values (%s, %s, %s, %s)
                           on conflict (account_id, folder) do update set mailbox = excluded.mailbox,
                               uidvalidity = excluded.uidvalidity, updated_at = now()""",
                        (account_id, folder, box["mailbox"], box["uidvalidity"]))
            new = 0
            for folder in ("inbox", "sent"):
                new += await _store(conn, account, folder, fetched.get(folder, []), now)
            await recompute(conn, account)
            await _notify_vips(conn, account, now)
            await conn.execute("update mail_accounts set last_sync_at = %s, last_error = null where id = %s",
                               (now, account_id))
        return {"ok": True, "new": new}
    except Exception as exc:  # noqa: BLE001 - stored, not raised
        err = safe_error(exc, password)
        log.warning("mail sync failed for account %s: %s", account_id, err)
        with contextlib.suppress(Exception):
            async with pool.connection() as conn:
                await conn.execute("update mail_accounts set last_error = %s where id = %s", (err, account_id))
        return {"ok": False, "error": err}


async def purge(pool, now: datetime) -> int:
    """Stored mail is kept 30 days: by date stored, and by date sent once the message has left the 14-day fetch
    window (a message with an old Date header but a recent arrival would otherwise be fetched again every sync)."""
    cutoff = now - timedelta(days=KEEP_DAYS)
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "delete from mail_messages where created_at < %s or (sent_at < %s and created_at < %s)",
            (cutoff, cutoff, now - timedelta(days=FETCH_DAYS + 1)))
        n = cur.rowcount
        await conn.execute("""delete from mail_threads t where not exists (
                                  select 1 from mail_messages m
                                  where m.account_id = t.account_id and m.thread_key = t.thread_key)""")
        await conn.execute("delete from mail_drafts where created_at < %s", (cutoff,))  # drafts: 30 days too
    return n


async def sync_all(pool, now: datetime, *, settings) -> int | None:
    """The 10-minute job: every owner's account (Release 3.4: a member, a demoted owner included, has no mail), one
    after another, then the 30-day purge. None when email is off."""
    if not settings.email_enabled:
        return None
    async with pool.connection() as conn:
        ids = [r["id"] for r in await (await conn.execute(
            """select a.id from mail_accounts a join users u on u.id = a.user_id
               where u.disabled_at is null and u.role = 'owner' order by a.created_at""")).fetchall()]
    for account_id in ids:
        try:
            await sync_account(pool, account_id, now)
        except Exception:  # noqa: BLE001 - one account never stops the others or the purge
            log.exception("mail sync crashed for account %s", account_id)
    await purge(pool, now)
    return len(ids)


_running: asyncio.Task | None = None
_background: set[asyncio.Task] = set()
_stopping = False  # set by stop(): no new sync starts while the running ones are cancelled


def _log_failure(task: asyncio.Task) -> None:
    _background.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("mail sync task failed", exc_info=task.exception())


async def _not_started() -> dict:
    return {"ok": False, "error": "the server is stopping"}


def start_account_sync(pool, account_id: UUID, now: datetime) -> asyncio.Task:
    """Sync now (route): in the background; the result lands in last_sync_at / last_error. None while stopping."""
    task = asyncio.create_task(_not_started() if _stopping else sync_account(pool, account_id, now))
    _background.add(task)
    task.add_done_callback(_log_failure)
    return task


async def scheduled_sync(pool, now: datetime, *, settings) -> None:
    """Scheduler entry: start a sync in its own task (a slow server never holds up the other jobs); skip the tick
    when the previous sync is still running."""
    global _running
    if _stopping or not settings.email_enabled or (_running is not None and not _running.done()):
        return
    _running = asyncio.create_task(sync_all(pool, now, settings=settings))
    _background.add(_running)
    _running.add_done_callback(_log_failure)


async def drain() -> None:
    """Wait for every running sync (tests)."""
    while _background:
        await asyncio.gather(*list(_background), return_exceptions=True)
        await asyncio.sleep(0)


async def stop() -> None:
    """Shutdown (main lifespan, after the scheduler is cancelled): no new sync starts, then every running one is
    cancelled and awaited until none is left."""
    global _running, _stopping
    _stopping = True
    try:
        while _background:
            tasks = list(_background)
            for task in tasks:
                task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*tasks, return_exceptions=True)
            _background.difference_update(tasks)
        _running = None
    finally:
        _stopping = False


# ---------------------------------------------------------------------------------------------------------------
# Triage queries (routes, catch-up, Task 4/7)

async def vip_set(conn, user_id: UUID) -> set[str]:
    return {r["address"] for r in await (await conn.execute("select address from mail_vips where user_id = %s",
                                                              (user_id,))).fetchall()}


async def needs_reply(conn, user_id: UUID, now: datetime, *, account_id: UUID | None = None,
                      limit: int = 200) -> list[dict]:
    """Threads that need the owner: VIPs first, then the oldest wait first. Subject/snippet are untrusted mail text."""
    rows = await (await conn.execute(
        f"""select t.account_id, a.address as account_address, t.thread_key, t.last_from_other_at,
                  m.subject, m.from_addr, m.from_name, left(m.body_text, 200) as snippet, m.attachments,
                  (select count(*) from mail_messages c where c.account_id = t.account_id
                       and c.thread_key = t.thread_key) as message_count,
                  exists (select 1 from mail_vips v where v.user_id = a.user_id and v.address = m.from_norm) as vip
           from mail_threads t join mail_accounts a on a.id = t.account_id
           join lateral (select subject, from_addr, from_name, body_text, attachments,
                                {norm('from_addr')} as from_norm
                         from mail_messages where account_id = t.account_id and thread_key = t.thread_key
                         order by (is_bulk or folder = 'sent' or {norm('from_addr')} = {norm('a.address')}),
                                  coalesce(sent_at, created_at) desc, id desc
                         limit 1) m on true
           where a.user_id = %s and t.needs_reply and not t.no_reply_needed
             and (%s::uuid is null or t.account_id = %s::uuid)
           order by vip desc, t.last_from_other_at asc nulls last limit %s""",
        (user_id, account_id, account_id, limit))).fetchall()
    out = []
    for r in rows:
        at = r["last_from_other_at"]
        out.append({"account_id": str(r["account_id"]), "account_address": r["account_address"],
                    "thread_key": r["thread_key"], "subject": r["subject"], "from_addr": r["from_addr"],
                    "from_name": r["from_name"], "vip": r["vip"], "snippet": r["snippet"],
                    "has_attachments": bool(r["attachments"]), "message_count": r["message_count"],
                    "last_from_other_at": at.isoformat() if at else None,
                    "age_s": max(0, int((now - at).total_seconds())) if at else 0, "untrusted": True})
    return out


async def thread_view(conn, user_id: UUID, key: str) -> dict | None:
    t = await (await conn.execute(
        """select t.*, a.address as account_address, a.username, a.sent_folder_found from mail_threads t
           join mail_accounts a on a.id = t.account_id where t.thread_key = %s and a.user_id = %s""",
        (key, user_id))).fetchone()
    if t is None:
        return None
    msgs = await (await conn.execute(
        """select id, folder, message_id, from_addr, from_name, to_addrs, cc_addrs, subject, sent_at, body_text,
                  attachments, is_bulk from mail_messages where account_id = %s and thread_key = %s
           order by coalesce(sent_at, created_at), id""", (t["account_id"], key))).fetchall()
    from_me = await from_me_rule(conn, {"id": t["account_id"], "address": t["account_address"],
                                        "username": t["username"], "sent_folder_found": t["sent_folder_found"]})
    vips = await vip_set(conn, user_id)
    return {
        "account_id": str(t["account_id"]), "account_address": t["account_address"], "thread_key": key,
        "subject": msgs[-1]["subject"] if msgs else "", "needs_reply": t["needs_reply"],
        "no_reply_needed": t["no_reply_needed"],
        "last_from_other_at": t["last_from_other_at"].isoformat() if t["last_from_other_at"] else None,
        "last_from_me_at": t["last_from_me_at"].isoformat() if t["last_from_me_at"] else None,
        "untrusted": True,
        "messages": [{"id": m["id"], "folder": m["folder"], "message_id": m["message_id"],
                      "from_addr": m["from_addr"], "from_name": m["from_name"], "to_addrs": m["to_addrs"],
                      "cc_addrs": m["cc_addrs"], "subject": m["subject"],
                      "sent_at": m["sent_at"].isoformat() if m["sent_at"] else None, "body_text": m["body_text"],
                      "attachments": m["attachments"], "is_bulk": m["is_bulk"],
                      "from_me": from_me(m), "from_me_unconfirmed": from_me.forged(m),
                      "vip": norm_addr(m["from_addr"]) in vips} for m in msgs],
    }


async def set_no_reply(conn, user_id: UUID, key: str, value: bool) -> bool:
    row = await (await conn.execute(
        """update mail_threads t set no_reply_needed = %s from mail_accounts a
           where a.id = t.account_id and a.user_id = %s and t.thread_key = %s returning t.thread_key""",
        (value, user_id, key))).fetchone()
    return row is not None


async def mail_waiting(w: catchup.Window) -> list[dict]:
    """Catch me up: email threads that need a reply (VIP first). The title is the subject: untrusted mail text."""
    items = await needs_reply(w.conn, w.user_id, w.now, limit=catchup.PER_PROVIDER)
    return [{"kind": "mail_needs_reply", "id": i["thread_key"], "title": i["subject"] or "(no subject)",
             "age_s": i["age_s"], "account": i["account_address"], "from_addr": i["from_addr"], "vip": i["vip"],
             "untrusted": True} for i in items]


if mail_waiting not in catchup.WAITING_PROVIDERS:
    catchup.WAITING_PROVIDERS.append(mail_waiting)


# ---------------------------------------------------------------------------------------------------------------
# Sending (Task 4): only ever from an approved, signed Send card (worker.handle_send_email)

MAX_RECIPIENTS = 20         # To + Cc + Bcc together
SUBJECT_MAX = 200
BODY_MAX = 20000            # characters
MAX_REFERENCES = 20         # newest ids kept in References
FORWARD_MIN_CHARS = 160     # received text shorter than this (normalised, without quotes) may be quoted whole
FORWARD_SHINGLE = 8         # words per shingle for the forward rule
FORWARD_SHARE = 0.5         # >= 50 % of a received message's shingles in the outgoing text = a forward
FORWARD_RUN_CHARS = 200     # or one shared run of consecutive shingles spanning >= 200 characters
SEND_TIMEOUT_S = 300.0      # whole SMTP conversation; past this the outcome is uncertain

# A plain address only (no display name, no comments, no quoted local part, ASCII): what the owner reads on the card is
# exactly what goes in the envelope.
_LOCAL = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_ADDRESS = re.compile(rf"{_LOCAL}@{_LABEL}(?:\.{_LABEL})+")
_HEADER_BAD = re.compile(r"[\x00-\x1f\x7f  \x85]")
_BODY_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ONE_ID = re.compile(r"<[!-;=?-~]{1,994}>")  # printable ASCII, no '<' or '>' inside, no spaces
# RFC 2047 encoded word: the header parser would decode it on the wire, so the recipient would read a text that is
# not what the card shows. Refused in every header value.
_ENCODED_WORD = re.compile(r"=\?[^?]+\?[bBqQ]\?[^?]*\?=")
SETTINGS = None  # the app's Settings (main.create_app sets it); read at the moment of approving and sending


def email_on() -> bool:
    """Email is switched on in this installation right now (fail closed when unknown)."""
    return bool(getattr(SETTINGS, "email_enabled", False))


def _no_encoded_word(value: str, what: str) -> None:
    if _ENCODED_WORD.search(value):
        raise ValueError(f"the {what} may not contain an encoded word (=?charset?q?...?=)")


class SendFailed(MailError):
    """Nothing went out (refused before the message data was accepted)."""


class SendUncertain(MailError):
    """The message data may have reached the server: never send it again automatically."""


def valid_address(value) -> str:
    """One plain address, lower case; ValueError otherwise."""
    if not isinstance(value, str) or _HEADER_BAD.search(value):
        raise ValueError("invalid address (one plain address per entry, no names or line breaks)")
    a = value.strip()
    _no_encoded_word(a, "address")
    if len(a) > 254 or not _ADDRESS.fullmatch(a) or len(a.split("@")[0]) > 64 or \
            email.utils.parseaddr(a) != ("", a):
        raise ValueError(f"invalid address {a[:80]!r} (one plain address per entry, like name@example.com)")
    return a.lower()


def header_text(value, what: str, limit: int) -> str:
    """A header value: no CR/LF or other control characters (refused, never stripped), 1..limit characters."""
    if not isinstance(value, str) or _HEADER_BAD.search(value):
        raise ValueError(f"the {what} must be one line without control characters")
    v = value.strip()
    if not 1 <= len(v) <= limit:
        raise ValueError(f"the {what} must be 1-{limit} characters")
    _no_encoded_word(v, what)
    return v


def body_text(value) -> str:
    if not isinstance(value, str) or _BODY_BAD.search(value):
        raise ValueError("the body must be plain text without control characters")
    v = value.replace("\r\n", "\n").replace("\r", "\n")
    if not v.strip() or len(v) > BODY_MAX:
        raise ValueError(f"the body must be 1-{BODY_MAX} characters")
    return v


def message_ids(value, what: str) -> list[str]:
    ids = value if isinstance(value, list) else [value]
    out = []
    for i in ids:
        if not isinstance(i, str) or not _ONE_ID.fullmatch(i) or _ENCODED_WORD.search(i):
            raise ValueError(f"invalid {what}")
        out.append(i)
    return out


def check_recipients(to, cc, bcc) -> tuple[list[str], list[str], list[str]]:
    """Valid, lower-cased, each address once (To before Cc before Bcc), at most MAX_RECIPIENTS, To not empty."""
    seen: set[str] = set()
    lists = []
    for values in (to, cc, bcc):
        if values is None:
            values = []
        if not isinstance(values, list):
            raise ValueError("recipients must be lists of addresses")
        out = []
        for v in values:
            a = valid_address(v)
            if a not in seen:
                seen.add(a)
                out.append(a)
        lists.append(out)
    if not lists[0]:
        raise ValueError("at least one recipient in To is needed")
    if len(seen) > MAX_RECIPIENTS:
        raise ValueError(f"at most {MAX_RECIPIENTS} recipients in all")
    return lists[0], lists[1], lists[2]


def check_send(p: dict) -> dict:
    """The sendable fields of a card payload or draft, validated again (ValueError)."""
    to, cc, bcc = check_recipients(p.get("to"), p.get("cc"), p.get("bcc"))
    if [*to, *cc, *bcc] != [*(p.get("to") or []), *(p.get("cc") or []), *(p.get("bcc") or [])]:
        raise ValueError("recipients are not in their checked form")
    account_id = UUID(str(p.get("account_id")))
    reply = p.get("in_reply_to")
    return {"account_id": str(account_id), "to": to, "cc": cc, "bcc": bcc,
            "subject": header_text(p.get("subject"), "subject", SUBJECT_MAX), "body": body_text(p.get("body")),
            "in_reply_to": message_ids(reply, "In-Reply-To")[0] if reply else None,
            "references": message_ids(p.get("references") or [], "References")[-MAX_REFERENCES:]}


def send_digest(payload: dict) -> bytes:
    """sha256 over the whole card payload in canonical JSON: what the owner approved, byte for byte."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).digest()


# Latin look-alikes from Cyrillic and Greek (after NFKD, lower case), so a swapped letter is still the same word
_LOOKALIKE = str.maketrans({"\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c",
                            "\u0445": "x", "\u0443": "y", "\u0456": "i", "\u0458": "j", "\u0455": "s",
                            "\u04bb": "h", "\u0501": "d", "\u051b": "q", "\u051d": "w", "\u043a": "k",
                            "\u043c": "m", "\u043d": "h", "\u0442": "t", "\u0432": "b",
                            "\u03bf": "o", "\u03b1": "a", "\u03bd": "v", "\u03b5": "e", "\u03b9": "i",
                            "\u03ba": "k", "\u03c1": "p", "\u03c4": "t", "\u03c5": "u", "\u03c7": "x"})
_INWORD_SPACE = re.compile(r"(?<=\w)[\u00a0\u2007\u202f\u2060](?=\w)")
_INWORD_SEP = re.compile(r"(?<=[^\W_])[-\u2010-\u2015'\u2019.\u00b7](?=[^\W_])")


def _norm_words_text(text: str) -> str:
    """Text as the forward rule reads it: no invisible or combining characters, compatibility forms folded
    (full-width letters, ligatures), accents dropped, common Cyrillic/Greek look-alikes as Latin, lower case, and
    separators inside a word (hyphen, dot, apostrophe, no-break space) removed. Applied to both sides."""
    t = _INWORD_SPACE.sub("", text or "")
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if ch in "\n\t" or unicodedata.category(ch)[0] not in "CM")
    t = t.lower().translate(_LOOKALIKE)
    return _INWORD_SEP.sub("", t)


def _words(text: str) -> list[str]:
    """Normalised words (see _norm_words_text): reformatting, re-wrapping, `>` quoting or invisible edits leave
    the same word stream."""
    return re.findall(r"[^\W_]+", _norm_words_text(text))


_REPLY_TAIL = re.compile(
    r"^\s*(on\b.{0,300}\bwrote:\s*$|-{2,}\s*(original|forwarded) message\s*-{2,}|from:\s.*$)", re.I)


def split_own(body: str) -> tuple[str, str]:
    """(what the writer added, the rest). The rest is the `>`-quoted lines and everything from the first reply or
    forward header ("On ... wrote:", "-----Original Message-----", "---------- Forwarded message ----------", an
    Outlook "From: ... / Sent: ..." block) onward. The forward rule checks both parts (a header on line 1 hides
    nothing); only the owner's own earlier Sent text is subtracted from either."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    own, rest = [], []
    for n, ln in enumerate(lines):
        m = _REPLY_TAIL.match(ln)
        if m:
            # a "From:" line starts a quoted header block only when Sent:/Date:/To:/Subject: follow closely
            if not ln.strip().lower().startswith("from:") or \
                    any(re.match(r"^\s*(sent|date|to|subject):", nxt, re.I) for nxt in lines[n + 1:n + 5]):
                rest.extend(lines[n:])
                break
        (rest if re.match(r"^\s*>", ln) else own).append(ln)
    return "\n".join(own), "\n".join(rest)


def own_words(body: str) -> str:
    """The text the writer added (split_own's first part)."""
    return split_own(body)[0]


def _hash(shingle: str) -> int:
    return int.from_bytes(hashlib.blake2b(shingle.encode(), digest_size=8).digest(), "big", signed=True)


def _fp(text: str) -> tuple[list[int], list[int]]:
    """(64-bit hashes of the 8-word shingles in order, the length of each normalised word)."""
    words = _words(text)
    k = FORWARD_SHINGLE
    return [_hash(" ".join(words[i:i + k])) for i in range(len(words) - k + 1)], [len(w) for w in words]


def fingerprint(body: str, folder: str) -> list[tuple[int, list[int], list[int]]]:
    """[(part, hashes, word_lens)]: a received message has two parts (0 what its sender wrote, 1 the quoted text and
    the tail); the owner's Sent mail one (what they wrote), which is what may be subtracted as their own."""
    own, rest = split_own(body)
    if folder == "sent":
        return [(0, *_fp(own))]
    return [(0, *_fp(own)), (1, *_fp(rest))]


def outgoing_shingles(text: str) -> set[int]:
    return set(_fp(text)[0])


def _part_forwarded(dset: set[int], hashes: list[int], lens: list[int], mine: set[int]) -> bool:
    """One part of a received message: >= 50 % of its shingles (not the owner's own) in the outgoing text, or one shared
    run of consecutive shingles spanning >= 200 characters; parts under 160 characters of such text never count."""
    k = FORWARD_SHINGLE
    theirs = [i for i, h in enumerate(hashes) if h not in mine]
    if not theirs:
        return False
    covered = {j for i in theirs for j in range(i, i + k)}
    if sum(lens[j] for j in covered) + len(covered) - 1 < FORWARD_MIN_CHARS:
        return False
    hits = {i for i in theirs if hashes[i] in dset}
    if not hits:
        return False
    if len(hits) >= FORWARD_SHARE * len(theirs):
        return True
    pre = [0]
    for n in lens:
        pre.append(pre[-1] + n)
    run = 0
    for i in range(len(hashes)):
        run = run + 1 if i in hits else 0
        if run:
            a, b = i - run + 1, min(i + k, len(lens))
            if pre[b] - pre[a] + (b - a - 1) >= FORWARD_RUN_CHARS:
                return True
    return False


def forwards_received(text: str, received: list[str], own: list[str] = ()) -> bool:
    """Hard rule 1 (never forward an email): `text` (subject and body) carries a large part of one received
    message. Deterministic shingle check on normalised words (_norm_words_text): each received message is checked as
    two parts (split_own: what its sender wrote, and its quoted text and tail), and shingles that also occur in
    the owner's own sent text (`own`: their signature, disclaimer, earlier mails) do not count. A part with at least 160
    characters of such text is forwarded when >= 50 % of its 8-word shingles appear in `text`, or when consecutive
    shared shingles span >= 200 characters. A one-word or invisible edit, a dropped sentence or re-quoting does not
    escape it; quoting a line or two, a short question, or a paraphrase passes. (The stored-mail check,
    copies_received, uses the same parts from the fingerprints made at sync time, with time order for `own`.)"""
    dset = outgoing_shingles(text)
    if not dset:
        return False
    mine = {h for o in own for h in fingerprint(o, "sent")[0][1]}
    return any(_part_forwarded(dset, hashes, lens, mine)
               for r in received for _, hashes, lens in fingerprint(r, "inbox"))


def forwards_fingerprints(dset: set[int], received: list[tuple], sent: list[tuple]) -> bool:
    """The pure part of copies_received (run in a thread): `received` [(at, hashes, word_lens)] candidate parts,
    `sent` [(at, hashes)]. Only Sent mail dated no later than a received message can be quoted in it, so only that
    mail counts as the owner's own text for it (M15)."""
    sent = sorted(sent, key=lambda s: s[0])
    for at, hashes, lens in received:
        mine = {h for s_at, s_hashes in sent if s_at <= at for h in s_hashes}
        if _part_forwarded(dset, list(hashes), list(lens), mine):
            return True
    return False


def _pg_array(values) -> str:
    """An int array literal: much cheaper to send than letting the driver adapt thousands of Python ints."""
    return "{" + ",".join(map(str, values)) + "}"


def _fingerprint_rows(body: str, folder: str) -> list[tuple[int, str, str]]:
    return [(part, _pg_array(h), _pg_array(n)) for part, h, n in fingerprint(body, folder)]


async def save_fingerprint(conn, message_id: int, folder: str, body: str) -> None:
    """Made once per stored message, off the event loop."""
    for part, hashes, lens in await asyncio.to_thread(_fingerprint_rows, body or "", folder):
        await conn.execute(
            """insert into mail_fingerprints (message_id, part, hashes, word_lens)
               values (%s, %s, %s::bigint[], %s::integer[]) on conflict (message_id, part) do nothing""",
            (message_id, part, hashes, lens))


FINGERPRINT_BACKFILL = 500  # per check: messages stored without a fingerprint (none in normal operation)


async def _backfill_fingerprints(conn, user_id: UUID) -> None:
    rows = await (await conn.execute(
        """select m.id, m.folder, m.body_text from mail_messages m join mail_accounts a on a.id = m.account_id
           where a.user_id = %s and not exists (select 1 from mail_fingerprints f where f.message_id = m.id)
           order by m.id desc limit %s""",
        (user_id, FINGERPRINT_BACKFILL))).fetchall()
    for r in rows:
        await save_fingerprint(conn, r["id"], r["folder"], r["body_text"])


async def copies_received(conn, user_id: UUID, text: str) -> bool:
    """The forward rule against this person's stored mail (used at draft/card creation and by the worker). Every
    stored received message (all of the 30-day retention: the orchestrator can read all of it) that shares at least one shingle
    with `text` is found through the fingerprint index; the shingle work runs in a thread, so a large mailbox never
    holds up the event loop. Order for "The owner's own text": a received message's time is when it was stored (no
    sender controls it, unlike a Date header), on both sides (the server's Sent copy keeps the stored time of the
    app's local copy it replaces, _store)."""
    await _backfill_fingerprints(conn, user_id)
    dset = await asyncio.to_thread(outgoing_shingles, text)
    if not dset:
        return False
    hashes = _pg_array(sorted(dset))
    received = await (await conn.execute(
        """select m.created_at as at, f.hashes, f.word_lens
           from mail_fingerprints f join mail_messages m on m.id = f.message_id
           join mail_accounts a on a.id = m.account_id
           where a.user_id = %s and m.folder = 'inbox' and f.hashes && %s::bigint[]""",
        (user_id, hashes))).fetchall()
    if not received:
        return False
    theirs = await asyncio.to_thread(lambda: _pg_array(sorted({h for r in received for h in r["hashes"]})))
    sent = await (await conn.execute(
        """select m.created_at as at, f.hashes
           from mail_fingerprints f join mail_messages m on m.id = f.message_id
           join mail_accounts a on a.id = m.account_id
           where a.user_id = %s and m.folder = 'sent' and f.part = 0 and f.hashes && %s::bigint[]""",
        (user_id, theirs))).fetchall()
    return await asyncio.to_thread(forwards_fingerprints, dset,
                                   [(r["at"], r["hashes"], r["word_lens"]) for r in received],
                                   [(r["at"], r["hashes"]) for r in sent])


def new_message_id(address: str) -> str:
    return email.utils.make_msgid(domain=address.rsplit("@", 1)[1].lower())


def build_message(address: str, *, to: list[str], cc: list[str], subject: str, body: str, message_id: str,
                  date: datetime, in_reply_to: str | None, references: list[str]) -> email.message.EmailMessage:
    """The RFC 5322 message (Bcc is envelope only). Every header value is checked: CR/LF is refused."""
    for a in [address, *to, *cc]:
        if valid_address(a) != a.lower():
            raise ValueError("invalid address")
    header_text(subject, "subject", SUBJECT_MAX)
    for i in [message_id, *([in_reply_to] if in_reply_to else []), *references]:
        message_ids(i, "message id")
    msg = email.message.EmailMessage(policy=email.policy.SMTP)
    msg["From"] = address
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg["Date"] = email.utils.format_datetime(date.astimezone(LOCAL_TZ))  # RFC 5322 with +0800
    msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = " ".join(references)
    msg.set_content(body_text(body), cte="quoted-printable")
    return msg


def send_blocking(c: Conn, msg: email.message.EmailMessage, rcpts: list[str]) -> None:
    """One SMTP conversation. Before DATA is accepted every failure is SendFailed; a failure while the message data
    is in flight (timeout, dropped connection) is SendUncertain. A refused recipient refuses the whole email."""
    data = msg.as_bytes(policy=email.policy.SMTP)
    try:
        smtp = smtp_connect(c)
    except Exception as exc:  # noqa: BLE001 - sign-in or connection: nothing was sent
        raise SendFailed(safe_error(exc, c.password)) from None
    try:
        try:
            code, _ = smtp.mail(c.address)
            if code != 250:
                raise SendFailed("the server refused the sender address")
            for r in rcpts:
                code, _ = smtp.rcpt(r)
                if code not in (250, 251):
                    with contextlib.suppress(Exception):
                        smtp.rset()
                    raise SendFailed(f"the server refused the recipient {r}; nothing was sent")
        except SendFailed:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SendFailed(safe_error(exc, c.password)) from None
        try:
            code, _ = smtp.data(data)
        except smtplib.SMTPDataError as exc:  # the server answered with an error: it did not take the message
            raise SendFailed(f"the server refused the message ({exc.smtp_code})") from None
        except Exception as exc:  # noqa: BLE001 - mid-transfer: it may have been delivered
            raise SendUncertain(safe_error(exc, c.password)) from None
        # smtplib returns (not raises) the reply to the message itself: anything but 250 (a 4xx or 5xx after the
        # data) is a definite refusal, so the message was not taken
        if code != 250:
            raise SendFailed(f"the server refused the message ({code})")
    finally:
        with contextlib.suppress(Exception):
            smtp.quit()
        with contextlib.suppress(Exception):
            smtp.close()


async def send(c: Conn, to: list[str], cc: list[str], bcc: list[str], subject: str, body: str,
               in_reply_to: str | None = None, references: list[str] | None = None, *, message_id: str | None = None,
               now: datetime | None = None) -> str:
    """Send one email from the account `c`; returns its Message-ID. Raises SendFailed / SendUncertain (an overall
    timeout is uncertain) or ValueError for a malformed email (nothing sent)."""
    message_id = message_id or new_message_id(c.address)
    msg = build_message(c.address, to=to, cc=cc, subject=subject, body=body, message_id=message_id,
                        date=now or datetime.now(UTC), in_reply_to=in_reply_to, references=references or [])
    try:
        await asyncio.wait_for(asyncio.to_thread(send_blocking, c, msg, [*to, *cc, *bcc]), SEND_TIMEOUT_S)
    except TimeoutError:
        raise SendUncertain("the server did not finish in time") from None
    return message_id


async def record_sent(conn, account: dict, *, message_id: str, to: list[str], cc: list[str], bcc: list[str],
                      subject: str, body: str, in_reply_to: str | None, references: list[str], at: datetime) -> None:
    """After a send: the account has now written to these addresses, and the mail counts as the owner's reply. Stored as
    a local Sent copy (uid < 0) until the Sent folder sync brings the server's copy (which replaces it); a provider
    that does not keep sent SMTP mail keeps the local copy for the 30 days."""
    await conn.execute("select id from mail_accounts where id = %s for update", (account["id"],))  # vs a sync
    root = thread_root(message_id, in_reply_to, references, subject)
    cur = await conn.execute(
        """insert into mail_messages (account_id, uid, folder, message_id, in_reply_to, refs, thread_key, from_addr,
                                      to_addrs, cc_addrs, subject, sent_at, body_text)
           values (%s, -nextval('mail_messages_id_seq'), 'sent', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           returning id, body_text""",
        (account["id"], message_id, in_reply_to, references, thread_key(account["id"], root),
         account["address"].lower(), to, cc, subject, at, cap_bytes(body)))
    row = await cur.fetchone()
    await save_fingerprint(conn, row["id"], "sent", row["body_text"])
    await add_contacts(conn, account["id"], [*to, *cc, *bcc], at)
    await recompute(conn, account)
