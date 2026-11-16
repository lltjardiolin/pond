"""Release 3.3 Task 10 (spec 17.0a): replies from `webhook` agents (an outside bot) and their continuity test.

POST /hooks/agent-reply/{task_id} is the reply URL the worker put in the signed POST. No session and no cookies: the
only credential is the task's single-use reply token (sent once in that POST, stored as its SHA-256, valid 7 days),
from `Authorization: Bearer` or the body field the template maps to {reply_token} (either one carries it), plus the
configured HMAC signature over the raw body when the profile has a `reply_secret_ref`. Every refusal (bad, used-up
for another task or expired token, bad signature, a body naming another task id, an unknown task) gets the same 401
body, so task ids cannot be probed. The body is read to at most 64 KB before parsing; the text is at most 16000 characters, control characters
stripped; at most 30 requests a minute per integration. A repeat with the same token is 200 {"duplicate": true} and
changes nothing. The reply is AGENT-REPORTED and untrusted (worker.record_webhook_reply): nothing in it is routed to
any agent. Every outcome is audited (`webhook.reply`: outcome, task id, sizes; never the text).

The tailnet app serves this path; the public host serves it only for an integration with `reply_public: true`
(connector.PublicHostGuard lets the path through while one exists and marks the request; here the task's own
integration must be that one).

Test connection (start_connection_test, behind POST /api/v2/agents/{id}/webhook-test): five rounds of the fixed
`connection_test` request, one at a time; a reply carrying the round's number within 10 minutes of delivery passes
the round, anything else fails the test. Five passes record continuity_passed_at and the webhook block's hash, so the
contract is `ok` (registry._probe_webhook) until the block changes. It is the one send allowed while send_verified is
false: owner-started, fixed text; send_verified itself stays the operator's config change.
"""
import hashlib
import hmac
import json
import logging
import re
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import agent_tools, audit, policy, secrets, worker
from ..agent_tools import send_internal_instruction
from ..connector import PUBLIC_SCOPE, Limiter, client_ip
from ..connectors import webhook as webhook_conn
from ..registry import webhook_config_hash
from .deps import public

log = logging.getLogger("uacc.hooks")
router = APIRouter()

MAX_BODY = 64 * 1024
MAX_TEXT = 16000
PER_MINUTE = 30
# Fix round 1 (review I1, I2), the connector's pattern: in memory and before any database work, per client IP
# (connector.client_ip: uvicorn's --proxy-headers trusts X-Forwarded-For only from Caddy on 127.0.0.1) and for all
# sources together; a known and an unknown task id take exactly this path. The per-integration 30/min caps accepted
# work per agent and is charged only after the token (and signature) verified.
IP_PER_MINUTE = 60
TOTAL_PER_MINUTE = 600
IP_LIMIT = Limiter(IP_PER_MINUTE, max_keys=5000)  # key: client IP
TOTAL_LIMIT = Limiter(TOTAL_PER_MINUTE)  # key: "all"
LIMIT = Limiter(PER_MINUTE, max_keys=1000)  # key: integration id
ANNOUNCED: dict[str, float] = {}  # limiter key -> when its 429 was last audited (once per window per source)
ROUND_WINDOW = timedelta(minutes=10)
REFUSED = {"detail": "reply refused"}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_NO_TOKEN = hashlib.sha256(b"no reply token").digest()  # compared against when there is no row: same work either way
NO_STORE = {"Cache-Control": "no-store"}


def _answer(status: int, body: dict, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={**NO_STORE, **(headers or {})})


def _at(payload, path):
    for key in path or ():
        if not isinstance(payload, dict):
            return None
        payload = payload.get(key)
    return payload if path else None


def reply_text(payload, reply_field: str | None):
    """The reply's text: webhook.reply_field when set (a field name, or a dotted path such as "output.text" into
    nested objects; a top-level key that itself holds the dots wins), else the first of REPLY_FIELDS present."""
    if not isinstance(payload, dict):
        return None
    if reply_field:
        return payload[reply_field] if reply_field in payload else _at(payload, tuple(reply_field.split(".")))
    return next((payload[f] for f in webhook_conn.REPLY_FIELDS if f in payload), None)


def clean_text(text: str) -> str:
    """The reply as stored: CR LF made LF, control characters (other than tab and newline) removed."""
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


async def _read(request: Request) -> bytes | None:
    """The raw body, or None past MAX_BODY (read no further)."""
    try:
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return None
    except ValueError:
        return None
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            return None
    return raw


