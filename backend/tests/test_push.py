"""Release 3 Task 1: Web Push (RFC 8291 aes128gcm + RFC 8292 VAPID), the push outbox fed by worker.notify, batching
(one push per 2-minute window), quiet hours across midnight, per-kind off, counts-only text, the push routes, and
subscriptions dropped on 404/410 and with their device."""
import base64
import hashlib
import json
import os
import secrets as pysecrets
import stat
from datetime import UTC, datetime, time, timedelta

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from uacc import auth, push, worker
from uacc.timeutil import LOCAL_TZ, in_window

H = {"x-uacc-request": "1"}
API = "/api/v2/push"
ENDPOINT = "https://fcm.googleapis.com/fcm/send/"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---- RFC 8291 section 5 test vector -------------------------------------------------------------------------------

RFC = {
    "plaintext": b"When I grow up, I want to be a watermelon",
    "as_private": "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw",
    "ua_public": "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
    "ua_private": "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94",
    "auth": "BTBZMqHH6r4Tts7J_aSIgg",
    "salt": "DGv6ra1nlYgDCS1FRnbzlw",
    "body": ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqK"
             "K6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"),
}


def test_encrypt_matches_rfc8291_vector():
    as_private = ec.derive_private_key(int.from_bytes(unb64u(RFC["as_private"]), "big"), ec.SECP256R1())
    body = push.encrypt(RFC["plaintext"], unb64u(RFC["ua_public"]), unb64u(RFC["auth"]),
                        salt=unb64u(RFC["salt"]), as_private=as_private)
    assert b64u(body) == RFC["body"]


def _hkdf(salt: bytes, ikm: bytes, info: bytes, n: int) -> bytes:
    h = hmac.HMAC(salt, hashes.SHA256()); h.update(ikm); prk = h.finalize()
    h = hmac.HMAC(prk, hashes.SHA256()); h.update(info + b"\x01")
    return h.finalize()[:n]


def decrypt(body: bytes, ua_private: ec.EllipticCurvePrivateKey, auth_secret: bytes) -> bytes:
    """The browser's side of RFC 8291, so tests can read what was actually pushed."""
    salt, idlen = body[:16], body[20]
    as_public = body[21:21 + idlen]
    ua_public = ua_private.public_key().public_bytes(serialization.Encoding.X962,
                                                     serialization.PublicFormat.UncompressedPoint)
    shared = ua_private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = _hkdf(auth_secret, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plain = AESGCM(cek).decrypt(nonce, body[21 + idlen:], None)
    return plain.rstrip(b"\x00")[:-1]  # strip padding and the 0x02 last-record delimiter


def test_encrypt_record_size_limit():
    key = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    push.encrypt(b"x" * (4096 - 18), key, b"a" * 16)  # RFC 8291 section 4: rs > plaintext + 1 + 16
    with pytest.raises(ValueError):
        push.encrypt(b"x" * (4096 - 17), key, b"a" * 16)


def test_decrypt_reads_rfc_vector():
    ua_private = ec.derive_private_key(int.from_bytes(unb64u(RFC["ua_private"]), "big"), ec.SECP256R1())
    assert decrypt(unb64u(RFC["body"]), ua_private, unb64u(RFC["auth"])) == RFC["plaintext"]


# ---- VAPID ---------------------------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def vapid_file(tmp_path, monkeypatch):
    monkeypatch.setattr(push, "VAPID_FILE", tmp_path / "vapid.pem")
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    push._KEY_CACHE.clear()
    yield tmp_path / "vapid.pem"
    push._KEY_CACHE.clear()


def test_vapid_key_generated_once_0600(vapid_file):
    assert not vapid_file.exists()
    first = push.public_key_b64()
    assert vapid_file.exists() and stat.S_IMODE(os.stat(vapid_file).st_mode) == 0o600
    push._KEY_CACHE.clear()
    assert push.public_key_b64() == first and len(unb64u(first)) == 65 and unb64u(first)[0] == 4


def test_vapid_key_with_loose_mode_is_refused(vapid_file):
    push.public_key_b64()
    push._KEY_CACHE.clear()
    vapid_file.chmod(0o644)
    with pytest.raises(RuntimeError):
        push.public_key_b64()


def test_vapid_header_is_a_valid_es256_jwt():
    now = datetime(2026, 11, 10, 1, 0, tzinfo=UTC)
    header = push.vapid_header(ENDPOINT + "abc", "https://pond.example.com", now)
    assert header.startswith("vapid t=") and ", k=" in header
    token, key = header[len("vapid t="):].split(", k=")
    assert key == push.public_key_b64()
    h, c, s = token.split(".")
    assert json.loads(unb64u(h)) == {"typ": "JWT", "alg": "ES256"}
    claims = json.loads(unb64u(c))
    assert claims["aud"] == "https://fcm.googleapis.com" and claims["sub"] == "https://pond.example.com"
    assert now.timestamp() < claims["exp"] <= now.timestamp() + 24 * 3600
    sig = unb64u(s)
    assert len(sig) == 64
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(key))
    pub.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
               f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if invalid


