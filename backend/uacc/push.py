"""Phone push (spec 14.1): Web Push from the app's own server.

Own small implementation of RFC 8291 (message encryption, aes128gcm) and RFC 8292 (VAPID, an ES256 JWT) over the
already-present `cryptography` and httpx, instead of pywebpush (which pulls in requests, py-vapid and http-ece).
encrypt() is checked against the RFC 8291 section 5 test vector in tests/test_push.py.

- VAPID key: one P-256 key, generated on first use into <SECRETS_DIR>/vapid.pem (0600, created exclusively, never
  overwritten; a looser mode is refused), or read from the systemd credential `uacc-vapid-key`. Same handling as the
  dispatch key. Losing it only means every phone must turn push on again.
- Outbox: worker.notify() adds a push_outbox row (person + kind, never text) when that person has a subscription.
- flush(): per person, once the oldest unsent row is `push_batch_seconds` old and it is outside their quiet hours
  (local time), every unsent row is claimed and ONE push goes to each of their subscriptions with counts only
  ("3 new: 2 agent replies, 1 card") and a deep link. Kinds the person turned off are claimed and dropped. During
  quiet hours rows wait, so the first flush after quiet hours sends one summary.
- Push text never carries titles, bodies, names or amounts: pushes pass through Google's and Apple's servers.
- A permanent refusal (PERMANENT: 404/410, unsubscribed or expired) deletes that subscription; every other failure
  (400/401/403 too: a clock skew or a short misconfiguration must not wipe every phone in one batch) counts up
  failed_count and MAX_FAILURES in a row delete it; a success resets the count.
- Disabled people get nothing: no outbox rows, no delivery (people_routes.disable also deletes their
  subscriptions and unsent rows).
- Delivery is at most once: a batch is claimed before it is sent, so a batch whose every send fails transiently is
  not retried (no retry storms; the next event starts a new batch).
- "Mute 1 hour" (notification action, POST /api/v2/push/mute): held like quiet hours until muted_until.
- Endpoints must be https on an allowed push service host (settings.push_hosts), so a browser-supplied URL can never
  make the server POST anywhere else.
"""
import base64
import json
import logging
import os
import re
import stat
from collections import Counter
from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .config import SECRETS_DIR, Settings
from .timeutil import in_window, to_local

log = logging.getLogger("uacc.push")
VAPID_FILE = SECRETS_DIR / "vapid.pem"
_KEY_CACHE: dict[str, ec.EllipticCurvePrivateKey] = {}
RECORD_SIZE = 4096
JWT_LIFETIME = timedelta(hours=12)  # RFC 8292: at most 24 hours
SEND_TIMEOUT_S = 10.0
TITLE = "Pond"
# Answers that mean this subscription can never work: 404/410 unsubscribed or expired. Everything else counts toward
# MAX_FAILURES consecutive failures, then the row is dropped too: 400/401/403 (a bad or changed VAPID key, FCM's 403
# VapidPkHashMismatch, but also a clock skew judging the JWT expired), 413, 408/425/429/5xx and network errors. The
# browser subscribes again the next time push is turned on.
PERMANENT = {404, 410}
MAX_FAILURES = 5
MUTE_MAX_MINUTES = 24 * 60

# Every notification kind can be pushed; each can be turned off per person. Order breaks ties in the summary.
PUSH_KINDS = ("agent_reply", "card", "mail_vip", "reminder", "morning_plan", "evening_report", "weekly_review",
              "board_change", "review_required", "completion_reported", "failure", "send_uncertain", "connectivity_lost",
              "security", "file_ready", "file_saved", "file_wait")
