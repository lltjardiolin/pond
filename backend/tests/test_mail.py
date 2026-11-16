"""Release 3 Task 3: email accounts, the 10-minute sync, needs-reply triage, VIPs and the Mail API.

Local servers only (tests/mailstub.py: an IMAP4rev1 stub over TLS and aiosmtpd), certificates made here. The app
password must never come back in a response, a log, an audit row or an error."""
import asyncio
import hashlib
import logging
import secrets as pysecrets
import socket
import uuid
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import format_datetime, make_msgid

import pytest

from uacc import catchup, mail, mail_presets, vault
from uacc.api import mail_routes
from tests.mailstub import ImapServer, ImapState, SmtpServer, make_certs

H = {"x-uacc-request": "1"}
ME = "owner@globex.example.com"
PW = "abcd efgh ijkl mnop-SECRET"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    return make_certs(tmp_path_factory.mktemp("certs"))


@pytest.fixture(autouse=True)
def trust_test_ca(certs, monkeypatch):
    monkeypatch.setattr(mail, "CA_FILE", str(certs.ca))
    monkeypatch.setattr(mail, "TIMEOUT_S", 5.0)
    mail_routes._last_test.clear()
    mail_routes._last_sync.clear()


@pytest.fixture
def email_on(app, monkeypatch):
    monkeypatch.setattr(app.state.settings, "email_enabled", True)


@pytest.fixture
def imap_state():
    return ImapState(user=ME, password=PW)


@pytest.fixture
def imap(certs, imap_state):
    with ImapServer(imap_state, certs.server_context()) as srv:
        yield srv


def msg(frm, to, subject, body="Hello", *, cc=None, when=None, headers=None, in_reply_to=None, html=None,
        attachment=None, message_id=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, to, subject
    if cc:
        m["Cc"] = cc
    m["Date"] = format_datetime(when or datetime.now(UTC))
    m["Message-ID"] = message_id or make_msgid(domain="test.example")
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    for k, v in (headers or {}).items():
        m[k] = v
    if html is not None:
        m.set_content(html, subtype="html")
    else:
        m.set_content(body)
    if attachment:
        name, data = attachment
        m.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    return m


def raw(m: EmailMessage) -> bytes:
    return m.as_bytes(policy=SMTP_POLICY)


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else None


async def _account(app, user_id, port, *, address=ME, password=PW, smtp_port=465, smtp_security="ssl"):
    c = mail.Conn(address, "localhost", port, "localhost", smtp_port, smtp_security, address, password)
    async with app.state.pool.connection() as conn:
        return await mail.create_account(conn, user_id, c, "other")


async def _other_person(app, client):
    """A second owner signed in on `client` (replacing the cookie)."""
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role) values ('Other', 'owner') returning id")).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'T', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, now() + interval '1 hour', now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), user, device))
    client.cookies.set("uacc_session", token)
    return user


async def _unverify(app, signed_in):
    await _rows(app, "update web_sessions set verified_until = null where user_id = %s", signed_in["user_id"])


# ------------------------------------------------------------------------------------------------ presets

def test_presets_exact():
    p = mail_presets.PRESETS
    assert list(p) == ["gmail", "google_workspace", "hostinger", "bluehost", "microsoft", "other"]
    for k in ("gmail", "google_workspace"):
        assert (p[k]["imap_host"], p[k]["imap_port"], p[k]["smtp_host"]) == ("imap.gmail.com", 993, "smtp.gmail.com")
    assert (p["hostinger"]["imap_host"], p["hostinger"]["imap_port"], p["hostinger"]["smtp_host"],
            p["hostinger"]["smtp_port"]) == ("imap.hostinger.com", 993, "smtp.hostinger.com", 465)
    ms = p["microsoft"]
    assert (ms["imap_host"], ms["smtp_host"], ms["smtp_port"], ms["smtp_security"]) == \
        ("outlook.office365.com", "smtp.office365.com", 587, "starttls")
    assert "app passwords" in ms["note"] and "admin change" in ms["note"] and "not an app change" in ms["note"]
    assert mail_presets.resolve("bluehost", "x@example.org")["imap_host"] == "mail.example.org"
    assert mail_presets.resolve("hostinger", "owner@initech.example")["smtp_security"] == "ssl"
    with pytest.raises(ValueError):
        mail_presets.resolve("other", "x@example.org")
    assert mail_presets.resolve("other", "x@e.example", imap_host="i", smtp_host="s", smtp_port=587)["smtp_security"] \
        == "starttls"


# ------------------------------------------------------------------------------------------------ pure parsing