@pytest.fixture(autouse=True)
async def _clean_push(request):
    """Each test starts with no subscriptions and no outbox rows, so one test's leftovers are never pushed in the next."""
    if "app" in request.fixturenames:
        app = request.getfixturevalue("app")
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from push_outbox")
            await conn.execute("delete from push_subscriptions")
            await conn.execute("delete from push_prefs")
    yield


# ---- text ----------------------------------------------------------------------------------------------------------

def test_summary_counts_only():
    assert push.summary({"agent_reply": 2, "card": 1}) == "3 new: 2 agent replies, 1 card"
    assert push.summary({"card": 1}) == "1 new: 1 card"
    assert push.summary({"mail_vip": 3, "reminder": 1, "morning_plan": 1}) == \
        "5 new: 3 VIP emails, 1 reminder, 1 morning plan"


def test_deep_links():
    assert push.deep_link({"card"}) == "/#orchestrator"
    assert push.deep_link({"card", "agent_reply"}) == "/#orchestrator"
    assert push.deep_link({"mail_vip"}) == "/#mail"
    assert push.deep_link({"card", "mail_vip"}) == "/#inbox"


def test_quiet_window_across_midnight():
    s, e = time(21, 0), time(6, 30)
    assert in_window(time(21, 0), s, e) and in_window(time(23, 59), s, e) and in_window(time(0, 0), s, e)
    assert in_window(time(6, 29), s, e)
    assert not in_window(time(6, 30), s, e) and not in_window(time(12, 0), s, e) and not in_window(time(20, 59), s, e)
    assert in_window(time(13, 0), time(12, 0), time(14, 0)) and not in_window(time(14, 0), time(12, 0), time(14, 0))
    assert not in_window(time(3, 0), time(5, 0), time(5, 0))  # same start and end: no quiet hours


# ---- fixtures ------------------------------------------------------------------------------------------------------

@pytest.fixture
def push_on(app, monkeypatch):
    monkeypatch.setattr(app.state.settings, "push_enabled", True)


def _browser():
    """A fake browser subscription: its own P-256 key and auth secret, so the test can decrypt what it receives."""
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    secret = pysecrets.token_bytes(16)
    endpoint = ENDPOINT + pysecrets.token_urlsafe(12)
    return {"key": key, "secret": secret, "endpoint": endpoint,
            "json": {"endpoint": endpoint, "keys": {"p256dh": b64u(public), "auth": b64u(secret)}}}


