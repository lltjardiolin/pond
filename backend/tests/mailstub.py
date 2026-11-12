"""Local mail servers for tests: a small IMAP4rev1 server over TLS (or plaintext, to prove the client refuses it),
an aiosmtpd SMTP server (SMTPS or STARTTLS), and self-signed certificates made in the test. Never the internet."""
import datetime as dt
import email
import email.policy
import ipaddress
import re
import socket
import socketserver
import ssl
import threading
from dataclasses import dataclass, field
from pathlib import Path

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


# ------------------------------------------------------------------------------------------------ certificates

@dataclass
class Certs:
    ca: Path         # trust this
    cert: Path       # server certificate (localhost, 127.0.0.1), signed by ca
    key: Path
    rogue_cert: Path  # self-signed, not trusted by the client
    rogue_key: Path

    def server_context(self, rogue: bool = False) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.rogue_cert if rogue else self.cert, self.rogue_key if rogue else self.key)
        return ctx


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _write_key(key, path: Path) -> None:
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))


def make_certs(tmp: Path) -> Certs:
    now = dt.datetime.now(dt.UTC)
    san = x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = (x509.CertificateBuilder().subject_name(_name("Test CA")).issuer_name(_name("Test CA"))
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                       content_commitment=False, key_encipherment=False, data_encipherment=False,
                                       key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(_name("localhost")).issuer_name(ca.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .add_extension(san, critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    rogue_key = ec.generate_private_key(ec.SECP256R1())
    rogue = (x509.CertificateBuilder().subject_name(_name("localhost")).issuer_name(_name("localhost"))
             .public_key(rogue_key.public_key()).serial_number(x509.random_serial_number())
             .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
             .add_extension(san, critical=False).sign(rogue_key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    (tmp / "ca.pem").write_bytes(ca.public_bytes(pem))
    (tmp / "cert.pem").write_bytes(leaf.public_bytes(pem))
    _write_key(key, tmp / "key.pem")
    (tmp / "rogue.pem").write_bytes(rogue.public_bytes(pem))
    _write_key(rogue_key, tmp / "rogue-key.pem")
    return Certs(tmp / "ca.pem", tmp / "cert.pem", tmp / "key.pem", tmp / "rogue.pem", tmp / "rogue-key.pem")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ------------------------------------------------------------------------------------------------ IMAP

@dataclass
class Stored:
    uid: int
    raw: bytes
    internaldate: dt.datetime


@dataclass
class ImapState:
    user: str
    password: str
    folders: dict = field(default_factory=lambda: {"INBOX": [], "[Gmail]/Sent Mail": []})
    special: dict = field(default_factory=lambda: {"[Gmail]/Sent Mail": "\\Sent"})
    log: list = field(default_factory=list)
    next_uid: int = 100
    drop_on_login: bool = False  # close the connection mid-LOGIN (IMAP4.abort on the client)
    uidvalidity: dict = field(default_factory=dict)  # folder -> UIDVALIDITY (default 1)
    fail_body: set = field(default_factory=set)      # UIDs whose body-part FETCH answers NO

    def add(self, folder: str, raw: bytes | str, when: dt.datetime | None = None) -> int:
        self.next_uid += 1
        self.folders.setdefault(folder, []).append(
            Stored(self.next_uid, raw.encode() if isinstance(raw, str) else raw, when or dt.datetime.now(dt.UTC)))
        return self.next_uid


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _bodystructure(part) -> str:
    if part.is_multipart():
        return "(" + "".join(_bodystructure(p) for p in part.get_payload()) + f" {_q(part.get_content_subtype())})"
    maintype, sub = part.get_content_maintype(), part.get_content_subtype()
    params = part.get_params() or []
    params = params[1:]
    pstr = "(" + " ".join(f"{_q(k)} {_q(v if isinstance(v, str) else str(v))}" for k, v in params) + ")" \
        if params else "NIL"
    enc = (part.get("Content-Transfer-Encoding") or "7bit").strip()
    payload = part.get_payload()
    size = len(payload.encode() if isinstance(payload, str) else bytes(payload))
    disp, fn = part.get_content_disposition(), part.get_filename()
    dstr = f"({_q(disp)} ({_q('filename')} {_q(fn)}))" if disp and fn else (f"({_q(disp)} NIL)" if disp else "NIL")
    if maintype == "text":
        lines = payload.count("\n") if isinstance(payload, str) else 0
        return f"({_q(maintype)} {_q(sub)} {pstr} NIL NIL {_q(enc)} {size} {lines} NIL {dstr} NIL)"
    return f"({_q(maintype)} {_q(sub)} {pstr} NIL NIL {_q(enc)} {size} NIL {dstr} NIL)"


def _part(msg, number: str):
    node = msg
    for n in number.split("."):
        if node.is_multipart():
            node = node.get_payload()[int(n) - 1]
        elif n != "1":
            raise KeyError(number)
    return node


def _uidset(spec: str, uids: list[int]) -> list[int]:
    out = []
    for piece in spec.split(","):
        if ":" in piece:
            a, b = piece.split(":")
            lo = int(a)
            hi = max(uids or [0]) if b == "*" else int(b)
            out += [u for u in uids if lo <= u <= hi]
        elif int(piece) in uids:
            out.append(int(piece))
    return out


def _args(line: str) -> list[str]:
    return [a[1:-1].replace('\\"', '"').replace("\\\\", "\\") if a.startswith('"') else a
            for a in re.findall(r'"(?:[^"\\]|\\.)*"|\([^)]*\)|\S+', line)]


class _Handler(socketserver.StreamRequestHandler):
    def setup(self):
        srv = self.server
        if srv.ssl_ctx is not None:
            try:
                self.request = srv.ssl_ctx.wrap_socket(self.request, server_side=True)
            except (ssl.SSLError, OSError):
                self.request.close()
                raise
        super().setup()

    def w(self, data: bytes | str):
        self.wfile.write(data.encode() if isinstance(data, str) else data)

    def handle(self):
        st: ImapState = self.server.state
        selected = None
        self.w("* OK [CAPABILITY IMAP4rev1 SPECIAL-USE] stub ready\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            tag, _, rest = text.partition(" ")
            st.log.append(rest)
            args = _args(rest)
            cmd = args[0].upper() if args else ""
            if cmd == "CAPABILITY":
                self.w("* CAPABILITY IMAP4rev1 SPECIAL-USE\r\n" f"{tag} OK done\r\n")
            elif cmd == "LOGIN":
                if st.drop_on_login:
                    return
                if args[1:3] == [st.user, st.password]:
                    self.w(f"{tag} OK signed in\r\n")
                else:
                    self.w(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n")
            elif cmd == "LIST":
                for name in st.folders:
                    flags = "\\HasNoChildren" + (" " + st.special[name] if name in st.special else "")
                    self.w(f'* LIST ({flags}) "/" {_q(name)}\r\n')
                self.w(f"{tag} OK done\r\n")
            elif cmd in ("EXAMINE", "SELECT"):
                selected = args[1]
                if selected not in st.folders:
                    self.w(f"{tag} NO no such folder\r\n")
                    selected = None
                    continue
                self.w(f"* {len(st.folders[selected])} EXISTS\r\n"
                       f"* OK [UIDVALIDITY {st.uidvalidity.get(selected, 1)}] ok\r\n"
                       f"{tag} OK [{'READ-ONLY' if cmd == 'EXAMINE' else 'READ-WRITE'}] done\r\n")
            elif cmd == "UID" and len(args) > 1 and args[1].upper() == "SEARCH":
                since = dt.datetime.strptime(args[3], "%d-%b-%Y").replace(tzinfo=dt.UTC).date()
                uids = [m.uid for m in st.folders[selected] if m.internaldate.date() >= since]
                self.w(f"* SEARCH {' '.join(map(str, uids))}\r\n{tag} OK done\r\n")
            elif cmd == "UID" and len(args) > 1 and args[1].upper() == "FETCH":
                msgs = {m.uid: m for m in st.folders[selected]}
                items = rest.split(" ", 3)[3]
                if re.search(r"BODY(?:\.PEEK)?\[[\d.]+\]", items, re.I) and args[2].isdigit() \
                        and int(args[2]) in st.fail_body:
                    self.w(f"{tag} NO body fetch failed\r\n")
                    continue
                for seq, uid in enumerate(_uidset(args[2], sorted(msgs)), 1):
                    self._fetch(seq, msgs[uid], items)
                self.w(f"{tag} OK done\r\n")
            elif cmd == "LOGOUT":
                self.w(f"* BYE bye\r\n{tag} OK done\r\n")
                return
            elif cmd == "NOOP":
                self.w(f"{tag} OK done\r\n")
            else:
                self.w(f"{tag} BAD unknown\r\n")

    def _fetch(self, seq: int, m: Stored, items: str):
        msg = email.message_from_bytes(m.raw, policy=email.policy.compat32)
        out = [f"* {seq} FETCH (UID {m.uid}".encode()]
        up = items.upper()
        if "INTERNALDATE" in up:
            out.append(f' INTERNALDATE "{m.internaldate.strftime("%d-%b-%Y %H:%M:%S +0000")}"'.encode())
        if "BODYSTRUCTURE" in up:
            out.append(b" BODYSTRUCTURE " + _bodystructure(msg).encode())
        hm = re.search(r"BODY(?:\.PEEK)?\[HEADER\](?:<(\d+)\.(\d+)>)?", items, re.I)
        if hm:
            head = m.raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n" if b"\r\n\r\n" in m.raw else \
                m.raw.split(b"\n\n", 1)[0] + b"\n\n"
            key = "BODY[HEADER]"
            if hm.group(1):
                head = head[int(hm.group(1)):int(hm.group(1)) + int(hm.group(2))]
                key += f"<{hm.group(1)}>"
            out.append(f" {key} {{{len(head)}}}\r\n".encode() + head)
        for number, start, length in re.findall(r"BODY(?:\.PEEK)?\[([\d.]+)\](?:<(\d+)\.(\d+)>)?", items, re.I):
            payload = _part(msg, number).get_payload()
            data = payload.encode() if isinstance(payload, str) else bytes(payload)
            key = f"BODY[{number}]"
            if start:
                data = data[int(start):int(start) + int(length)]
                key += f"<{start}>"
            out.append(f" {key} {{{len(data)}}}\r\n".encode() + data)
        out.append(b")\r\n")
        self.w(b"".join(out))


class ImapServer:
    def __init__(self, state: ImapState, ssl_ctx: ssl.SSLContext | None):
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
        self.srv.daemon_threads = True
        self.srv.state, self.srv.ssl_ctx = state, ssl_ctx
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()


# ------------------------------------------------------------------------------------------------ SMTP

class _Sink:
    def __init__(self):
        self.messages = []

    async def handle_DATA(self, server, session, envelope):
        self.messages.append(envelope)
        return "250 OK"


class SmtpServer:
    """aiosmtpd: mode 'ssl' (SMTPS), 'starttls' (STARTTLS offered and required) or 'plain' (no TLS at all)."""

    def __init__(self, certs: Certs, mode: str, user: str, password: str):
        self.auth_calls: list[tuple[str, str]] = []
        self.port = free_port()
        self.sink = _Sink()
        kwargs = {"authenticator": self._auth}
        if mode == "ssl":
            kwargs.update(ssl_context=certs.server_context(), auth_require_tls=False)
        elif mode == "starttls":
            kwargs.update(tls_context=certs.server_context(), require_starttls=True, auth_require_tls=True)
        else:
            kwargs.update(auth_require_tls=False)
        self.user, self.password, self.certs, self.mode = user, password, certs, mode
        outer = self

        class _Ctl(Controller):
            def _trigger_server(self):
                with socket.create_connection(("127.0.0.1", self.port), 2.0) as s:
                    if outer.mode == "ssl":
                        ctx = ssl.create_default_context(cafile=str(outer.certs.ca))
                        with ctx.wrap_socket(s, server_hostname="localhost") as t:
                            t.recv(1024)
                    else:
                        s.recv(1024)

        self.ctl = _Ctl(self.sink, hostname="127.0.0.1", port=self.port, **kwargs)

    def _auth(self, server, session, envelope, mechanism, auth_data):
        login = auth_data.login.decode() if isinstance(auth_data.login, bytes) else auth_data.login
        pw = auth_data.password.decode() if isinstance(auth_data.password, bytes) else auth_data.password
        self.auth_calls.append((login, pw))
        ok = (login, pw) == (self.user, self.password)
        return AuthResult(success=ok, handled=False)

    def __enter__(self):
        self.ctl.start()
        return self

    def __exit__(self, *exc):
        self.ctl.stop()