def test_html_to_text_offline(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("network used")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    text = mail.html_to_text('<html><head><style>p{}</style><script>alert(1)</script></head><body>'
                             '<p>Hi&nbsp;Owner,</p><img src="http://track.example/x.gif"><p>See <a href="http://e.x">'
                             'the deck</a> &amp; reply.</p><ul><li>one</li></ul></body></html>')
    assert text == "Hi Owner,\n\nSee the deck & reply.\n\n- one"
    assert "track.example" not in text and "alert" not in text


def test_bulk_and_thread_rules():
    assert mail.is_bulk({}, "no-reply@x.example") and mail.is_bulk({}, "noreply@x.example")
    assert mail.is_bulk({}, "notifications@github.example") and mail.is_bulk({}, "do-not-reply@x.example")
    assert mail.is_bulk({"List-Id": "<x.list>"}, "a@x.example")
    assert mail.is_bulk({"List-Unsubscribe": "<mailto:u@x>"}, "a@x.example")
    assert mail.is_bulk({"Precedence": "bulk"}, "a@x.example") and mail.is_bulk({"Auto-Submitted": "auto-replied"}, "a@x")
    assert not mail.is_bulk({"Auto-Submitted": "no"}, "alice@x.example")
    assert not mail.is_bulk({}, "noreen@x.example")
    assert mail.thread_root("<b@x>", "<a@x>", ["<root@x>", "<a@x>"], "Re: hi") == "<root@x>"
    assert mail.thread_root("<b@x>", "<a@x>", [], "Re: hi") == "<a@x>"
    assert mail.thread_root("<b@x>", None, [], "hi") == "<b@x>"
    assert mail.thread_root(None, None, [], "Re: Fwd: Hi  there") == "subject:hi there"
    assert mail.norm_addr("Owner+news@Globex.Example.com") == ME


def test_bodystructure_parts_and_attachments():
    data = [(b'1 (UID 7 BODYSTRUCTURE ((("text" "plain" ("charset" "utf-8") NIL NIL "quoted-printable" 10 1 NIL '
             b'NIL NIL)("text" "html" ("charset" "utf-8") NIL NIL "7bit" 20 1 NIL NIL NIL) "alternative")'
             b'("application" "pdf" ("name" "a.pdf") NIL NIL "base64" 400 NIL ("attachment" ("filename" '
             b'"contract.pdf")) NIL) "mixed") BODY[HEADER] {12}', b"Subject: x\r\n"), b")"]
    item = mail.parse_fetch(data)[0]
    assert item["UID"] == "7" and item["BODY[HEADER]"] == b"Subject: x\r\n"
    parts = mail.walk_structure(item["BODYSTRUCTURE"])
    assert [p.number for p in parts] == ["1.1", "1.2", "2"]
    body, atts = mail.choose_parts(parts)
    assert body.number == "1.1" and atts == [{"name": "contract.pdf", "size": 300}]


# ------------------------------------------------------------------------------------------------ sync

async def _seed(st: ImapState, now: datetime):
    """The needs-reply cases of spec 14.5."""
    t = lambda h: now - timedelta(hours=h)  # noqa: E731
    st.add("INBOX", raw(msg("Alice <alice@client.example>", ME, "Proposal", when=t(5))), t(5))
    st.add("INBOX", raw(msg("Bob <bob@client.example>", "other@client.example", "FYI", cc=ME, when=t(4))), t(4))
    st.add("INBOX", raw(msg("Service <no-reply@service.example>", ME, "Your receipt", when=t(4))), t(4))
    st.add("INBOX", raw(msg("Lister <news@lists.example>", ME, "Digest", headers={"List-Id": "<d.lists.example>"},
                            when=t(4))), t(4))
    st.add("INBOX", raw(msg("Promo <hello@shop.example>", ME, "Sale", headers={"Precedence": "bulk"}, when=t(4))),
           t(4))
    carol = msg("Carol <carol@partner.example>", ME, "Meeting", when=t(6))
    st.add("INBOX", raw(carol), t(6))
    st.add("[Gmail]/Sent Mail", raw(msg(ME, "carol@partner.example", "Re: Meeting", when=t(3),
                                        in_reply_to=carol["Message-ID"])), t(3))
    st.add("INBOX", raw(msg("Dave VIP <dave@bigco.example>", ME, "Urgent", when=t(1))), t(1))
    st.add("INBOX", raw(msg("Erin <erin@client.example>", ME, "Contract", body="Please sign the attached.", when=t(2),
                            attachment=("contract.pdf", b"%PDF-1.4 SECRET-ATTACHMENT-BYTES" * 40))), t(2))
    st.add("INBOX", raw(msg("Frank <frank@client.example>", ME, "Html only", html="<p>Hello <b>Owner</b></p>"
                            "<script>x()</script>", when=t(7))), t(7))
    st.add("INBOX", raw(msg("Old <old@client.example>", ME, "Too old", when=now - timedelta(days=20))),
           now - timedelta(days=20))


async def test_sync_triage_end_to_end(app, client, signed_in, email_on, imap, imap_state, caplog):
    caplog.set_level(logging.DEBUG)
    now = datetime.now(UTC)
    await _seed(imap_state, now)
    acc = await _account(app, signed_in["user_id"], imap.port)
    r = await client.post("/api/v2/mail/vips", json={"address": "Dave@BigCo.example"}, headers=H)
    assert r.status_code == 200 and r.json()["data"][0]["address"] == "dave@bigco.example"

    result = await mail.sync_account(app.state.pool, acc["id"], now)
    assert result == {"ok": True, "new": 10}  # the 20-day-old one is outside the 14-day window

    # read-only: EXAMINE, never SELECT or STORE; every body fetch peeks; the attachment is never fetched
    cmds = [c.upper() for c in imap_state.log]
    assert any(c.startswith("EXAMINE") for c in cmds)
    assert not any(c.startswith(("SELECT", "STORE", "UID STORE", "COPY", "UID COPY", "EXPUNGE")) for c in cmds)
    fetches = [c for c in cmds if c.startswith("UID FETCH")]
    assert fetches and all("BODY[" not in c and "RFC822" not in c.replace("RFC822.SIZE", "") for c in fetches)
    erin_uid = next(m.uid for m in imap_state.folders["INBOX"] if b"Contract" in m.raw)
    erin_body_fetches = [c for c in fetches if c.split()[2] == str(erin_uid) and "PEEK[1]" in c]
    assert erin_body_fetches and not any("PEEK[2]" in c for c in fetches)
    stored = await _rows(app, "select body_text, attachments from mail_messages where subject = 'Contract'")
    assert stored[0]["body_text"].strip() == "Please sign the attached."
    assert stored[0]["attachments"] == [{"name": "contract.pdf", "size": stored[0]["attachments"][0]["size"]}]
    assert stored[0]["attachments"][0]["size"] > 1000
    assert not await _rows(app, "select 1 from mail_messages where body_text like '%%SECRET-ATTACHMENT%%'")
    html = await _rows(app, "select body_text from mail_messages where subject = 'Html only'")
    assert html[0]["body_text"] == "Hello Owner"

    # the rule: Cc-only, no-reply, lists, bulk, and the thread Owner answered in Sent are out; VIP first, then oldest
    r = await client.get("/api/v2/mail/needs-reply")
    assert r.status_code == 200 and r.json()["enabled"] is True
    rows = r.json()["data"]
    assert [x["subject"] for x in rows] == ["Urgent", "Html only", "Proposal", "Contract"]
    assert rows[0]["vip"] is True and rows[0]["from_addr"] == "dave@bigco.example" and rows[0]["untrusted"] is True
    assert rows[3]["has_attachments"] is True and rows[0]["age_s"] >= 3500

    # Owner's reply made Carol's address a known contact ("New address" in Task 4)
    async with app.state.pool.connection() as conn:
        assert await mail.is_known_contact(conn, acc["id"], "Carol@partner.example")
        assert not await mail.is_known_contact(conn, acc["id"], "alice@client.example")

    # one mail_vip notification, and only once across syncs
    notes = await _rows(app, "select title, body from notifications where user_id = %s and kind = 'mail_vip'",
                        signed_in["user_id"])
    assert len(notes) == 1 and "dave@bigco.example" in notes[0]["body"]
    again = await mail.sync_account(app.state.pool, acc["id"], now + timedelta(minutes=10))
    assert again == {"ok": True, "new": 0}
    assert len(await _rows(app, "select 1 from notifications where kind = 'mail_vip' and user_id = %s",
                           signed_in["user_id"])) == 1

    # the thread reader
    key = rows[2]["thread_key"]
    t = (await client.get(f"/api/v2/mail/threads/{key}")).json()
    assert t["subject"] == "Proposal" and t["needs_reply"] and t["untrusted"] is True
    assert t["messages"][0]["from_addr"] == "alice@client.example" and t["messages"][0]["from_me"] is False
    carol_key = (await _rows(app, "select thread_key from mail_messages where subject = 'Meeting'"))[0]["thread_key"]
    ct = (await client.get(f"/api/v2/mail/threads/{carol_key}")).json()
    assert [m["from_me"] for m in ct["messages"]] == [False, True] and ct["needs_reply"] is False

    # No reply needed, then a new message from Alice brings the thread back
    r = await client.post(f"/api/v2/mail/threads/{key}/no-reply", headers=H)
    assert r.json() == {"ok": True, "no_reply_needed": True}
    assert "Proposal" not in [x["subject"] for x in (await client.get("/api/v2/mail/needs-reply")).json()["data"]]
    first = await _rows(app, "select message_id from mail_messages where subject = 'Proposal'")
    imap_state.add("INBOX", raw(msg("Alice <alice@client.example>", ME, "Re: Proposal", when=now + timedelta(minutes=5),
                                    in_reply_to=first[0]["message_id"])), now)
    await mail.sync_account(app.state.pool, acc["id"], now + timedelta(minutes=20))
    subjects = [x["subject"] for x in (await client.get("/api/v2/mail/needs-reply")).json()["data"]]
    assert "Re: Proposal" in subjects

    # catch me up lists mail needing a reply
    r = await client.get("/api/v2/catchup")
    waiting = [i for i in r.json()["waiting"] if i["kind"] == "mail_needs_reply"]
    assert waiting and waiting[0]["untrusted"] is True and {i["title"] for i in waiting} >= {"Urgent"}

    # the password appears nowhere: logs, accounts route, audit rows
    assert PW not in caplog.text
    body = (await client.get("/api/v2/mail/accounts")).text
    assert PW not in body and "ciphertext" not in body
    audit = await _rows(app, "select detail::text as d from audit_log where action like 'mail.%%'")
    assert audit and not any(PW in a["d"] for a in audit)


async def test_mail_vip_notification_only_for_vips_and_recent(app, signed_in, email_on, imap, imap_state):
    now = datetime.now(UTC)
    imap_state.add("INBOX", raw(msg("Vip Old <vip@x.example>", ME, "Old one", when=now - timedelta(days=3))),
                   now - timedelta(days=3))
    imap_state.add("INBOX", raw(msg("Not Vip <nv@x.example>", ME, "New one", when=now)), now)
    await _rows(app, "insert into mail_vips (user_id, address) values (%s, 'vip@x.example'), (%s, 'nv2@x.example')",
                signed_in["user_id"], signed_in["user_id"])
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    assert not await _rows(app, "select 1 from notifications where kind = 'mail_vip' and user_id = %s",
                           signed_in["user_id"])


async def test_sync_errors_are_stored_not_raised(app, signed_in, certs, imap_state, caplog):
    caplog.set_level(logging.DEBUG)
    # wrong password
    with ImapServer(imap_state, certs.server_context()) as srv:
        acc = await _account(app, signed_in["user_id"], srv.port, password="wrong-" + PW)
        out = await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC))
    assert out["ok"] is False and "sign-in refused" in out["error"]
    row = (await _rows(app, "select last_error, last_sync_at from mail_accounts where id = %s", acc["id"]))[0]
    assert row["last_error"] == out["error"] and row["last_sync_at"] is None and PW not in row["last_error"]
    # untrusted certificate
    with ImapServer(imap_state, certs.server_context(rogue=True)) as srv:
        acc2 = await _account(app, signed_in["user_id"], srv.port, address="b@globex.example.com")
        out = await mail.sync_account(app.state.pool, acc2["id"], datetime.now(UTC))
    assert out == {"ok": False, "error": "the server's TLS certificate could not be verified"}
    # a plaintext IMAP server: refused (no password sent)
    imap_state.log.clear()
    with ImapServer(imap_state, None) as srv:
        acc3 = await _account(app, signed_in["user_id"], srv.port, address="c@globex.example.com")
        out = await mail.sync_account(app.state.pool, acc3["id"], datetime.now(UTC))
    assert out["ok"] is False and not any(c.upper().startswith("LOGIN") for c in imap_state.log)
    # nobody listening
    acc4 = await _account(app, signed_in["user_id"], 1, address="d@globex.example.com")
    out = await mail.sync_account(app.state.pool, acc4["id"], datetime.now(UTC))
    assert out == {"ok": False, "error": "connection refused"}
    assert PW not in caplog.text