async def _exec(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else None


async def _subscribe(app, user_id, device_id, browser):
    async with app.state.pool.connection() as conn:
        await push.save_subscription(conn, user_id, device_id, browser["json"]["endpoint"],
                                     browser["json"]["keys"]["p256dh"], browser["json"]["keys"]["auth"])


async def _person(app):
    uid = (await _exec(app, "insert into users (display_name, role) values ('Push person', 'owner') returning id"))[0]["id"]
    dev = (await _exec(app, "insert into devices (user_id, label, credential_id, public_key) values (%s, 'Phone', %s, %s)"
                            " returning id", uid, pysecrets.token_bytes(16), b"pk"))[0]["id"]
    return uid, dev


async def _notify(app, uid, kind, n=1, *, at: datetime | None = None, text="Secret Name owes USD 50,000"):
    """n notifications; `at` backdates the push_outbox rows they created (the fake clock's time)."""
    before = (await _exec(app, "select coalesce(max(id), 0) as m from push_outbox"))[0]["m"]
    async with app.state.pool.connection() as conn:
        for _ in range(n):
            await worker.notify(conn, uid, kind, f"title {text}", f"body {text}", {"x": text},
                                f"t:{pysecrets.token_hex(8)}")
    if at is not None:
        await _exec(app, "update push_outbox set created_at = %s where user_id = %s and id > %s", at, uid, before)


async def _flush(app, now):
    async with httpx.AsyncClient() as client:
        return await push.flush(app.state.pool, now, settings=app.state.settings, client=client)


def _local(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=LOCAL_TZ)


# ---- outbox --------------------------------------------------------------------------------------------------------

async def test_notify_feeds_outbox_only_for_subscribed_people(app):
    uid, dev = await _person(app)
    await _notify(app, uid, "card")
    assert await _exec(app, "select * from push_outbox where user_id = %s", uid) == []  # no subscription: no row
    await _subscribe(app, uid, dev, _browser())
    await _notify(app, uid, "agent_reply")
    rows = await _exec(app, "select * from push_outbox where user_id = %s", uid)
    assert [r["kind"] for r in rows] == ["agent_reply"]
    assert set(rows[0]) == {"id", "user_id", "kind", "created_at", "sent_at"}  # kind only, never text
    async with app.state.pool.connection() as conn:  # a deduplicated notification is not pushed twice
        await worker.notify(conn, uid, "card", "t", "b", {}, "same-key-push")
        await worker.notify(conn, uid, "card", "t", "b", {}, "same-key-push")
    assert len(await _exec(app, "select * from push_outbox where user_id = %s and kind = 'card'", uid)) == 1


async def test_new_kinds_accepted(app):
    uid, _ = await _person(app)
    for kind in ("reminder", "agent_reply", "card", "morning_plan", "evening_report", "mail_vip"):
        await _notify(app, uid, kind)


# ---- batching, quiet hours, kinds ----------------------------------------------------------------------------------

@respx.mock
async def test_batching_one_push_per_window(app, push_on):
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    route = respx.post(b["endpoint"]).respond(201)
    t0 = _local(2026, 11, 10, 10, 0)
    await _notify(app, uid, "agent_reply", 2, at=t0)
    await _notify(app, uid, "card", 1, at=t0 + timedelta(seconds=50))
    assert await _flush(app, t0 + timedelta(seconds=60)) == 0 and not route.called  # window still open
    assert await _flush(app, t0 + timedelta(seconds=121)) == 1 and route.call_count == 1
    req = route.calls[0].request
    assert req.headers["content-encoding"] == "aes128gcm" and req.headers["authorization"].startswith("vapid t=")
    assert int(req.headers["ttl"]) > 0
    payload = json.loads(decrypt(req.content, b["key"], b["secret"]))
    assert payload["body"] == "3 new: 2 agent replies, 1 card" and payload["url"] == "/#orchestrator"
    assert await _flush(app, t0 + timedelta(seconds=300)) == 0 and route.call_count == 1  # nothing left
    sub = (await _exec(app, "select * from push_subscriptions where endpoint = %s", b["endpoint"]))[0]
    assert sub["last_ok_at"] is not None and sub["failed_count"] == 0


@respx.mock
async def test_review_focus_4_quiet_hours_hold_then_one_summary(app, push_on):
    """30 events in 2 minutes during quiet hours -> zero pushes until 06:30, then exactly one summary push with counts
    only, no names or text."""
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    route = respx.post(b["endpoint"]).respond(201)
    start = _local(2026, 11, 10, 23, 0)
    for i in range(30):
        await _notify(app, uid, ("agent_reply", "card", "mail_vip")[i % 3])
        await _exec(app, "update push_outbox set created_at = %s where id = (select max(id) from push_outbox "
                         "where user_id = %s)", start + timedelta(seconds=4 * i), uid)
    t = start
    while t < _local(2026, 11, 11, 6, 30):
        assert await _flush(app, t) == 0
        t += timedelta(minutes=7)
    assert await _flush(app, _local(2026, 11, 11, 6, 29)) == 0
    assert not route.called
    assert await _flush(app, _local(2026, 11, 11, 6, 30)) == 1
    assert await _flush(app, _local(2026, 11, 11, 6, 31)) == 0
    assert route.call_count == 1
    raw = decrypt(route.calls[0].request.content, b["key"], b["secret"]).decode()
    payload = json.loads(raw)
    assert payload["body"] == "30 new: 10 agent replies, 10 cards, 10 VIP emails"
    assert set(payload) == {"title", "body", "url", "tag"}
    for secret in ("Secret", "Name", "50,000", "USD", "owes"):
        assert secret not in raw


@respx.mock
async def test_custom_quiet_hours_and_kind_off(app, client, signed_in, push_on):
    uid, dev = signed_in["user_id"], signed_in["device_id"]
    b = _browser()
    await _subscribe(app, uid, dev, b)
    route = respx.post(b["endpoint"]).respond(201)
    r = await client.put(f"{API}/prefs", headers=H,
                         json={"quiet_start": "22:00", "quiet_end": "07:15", "kinds": {"card": False}})
    assert r.status_code == 200, r.text
    t0 = _local(2026, 11, 10, 6, 50)
    await _notify(app, uid, "card", 3, at=t0)
    await _notify(app, uid, "agent_reply", 1, at=t0)
    assert await _flush(app, _local(2026, 11, 10, 7, 0)) == 0  # 07:00 is still quiet under 22:00-07:15
    assert await _flush(app, _local(2026, 11, 10, 7, 15)) == 1
    payload = json.loads(decrypt(route.calls[0].request.content, b["key"], b["secret"]))
    assert payload["body"] == "1 new: 1 agent reply"  # cards are off for this person
    # only kinds that are off: nothing is pushed and nothing is left waiting
    await _notify(app, uid, "card", 2, at=_local(2026, 11, 10, 12, 0))
    assert await _flush(app, _local(2026, 11, 10, 12, 5)) == 0 and route.call_count == 1
    assert await _exec(app, "select * from push_outbox where user_id = %s and sent_at is null", uid) == []


@respx.mock
async def test_gone_subscription_is_dropped_others_counted(app, push_on):
    uid, dev = await _person(app)
    gone, missing, flaky, ok = _browser(), _browser(), _browser(), _browser()
    for b in (gone, missing, flaky, ok):
        await _subscribe(app, uid, dev, b)
    respx.post(gone["endpoint"]).respond(410)
    respx.post(missing["endpoint"]).respond(404)
    respx.post(flaky["endpoint"]).respond(500)
    respx.post(ok["endpoint"]).respond(201)
    t0 = _local(2026, 11, 10, 10, 0)
    await _notify(app, uid, "reminder", at=t0)
    assert await _flush(app, t0 + timedelta(minutes=3)) == 1
    left = {r["endpoint"]: r for r in await _exec(app, "select * from push_subscriptions where user_id = %s", uid)}
    assert set(left) == {flaky["endpoint"], ok["endpoint"]}
    assert left[flaky["endpoint"]]["failed_count"] == 1 and left[ok["endpoint"]]["last_ok_at"] is not None


@respx.mock
@pytest.mark.parametrize("status", [404, 410])
async def test_permanent_refusal_drops_subscription(app, push_on, status):
    """404/410: unsubscribed or expired, that subscription can never work."""
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    respx.post(b["endpoint"]).respond(status)
    t0 = _local(2026, 11, 10, 10, 0)
    await _notify(app, uid, "card", at=t0)
    assert await _flush(app, t0 + timedelta(minutes=3)) == 0
    assert await _exec(app, "select * from push_subscriptions where user_id = %s", uid) == []


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 403, 413])
async def test_auth_refusals_count_toward_max_failures(app, push_on, status):
    """Parked T1 M12: 400/401/403 (a changed VAPID key, but also a clock skew) are not an instant delete: they count
    toward MAX_FAILURES like any other failure, so one bad batch does not wipe every phone."""
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    respx.post(b["endpoint"]).respond(status)
    t = _local(2026, 11, 10, 10, 0)
    for i in range(push.MAX_FAILURES):
        assert await _exec(app, "select 1 from push_subscriptions where user_id = %s", uid), i
        await _notify(app, uid, "card", at=t)
        t += timedelta(minutes=3)
        await _flush(app, t)
    assert await _exec(app, "select * from push_subscriptions where user_id = %s", uid) == []