def _first_429(key: str) -> bool:
    """Whether this 429 is the first for `key` in the current minute (only that one is audited)."""
    t = LIMIT.clock()
    if t - ANNOUNCED.get(key, float("-inf")) < 60:
        return False
    ANNOUNCED[key] = t
    while len(ANNOUNCED) > 5000:
        ANNOUNCED.pop(next(iter(ANNOUNCED)))
    return True


TOO_MANY = {"detail": "too many requests"}


@router.post("/hooks/agent-reply/{task_id}", include_in_schema=False, dependencies=[Depends(public)])
async def agent_reply(task_id: str, request: Request):
    pool, registry = request.app.state.pool, request.app.state.registry
    on_public = bool(request.scope.get(PUBLIC_SCOPE))
    try:
        tid = UUID(task_id)
    except ValueError:
        tid = None
    ip = client_ip(request.scope)
    # No lookup and no body read: a flood never reaches Postgres. The per-IP and the global limit are checked apart so
    # each refusal is audited under its own key: once a minute per IP, and once a minute in all for the global ceiling
    # (re-review N1: many new source IPs must not each write an audit row).
    source, wait = "ip", IP_LIMIT.hit(ip)
    if not wait:
        source, wait = "all", TOTAL_LIMIT.hit("all")
    if wait:
        if _first_429(f"ip:{ip}" if source == "ip" else "all"):
            async with pool.connection() as conn:
                await audit.record(conn, action="webhook.reply", outcome="rate_limited", target=None,
                                   detail={"source": source, "public": on_public})
        return _answer(429, TOO_MANY, {"Retry-After": str(wait)})
    async with pool.connection() as conn:
        row = await (await conn.execute(
            """select r.*, t.request_kind from webhook_replies r join tasks t on t.id = r.task_id
               where r.task_id = %s""", (tid,))).fetchone() if tid else None
    iid = row["integration_id"] if row else None
    detail = {"bytes": None, "public": on_public}

    async def audited(outcome: str, status: int, body: dict, *, reason: str | None = None, headers=None, **more):
        async with pool.connection() as conn:
            await audit.record(conn, action="webhook.reply", outcome=outcome, integration_id=iid,
                               target=str(tid) if tid else None,
                               detail={**detail, **({"reason": reason} if reason else {}), **more})
        return _answer(status, body, headers)

    raw = await _read(request)
    if raw is None:
        return await audited("too_large", 413, {"detail": f"body over {MAX_BODY // 1024} KB"})
    detail["bytes"] = len(raw)
    try:
        payload = json.loads(raw) if raw else None
    except (ValueError, TypeError, RecursionError):  # review I3: b"[" * 30000 is a bad body, never a 500
        payload = None
    target = None
    if row and registry.runtime_kind(iid) == "webhook":
        i = registry.integration(iid)
        target = registry.target(iid, i["main_profile"])
    # The token: from `Authorization: Bearer` or from where the template put {reply_token}; either may carry it
    # (final review I1: a hosted bot can send a platform Bearer of its own and our token in the body). Both
    # candidates are always hashed and compared in constant time, even with no row; one token is stored.
    auth = request.headers.get("authorization") or ""
    bearer = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    in_body = _at(payload, webhook_conn.slot_path(target.body, "{reply_token}")) if target else None
    want = bytes(row["token_hash"]) if row else _NO_TOKEN
    token_ok = False
    for candidate in (bearer, in_body if isinstance(in_body, str) else ""):
        token_ok |= hmac.compare_digest(hashlib.sha256(candidate.encode()).digest(), want)
    if not row:
        return await audited("refused", 401, REFUSED, reason="unknown_task")
    if target is None:
        return await audited("refused", 401, REFUSED, reason="not_a_webhook_agent")
    if on_public and not target.reply_public:
        return await audited("refused", 401, REFUSED, reason="public_host")
    if not token_ok:
        return await audited("refused", 401, REFUSED, reason="token")
    if target.reply_secret_ref:
        try:
            secret = secrets.resolve(target.reply_secret_ref)
        except secrets.SecretUnavailable:
            log.error("reply secret for %s cannot be read; replies are refused", iid)
            return await audited("refused", 401, REFUSED, reason="reply_secret_unavailable")
        got = request.headers.get(target.signature_header) or ""
        want = target.signature_prefix + webhook_conn.signature(secret, raw)
        if not hmac.compare_digest(got.encode(), want.encode()):
            return await audited("refused", 401, REFUSED, reason="signature")
    named = _at(payload, webhook_conn.slot_path(target.body, "{task_id}"))
    if named is not None and named != str(tid):
        return await audited("refused", 401, REFUSED, reason="task_id")
    if wait := LIMIT.hit(iid):  # verified: count it against this agent's 30 a minute
        if _first_429(f"integration:{iid}"):
            return await audited("rate_limited", 429, TOO_MANY, headers={"Retry-After": str(wait)},
                                 source="integration")
        return _answer(429, TOO_MANY, {"Retry-After": str(wait)})

    async with pool.connection() as conn, conn.transaction():
        held = await (await conn.execute(
            "select used_at, expires_at < now() as expired from webhook_replies where task_id = %s for update",
            (tid,))).fetchone()
        if held is None:  # review M4: the row went away since the first read
            outcome = ("refused", 401, REFUSED, "unknown_task")
        elif held["expired"]:
            outcome = ("refused", 401, REFUSED, "expired")
        elif held["used_at"] is not None:
            outcome = ("duplicate", 200, {"ok": True, "duplicate": True}, None)
        else:
            outcome = None
        if outcome is None:
            text = reply_text(payload, target.reply_field)
            if not isinstance(text, str) or not (text := clean_text(text)).strip():
                outcome = ("invalid", 422, {"detail": "no reply text"}, "no_text")
            elif len(text) > MAX_TEXT:
                outcome = ("too_large", 413, {"detail": f"reply over {MAX_TEXT} characters"}, "text")
        if outcome is None:
            await conn.execute("update webhook_replies set used_at = now() where task_id = %s", (tid,))
            # Astra review: the round's lateness is read (and its test locked) before the reply is recorded, since
            # record_webhook_reply sets delivered_at, which would restart a round whose POST timed out.
            test = await _round_test(conn, tid) if row["request_kind"] == "connection_test" else None
            cmd = await worker.record_webhook_reply(conn, tid, text)
            if test is not None:
                await _advance_test(conn, registry, test, text, named_task=named == str(tid))
            await audit.record(conn, action="webhook.reply", outcome="ok", integration_id=iid, target=str(tid),
                               detail={**detail, "text_chars": len(text)})
    if outcome is not None:
        status_outcome, status, body, reason = outcome
        return await audited(status_outcome, status, body, reason=reason)
    if cmd is not None and row["request_kind"] != "connection_test":
        await worker._vault_reply(pool, cmd)  # after the commit, like a Hermes reply (memvault never raises)
    if cmd is not None and cmd.get("task_session"):
        from .. import sessions  # Release 3.7 Task 6: the reply may complete its agent session's round
        await sessions.after_reply(pool, registry, tid)  # never raises; the tick catches up anyway
    return _answer(200, {"ok": True})