async def test_sync_all_off_and_scheduler_job(app, signed_in, imap, imap_state):
    assert app.state.settings.email_enabled is False  # off unless the environment turns it on
    assert "mail.sync" in app.state.scheduler._intervals
    assert app.state.scheduler._intervals["mail.sync"].every_s == 600
    acc = await _account(app, signed_in["user_id"], imap.port)
    imap_state.add("INBOX", raw(msg("a@x.example", ME, "hi")))
    assert await mail.sync_all(app.state.pool, datetime.now(UTC), settings=app.state.settings) is None
    await mail.scheduled_sync(app.state.pool, datetime.now(UTC), settings=app.state.settings)
    assert mail._running is None
    assert not imap_state.log and not await _rows(app, "select 1 from mail_messages where account_id = %s", acc["id"])


async def test_scheduled_sync_runs_in_background(app, signed_in, email_on, imap, imap_state):
    acc = await _account(app, signed_in["user_id"], imap.port)
    imap_state.add("INBOX", raw(msg("a@x.example", ME, "hi")))
    await mail.scheduled_sync(app.state.pool, datetime.now(UTC), settings=app.state.settings)
    task = mail._running
    await mail.scheduled_sync(app.state.pool, datetime.now(UTC), settings=app.state.settings)
    assert mail._running is task  # a second tick while running does not start another
    await task
    assert await _rows(app, "select 1 from mail_messages where account_id = %s", acc["id"])
    await mail.stop()


async def test_retention_purges_after_30_days(app, signed_in):
    acc = await _account(app, signed_in["user_id"], 1)
    now = datetime.now(UTC)
    for uid, age in ((1, 31), (2, 29)):
        await _rows(app, """insert into mail_messages (account_id, uid, folder, thread_key, from_addr, to_addrs,
                                                       sent_at, created_at)
                            values (%s, %s, 'inbox', %s, 'a@x.example', %s, %s, %s)""",
                    acc["id"], uid, f"k{uid}", [ME], now - timedelta(days=age), now - timedelta(days=age - 1))
        await _rows(app, "insert into mail_threads (account_id, thread_key, needs_reply) values (%s, %s, true)",
                    acc["id"], f"k{uid}")
    await _rows(app, """insert into mail_messages (account_id, uid, folder, thread_key, sent_at, created_at)
                        values (%s, 3, 'inbox', 'k2', %s, %s)""", acc["id"], now, now - timedelta(days=31))
    # an old Date header on mail that arrived today stays until it leaves the fetch window
    await _rows(app, """insert into mail_messages (account_id, uid, folder, thread_key, sent_at)
                        values (%s, 4, 'inbox', 'k2', %s)""", acc["id"], now - timedelta(days=40))
    assert await mail.purge(app.state.pool, now) == 2
    assert [r["uid"] for r in await _rows(app, "select uid from mail_messages where account_id = %s order by uid",
                                          acc["id"])] == [2, 4]
    assert [r["thread_key"] for r in await _rows(app, "select thread_key from mail_threads where account_id = %s",
                                                 acc["id"])] == ["k2"]


# ------------------------------------------------------------------------------------------------ test connection

async def test_connection_ssl_and_starttls(certs, imap, imap_state):
    with SmtpServer(certs, "ssl", ME, PW) as smtp:
        c = mail.Conn(ME, "localhost", imap.port, "localhost", smtp.port, "ssl", ME, PW)
        out = await mail.test_connection(c, "other")
        assert out == {"imap": "ok", "imap_detail": None, "smtp": "ok", "smtp_detail": None, "note": None}
        assert smtp.auth_calls == [(ME, PW)] and not smtp.sink.messages  # signed in, nothing sent
    with SmtpServer(certs, "starttls", ME, PW) as smtp:
        c = mail.Conn(ME, "localhost", imap.port, "localhost", smtp.port, "starttls", ME, PW)
        out = await mail.test_connection(c, "microsoft")
        assert out["smtp"] == "ok" and out["imap"] == "ok" and out["note"] is None
        with mail.smtp_session(c) as s:  # the reusable connection layer for Task 4
            assert s.sock is not None and hasattr(s.sock, "cipher")