@respx.mock
async def test_repeated_failures_drop_subscription(app, push_on):
    uid, dev = await _person(app)
    b, ok = _browser(), _browser()
    await _subscribe(app, uid, dev, b)
    await _subscribe(app, uid, dev, ok)
    respx.post(b["endpoint"]).respond(503)
    respx.post(ok["endpoint"]).respond(201)
    t = _local(2026, 11, 10, 10, 0)
    for i in range(push.MAX_FAILURES):
        left = {r["endpoint"] for r in await _exec(app, "select endpoint from push_subscriptions where user_id = %s",
                                                    uid)}
        assert b["endpoint"] in left, i
        await _notify(app, uid, "card", at=t)
        t += timedelta(minutes=3)
        await _flush(app, t)
    left = {r["endpoint"] for r in await _exec(app, "select endpoint from push_subscriptions where user_id = %s", uid)}
    assert left == {ok["endpoint"]}


@respx.mock
async def test_a_success_resets_the_failure_count(app, push_on):
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    route = respx.post(b["endpoint"])
    route.side_effect = [httpx.Response(503)] * (push.MAX_FAILURES - 1) + [httpx.Response(201), httpx.Response(503)]
    t = _local(2026, 11, 10, 10, 0)
    for _ in range(push.MAX_FAILURES + 1):
        await _notify(app, uid, "card", at=t)
        t += timedelta(minutes=3)
        await _flush(app, t)
    row = (await _exec(app, "select failed_count from push_subscriptions where endpoint = %s", b["endpoint"]))[0]
    assert row["failed_count"] == 1