# --- Test connection: the continuity test ------------------------------------------------------------------------

def _round_title(n: int) -> str:
    return f"Connection test {n} of {policy.CONNECTION_ROUNDS}"


async def _send_round(conn, registry, test: dict, n: int):
    """One round: the fixed connection_test text as an orchestrator task to the webhook agent's main profile."""
    iid = test["integration_id"]
    return await send_internal_instruction(
        conn, registry, user_id=test["user_id"], device_id=test["device_id"], thread_id=None, integration_id=iid,
        profile_key=registry.integration(iid)["main_profile"], title=_round_title(n),
        message=policy.render_request("connection_test", {"n": n}), request_kind="connection_test")


async def _fail_test(conn, registry, test: dict, reason: str) -> None:
    await conn.execute("update webhook_tests set state = 'failed', failure = %s, finished_at = now() where id = %s",
                       (reason, test["id"]))
    # Astra review: a round still queued (behind a busy agent, or not yet picked up) is cancelled with its job, so the
    # worker never posts it once the test has ended (worker.send_webhook also checks the test is still running).
    if test["task_id"]:
        await worker.cancel_test_round(conn, test["task_id"])
    if test["task_id"]:  # a round still out no longer holds the agent (worker.busy_command) or waits for the tracker
        await conn.execute(
            """update message_commands set reconciliation = 'stopped polling; connection test ended', updated_at = now()
               where id = (select message_command_id from tasks where id = %s) and state = 'sent'""",
            (test["task_id"],))
        await conn.execute(
            "update tasks set tracker_state = 'failed', updated_at = now() where id = %s and tracker_state = 'sent'",
            (test["task_id"],))
        # Final review M5: the round's reply token ends with the test (a later reply is refused as expired).
        await conn.execute("update webhook_replies set expires_at = now() where task_id = %s and used_at is null",
                           (test["task_id"],))
    await audit.record(conn, action="webhook.test", outcome="failed", actor_user_id=test["user_id"],
                       integration_id=test["integration_id"], target=test["integration_id"],
                       detail={"test_id": str(test["id"]), "round": test["round"], "passes": test["passes"],
                               "reason": reason})
    name = registry.display_name(test["integration_id"], registry.integration(test["integration_id"])["main_profile"])
    await worker.notify(conn, test["user_id"], "failure", "Connection test failed",
                        f"{name}: {reason}. Sending stays off; run Test connection again.",
                        {"integration_id": test["integration_id"]}, f"webhook-test:{test['id']}:failed")