async def test_connection_refuses_plaintext_smtp(certs, imap):
    with SmtpServer(certs, "plain", ME, PW) as smtp:
        c = mail.Conn(ME, "localhost", imap.port, "localhost", smtp.port, "starttls", ME, PW)
        out = await mail.test_connection(c, "microsoft")
        assert out["smtp"] == "error" and "STARTTLS" in out["smtp_detail"]
        assert smtp.auth_calls == []  # the password never went out in plaintext
        assert out["note"] == mail_presets.MICROSOFT_NOTE
        c2 = mail.Conn(ME, "localhost", imap.port, "localhost", smtp.port, "ssl", ME, PW)
        out = await mail.test_connection(c2, "other")
        assert out["smtp"] == "error" and smtp.auth_calls == []


async def test_connection_wrong_password_detail_is_safe(certs, imap):
    with SmtpServer(certs, "ssl", ME, "other") as smtp:
        c = mail.Conn(ME, "localhost", imap.port, "localhost", smtp.port, "ssl", ME, PW + "x")
        out = await mail.test_connection(c, "other")
    assert out["imap"] == out["smtp"] == "error"
    assert "sign-in refused" in out["imap_detail"] and "sign-in refused" in out["smtp_detail"]
    assert PW not in str(out) and "PW" not in repr(c) and PW not in repr(c)


# ------------------------------------------------------------------------------------------------ routes

def _body(port, smtp_port, **kw):
    return {"address": ME, "provider": "other", "password": PW, "imap_host": "localhost", "imap_port": port,
            "smtp_host": "localhost", "smtp_port": smtp_port, **kw}


async def test_accounts_routes(app, client, signed_in, email_on, imap, certs):
    with SmtpServer(certs, "ssl", ME, PW) as smtp:
        r = await client.post("/api/v2/mail/accounts/test", json=_body(imap.port, smtp.port), headers=H)
        assert r.status_code == 200 and r.json()["imap"] == "ok" and r.json()["smtp"] == "ok"
        r = await client.post("/api/v2/mail/accounts", json=_body(imap.port, smtp.port), headers=H)
        assert r.status_code == 200, r.text
        acc = r.json()
        assert PW not in r.text and "password" not in acc and acc["smtp_security"] == "ssl"
        assert acc["address"] == ME and acc["username"] == ME and acc["provider_label"] == "Other"
        mail_routes._last_test.clear()
        r = await client.post("/api/v2/mail/accounts/test", json={"account_id": acc["id"]}, headers=H)
        assert r.json()["imap"] == "ok" and r.json()["smtp"] == "ok"
    stored = (await _rows(app, "select password_ciphertext from mail_accounts where id = %s", acc["id"]))[0]
    assert vault.decrypt(stored["password_ciphertext"]) == PW and PW.encode() not in bytes(stored["password_ciphertext"])
    r = await client.post("/api/v2/mail/accounts", json=_body(imap.port, 465), headers=H)
    assert r.status_code == 409
    listing = await client.get("/api/v2/mail/accounts")
    assert listing.json()["enabled"] is True and [a["id"] for a in listing.json()["data"]] == [acc["id"]]
    assert PW not in listing.text and {p["provider"] for p in listing.json()["presets"]} >= {"gmail", "microsoft"}
    r = await client.delete(f"/api/v2/mail/accounts/{acc['id']}", headers=H)
    assert r.json() == {"deleted": True}
    assert not await _rows(app, "select 1 from mail_accounts where id = %s", acc["id"])
    audit = await _rows(app, "select action, detail::text as d from audit_log where action like 'mail.account.%%'")
    assert {a["action"] for a in audit} >= {"mail.account.add", "mail.account.delete", "mail.account.test"}
    assert not any(PW in a["d"] or "abcdefgh" in a["d"] for a in audit)


async def test_gmail_preset_strips_app_password_spaces(app, client, signed_in, email_on):
    r = await client.post("/api/v2/mail/accounts", json={"address": "Sam.Owner@Gmail.example", "provider": "gmail",
                                                         "password": "abcd efgh ijkl mnop"}, headers=H)
    acc = r.json()
    assert (acc["address"], acc["imap_host"], acc["smtp_host"], acc["smtp_port"]) == \
        ("sam.owner@gmail.example", "imap.gmail.com", "smtp.gmail.com", 465)
    row = (await _rows(app, "select password_ciphertext from mail_accounts where id = %s", acc["id"]))[0]
    assert vault.decrypt(row["password_ciphertext"]) == "abcdefghijklmnop"
    r = await client.post("/api/v2/mail/accounts", json={"address": "owner@initech.example", "provider": "hostinger",
                                                         "password": "x y"}, headers=H)
    assert (r.json()["imap_host"], r.json()["smtp_port"]) == ("imap.hostinger.com", 465)
    r = await client.post("/api/v2/mail/accounts", json={"address": "owner@ms.example", "provider": "microsoft",
                                                         "password": "p"}, headers=H)
    assert r.json()["smtp_security"] == "starttls" and "admin change" in r.json()["note"]


async def test_bad_bodies_never_echo_the_password(app, client, signed_in, email_on):
    for body in ({"provider": "other", "password": PW},  # missing address
                 {"address": ME, "provider": "nope", "password": PW},
                 {"address": "not-an-address", "provider": "gmail", "password": PW},
                 {"address": ME, "provider": "other", "password": PW},  # no hosts
                 {"address": ME, "provider": "gmail", "password": PW, "imap_port": "993"},
                 {"address": ME, "provider": "gmail", "password": PW * 40}):
        for path in ("/api/v2/mail/accounts", "/api/v2/mail/accounts/test"):
            r = await client.post(path, json=body, headers=H)
            assert r.status_code == 422, (path, body, r.text)
            assert PW not in r.text


async def test_step_up_needed_for_add_delete_and_unsaved_test(app, client, signed_in, email_on):
    acc = await _account(app, signed_in["user_id"], 1)
    await _unverify(app, signed_in)
    for method, path, body in (("post", "/api/v2/mail/accounts", _body(1, 1)),
                               ("post", "/api/v2/mail/accounts/test", _body(1, 1)),
                               ("delete", f"/api/v2/mail/accounts/{acc['id']}", None)):
        r = await client.request(method.upper(), path, json=body, headers=H)
        assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert await _rows(app, "select 1 from mail_accounts where id = %s", acc["id"])
    # a saved account's test uses the stored password: no step-up
    r = await client.post("/api/v2/mail/accounts/test", json={"account_id": str(acc["id"])}, headers=H)
    assert r.status_code == 200 and r.json()["imap"] == "error"


async def test_email_off_routes_say_so(app, client, signed_in):
    acc = await _account(app, signed_in["user_id"], 1)
    assert (await client.get("/api/v2/mail/accounts")).json()["enabled"] is False
    assert (await client.get("/api/v2/mail/needs-reply")).json()["enabled"] is False
    for path, body in (("/api/v2/mail/accounts", _body(1, 1)), ("/api/v2/mail/accounts/test", _body(1, 1)),
                       (f"/api/v2/mail/accounts/{acc['id']}/sync", None)):
        r = await client.post(path, json=body, headers=H)
        assert r.status_code == 409 and "turned off" in r.text
    # removing an account (and its secret) still works
    assert (await client.delete(f"/api/v2/mail/accounts/{acc['id']}", headers=H)).json() == {"deleted": True}