@respx.mock
async def test_stored_endpoint_off_the_allowlist_is_dropped_not_sent(app, push_on, monkeypatch):
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    route = respx.post(b["endpoint"]).respond(201)
    monkeypatch.setattr(app.state.settings, "push_hosts", ["web.push.apple.com"])  # allowlist tightened later
    t0 = _local(2026, 11, 10, 10, 0)
    await _notify(app, uid, "card", at=t0)
    assert await _flush(app, t0 + timedelta(minutes=3)) == 0 and not route.called
    assert await _exec(app, "select * from push_subscriptions where user_id = %s", uid) == []


@respx.mock
async def test_quiet_hours_with_a_utc_clock(app, push_on):
    """The real clock is UTC: 22:30 UTC is 06:30 local, the end of the default quiet hours."""
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    route = respx.post(b["endpoint"]).respond(201)
    await _notify(app, uid, "card", at=datetime(2026, 11, 10, 14, 0, tzinfo=UTC))  # 22:00 local
    assert await _flush(app, datetime(2026, 11, 10, 22, 29, tzinfo=UTC)) == 0
    assert await _flush(app, datetime(2026, 11, 10, 22, 30, tzinfo=UTC)) == 1 and route.call_count == 1


@respx.mock
async def test_mute_holds_pushes_then_one_summary(app, client, signed_in, push_on):
    uid = signed_in["user_id"]
    b = _browser()
    await _subscribe(app, uid, signed_in["device_id"], b)
    route = respx.post(b["endpoint"]).respond(201)
    # The mute is set from the real clock, so quiet hours are off here: the result must not depend on the time of day.
    async with app.state.pool.connection() as conn:
        await push.set_prefs(conn, uid, quiet_start=time(0, 0), quiet_end=time(0, 0))
    r = await client.post(f"{API}/mute", headers=H, json={"minutes": 60})
    assert r.status_code == 200
    until = datetime.fromisoformat(r.json()["muted_until"])
    assert timedelta(minutes=59) < until - datetime.now(UTC) <= timedelta(minutes=60)
    assert (await client.get(f"{API}/prefs")).json()["muted_until"] == r.json()["muted_until"]
    await _notify(app, uid, "agent_reply", 2, at=until - timedelta(minutes=30))
    assert await _flush(app, until - timedelta(minutes=1)) == 0 and not route.called
    assert await _flush(app, until) == 1
    payload = json.loads(decrypt(route.calls[0].request.content, b["key"], b["secret"]))
    assert payload["body"] == "2 new: 2 agent replies"
    r = await client.post(f"{API}/mute", headers=H, json={"minutes": 0})  # unmute
    assert r.status_code == 200 and r.json()["muted_until"] is None
    for bad in (-1, 1441, "60"):
        assert (await client.post(f"{API}/mute", headers=H, json={"minutes": bad})).status_code == 422, bad
    assert (await client.post(f"{API}/mute", json={"minutes": 60})).status_code == 403  # header required


