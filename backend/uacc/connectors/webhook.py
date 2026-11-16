"""Generic outbound webhook connector (Release 3.3 Task 9, spec 17.0a): an agent hosted elsewhere (an outside bot)
that takes a signed JSON POST and replies later to a per-task reply URL (Task 10).

The body is built from the config's template by slot substitution in Python objects, serialised once, and signed with
HMAC-SHA256 over exactly those bytes; or, with `webhook.auth: "bearer"` (Release 3.6.1), sent with
`Authorization: Bearer <secret>` instead of a signature. The secret is never logged or returned. A response body is
never read into logs, errors or the UI: only the status code.
The HTTP client is outbound.client (the address-checked transport); redirects are never followed.
"""
import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx

from .. import outbound, secrets

CONNECTOR_VERSION = "webhook-connector/1"
TIMEOUT_S = 10.0
SLOTS = ("{task_id}", "{text}", "{reply_url}", "{reply_token}", "{agent}")
# reply_token is required in every template (fix round 1, review I1): Task 10 accepts a reply only with it.
DEFAULT_BODY = {"task_id": "{task_id}", "text": "{text}", "reply_url": "{reply_url}", "reply_token": "{reply_token}"}
DEFAULTS = {"signature_header": "X-Pond-Signature", "signature_prefix": "sha256=", "extra_headers": {},
            "health_url": None, "reply_public": False, "reply_field": None, "auth": "hmac"}
KEYS = {"url", "signature_header", "signature_prefix", "body", "extra_headers", "health_url", "reply_public",
        "reply_field", "auth"}
# How Pond proves itself to the bot: an HMAC signature header over the body, or the secret as a Bearer token.
AUTH_MODES = ("hmac", "bearer")
# Where a reply's text is read (Task 10): webhook.reply_field when it is set, else the first of these that is present.
REPLY_FIELDS = ("text", "reply", "message")
REPLY_PATH = "/hooks/agent-reply/"
_HEADER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_FIELD = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# Headers the connector sets itself or that would change how the request is framed or routed.
RESERVED_HEADERS = {"host", "content-length", "content-type", "transfer-encoding", "connection", "idempotency-key",
                    "expect", "upgrade", "te", "trailer", "proxy-authorization", "keep-alive", "cookie"}
MAX_FIELDS, MAX_DEPTH, MAX_LITERAL, MAX_HEADERS = 40, 4, 500, 20


@dataclass(frozen=True)
class WebhookTarget:
    """A webhook agent, built from the registry's validated config (never from a request)."""

    integration_id: str
    profile_key: str
    agent: str
    url: str
    secret_ref: str | None
    reply_secret_ref: str | None = None
    signature_header: str = DEFAULTS["signature_header"]
    signature_prefix: str = DEFAULTS["signature_prefix"]
    body: dict = field(default_factory=lambda: dict(DEFAULT_BODY))
    extra_headers: dict = field(default_factory=dict)
    health_url: str | None = None
    reply_public: bool = False
    reply_field: str | None = None
    auth: str = DEFAULTS["auth"]


def _printable(value: str) -> bool:
    return all(0x20 <= ord(c) <= 0x7E for c in value)


def slot_path(body: dict, slot: str) -> tuple[str, ...] | None:
    """The field path where the template puts `slot` ("{reply_token}" -> ("reply_token",)), or None. A reply's token
    and task id are read back from the same place in the bot's JSON."""
    for key, value in body.items():
        if value == slot:
            return (key,)
        if isinstance(value, dict) and (sub := slot_path(value, slot)):
            return (key, *sub)
    return None


def _slots_used(body: dict) -> set[str]:
    out = set()
    for value in body.values():
        out |= _slots_used(value) if isinstance(value, dict) else ({value} if value in SLOTS else set())
    return out


def template_problem(body, depth: int = 1, count: list | None = None) -> str | None:
    """Why a body template is refused, or None: an object whose values are exactly one slot, a literal string with no
    braces, or a nested object of these (at most MAX_DEPTH deep, MAX_FIELDS fields in all), that carries the
    {reply_token} slot somewhere (the bot cannot reply without it)."""
    if depth == 1 and count is None:
        if problem := template_problem(body, 1, [0]):
            return problem
        return None if "{reply_token}" in _slots_used(body) else "body must carry the {reply_token} slot"
    count = count if count is not None else [0]
    if not isinstance(body, dict) or not body:
        return "body must be a non-empty object"
    if depth > MAX_DEPTH:
        return f"body nests deeper than {MAX_DEPTH}"
    for key, value in body.items():
        count[0] += 1
        if count[0] > MAX_FIELDS:
            return f"body has more than {MAX_FIELDS} fields"
        if not isinstance(key, str) or not _FIELD.fullmatch(key):
            return f"body field name {key!r} is not allowed"
        if isinstance(value, dict):
            if problem := template_problem(value, depth + 1, count):
                return problem
        elif isinstance(value, str):
            if value in SLOTS:
                continue
            if "{" in value or "}" in value:
                return f"body field {key!r}: {value!r} is not a slot ({', '.join(SLOTS)})"
            if len(value) > MAX_LITERAL or not _printable(value):
                return f"body field {key!r}: a literal must be printable text up to {MAX_LITERAL} characters"
        else:
            return f"body field {key!r}: only slots, literal strings and objects are allowed"
    return None