async def _expire(conn, registry, iid: str) -> None:
    """A running test whose round has had no reply for 10 minutes (from delivery, or from when it was queued) fails."""
    test = await (await conn.execute(
        """select w.* from webhook_tests w left join tasks t on t.id = w.task_id
               left join message_commands c on c.id = t.message_command_id
           where w.integration_id = %s and w.state = 'running'
             and coalesce(c.delivered_at, w.round_sent_at) < now() - %s for update of w""",
        (iid, ROUND_WINDOW))).fetchone()
    if test:
        await _fail_test(conn, registry, test, f"no reply to round {test['round']} within 10 minutes")


def round_passes(text: str, n: int, prompt: str) -> bool:
    """Review M1: a round passes on the bot's own words: with every copy of the prompt taken out, the reply says OK
    and carries the round's number, and no number but it (and the "of 5")."""
    own = text
    for copy in (prompt + policy.TASK_FOOTER, prompt):
        own = own.replace(copy, " ")
    numbers = set(re.findall(r"\d+", own))
    return bool(re.search(r"\bok\b", own, re.I)) and str(n) in numbers \
        and numbers <= {str(n), str(policy.CONNECTION_ROUNDS)}


async def _round_test(conn, task_id: UUID) -> dict | None:
    """The running test whose round `task_id` is, locked, with `late`: the round's 10 minutes counted from delivery
    or else from when it was queued, read before the reply is recorded (Astra review). None when there is none."""
    return await (await conn.execute(
        """select w.*, coalesce(c.delivered_at, w.round_sent_at) < now() - %s as late
           from webhook_tests w join tasks t on t.id = w.task_id join message_commands c on c.id = t.message_command_id
           where w.task_id = %s and w.state = 'running' for update of w""", (ROUND_WINDOW, task_id))).fetchone()


async def _advance_test(conn, registry, test: dict, text: str, *, named_task: bool) -> None:
    """A reply to a round (`test` from _round_test, read before the reply was recorded), in the reply's transaction:
    pass (the next round, or the test passed after five) or fail. Never raises for a test reason: the reply itself
    stays recorded."""
    if test["integration_id"] not in registry.integration_ids():
        return  # an agent no longer configured
    n = test["round"]
    if test["late"]:
        await _fail_test(conn, registry, test, f"no reply to round {n} within 10 minutes")
        return
    if not named_task:
        await _fail_test(conn, registry, test, f"the reply to round {n} did not name its task id")
        return
    if not round_passes(text, n, policy.render_request("connection_test", {"n": n})):
        await _fail_test(conn, registry, test, f"the reply to round {n} did not say OK with the number {n}")
        return
    iid = test["integration_id"]
    if webhook_config_hash(registry.integration(iid)) != test["contract_sha256"]:  # review M2
        await _fail_test(conn, registry, test, "the webhook config changed during the test")
        return
    passes = test["passes"] + 1
    if passes < policy.CONNECTION_ROUNDS:
        next_task = await _send_round(conn, registry, test, n + 1)
        await conn.execute("update webhook_tests set passes = %s, round = %s, task_id = %s, round_sent_at = now() "
                           "where id = %s", (passes, n + 1, next_task, test["id"]))
        return
    await conn.execute("update webhook_tests set passes = %s, state = 'passed', finished_at = now() where id = %s",
                       (passes, test["id"]))
    # The continuity test passed for this exact webhook block: the contract is ok (and the round trips are proof of
    # reach) until the block changes. send_verified is not touched: turning sending on stays the operator's config change.
    await conn.execute(
        """update integrations set continuity_passed_at = now(), webhook_contract_sha256 = %s,
               webhook_last_ok_at = now(), contract_state = 'ok', connectivity = 'online', last_success_at = now()
           where id = %s""", (test["contract_sha256"], iid))
    await audit.record(conn, action="webhook.test", outcome="passed", actor_user_id=test["user_id"],
                       integration_id=iid, target=iid, detail={"test_id": str(test["id"]), "passes": passes})
    name = registry.display_name(iid, registry.integration(iid)["main_profile"])
    await worker.notify(conn, test["user_id"], "completion_reported", "Connection test passed",
                        f"{name}: 5 of 5 round trips. Sending stays off until it is turned on in config.",
                        {"integration_id": iid}, f"webhook-test:{test['id']}:passed")