async def test_push_off_sends_nothing(app):
    uid, dev = await _person(app)
    await _subscribe(app, uid, dev, _browser())
    t0 = _local(2026, 11, 10, 10, 0)
    await _notify(app, uid, "card", at=t0)
    with respx.mock(assert_all_called=False) as router:
        any_post = router.post(url__startswith=ENDPOINT).respond(201)
        assert await _flush(app, t0 + timedelta(minutes=3)) == 0
        assert not any_post.called


# ---- routes --------------------------------------------------------------------------------------------------------

async def test_key_and_subscription_routes(app, client, signed_in, push_on):
    r = await client.get(f"{API}/key")
    assert r.status_code == 200 and r.json() == {"enabled": True, "key": push.public_key_b64()}
    b = _browser()
    assert (await client.post(f"{API}/subscription", json=b["json"])).status_code == 403  # no x-uacc-request
    r = await client.post(f"{API}/subscription", headers=H, json=b["json"])
    assert r.status_code == 200, r.text
    row = (await _exec(app, "select * from push_subscriptions where endpoint = %s", b["endpoint"]))[0]
    assert row["user_id"] == signed_in["user_id"] and row["device_id"] == signed_in["device_id"]
    # the same endpoint again updates, never duplicates
    assert (await client.post(f"{API}/subscription", headers=H, json=b["json"])).status_code == 200
    assert len(await _exec(app, "select * from push_subscriptions where endpoint = %s", b["endpoint"])) == 1
    r = await client.request("DELETE", f"{API}/subscription", headers=H, json={"endpoint": b["endpoint"]})
    assert r.status_code == 200 and r.json() == {"ok": True, "removed": 1}
    assert await _exec(app, "select * from push_subscriptions where endpoint = %s", b["endpoint"]) == []


async def test_subscription_state_is_per_person_and_device(app, client, signed_in, push_on):
    """Settings shows "On" only when the server holds this browser's endpoint for this person on this device."""
    b = _browser()
    q = {"endpoint": b["endpoint"]}
    assert (await client.get(f"{API}/subscription", params=q)).json() == {"mine": False}
    assert (await client.post(f"{API}/subscription", headers=H, json=b["json"])).status_code == 200
    assert (await client.get(f"{API}/subscription", params=q)).json() == {"mine": True}
    # The same browser endpoint bound to someone else (they signed in there before): not mine.
    other, other_dev = await _person(app)
    await _subscribe(app, other, other_dev, b)
    assert (await client.get(f"{API}/subscription", params=q)).json() == {"mine": False}
    # Turn on again rebinds it to the signed-in person.
    assert (await client.post(f"{API}/subscription", headers=H, json=b["json"])).status_code == 200
    assert (await client.get(f"{API}/subscription", params=q)).json() == {"mine": True}
    # Same person, another of their devices: not this device's.
    my_other_dev = (await _exec(
        app, "insert into devices (user_id, label, credential_id, public_key) values (%s, 'Laptop', %s, %s) returning id",
        signed_in["user_id"], pysecrets.token_bytes(16), b"pk"))[0]["id"]
    await _subscribe(app, signed_in["user_id"], my_other_dev, b)
    assert (await client.get(f"{API}/subscription", params=q)).json() == {"mine": False}
    assert (await client.get(f"{API}/subscription")).status_code == 422     # endpoint required
    client.cookies.clear()
    assert (await client.get(f"{API}/subscription", params=q)).status_code == 401