async def test_foreign_person_gets_404(app, client, signed_in, email_on, imap, imap_state):
    now = datetime.now(UTC)
    imap_state.add("INBOX", raw(msg("alice@client.example", ME, "Mine")), now)
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    key = (await _rows(app, "select thread_key from mail_threads where account_id = %s", acc["id"]))[0]["thread_key"]
    await _other_person(app, client)
    assert (await client.get(f"/api/v2/mail/threads/{key}")).status_code == 404
    assert (await client.post(f"/api/v2/mail/threads/{key}/no-reply", headers=H)).status_code == 404
    assert (await client.delete(f"/api/v2/mail/accounts/{acc['id']}", headers=H)).status_code == 404
    assert (await client.post("/api/v2/mail/accounts/test", json={"account_id": str(acc["id"])},
                              headers=H)).status_code == 404
    assert (await client.post(f"/api/v2/mail/accounts/{acc['id']}/sync", headers=H)).status_code == 404
    assert (await client.get("/api/v2/mail/needs-reply")).json()["data"] == []
    assert (await client.get("/api/v2/mail/accounts")).json()["data"] == []
    assert (await client.get("/api/v2/mail/threads/not-a-key")).status_code == 404
    assert await _rows(app, "select 1 from mail_accounts where id = %s", acc["id"])
    assert not (await _rows(app, "select no_reply_needed from mail_threads where thread_key = %s", key))[0][
        "no_reply_needed"]


async def test_vips_routes_and_header(app, client, signed_in):
    r = await client.post("/api/v2/mail/vips", json={"address": "x@y.example"})
    assert r.status_code == 403  # CSRF header required
    r = await client.post("/api/v2/mail/vips", json={"address": "Boss+work@Y.example"}, headers=H)
    assert [v["address"] for v in r.json()["data"]] == ["boss@y.example"]
    assert (await client.post("/api/v2/mail/vips", json={"address": "nope"}, headers=H)).status_code == 422
    assert [v["address"] for v in (await client.get("/api/v2/mail/vips")).json()["data"]] == ["boss@y.example"]
    r = await client.request("DELETE", "/api/v2/mail/vips", json={"address": "boss@y.example"}, headers=H)
    assert r.json()["data"] == []


async def test_sync_now_route(app, client, signed_in, email_on, imap, imap_state):
    """Sync now starts the sync in the background (202); the UI polls last_sync_at / last_error."""
    imap_state.add("INBOX", raw(msg("alice@client.example", ME, "Hello")))
    acc = await _account(app, signed_in["user_id"], imap.port)
    r = await client.post(f"/api/v2/mail/accounts/{acc['id']}/sync", headers=H)
    assert r.status_code == 202 and r.json() == {"started": True}
    await mail.drain()
    a = (await client.get("/api/v2/mail/accounts")).json()["data"][0]
    assert a["last_sync_at"] and a["last_error"] is None
    assert await _rows(app, "select 1 from mail_messages where account_id = %s", acc["id"])
    assert (await client.post(f"/api/v2/mail/accounts/{acc['id']}/sync", headers=H)).status_code == 429


async def test_catchup_provider_registered():
    assert mail.mail_waiting in catchup.WAITING_PROVIDERS


# ------------------------------------------------------------------------------------------------ fix round 1

async def test_hostile_bytes_are_cleaned_and_stored(app, signed_in, email_on, imap, imap_state):
    """C1: NUL in Message-ID / References / an attachment file name, and malformed MIME, never break a sync."""
    now = datetime.now(UTC)
    imap_state.add("INBOX", (f"From: x@client.example\r\nTo: {ME}\r\nSubject: nul id\r\n"
                             "Message-ID: <a\x00b@x>\r\nIn-Reply-To: <c\x00d@x>\r\nReferences: <e\x00f@x>\r\n"
                             f"Date: {format_datetime(now)}\r\n\r\nbody\r\n").encode(), now)
    imap_state.add("INBOX", raw(msg("y@client.example", ME, "nul file", attachment=("a\x00b.pdf", b"data"))), now)
    imap_state.add("INBOX", (f"From: z@client.example\r\nTo: {ME}\r\nSubject: broken mime\r\n"
                             "Content-Type: multipart/mixed; boundary=\"nope\"\r\n"
                             "Content-Transfer-Encoding: base64\r\n\r\n!!!not mime at all\x00\r\n").encode(), now)
    imap_state.add("INBOX", raw(msg("w@client.example", ME, "normal")), now)
    acc = await _account(app, signed_in["user_id"], imap.port)
    out = await mail.sync_account(app.state.pool, acc["id"], now)
    assert out == {"ok": True, "new": 4}
    rows = {r["subject"]: r for r in await _rows(
        app, "select subject, message_id, in_reply_to, refs, attachments::text as a from mail_messages")}
    assert rows["nul id"]["message_id"] == "<ab@x>" and rows["nul id"]["refs"] == ["<ef@x>"]
    assert rows["nul id"]["in_reply_to"] == "<cd@x>"
    assert "ab.pdf" in rows["nul file"]["a"] and "\\u0000" not in rows["nul file"]["a"]
    assert {"broken mime", "normal"} <= set(rows)


async def test_one_bad_message_is_skipped_not_the_rest(app, signed_in, email_on, imap, imap_state, monkeypatch,
                                                      caplog):
    now = datetime.now(UTC)
    bad = imap_state.add("INBOX", raw(msg("bad@client.example", ME, "bad")), now)
    imap_state.add("INBOX", raw(msg("good@client.example", ME, "good")), now)
    real = mail._insert_message

    async def flaky(conn, account, folder, m):
        if m["uid"] == bad:
            await conn.execute("select 1/0")
        return await real(conn, account, folder, m)

    monkeypatch.setattr(mail, "_insert_message", flaky)
    acc = await _account(app, signed_in["user_id"], imap.port)
    out = await mail.sync_account(app.state.pool, acc["id"], now)
    assert out == {"ok": True, "new": 1}
    assert [r["subject"] for r in await _rows(app, "select subject from mail_messages where account_id = %s",
                                              acc["id"])] == ["good"]
    assert "skipped" in caplog.text


async def test_account_deleted_mid_sync_is_not_raised(app, signed_in, email_on, imap, imap_state, monkeypatch):
    import asyncio
    imap_state.add("INBOX", raw(msg("a@client.example", ME, "hi")))
    acc = await _account(app, signed_in["user_id"], imap.port)
    loop = asyncio.get_running_loop()
    real = mail.fetch_account

    def fetch_then_delete(c, now, known, seen=None):
        got = real(c, now, known, seen)
        asyncio.run_coroutine_threadsafe(_rows(app, "delete from mail_accounts where id = %s", acc["id"]),
                                         loop).result(5)
        return got

    monkeypatch.setattr(mail, "fetch_account", fetch_then_delete)
    out = await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC))
    assert out["ok"] is False and PW not in out["error"]