async def continuity(conn, registry, iid: str) -> dict:
    """The latest Test connection of a webhook agent, for the board (Task 11): {passed, passed_at, state (null when
    never tested, running, passed, failed), rounds (passes so far), round (the round out now, or the one that failed;
    null otherwise), last_at (when the round went out, or when the test ended), failure (the server's own reason),
    config_changed (a pass that no longer holds: the webhook block changed since), deadline (while running: when the
    round's 10 minutes end, from delivery or else from when it was queued, as _expire counts them; parked T11)}.
    Never the reply text."""
    row = await (await conn.execute(
        """select i.continuity_passed_at, i.webhook_contract_sha256, w.state, w.passes, w.round,
                  coalesce(w.finished_at, w.round_sent_at) as last_at, w.failure,
                  case when w.state = 'running' then coalesce(c.delivered_at, w.round_sent_at) + %s end as deadline
           from integrations i
               left join lateral (select * from webhook_tests where integration_id = i.id
                                  order by started_at desc limit 1) w on true
               left join tasks t on t.id = w.task_id left join message_commands c on c.id = t.message_command_id
           where i.id = %s""", (ROUND_WINDOW, iid))).fetchone()
    if not row:
        return {"passed": False, "passed_at": None, "state": None, "rounds": 0, "round": None, "last_at": None,
                "failure": None, "config_changed": False, "deadline": None}
    passed_at = row["continuity_passed_at"]
    holds = passed_at is not None and row["webhook_contract_sha256"] == webhook_config_hash(registry.integration(iid))
    return {"passed": holds, "passed_at": passed_at.isoformat() if passed_at else None,
            "state": row["state"], "rounds": row["passes"] or 0,
            "round": row["round"] if row["state"] in ("running", "failed") else None,
            "last_at": row["last_at"].isoformat() if row["last_at"] else None, "failure": row["failure"],
            "config_changed": passed_at is not None and not holds,
            "deadline": row["deadline"].isoformat() if row["deadline"] else None}


async def start_connection_test(conn, registry, principal, iid: str) -> dict:
    """Owner-started: round 1 of 5 goes out now (the worker sends it; the gates of send_state do not apply: this is
    the test that opens them, and its text is fixed). 404 for anything but a configured webhook agent, 409 while a
    test is running. Runs in the caller's transaction."""
    if registry.runtime_kind(iid) != "webhook":
        raise HTTPException(404, "no such webhook agent")
    await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (iid,))  # the per-agent lock of _open_gates
    await _expire(conn, registry, iid)
    running = await (await conn.execute(
        "select round from webhook_tests where integration_id = %s and state = 'running'", (iid,))).fetchone()
    if running:
        raise HTTPException(409, f"a connection test is already running (round {running['round']} of "
                                 f"{policy.CONNECTION_ROUNDS})")
    i = registry.integration(iid)
    if webhook_conn.slot_path((i.get("webhook") or {}).get("body", webhook_conn.DEFAULT_BODY), "{task_id}") is None:
        raise HTTPException(409, "the webhook body has no {task_id} field, so a reply cannot name its round; "
                                 "add one to the config")
    # Review I4: the daily cap is a gate here too (only send_verified is waived): all five rounds must fit today, so
    # no round is ever refused mid-test inside a reply's transaction.
    used = await agent_tools.sent_today(conn, iid, i["main_profile"])
    if used + policy.CONNECTION_ROUNDS > agent_tools.DAILY_AGENT_CAP:
        raise HTTPException(409, f"daily limit: a connection test needs {policy.CONNECTION_ROUNDS} messages and "
                                 f"{used} of {agent_tools.DAILY_AGENT_CAP} are used today")
    test = await (await conn.execute(
        """insert into webhook_tests (integration_id, user_id, device_id, contract_sha256) values (%s, %s, %s, %s)
           returning *""",
        (iid, principal.user_id, principal.device_id, webhook_config_hash(i)))).fetchone()
    task_id = await _send_round(conn, registry, test, 1)
    await conn.execute("update webhook_tests set task_id = %s where id = %s", (task_id, test["id"]))
    await audit.record(conn, action="webhook.test", outcome="started", actor_user_id=principal.user_id,
                       device_id=principal.device_id, integration_id=iid, target=iid,
                       detail={"test_id": str(test["id"]), "task_id": str(task_id)})
    return {"started": True, "test_id": str(test["id"]), "round": 1, "of": policy.CONNECTION_ROUNDS,
            "task_id": str(task_id)}