def test_test_push_opens_notifications_settings():
    assert push.TEST_MESSAGE["url"] == "/#settings?section=notifications"


@pytest.mark.parametrize("bad", [
    {"endpoint": "http://fcm.googleapis.com/fcm/send/x"},            # not https
    {"endpoint": "https://evil.example/fcm/send/x"},                 # not a known push service
    {"endpoint": "https://127.0.0.1/x"},
    {"endpoint": "https://fcm.googleapis.com.evil.example/x"},
    {"endpoint": "https://user@fcm.googleapis.com/x"},
    {"endpoint": "https://fcm.googleapis.com:443/x"},                # explicit port, even the default one
    {"endpoint": "https://fcm.googleapis.com:8443/x"},
    {"keys": {"p256dh": b64u(b"\x04" + b"\x01" * 64), "auth": b64u(b"a" * 16)}},  # not a point on the curve
    {"keys": {"p256dh": "not base64!", "auth": b64u(b"a" * 16)}},
    {"keys": {"auth": b64u(b"a" * 8)}},                                 # auth secret must be 16 bytes
])
async def test_bad_subscriptions_refused(app, client, signed_in, push_on, bad):
    body = _browser()["json"]
    if "keys" in bad:
        body["keys"] = {**body["keys"], **bad["keys"]}
    else:
        body["endpoint"] = bad["endpoint"]
    r = await client.post(f"{API}/subscription", headers=H, json=body)
    assert r.status_code in (400, 422), r.text
    assert await _exec(app, "select * from push_subscriptions where user_id = %s", signed_in["user_id"]) == []


def test_vapid_aud_is_the_origin():
    now = datetime(2026, 11, 10, 1, 0, tzinfo=UTC)
    for endpoint in ("https://FCM.GoogleAPIs.com/fcm/send/x", "https://fcm.googleapis.com./fcm/send/x"):
        token = push.vapid_header(endpoint, "https://pond.example.com", now)[len("vapid t="):].split(", k=")[0]
        assert json.loads(unb64u(token.split(".")[1]))["aud"] == "https://fcm.googleapis.com"


def test_uppercase_host_is_accepted_as_the_same_service():
    b = _browser()["json"]
    push.validate_subscription("https://FCM.googleapis.com/fcm/send/x", b["keys"]["p256dh"], b["keys"]["auth"],
                               ["fcm.googleapis.com"])


def test_allowed_hosts_wildcard():
    hosts = ["fcm.googleapis.com", "*.notify.windows.com"]
    assert push.host_allowed("wns2-par02p.notify.windows.com", hosts)
    assert not push.host_allowed("notify.windows.com.evil.example", hosts)
    assert not push.host_allowed("evilnotify.windows.com", hosts)


async def test_push_disabled_routes(app, client, signed_in):
    assert app.state.settings.push_enabled is False  # off unless the environment turns it on
    assert (await client.get(f"{API}/key")).json() == {"enabled": False, "key": None}
    r = await client.post(f"{API}/subscription", headers=H, json=_browser()["json"])
    assert r.status_code == 409
    assert (await client.post(f"{API}/test", headers=H)).status_code == 409


async def test_routes_need_sign_in(client):
    assert (await client.get(f"{API}/key")).status_code == 401
    assert (await client.get(f"{API}/prefs")).status_code == 401
    assert (await client.post(f"{API}/test", headers=H)).status_code == 401


async def test_prefs_defaults_and_validation(app, client, signed_in):
    r = await client.get(f"{API}/prefs")
    assert r.status_code == 200
    data = r.json()
    assert data["quiet_start"] == "21:00" and data["quiet_end"] == "06:30"
    assert set(data["kinds"]) == set(push.PUSH_KINDS) and all(data["kinds"].values())
    for bad in ({"quiet_start": "25:00"}, {"quiet_end": "7:00"}, {"kinds": {"nonsense": False}},
                {"kinds": {"card": "no"}}):
        assert (await client.put(f"{API}/prefs", headers=H, json=bad)).status_code in (400, 422), bad
    r = await client.put(f"{API}/prefs", headers=H, json={"quiet_end": "07:00", "kinds": {"mail_vip": False}})
    assert r.status_code == 200
    data = (await client.get(f"{API}/prefs")).json()
    assert data["quiet_start"] == "21:00" and data["quiet_end"] == "07:00"
    assert data["kinds"]["mail_vip"] is False and data["kinds"]["card"] is True