async def test_sync_all_continues_after_an_account_fails(app, signed_in, email_on, imap, imap_state, monkeypatch,
                                                        caplog):
    a1 = await _account(app, signed_in["user_id"], imap.port, address="one@globex.example.com")
    a2 = await _account(app, signed_in["user_id"], imap.port)
    imap_state.add("INBOX", raw(msg("a@client.example", ME, "hi")))
    await _rows(app, """insert into mail_messages (account_id, uid, folder, thread_key, sent_at, created_at)
                        values (%s, 1, 'inbox', 'old', now() - interval '40 days', now() - interval '40 days')""",
                a2["id"])
    real = mail.sync_account

    async def boom(pool, account_id, now):
        if account_id == a1["id"]:
            raise RuntimeError("unexpected")
        return await real(pool, account_id, now)

    monkeypatch.setattr(mail, "sync_account", boom)
    assert await mail.sync_all(app.state.pool, datetime.now(UTC), settings=app.state.settings) >= 2
    assert await _rows(app, "select 1 from mail_messages where account_id = %s and subject = 'hi'", a2["id"])
    assert not await _rows(app, "select 1 from mail_messages where thread_key = 'old'")  # the purge still ran
    assert "mail sync crashed" in caplog.text


async def test_scheduled_sync_failure_is_logged(app, email_on, monkeypatch, caplog):
    async def broken(pool, now, *, settings):
        raise RuntimeError("kaput")

    monkeypatch.setattr(mail, "sync_all", broken)
    await mail.scheduled_sync(app.state.pool, datetime.now(UTC), settings=app.state.settings)
    await mail.drain()
    assert "mail sync task failed" in caplog.text
    await mail.stop()


async def test_concurrent_sync_of_one_account_is_refused(app, signed_in, email_on, imap, imap_state):
    """I1: a second sync of the same account while one runs answers "already running" and fetches nothing."""
    imap_state.add("INBOX", raw(msg("a@client.example", ME, "hi")))
    acc = await _account(app, signed_in["user_id"], imap.port)
    async with app.state.pool.connection() as holder:
        await holder.execute("select pg_advisory_lock(%s)", (mail.lock_key(acc["id"]),))
        try:
            out = await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC))
        finally:
            await holder.execute("select pg_advisory_unlock(%s)", (mail.lock_key(acc["id"]),))
    assert out == {"ok": False, "error": "a sync of this account is already running"}
    assert not imap_state.log
    row = (await _rows(app, "select last_error from mail_accounts where id = %s", acc["id"]))[0]
    assert row["last_error"] is None  # not an account problem
    assert (await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC)))["ok"] is True


async def test_automated_message_last_does_not_hide_a_question(app, client, signed_in, email_on, imap, imap_state):
    """I2: an out-of-office reply (or a hostile Precedence: bulk) arriving last keeps the human question open."""
    now = datetime.now(UTC)
    q1 = msg("Alice <alice@client.example>", ME, "Question", cc="colleague@client.example", when=now - timedelta(hours=3))
    imap_state.add("INBOX", raw(q1), now - timedelta(hours=3))
    imap_state.add("INBOX", raw(msg("colleague@client.example", [ME, "alice@client.example"], "Out of office: Question",
                                    in_reply_to=q1["Message-ID"], headers={"Auto-Submitted": "auto-replied"},
                                    when=now - timedelta(hours=2))), now - timedelta(hours=2))
    q2 = msg("Bob <bob@client.example>", ME, "Second", when=now - timedelta(hours=4))
    imap_state.add("INBOX", raw(q2), now - timedelta(hours=4))
    imap_state.add("INBOX", raw(msg("mallory@client.example", ME, "Re: Second", in_reply_to=q2["Message-ID"],
                                    headers={"Precedence": "bulk"}, when=now - timedelta(hours=1))),
                   now - timedelta(hours=1))
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    rows = (await client.get("/api/v2/mail/needs-reply")).json()["data"]
    assert [(r["subject"], r["from_addr"]) for r in rows] == [("Second", "bob@client.example"),
                                                             ("Question", "alice@client.example")]
    assert rows[1]["age_s"] >= 3 * 3600 - 60  # age of Alice's message, not of the auto-reply


async def test_vip_dedupe_key_is_per_message(app, signed_in, email_on, imap, imap_state):
    now = datetime.now(UTC)
    imap_state.add("INBOX", raw(msg("vip@x.example", ME, "Hi")), now)
    await _rows(app, "insert into mail_vips (user_id, address) values (%s, 'vip@x.example')", signed_in["user_id"])
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    note = (await _rows(app, "select dedupe_key, link from notifications where kind = 'mail_vip' and user_id = %s",
                        signed_in["user_id"]))[0]
    mid = (await _rows(app, "select id, thread_key from mail_messages where account_id = %s", acc["id"]))[0]
    assert note["dedupe_key"] == f"mail_vip:{acc['id']}:{mid['id']}"
    assert note["link"]["mail_thread"] == mid["thread_key"]


async def test_header_fetch_is_capped(app, signed_in, email_on, imap, imap_state):
    imap_state.add("INBOX", raw(msg("a@client.example", ME, "hi", headers={"X-Junk": "x" * 900})))
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC))
    fetches = [c for c in imap_state.log if "HEADER" in c.upper()]
    assert fetches and all("BODY.PEEK[HEADER]<0.65536>" in c for c in fetches)
    assert await _rows(app, "select 1 from mail_messages where subject = 'hi'")


@pytest.mark.parametrize("folders,special,expect", [
    ({"INBOX": [], "INBOX.Sent": []}, {}, "INBOX.Sent"),
    ({"INBOX": [], "[Gmail]/Sent Mail": []}, {}, "[Gmail]/Sent Mail"),
    ({"INBOX": [], "Gesendet": []}, {"Gesendet": "\\Sent"}, "Gesendet"),
    ({"INBOX": [], "Archive": []}, {}, None),
])
async def test_sent_folder_fallbacks(app, signed_in, email_on, certs, folders, special, expect):
    st = ImapState(user=ME, password=PW, folders=folders, special=special)
    st.add("INBOX", raw(msg("a@client.example", ME, "Hi")))
    if expect:
        st.add(expect, raw(msg(ME, "a@client.example", "Re: Hi")))
    with ImapServer(st, certs.server_context()) as srv:
        acc = await _account(app, signed_in["user_id"], srv.port)
        out = await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC))
    assert out == {"ok": True, "new": 2 if expect else 1}
    examined = [c for c in st.log if c.upper().startswith("EXAMINE")]
    assert len(examined) == (2 if expect else 1)
    if expect:
        assert expect in examined[1]
        assert await _rows(app, "select 1 from mail_messages where account_id = %s and folder = 'sent'", acc["id"])


async def test_imap_drop_during_login_is_not_a_wrong_password(app, signed_in, certs, imap_state):
    imap_state.drop_on_login = True
    with ImapServer(imap_state, certs.server_context()) as srv:
        acc = await _account(app, signed_in["user_id"], srv.port)
        out = await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC))
    assert out["ok"] is False and "sign-in refused" not in out["error"]


def test_since_is_english_whatever_the_locale(monkeypatch):
    import time as _time
    monkeypatch.setattr(_time, "strftime", lambda *a, **k: "WRONG")
    assert mail._since(datetime(2026, 11, 15, 12, tzinfo=UTC)) == "01-Nov-2026"