_LABELS = {
    "agent_reply": ("agent reply", "agent replies"),
    "card": ("card", "cards"),
    "mail_vip": ("VIP email", "VIP emails"),
    "reminder": ("reminder", "reminders"),
    "morning_plan": ("morning plan", "morning plans"),
    "evening_report": ("evening report", "evening reports"),
    "weekly_review": ("weekly review", "weekly reviews"),
    "board_change": ("board update", "board updates"),  # Release 3.4: a member's agents
    "review_required": ("task to review", "tasks to review"),
    "completion_reported": ("finished task", "finished tasks"),
    "failure": ("failure", "failures"),
    "send_uncertain": ("unconfirmed send", "unconfirmed sends"),
    "connectivity_lost": ("connection alert", "connection alerts"),
    "security": ("security alert", "security alerts"),
    # Release 3.10 Task 7: a Pond agent's delivered file
    "file_ready": ("file ready", "files ready"),
    "file_saved": ("file saved", "files saved"),
    "file_wait": ("file waiting", "files waiting"),
}
# Tapping the notification opens this screen (hash routes of the app). Mixed kinds open the Inbox.
_LINKS = {"agent_reply": "/#orchestrator", "card": "/#orchestrator", "reminder": "/#orchestrator",
          "morning_plan": "/#orchestrator", "evening_report": "/#orchestrator", "mail_vip": "/#mail",
          "weekly_review": "/#week", "board_change": "/#agents", "file_ready": "/#agents", "file_saved": "/#agents",
          "file_wait": "/#agents"}
DEFAULT_LINK = "/#inbox"
DEFAULT_QUIET = (time(21, 0), time(6, 30))
_B64U = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