def headers_problem(headers) -> str | None:
    if not isinstance(headers, dict) or len(headers) > MAX_HEADERS:
        return f"extra_headers must be an object of at most {MAX_HEADERS} headers"
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name) or name.lower() in RESERVED_HEADERS:
            return f"extra header {name!r} is not allowed"
        if not isinstance(value, str) or not value or len(value) > MAX_LITERAL or not _printable(value):
            return f"extra header {name!r}: the value must be printable text"
    return None


def render_body(template: dict, slots: dict[str, str]) -> Any:
    """The template with each slot replaced by its value, as Python objects: a value never leaves its JSON string."""
    out = {}
    for key, value in template.items():
        if isinstance(value, dict):
            out[key] = render_body(value, slots)
        elif value in SLOTS:
            out[key] = slots[value]
        else:
            out[key] = value
    return out


def signature(secret: str, raw: bytes) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def reply_url(target: WebhookTarget, task_id: UUID, *, origin: str, public_url: str) -> str:
    """Where the bot posts its reply: the public host only when the integration says reply_public (and UACC_PUBLIC_URL
    is set), else this app."""
    base = public_url if target.reply_public and public_url else origin
    return f"{base.rstrip('/')}{REPLY_PATH}{task_id}"


class WebhookConnector:
    def __init__(self, client: httpx.AsyncClient, *, origin: str = "", public_url: str = ""):
        self._client = client
        self.origin, self.public_url = origin, public_url

    def reply_url(self, target: WebhookTarget, task_id: UUID) -> str:
        return reply_url(target, task_id, origin=self.origin, public_url=self.public_url)

    def _headers(self, target: WebhookTarget, secret: str, raw: bytes) -> dict:
        if target.auth == "bearer":
            return {**target.extra_headers, "Authorization": f"Bearer {secret}"}
        return {**target.extra_headers, target.signature_header: target.signature_prefix + signature(secret, raw)}

    async def send(self, target: WebhookTarget, *, task_id: UUID, text: str, reply_url: str,
                   reply_token: str) -> dict:
        """One signed POST. Returns {outcome, status_code, error}: outcome is `delivered` (2xx), `auth_error`
        (401/403, or no usable secret), `not_sent` (no connection was made: the request was never written; `error`
        `address_refused` when the address rule refused it), `uncertain` (a timeout or a broken connection after the
        request was written: it may have arrived) or `failed` (any other status, with the code only)."""
        if (secret := _secret(target)) is None:
            return {"outcome": "auth_error", "status_code": None, "error": "no usable webhook secret"}
        body = render_body(target.body, {"{task_id}": str(task_id), "{text}": text, "{reply_url}": reply_url,
                                         "{reply_token}": reply_token, "{agent}": target.agent})
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {**self._headers(target, secret, raw), "Content-Type": "application/json",
                   "Idempotency-Key": f"uacc-task-{task_id}"}
        try:
            # streamed and never read: only the status code is used (the body is the bot's, untrusted, and unbounded)
            async with self._client.stream("POST", target.url, content=raw, headers=headers, timeout=TIMEOUT_S,
                                           follow_redirects=False) as resp:
                code = resp.status_code
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            return {"outcome": "not_sent", "status_code": None,
                    "error": "address_refused" if outbound.refused(exc) else "unreachable"}
        except httpx.TransportError as exc:  # written (or partly written), then timed out or broke: may have arrived
            return {"outcome": "uncertain", "status_code": None, "error": type(exc).__name__}
        return _outcome(code)

    async def health(self, target: WebhookTarget) -> dict:
        """GET health_url, signed like a POST over the empty body (or with the same Bearer header). Returns {outcome,
        status_code, error}."""
        if (secret := _secret(target)) is None:
            return {"outcome": "auth_error", "status_code": None, "error": "no usable webhook secret"}
        try:
            async with self._client.stream("GET", target.health_url, headers=self._headers(target, secret, b""),
                                           timeout=TIMEOUT_S, follow_redirects=False) as resp:
                code = resp.status_code
        except httpx.TransportError as exc:
            return {"outcome": "not_sent", "status_code": None,
                    "error": "address_refused" if outbound.refused(exc) else "unreachable"}
        return _outcome(code)


def _secret(target: WebhookTarget) -> str | None:
    """The outbound secret, or None when it is unreadable or (as a Bearer token) not one printable header value: a
    token that would split or break the header is refused before any request, never sent."""
    try:
        secret = secrets.resolve(target.secret_ref)
    except secrets.SecretUnavailable:
        return None
    if target.auth == "bearer" and (not secret or not _printable(secret) or " " in secret):
        return None
    return secret


def _outcome(code: int) -> dict:
    if 200 <= code < 300:
        return {"outcome": "delivered", "status_code": code, "error": None}
    if code in (401, 403):
        return {"outcome": "auth_error", "status_code": code, "error": f"HTTP {code}"}
    return {"outcome": "failed", "status_code": code, "error": f"HTTP {code}"}