async def test_foreign_account_filter_is_404(app, client, signed_in):
    acc = await _account(app, signed_in["user_id"], 1)
    assert (await client.get(f"/api/v2/mail/needs-reply?account_id={acc['id']}")).status_code == 200
    await _other_person(app, client)
    assert (await client.get(f"/api/v2/mail/needs-reply?account_id={acc['id']}")).status_code == 404


async def test_smtp_security_case_insensitive(app, client, signed_in, email_on):
    r = await client.post("/api/v2/mail/accounts", headers=H, json={
        "address": "x@corp.example", "provider": "other", "password": "p", "imap_host": "imap.corp.example",
        "smtp_host": "smtp.corp.example", "smtp_port": 587, "smtp_security": " STARTTLS "})
    assert r.status_code == 200 and r.json()["smtp_security"] == "starttls"


async def test_test_endpoint_rate_limited(app, client, signed_in, email_on):
    acc = await _account(app, signed_in["user_id"], 1)
    r = await client.post("/api/v2/mail/accounts/test", json={"account_id": str(acc["id"])}, headers=H)
    assert r.status_code == 200
    r = await client.post("/api/v2/mail/accounts/test", json={"account_id": str(acc["id"])}, headers=H)
    assert r.status_code == 429
    r = await client.post("/api/v2/mail/accounts/test", json=_body(1, 1), headers=H)
    assert r.status_code == 429


async def test_no_reply_undo(app, client, signed_in, email_on, imap, imap_state):
    imap_state.add("INBOX", raw(msg("a@client.example", ME, "Ask")))
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC))
    key = (await client.get("/api/v2/mail/needs-reply")).json()["data"][0]["thread_key"]
    await client.post(f"/api/v2/mail/threads/{key}/no-reply", headers=H)
    assert (await client.get("/api/v2/mail/needs-reply")).json()["data"] == []
    r = await client.post(f"/api/v2/mail/threads/{key}/no-reply", json={"no_reply_needed": False}, headers=H)
    assert r.json() == {"ok": True, "no_reply_needed": False}
    assert [x["thread_key"] for x in (await client.get("/api/v2/mail/needs-reply")).json()["data"]] == [key]


async def test_reply_without_ids_joins_by_subject(app, signed_in, email_on, imap, imap_state):
    now = datetime.now(UTC)
    imap_state.add("INBOX", raw(msg("a@client.example", ME, "Budget", when=now - timedelta(hours=2))),
                   now - timedelta(hours=2))
    m = msg(ME, "a@client.example", "RE: Budget", when=now - timedelta(hours=1))
    imap_state.add("[Gmail]/Sent Mail", raw(m), now - timedelta(hours=1))
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    keys = {r["thread_key"] for r in await _rows(app, "select thread_key from mail_messages where account_id = %s",
                                                  acc["id"])}
    assert len(keys) == 1
    assert not (await _rows(app, "select needs_reply from mail_threads where account_id = %s", acc["id"]))[0][
        "needs_reply"]


# ------------------------------------------------------------------------------------------------ fix round 2

async def _thread_of(app, acc_id, subject):
    key = (await _rows(app, "select thread_key from mail_messages where account_id = %s and subject = %s",
                       acc_id, subject))[0]["thread_key"]
    return (await _rows(app, "select * from mail_threads where account_id = %s and thread_key = %s",
                        acc_id, key))[0], key


async def test_forged_from_me_in_inbox_does_not_close_the_thread(app, client, signed_in, email_on, imap, imap_state):
    """M8: From: <account address> in INBOX is "from me" only when the same Message-ID is in Sent."""
    now = datetime.now(UTC)
    q = msg("Alice <alice@client.example>", ME, "Invoice", when=now - timedelta(hours=3))
    imap_state.add("INBOX", raw(q), now - timedelta(hours=3))
    imap_state.add("INBOX", raw(msg(ME, "alice@client.example", "Re: Invoice", in_reply_to=q["Message-ID"],
                                    when=now - timedelta(hours=1))), now - timedelta(hours=1))
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    t, key = await _thread_of(app, acc["id"], "Invoice")
    assert t["needs_reply"] is True and t["last_from_me_at"] is None
    listed = (await client.get("/api/v2/mail/needs-reply")).json()["data"]
    assert [(x["thread_key"], x["from_addr"], x["subject"]) for x in listed] == [(key, "alice@client.example", "Invoice")]
    view = (await client.get(f"/api/v2/mail/threads/{key}")).json()
    assert [m["from_me"] for m in view["messages"]] == [False, False]
    assert [m["from_me_unconfirmed"] for m in view["messages"]] == [False, True]
    # also when the forged message is addressed to Owner
    imap_state.add("INBOX", raw(msg(ME, ME, "Re: Invoice", in_reply_to=q["Message-ID"], when=now)), now)
    await mail.sync_account(app.state.pool, acc["id"], now + timedelta(minutes=10))
    t, _ = await _thread_of(app, acc["id"], "Invoice")
    assert t["needs_reply"] is True and t["last_from_me_at"] is None


async def test_genuine_self_cc_still_counts_as_replied(app, client, signed_in, email_on, imap, imap_state):
    now = datetime.now(UTC)
    q = msg("Alice <alice@client.example>", ME, "Quote", when=now - timedelta(hours=3))
    imap_state.add("INBOX", raw(q), now - timedelta(hours=3))
    reply = msg(ME, "alice@client.example", "Re: Quote", cc=ME, in_reply_to=q["Message-ID"],
                when=now - timedelta(hours=1))
    imap_state.add("INBOX", raw(reply), now - timedelta(hours=1))
    imap_state.add("[Gmail]/Sent Mail", raw(reply), now - timedelta(hours=1))
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    t, key = await _thread_of(app, acc["id"], "Quote")
    assert t["needs_reply"] is False and t["last_from_me_at"] is not None
    view = (await client.get(f"/api/v2/mail/threads/{key}")).json()
    assert [m["from_me"] for m in view["messages"]] == [False, True, True]


async def test_no_sent_folder_trusts_from(app, signed_in, email_on, certs):
    """An account without any Sent folder keeps the From rule (nothing better to go on)."""
    now = datetime.now(UTC)
    st = ImapState(user=ME, password=PW, folders={"INBOX": []}, special={})
    q = msg("Alice <alice@client.example>", ME, "Plan", when=now - timedelta(hours=3))
    st.add("INBOX", raw(q), now - timedelta(hours=3))
    st.add("INBOX", raw(msg(ME, "alice@client.example", "Re: Plan", in_reply_to=q["Message-ID"],
                            when=now - timedelta(hours=1))), now - timedelta(hours=1))
    with ImapServer(st, certs.server_context()) as srv:
        acc = await _account(app, signed_in["user_id"], srv.port)
        await mail.sync_account(app.state.pool, acc["id"], now)
    t, _ = await _thread_of(app, acc["id"], "Plan")
    assert t["needs_reply"] is False
    assert (await _rows(app, "select sent_folder_found from mail_accounts where id = %s",
                        acc["id"]))[0]["sent_folder_found"] is False