# ---- encoding helpers ----------------------------------------------------------------------------------------------

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    if not isinstance(text, str) or not _B64U.match(text):
        raise ValueError("not base64url")
    text = text.rstrip("=")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _raw_public(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _hmac(key: bytes, data: bytes) -> bytes:
    h = hmac.HMAC(key, hashes.SHA256())
    h.update(data)
    return h.finalize()


# ---- VAPID key -----------------------------------------------------------------------------------------------------

def _private_key() -> ec.EllipticCurvePrivateKey:
    if "key" in _KEY_CACHE:
        return _KEY_CACHE["key"]
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred and (Path(cred) / "uacc-vapid-key").exists():
        pem = (Path(cred) / "uacc-vapid-key").read_bytes()
    else:
        if not VAPID_FILE.exists():
            VAPID_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            new = ec.generate_private_key(ec.SECP256R1()).private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            try:
                fd = os.open(VAPID_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(new)
            except FileExistsError:
                pass  # another caller made it first; use theirs
        if VAPID_FILE.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise RuntimeError("VAPID key file must be 0600")
        pem = VAPID_FILE.read_bytes()
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise RuntimeError("VAPID key must be a P-256 key")
    _KEY_CACHE["key"] = key
    return key


def public_key_b64() -> str:
    """The applicationServerKey the browser subscribes with (65-byte uncompressed point, base64url)."""
    return b64u(_raw_public(_private_key()))


def vapid_header(endpoint: str, subject: str, now: datetime) -> str:
    """RFC 8292 Authorization header: `vapid t=<ES256 JWT>, k=<public key>`."""
    parts = urlsplit(endpoint)
    header = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    # RFC 8292 section 2: the origin of the push resource (RFC 6454: lowercased host, no default port). Stored
    # endpoints never carry a port (validate_subscription refuses one).
    claims = b64u(json.dumps({"aud": f"https://{(parts.hostname or '').lower().rstrip('.')}",
                              "exp": int((now + JWT_LIFETIME).timestamp()), "sub": subject},
                             separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode()
    r, s = decode_dss_signature(_private_key().sign(signing_input, ec.ECDSA(hashes.SHA256())))
    token = f"{header}.{claims}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return f"vapid t={token}, k={public_key_b64()}"


# ---- RFC 8291 ------------------------------------------------------------------------------------------------------

def encrypt(plaintext: bytes, ua_public: bytes, auth_secret: bytes, *, salt: bytes | None = None,
            as_private: ec.EllipticCurvePrivateKey | None = None, rs: int = RECORD_SIZE) -> bytes:
    """One aes128gcm record (RFC 8188) keyed per RFC 8291. salt and as_private are only passed by the test vector."""
    if len(plaintext) >= rs - 17:  # RFC 8291 section 4: rs > plaintext + 1 (delimiter) + 16 (tag)
        raise ValueError("push payload too large")
    salt = salt or os.urandom(16)
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = _raw_public(as_private)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    shared = as_private.exchange(ec.ECDH(), ua_key)
    prk_key = _hmac(auth_secret, shared)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    record = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    return salt + rs.to_bytes(4, "big") + bytes([len(as_public)]) + as_public + record


# ---- text ----------------------------------------------------------------------------------------------------------

def summary(counts: dict[str, int]) -> str:
    """'3 new: 2 agent replies, 1 card'. Counts and kinds only, by design."""
    order = {k: i for i, k in enumerate(PUSH_KINDS)}
    items = sorted(((k, n) for k, n in counts.items() if n > 0), key=lambda kn: (-kn[1], order.get(kn[0], 99)))
    words = [f"{n} {_LABELS.get(k, ('update', 'updates'))[0 if n == 1 else 1]}" for k, n in items]
    return f"{sum(n for _, n in items)} new: {', '.join(words)}"


def deep_link(kinds: set[str]) -> str:
    links = {_LINKS.get(k, DEFAULT_LINK) for k in kinds}
    return links.pop() if len(links) == 1 else DEFAULT_LINK


# ---- subscriptions -------------------------------------------------------------------------------------------------

def host_allowed(host: str, hosts: list[str]) -> bool:
    host = (host or "").lower().rstrip(".")
    for allowed in hosts:
        allowed = allowed.lower()
        if allowed.startswith("*."):
            suffix = allowed[1:]
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == allowed:
            return True
    return False


def validate_subscription(endpoint: str, p256dh: str, auth: str, hosts: list[str]) -> None:
    """Raises ValueError with a short reason. The endpoint is a URL the server will POST to, so it is held tight."""
    if not isinstance(endpoint, str) or len(endpoint) > 1024:
        raise ValueError("endpoint too long")
    parts = urlsplit(endpoint)
    try:
        port = parts.port
    except ValueError:
        raise ValueError("endpoint must be a plain https URL") from None
    if parts.scheme != "https" or "@" in parts.netloc or port is not None or ":" in parts.netloc:
        raise ValueError("endpoint must be a plain https URL with no port")
    if not host_allowed(parts.hostname or "", hosts):
        raise ValueError("endpoint is not a known push service")
    try:
        ua_public = unb64u(p256dh)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    except ValueError:
        raise ValueError("p256dh is not a P-256 public key") from None
    if len(ua_public) != 65:
        raise ValueError("p256dh must be an uncompressed P-256 point")
    if len(unb64u(auth)) != 16:
        raise ValueError("auth secret must be 16 bytes")


async def save_subscription(conn, user_id: UUID, device_id: UUID, endpoint: str, p256dh: str, auth: str) -> None:
    """The same endpoint again (or on another sign-in in that browser) updates the row; it never duplicates."""
    await conn.execute(
        """insert into push_subscriptions (user_id, device_id, endpoint, p256dh, auth) values (%s, %s, %s, %s, %s)
           on conflict (endpoint) do update set user_id = excluded.user_id, device_id = excluded.device_id,
               p256dh = excluded.p256dh, auth = excluded.auth, failed_count = 0""",
        (user_id, device_id, endpoint, p256dh, auth))


async def is_mine(conn, user_id: UUID, device_id: UUID, endpoint: str) -> bool:
    """Is this browser's endpoint registered for this person on this device? (Settings shows "On" only then: a
    browser can still hold a subscription bound to someone who signed out.)"""
    row = await (await conn.execute(
        "select 1 from push_subscriptions where endpoint = %s and user_id = %s and device_id = %s",
        (endpoint, user_id, device_id))).fetchone()
    return row is not None


async def remove_subscriptions(conn, user_id: UUID, *, endpoint: str | None = None,
                               device_id: UUID | None = None) -> int:
    cur = await conn.execute(
        """delete from push_subscriptions where user_id = %s
               and (endpoint = %s or (%s::text is null and device_id = %s))""",
        (user_id, endpoint, endpoint, device_id))
    return cur.rowcount


async def enqueue(conn, user_id: UUID, kind: str) -> None:
    """Called by worker.notify for each new notification: kind only, and only for people who have push on."""
    await conn.execute(
        """insert into push_outbox (user_id, kind) select %s, %s
           where exists (select 1 from push_subscriptions where user_id = %s)
             and exists (select 1 from users where id = %s and disabled_at is null)""",
        (user_id, kind, user_id, user_id))


# ---- preferences ---------------------------------------------------------------------------------------------------

async def get_prefs(conn, user_id: UUID) -> dict:
    row = await (await conn.execute(
        "select quiet_start, quiet_end, kinds, muted_until from push_prefs where user_id = %s",
        (user_id,))).fetchone()
    stored = (row or {}).get("kinds") or {}
    return {"quiet_start": row["quiet_start"] if row else DEFAULT_QUIET[0],
            "quiet_end": row["quiet_end"] if row else DEFAULT_QUIET[1],
            "kinds": {k: stored.get(k, True) is not False for k in PUSH_KINDS},
            "muted_until": row["muted_until"] if row else None}


async def set_mute(conn, user_id: UUID, until: datetime | None) -> None:
    """"Mute 1 hour" from a notification: pushes wait (like quiet hours) until `until`; None unmutes."""
    await conn.execute(
        """insert into push_prefs (user_id, muted_until) values (%s, %s)
           on conflict (user_id) do update set muted_until = excluded.muted_until, updated_at = now()""",
        (user_id, until))


async def set_prefs(conn, user_id: UUID, *, quiet_start: time | None = None, quiet_end: time | None = None,
                    kinds: dict[str, bool] | None = None) -> None:
    unknown = set(kinds or {}) - set(PUSH_KINDS)
    if unknown:
        raise ValueError(f"unknown kinds: {', '.join(sorted(unknown))}")
    await conn.execute(
        """insert into push_prefs (user_id, quiet_start, quiet_end, kinds)
           values (%(u)s, coalesce(%(s)s, '21:00'::time), coalesce(%(e)s, '06:30'::time), %(k)s)
           on conflict (user_id) do update set quiet_start = coalesce(%(s)s, push_prefs.quiet_start),
               quiet_end = coalesce(%(e)s, push_prefs.quiet_end), kinds = push_prefs.kinds || %(k)s,
               updated_at = now()""",
        {"u": user_id, "s": quiet_start, "e": quiet_end, "k": Jsonb(kinds or {})})


# ---- sending -------------------------------------------------------------------------------------------------------

def _endpoint_allowed(endpoint: str, hosts: list[str]) -> bool:
    parts = urlsplit(endpoint)
    return parts.scheme == "https" and parts.port is None and host_allowed(parts.hostname or "", hosts)


async def _send_one(pool: AsyncConnectionPool, client: httpx.AsyncClient, settings: Settings, sub: dict,
                    payload: bytes, now: datetime) -> bool:
    status = None
    if not _endpoint_allowed(sub["endpoint"], settings.push_hosts):  # the allowlist was tightened since it was saved
        async with pool.connection() as conn:
            await conn.execute("delete from push_subscriptions where id = %s", (sub["id"],))
        log.info("push subscription %s is no longer on an allowed push service; removed", sub["id"])
        return False
    try:
        body = encrypt(payload, unb64u(sub["p256dh"]), unb64u(sub["auth"]))
        resp = await client.post(sub["endpoint"], content=body, timeout=SEND_TIMEOUT_S, follow_redirects=False,
                                 headers={"TTL": str(settings.push_ttl_seconds), "Content-Encoding": "aes128gcm",
                                          "Content-Type": "application/octet-stream", "Urgency": "normal",
                                          "Authorization": vapid_header(sub["endpoint"], settings.vapid_subject(), now)})
        status = resp.status_code
    except Exception as exc:  # network trouble, or a key that no longer decodes: count it, never crash the batch
        log.warning("push to subscription %s failed: %s", sub["id"], type(exc).__name__)
    async with pool.connection() as conn:
        if status is not None and 200 <= status < 300:
            await conn.execute("update push_subscriptions set last_ok_at = %s, failed_count = 0 where id = %s",
                               (now, sub["id"]))
            return True
        if status in PERMANENT:
            await conn.execute("delete from push_subscriptions where id = %s", (sub["id"],))
            log.info("push subscription %s refused for good (HTTP %s); removed", sub["id"], status)
            return False
        if status is not None:
            log.warning("push to subscription %s refused: HTTP %s", sub["id"], status)
        row = await (await conn.execute(
            """update push_subscriptions set failed_count = failed_count + 1 where id = %s
               returning failed_count""", (sub["id"],))).fetchone()
        if row and row["failed_count"] >= MAX_FAILURES:
            await conn.execute("delete from push_subscriptions where id = %s", (sub["id"],))
            log.warning("push subscription %s failed %s times in a row; removed", sub["id"], row["failed_count"])
    return False


async def deliver(pool: AsyncConnectionPool, client: httpx.AsyncClient, settings: Settings, user_id: UUID,
                  message: dict, now: datetime) -> dict:
    """Push one message to each of a person's subscriptions now. Returns {'sent': n, 'failed': m}."""
    async with pool.connection() as conn:
        subs = await (await conn.execute(
            """select s.id, s.endpoint, s.p256dh, s.auth from push_subscriptions s join users u on u.id = s.user_id
               where s.user_id = %s and u.disabled_at is null order by s.id""", (user_id,))).fetchall()
    payload = json.dumps(message, separators=(",", ":")).encode()
    sent = 0
    for sub in subs:
        sent += await _send_one(pool, client, settings, sub, payload, now)
    return {"sent": sent, "failed": len(subs) - sent}


def message(counts: dict[str, int]) -> dict:
    return {"title": TITLE, "body": summary(counts), "url": deep_link(set(counts)), "tag": "uacc"}


TEST_MESSAGE = {"title": TITLE, "body": "Test notification: push is working.", "url": "/#settings?section=notifications",
                "tag": "uacc-test"}


async def flush(pool: AsyncConnectionPool, now: datetime, *, settings: Settings, client: httpx.AsyncClient) -> int:
    """One batch per person (see the module docstring). Returns how many people got a push."""
    batch = timedelta(seconds=settings.push_batch_seconds)
    async with pool.connection() as conn:
        await conn.execute("delete from push_outbox where sent_at < now() - interval '2 days'")
        if not settings.push_enabled:
            # Nothing is pushed while push is off, and nothing piles up to be replayed when it is turned on.
            await conn.execute("delete from push_outbox where sent_at is null")
            return 0
        await conn.execute("""delete from push_outbox o using users u
                              where u.id = o.user_id and u.disabled_at is not null and o.sent_at is null""")
        waiting = await (await conn.execute(
            """select user_id, min(created_at) as oldest from push_outbox
               where sent_at is null and created_at <= %s group by user_id""", (now,))).fetchall()
    pushed = 0
    wall = to_local(now).time()
    for w in waiting:
        try:
            if now - w["oldest"] < batch:
                continue
            async with pool.connection() as conn:
                prefs = await get_prefs(conn, w["user_id"])
                if in_window(wall, prefs["quiet_start"], prefs["quiet_end"]) or \
                        (prefs["muted_until"] is not None and now < prefs["muted_until"]):
                    continue  # held; the first flush after quiet hours (or the mute) sends one summary
                rows = await (await conn.execute(
                    """update push_outbox set sent_at = %s
                       where user_id = %s and sent_at is null and created_at <= %s returning kind""",
                    (now, w["user_id"], now))).fetchall()
            counts = Counter(r["kind"] for r in rows if prefs["kinds"].get(r["kind"], True))
            if not counts:
                continue
            result = await deliver(pool, client, settings, w["user_id"], message(dict(counts)), now)
            pushed += result["sent"] > 0
        except Exception:
            log.exception("push batch for %s failed", w["user_id"])
    return pushed