@respx.mock
async def test_send_a_test_push(app, client, signed_in, push_on):
    b = _browser()
    await client.post(f"{API}/subscription", headers=H, json=b["json"])
    route = respx.post(b["endpoint"]).respond(201)
    r = await client.post(f"{API}/test", headers=H)
    assert r.status_code == 200 and r.json() == {"sent": 1, "failed": 0}
    payload = json.loads(decrypt(route.calls[0].request.content, b["key"], b["secret"]))
    assert payload["body"] == "Test notification: push is working."
    assert (await client.post(f"{API}/test", headers=H)).status_code == 429  # one test per 10 seconds
    assert route.call_count == 1


async def test_revoke_device_drops_its_subscriptions(app, signed_in):
    uid = signed_in["user_id"]
    other_dev = (await _exec(app, "insert into devices (user_id, label, credential_id, public_key) "
                                  "values (%s, 'Old phone', %s, %s) returning id",
                             uid, pysecrets.token_bytes(16), b"pk"))[0]["id"]
    kept, dropped = _browser(), _browser()
    await _subscribe(app, uid, signed_in["device_id"], kept)
    await _subscribe(app, uid, other_dev, dropped)
    principal = auth.Principal(uid, signed_in["device_id"], "owner", True, hashlib.sha256(b"x").digest())
    await auth.revoke_device(app.state.pool, principal, other_dev)
    left = {r["endpoint"] for r in await _exec(app, "select endpoint from push_subscriptions where user_id = %s", uid)}
    assert left == {kept["endpoint"]}


async def test_a_mute_that_has_ended_reads_as_none(app, client, signed_in, push_on):
    """Parked T1 M13: GET /prefs never shows "muted until <the past>"."""
    async with app.state.pool.connection() as conn:
        await push.set_mute(conn, signed_in["user_id"], datetime.now(UTC) - timedelta(minutes=5))
    assert (await client.get(f"{API}/prefs")).json()["muted_until"] is None


@respx.mock
async def test_disabled_people_get_no_pushes(app, client, signed_in, push_on):
    """Astra / Fable M-1: a disabled person's phones get nothing (queued or new), and disabling deletes their
    subscriptions and unsent pushes."""
    uid, dev = await _person(app)
    b = _browser()
    await _subscribe(app, uid, dev, b)
    route = respx.post(b["endpoint"]).respond(201)
    t0 = _local(2026, 11, 10, 10, 0)
    await _notify(app, uid, "card", at=t0)
    await _exec(app, "update users set disabled_at = now() where id = %s", uid)
    await _notify(app, uid, "card", at=t0)  # nothing new is queued for them
    assert len(await _exec(app, "select 1 from push_outbox where user_id = %s", uid)) == 1
    assert await _flush(app, t0 + timedelta(minutes=3)) == 0 and not route.called
    assert await _exec(app, "select 1 from push_outbox where user_id = %s and sent_at is null", uid) == []
    async with httpx.AsyncClient() as http:
        assert (await push.deliver(app.state.pool, http, app.state.settings, uid, push.TEST_MESSAGE, t0))["sent"] == 0
    assert not route.called
    # the route: disabling deletes their subscriptions and unsent pushes in the same transaction
    await _exec(app, "update users set disabled_at = null where id = %s", uid)
    await _notify(app, uid, "card", at=t0)
    r = await client.post(f"/api/v2/people/{uid}/disable", headers=H)
    assert r.status_code == 200, r.text
    assert await _exec(app, "select 1 from push_subscriptions where user_id = %s", uid) == []
    assert await _exec(app, "select 1 from push_outbox where user_id = %s and sent_at is null", uid) == []