async def test_forged_from_me_does_not_silence_a_vip(app, signed_in, email_on, imap, imap_state):
    now = datetime.now(UTC)
    q = msg("vip@x.example", ME, "Board", when=now - timedelta(minutes=30))
    imap_state.add("INBOX", raw(q), now)
    imap_state.add("INBOX", raw(msg(ME, ME, "Re: Board", in_reply_to=q["Message-ID"], when=now)), now)
    await _rows(app, "insert into mail_vips (user_id, address) values (%s, 'vip@x.example')", signed_in["user_id"])
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    assert len(await _rows(app, "select 1 from notifications where kind = 'mail_vip' and user_id = %s",
                           signed_in["user_id"])) == 1


# ------------------------------------------------------------------------------------------------ fix round 3

async def test_replayed_sent_message_id_does_not_confirm_or_merge(app, client, signed_in, email_on, imap, imap_state):
    """M8b: Mallory (Cc'd on Alice's question) sends From: owner@ with In-Reply-To Alice's id and the Message-ID of
    Owner's week-old mail to them, with a fresh Date. Not the same message as the Sent copy -> not "from me", and
    Alice's thread is not merged with the old Owner-Mallory thread."""
    now = datetime.now(UTC)
    old = msg(ME, "mallory@client.example", "Lunch", when=now - timedelta(days=7))
    imap_state.add("[Gmail]/Sent Mail", raw(old), now - timedelta(days=7))
    q = msg("Alice <alice@client.example>", ME, "Contract terms", cc="mallory@client.example", when=now - timedelta(hours=2))
    imap_state.add("INBOX", raw(q), now - timedelta(hours=2))
    imap_state.add("INBOX", raw(msg(ME, "alice@client.example", "Re: Contract terms", in_reply_to=q["Message-ID"],
                                    message_id=old["Message-ID"], when=now)), now)
    acc = await _account(app, signed_in["user_id"], imap.port)
    await mail.sync_account(app.state.pool, acc["id"], now)
    t, key = await _thread_of(app, acc["id"], "Contract terms")
    assert t["needs_reply"] is True and t["last_from_me_at"] is None
    lunch_key = (await _rows(app, "select thread_key from mail_messages where account_id = %s and subject = 'Lunch'",
                             acc["id"]))[0]["thread_key"]
    assert lunch_key != key
    listed = (await client.get("/api/v2/mail/needs-reply")).json()["data"]
    assert [(x["thread_key"], x["from_addr"]) for x in listed] == [(key, "alice@client.example")]
    view = (await client.get(f"/api/v2/mail/threads/{key}")).json()
    assert [(m["from_me"], m["from_me_unconfirmed"]) for m in view["messages"]] == [(False, False), (False, True)]


def test_same_message_rule():
    t = datetime(2026, 11, 10, 9, tzinfo=UTC)
    a = {"message_id": "<x@y>", "sent_at": t, "to_addrs": ["Alice+a@Client.example", "b@c.example"]}
    assert mail.same_message(a, {**a, "sent_at": t + timedelta(minutes=5), "to_addrs": ["b@c.example", "alice@client.example"]})
    assert not mail.same_message(a, {**a, "sent_at": t + timedelta(minutes=6)})
    assert not mail.same_message(a, {**a, "sent_at": None})
    assert not mail.same_message(a, {**a, "to_addrs": ["alice@client.example"]})
    assert not mail.same_message(a, {**a, "message_id": "<z@y>"})
    assert not mail.same_message({**a, "message_id": None}, {**a, "message_id": None})


async def test_no_sync_starts_while_mail_stops(app, signed_in, email_on, monkeypatch):
    """Code review 3: once stop() runs, a scheduler tick or a Sync now starts nothing; stop() waits for every task."""
    in_cancel = asyncio.Event()

    async def slow(pool, now, *, settings):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            in_cancel.set()
            await asyncio.sleep(0.2)  # still winding down while stop() waits
            raise

    monkeypatch.setattr(mail, "sync_all", slow)
    await mail.scheduled_sync(app.state.pool, datetime.now(UTC), settings=app.state.settings)
    stopping = asyncio.create_task(mail.stop())
    await in_cancel.wait()
    monkeypatch.setattr(mail, "_running", None)  # as if the slow sync had already finished
    await mail.scheduled_sync(app.state.pool, datetime.now(UTC), settings=app.state.settings)
    assert mail._running is None
    late = mail.start_account_sync(app.state.pool, uuid.uuid4(), datetime.now(UTC))
    assert (await late) == {"ok": False, "error": "the server is stopping"}
    await stopping
    assert not mail._background and mail._stopping is False


async def test_uidvalidity_change_drops_the_mailboxs_cached_copies(app, signed_in, email_on, imap, imap_state):
    """Astra / T3 M3: UIDVALIDITY is kept per mailbox; when it changes, the old UIDs name other messages, so that
    mailbox's cached copies go and its messages are fetched again (the other mailbox is untouched)."""
    acc = await _account(app, signed_in["user_id"], imap.port)
    imap_state.add("INBOX", raw(msg("a@client.example", ME, "old one")))
    imap_state.add("[Gmail]/Sent Mail", raw(msg(ME, "b@client.example", "sent one")))
    assert (await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC)))["ok"]
    boxes = await _rows(app, "select folder, mailbox, uidvalidity from mail_mailboxes where account_id = %s "
                             "order by folder", acc["id"])
    assert [(b["folder"], b["mailbox"], b["uidvalidity"]) for b in boxes] == [
        ("inbox", "INBOX", 1), ("sent", "[Gmail]/Sent Mail", 1)]
    # the mailbox is rebuilt: same UID, another message
    uid = imap_state.folders["INBOX"][0].uid
    imap_state.folders["INBOX"] = []
    imap_state.next_uid = uid - 1
    imap_state.add("INBOX", raw(msg("c@client.example", ME, "new one")))
    imap_state.uidvalidity["INBOX"] = 7
    assert (await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC)))["ok"]
    inbox = await _rows(app, "select uid, subject from mail_messages where account_id = %s and folder = 'inbox'",
                        acc["id"])
    assert [(r["uid"], r["subject"]) for r in inbox] == [(uid, "new one")]
    sent = await _rows(app, "select subject from mail_messages where account_id = %s and folder = 'sent'", acc["id"])
    assert [r["subject"] for r in sent] == ["sent one"]
    (b,) = await _rows(app, "select uidvalidity from mail_mailboxes where account_id = %s and folder = 'inbox'",
                       acc["id"])
    assert b["uidvalidity"] == 7


async def test_a_failed_body_fetch_is_retried_next_sync(app, signed_in, email_on, imap, imap_state):
    """Astra: a header that came back with a body FETCH answering NO is not stored (no empty text, no known UID);
    the next sync fetches it again."""
    acc = await _account(app, signed_in["user_id"], imap.port)
    uid = imap_state.add("INBOX", raw(msg("a@client.example", ME, "body later", "The full text of the message.")))
    imap_state.fail_body.add(uid)
    assert (await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC)))["ok"]
    assert not await _rows(app, "select 1 from mail_messages where account_id = %s and uid = %s", acc["id"], uid)
    imap_state.fail_body.clear()
    assert (await mail.sync_account(app.state.pool, acc["id"], datetime.now(UTC)))["ok"]
    (m,) = await _rows(app, "select body_text from mail_messages where account_id = %s and uid = %s", acc["id"], uid)
    assert "full text" in m["body_text"]
