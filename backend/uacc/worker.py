"""Durable job worker (PRD 14.5): Postgres jobs claimed with FOR UPDATE SKIP LOCKED and a lease.

Sends go through Hermes /v1/runs with a stable Idempotency-Key, so retrying after a timeout is a
native replay, never a second send (H7-F, 2026-10-14). Job payloads hold message text only until the
run is admitted; it is scrubbed afterwards.
"""
import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

from psycopg_pool import AsyncConnectionPool

from .connectors.base import AuthFailed, Busy, ConnectorError, ContractMismatch, NotFound, Unreachable, \
    UnsupportedCapability
from . import dispatch_sig, instance, policy, push
from .connectors.hermes import HermesConnector
from .registry import Registry

log = logging.getLogger("uacc.worker")
_BACKGROUND: set[asyncio.Task] = set()

LEASE = timedelta(seconds=60)
MAX_SEND_ATTEMPTS = 8
POLL_FAST, POLL_SLOW, POLL_LIMIT = 3, 15, 360  # ~3 s for the first minute, then 15 s, up to ~90 min
TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
QUEUED_AUTHORITIES = ("orchestrator", "card")  # one such message in flight per agent; owner sends are not queued
AGENT_BUSY_RETRY_S = 15
AGENT_BUSY_MAX_AGE = timedelta(hours=2)  # an older 'sent' row is presumed lost and no longer holds the agent
TRACKER_NO_REPLY = timedelta(hours=2)  # a delivered instruction with no reply this long gets one status check
TRACKER_SWEEP_S = 300


async def enqueue(conn, queue: str, kind: str, payload: dict, delay_s: float = 0) -> None:
    await conn.execute(
        "insert into jobs (queue, kind, payload, run_after) values (%s, %s, %s, now() + %s)",
        (queue, kind, json.dumps(payload), timedelta(seconds=delay_s)))


async def claim(pool: AsyncConnectionPool) -> dict | None:
    """Take one ready job, or one whose lease expired (its worker died mid-flight)."""
    async with pool.connection() as conn:
        return await (await conn.execute(
            """update jobs set status = 'claimed', lease_until = now() + %s, attempts = attempts + 1, updated_at = now()
               where id = (select id from jobs
                           where (status = 'pending' and run_after <= now())
                              or (status = 'claimed' and lease_until < now())
                           order by run_after, id for update skip locked limit 1)
               returning *""", (LEASE,))).fetchone()


async def _finish(conn, job_id: int, *, scrub: bool = True) -> None:
    await conn.execute(
        "update jobs set status = 'done', updated_at = now(), payload = case when %s then payload - 'text' else payload end "
        "where id = %s", (scrub, job_id))


async def _retry(conn, job_id: int, delay_s: float, error: str) -> None:
    await conn.execute(
        "update jobs set status = 'pending', run_after = now() + %s, last_error = %s, updated_at = now() where id = %s",
        (timedelta(seconds=delay_s), error, job_id))


async def _dead(conn, job_id: int, error: str) -> None:
    await conn.execute(
        "update jobs set status = 'dead', last_error = %s, payload = payload - 'text', updated_at = now() where id = %s",
        (error, job_id))


async def notify(conn, user_id, kind: str, title: str, body: str, link: dict, dedupe_key: str) -> None:
    """In-app notification; a new one also queues a phone push (kind only, never the text: push.enqueue)."""
    row = await (await conn.execute(
        """insert into notifications (user_id, kind, title, body, link, dedupe_key) values (%s, %s, %s, %s, %s, %s)
           on conflict (dedupe_key) do nothing returning id""",
        (user_id, kind, title[:200], body[:1000], json.dumps(link), dedupe_key))).fetchone()
    if row is not None:
        await push.enqueue(conn, user_id, kind)


CARD_WHAT = {"agent_message": "an agent message", "email_send": "an email", "playbook": "a playbook"}


async def card_notice(conn, user_id, card_id, thread_id, kind: str, *, chat: tuple | None = None) -> None:
    """One `card` notification per new card (dedupe card:<id>), in the transaction that made the card, wherever it was
    made (the app, the connector's ask tool, an unattended run). Kind only: never the card's title or text (an email
    card's title carries an address, a playbook card's text is the orchestrator-written). `chat` = (agent name, conversation id)
    for a card the owner made himself by tagging an agent in Chat (Release 3.1 Task 8): it says so and links there."""
    if chat:
        await notify(conn, user_id, "card", "A card is waiting for you",
                     f"You tagged {chat[0]} in Chat: approve or skip the card in the conversation or in Decisions.",
                     {"card_id": str(card_id), "thread_id": None, "chat_conversation_id": str(chat[1])},
                     f"card:{card_id}")
        return
    await notify(conn, user_id, "card", "A card is waiting for you",
                 f"{instance.orchestrator()} made a card for {CARD_WHAT.get(kind, 'your decision')}: approve or skip it in {instance.orchestrator()}.",
                 {"card_id": str(card_id), "thread_id": str(thread_id) if thread_id else None}, f"card:{card_id}")


def _reply_notice(cmd: dict, link: dict, *, default: tuple[str, str]) -> tuple[str, str, dict]:
    """The notice for an agent's finished run. A reply to a task the orchestrator started (orchestrator origin: the orchestrator messages and
    morning plan tasks) is an `agent_reply` that opens the orchestrator on that conversation; an owner-dispatched task keeps
    `review_required`, a Sessions-screen message keeps `completion_reported` (`default`). One notice per run."""
    if cmd.get("task_id") and cmd.get("task_origin") == "orchestrator":
        return "agent_reply", "Agent replied", {**link, "thread_id": str(cmd["task_thread_id"])
                                                if cmd.get("task_thread_id") else None}
    return default[0], default[1], link


async def _command(conn, command_id: str) -> dict | None:
    return await (await conn.execute(
        """select c.*, s.native_session_id, coalesce(s.title, t.title) as session_title,
                  a.idempotency_key, a.id as attempt_id, t.id as task_id, t.origin as task_origin,
                  t.thread_id as task_thread_id
           from message_commands c left join sessions s on s.id = c.session_id
           join run_attempts a on a.message_command_id = c.id
           left join tasks t on t.message_command_id = c.id
           where c.id = %s""", (command_id,))).fetchone()


async def _track(conn, cmd: dict, state: str) -> None:
    """Tracker state on tasks the orchestrator started (sent / replied / failed); other tasks have none."""
    if cmd.get("task_id") and cmd.get("task_origin") == "orchestrator":
        # Release 3.1: what the owner set himself (Confirm done / Not done) is never moved by the agent's run finishing,
        # failing or replying afterwards; the four stages stay apart.
        await conn.execute("update tasks set tracker_state = %s, updated_at = now() "
                           "where id = %s and coalesce(done_by, '') <> 'owner'", (state, cmd["task_id"]))
        if state == "replied":  # a reply to a status check also answers the instruction it checked on
            # (Release 3.1: a status check the owner asked for from the board also answers a stuck one, including one he
            # marked not done: his mark is spent once he asked and got an answer, so done_by is cleared.)
            await conn.execute(
                """update tasks o set tracker_state = 'replied', stuck_reason = null, updated_at = now(),
                       done_by = case when n.owner_ask then null else o.done_by end
                   from tasks n where n.id = %s and o.id = n.nudge_of
                       and ((o.tracker_state = 'sent' and coalesce(o.done_by, '') <> 'owner')
                            or (n.owner_ask and o.tracker_state = 'stuck'))""",
                (cmd["task_id"],))
            await post_agent_event(conn, cmd["task_id"], "replied")


async def post_agent_event(conn, task_id, event: str, text: str | None = None) -> None:
    """Release 3.1 Task 8 (spec 15.6): an instruction the owner sent by tagging an agent in Chat (tasks.chat_conversation_id,
    or the instruction a status check is about) gets its reply (`event` 'replied': the agent's result_excerpt) or the
    tracker's stuck line ('stuck': `text`) posted into that conversation as a message with role 'agent'. Once per task
    and event (the unique index); the text is the agent's, shown AGENT-REPORTED and given to the engines untrusted.
    Nothing in it is routed: only the owner's own messages route."""
    row = await (await conn.execute(
        """insert into chat_messages (conversation_id, role, text, status, agent_integration_id, agent_profile_key,
                                      task_id, agent_event)
           select coalesce(t.chat_conversation_id, o.chat_conversation_id), 'agent',
                  left(coalesce(%s, nullif(t.result_excerpt, ''), '(No reply text.)'), 100000), 'done',
                  t.integration_id, t.profile_key, t.id, %s
           from tasks t left join tasks o on o.id = t.nudge_of
           where t.id = %s and coalesce(t.chat_conversation_id, o.chat_conversation_id) is not null
           on conflict (task_id, agent_event) where role = 'agent' do nothing
           returning conversation_id""", (text, event, task_id))).fetchone()
    if row:
        await conn.execute("update chat_conversations set updated_at = now() where id = %s", (row["conversation_id"],))


async def record_plan_reply(conn, task_id, text: str) -> dict:
    """Release 3 Task 5: per-item status inside a morning plan task. `task_id` is the plan task itself or its 18:00
    status check (nudge_of = the plan); lines like "1. done", "2) in progress", "#3: blocked" in the agent's reply set
    those items' status (daily_runs.parse_item_statuses). The reply is agent-written (untrusted): it can only move an
    existing item between done / in_progress / blocked, never add, remove or rename one. Returns {n: status} set."""
    from .daily_runs import parse_item_statuses  # daily_runs imports agent_tools, which imports this module

    if not task_id or not text:
        return {}
    t = await (await conn.execute("select id, items, nudge_of from tasks where id = %s", (task_id,))).fetchone()
    if not t:
        return {}
    plan_id = t["id"] if t["items"] is not None else t["nudge_of"]
    if not plan_id:
        return {}
    plan = await (await conn.execute("select id, items from tasks where id = %s and items is not null for update",
                                     (plan_id,))).fetchone()
    if not plan:
        return {}
    # Release 3.1: what the reply says is AGENT-REPORTED (by 'agent'); an item the owner set himself (Confirm done / Not
    # done, by 'owner') is never moved by an agent's reply.
    found = {n: v for n, v in parse_item_statuses(text, {i.get("n") for i in plan["items"]}).items()
             if not any(i.get("n") == n and i.get("by") == "owner" for i in plan["items"])}
    if found:
        at = datetime.now(UTC).isoformat()
        items = [{**i, "status": found[i["n"]]["status"], "by": found[i["n"]]["by"], "at": at}
                 if i.get("n") in found else i for i in plan["items"]]
        await conn.execute("update tasks set items = %s, updated_at = now() where id = %s",
                           (json.dumps(items), plan["id"]))
    return {n: v["status"] for n, v in found.items()}


async def busy_command(conn, integration_id: str, profile_key: str, exclude_id=None) -> dict | None:
    """The orchestrator- or card-authorised message to this agent that is still running, if any (the one-in-flight
    rule): {id, since, task_id, title}. A 'sent' row that is over two hours old, or that polling gave up on, does not
    count: its run was lost or abandoned, and it must not hold the agent forever. Its state is left alone
    ('uncertain' would make it resend). The single source for the worker's queue and agent_tools.send_state."""
    return await (await conn.execute(
        """select c.id, coalesce(c.delivered_at, c.updated_at) as since, t.id as task_id, t.title
           from message_commands c left join tasks t on t.message_command_id = c.id
           where c.integration_id = %s and c.profile_key = %s and c.id is distinct from %s
               and c.state = 'sent' and c.authority in ('orchestrator', 'card')
               and c.updated_at > now() - %s and coalesce(c.reconciliation, '') not like 'stopped polling%%'
           order by c.updated_at limit 1""",
        (integration_id, profile_key, exclude_id, AGENT_BUSY_MAX_AGE))).fetchone()


def run_open(state, updated_at, reconciliation, now: datetime | None = None) -> bool:
    """Whether a message's run still holds its conversation: busy_command's test (state 'sent', under
    AGENT_BUSY_MAX_AGE since its last update, polling not given up on) for a row already read. The tracker sweep, the
    evening run and the board's Ask for status use it, so a lost run never blocks a status check forever (Task 4
    review M10)."""
    if state != "sent" or updated_at is None or (reconciliation or "").startswith("stopped polling"):
        return False
    return updated_at > (now or datetime.now(UTC)) - AGENT_BUSY_MAX_AGE


async def _agent_busy(conn, cmd: dict) -> bool:
    """Another orchestrator- or card-authorised message to the same agent is still running (busy_command)."""
    return await busy_command(conn, cmd["integration_id"], cmd["profile_key"], cmd["id"]) is not None


async def _wait_busy(conn, job_id: int) -> None:
    """Retry later without spending the delivery retry budget: waiting in the queue is not a failed attempt."""
    await conn.execute(
        """update jobs set status = 'pending', run_after = now() + %s, last_error = 'agent busy',
               attempts = greatest(attempts - 1, 0), updated_at = now() where id = %s""",
        (timedelta(seconds=AGENT_BUSY_RETRY_S), job_id))


_CODE_WORDS = {"card_number": "a card number", "bank_details": "bank details",
               "personal_info": "a detail from a private details list"}


def _codes_as_words(codes: list[str]) -> str:
    words = [_CODE_WORDS.get(c, c.replace("_", " ")) for c in codes]
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _link(cmd: dict) -> dict:
    return {"session_id": str(cmd["session_id"]) if cmd["session_id"] else None,
            "task_id": str(cmd["task_id"]) if cmd["task_id"] else None}


async def _fail_send(conn, cmd: dict, job_id: int, *, reconciliation: str, dead_error: str) -> None:
    """A send_message job that will never run: the command and its task fail (tracker too) and the job is dead."""
    await conn.execute("update message_commands set state = 'failed', reconciliation = %s, updated_at = now() "
                       "where id = %s", (reconciliation, cmd["id"]))
    if cmd.get("task_id"):
        await conn.execute("update tasks set execution_state = 'failed', updated_at = now() where id = %s",
                           (cmd["task_id"],))
    await _track(conn, cmd, "failed")
    await _dead(conn, job_id, dead_error)


async def _policy_refusal(pool: AsyncConnectionPool, registry: Registry, cmd: dict, text: str):
    """Why a correctly signed orchestrator or card send must still not go out, as (outcome, reason, audit detail,
    notice), or None. The orchestrator may only send internal work, and only a fixed request (re-checked on the
    text, not just the signed label); both authorities get the hard rules again with everyone's private terms as
    they are now."""
    if cmd["authority"] == "orchestrator":
        if cmd["effect"] != policy.Effect.INTERNAL:
            return ("policy", f"orchestrator may not send a {cmd['effect']} message", {"effect": cmd["effect"]},
                    "Not sent: the orchestrator may only send internal work; outside work needs your approval card.")
        # Task 14 (owner decision 2026-11-09): the orchestrator may only send the app's own fixed requests, exactly as
        # rendered (policy.REQUEST_KINDS + TASK_FOOTER). Anything the orchestrator wrote itself goes on a card (authority 'card').
        if not policy.is_fixed_request(text):
            return ("policy", "orchestrator message is not one of the app's fixed requests", {"fixed_request": False},
                    "Not sent: the orchestrator may only send the app's fixed requests; anything else needs your "
                    "approval card. Ask again and approve the card.")
    if cmd["authority"] not in QUEUED_AUTHORITIES:
        return None
    from .agent_tools import TermsUnreadable, load_all_personal_terms  # agent_tools imports this module

    try:
        async with pool.connection() as conn:
            terms = await load_all_personal_terms(conn)
    except TermsUnreadable:
        return ("hard_rule", "personal terms unreadable", {"codes": ["personal_terms_unreadable"]},
                "Not sent: a private-details list could not be read. An owner should open Settings \u2192 Private details "
                "and save it again.")
    if codes := policy.hard_rule_violations(policy.hard_rule_text(text), terms):
        return ("hard_rule", f"hard rules: {', '.join(codes)}", {"codes": codes},
                f"Not sent: it contained {_codes_as_words(codes)}.")
    return None


async def handle_send(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector, job: dict) -> None:
    payload = job["payload"]
    async with pool.connection() as conn:
        cmd = await _command(conn, payload["command_id"])
    if not cmd or cmd["state"] not in ("prepared", "uncertain"):
        async with pool.connection() as conn:
            await _finish(conn, job["id"])
        return
    # Only act on what the owner actually authorised: recompute the signature from the stored command.
    text = payload.get("text", "")
    try:
        if hashlib.sha256(text.encode()).digest() != bytes(cmd["content_digest"]):
            raise dispatch_sig.SignatureError("text does not match the authorised command")
        dispatch_sig.verify(payload.get("sig"), command_id=cmd["id"], integration_id=cmd["integration_id"],
                            profile_key=cmd["profile_key"], mode=cmd["mode"],
                            session_id=cmd["session_id"] if cmd["mode"] == "session" else None,
                            session_key=cmd["session_key"], text=text,
                            authorised_by=cmd["device_id"], authority=cmd["authority"], effect=cmd["effect"])
    except dispatch_sig.SignatureError as exc:
        log.error("refused unsigned or altered dispatch for command %s: %s", cmd["id"], exc)
        async with pool.connection() as conn, conn.transaction():
            await _fail_send(conn, cmd, job["id"], reconciliation=f"refused: {exc}", dead_error="signature")
            await conn.execute(
                """insert into audit_log (actor_user_id, action, integration_id, profile_key, target, outcome, detail)
                   values (%s, 'dispatch.refused', %s, %s, %s, 'signature', %s)""",
                (cmd["actor_user_id"], cmd["integration_id"], cmd["profile_key"], str(cmd["id"]),
                 json.dumps({"reason": str(exc)})))
            await notify(conn, cmd["actor_user_id"], "security", "Blocked an unauthorised send",
                         f"A send to {cmd['profile_key']} was not signed by your approval and was refused. "
                         "Something may be writing to the command-center database.", {}, f"cmd:{cmd['id']}:refused")
        return
    if refusal := await _policy_refusal(pool, registry, cmd, text):
        outcome, reason, detail, body = refusal
        log.warning("did not send command %s: %s", cmd["id"], reason)
        async with pool.connection() as conn, conn.transaction():
            await _fail_send(conn, cmd, job["id"], reconciliation=f"not sent: {reason}", dead_error=outcome)
            await conn.execute(
                """insert into audit_log (actor_user_id, action, integration_id, profile_key, target, outcome, detail)
                   values (%s, %s, %s, %s, %s, %s, %s)""",
                (cmd["actor_user_id"], "dispatch.blocked" if outcome == "hard_rule" else "dispatch.refused",
                 cmd["integration_id"], cmd["profile_key"], str(cmd["id"]), outcome, json.dumps(detail)))
            await notify(conn, cmd["actor_user_id"], "failure", "Message was not sent",
                         f"{body} ({registry.display_name(cmd['integration_id'], cmd['profile_key'])} · "
                         f"{cmd['session_title'] or 'instruction'})", _link(cmd),
                         f"cmd:{cmd['id']}:failed")
        return
    if cmd["authority"] in QUEUED_AUTHORITIES:
        async with pool.connection() as conn:
            if await _agent_busy(conn, cmd):
                await _wait_busy(conn, job["id"])
                return
    if cmd["mode"] == "openclaw_cli":
        # Claim it (state 'sent') *before* the turn starts: if this job's lease is reclaimed later, the state check
        # above finishes it instead of starting a second Nova turn. The claim is not delivery: delivered_at waits
        # for evidence the agent took it (dispatch_openclaw). Runs in the background (up to 10 min).
        async with pool.connection() as conn:
            claimed = await (await conn.execute(
                "update message_commands set state = 'sent', updated_at = now() "
                "where id = %s and state = 'prepared' "
                "returning id", (cmd["id"],))).fetchone()
            if claimed:
                await _track(conn, cmd, "sent")
        if claimed:
            task = asyncio.create_task(dispatch_openclaw(pool, job, cmd, payload["text"]))
            _BACKGROUND.add(task)
            task.add_done_callback(_BACKGROUND.discard)
        return
    target = registry.target(cmd["integration_id"], cmd["profile_key"])
    try:
        admitted = await hermes.create_run(target, session_id=cmd["native_session_id"], text=payload["text"],
                                           idempotency_key=cmd["idempotency_key"])
    except Busy:
        async with pool.connection() as conn, conn.transaction():  # 429 means not admitted: safe to try later
            if job["attempts"] >= MAX_SEND_ATTEMPTS:  # bounded like every other retry (task 14 fix round 1)
                await _fail_send(conn, cmd, job["id"], reconciliation=f"busy: gave up after {MAX_SEND_ATTEMPTS} "
                                 "tries, not admitted", dead_error="busy")
                await notify(conn, cmd["actor_user_id"], "failure", "Message was not sent",
                             f"{cmd['session_title'] or 'instruction'}: the agent stayed busy after "
                             f"{MAX_SEND_ATTEMPTS} tries. Nothing was sent.", _link(cmd), f"cmd:{cmd['id']}:failed")
            else:  # back off (fix round 2): a busy agent is not hammered every 10 s
                await _retry(conn, job["id"], min(10 * 2 ** job["attempts"], 120), "busy")
        return
    except Unreachable as exc:
        # The request may or may not have reached Hermes. Retrying with the same key is a native replay.
        async with pool.connection() as conn, conn.transaction():
            await conn.execute("update message_commands set state = 'uncertain', reconciliation = %s, updated_at = now() "
                               "where id = %s", (f"transport: {exc}", cmd["id"]))
            if job["attempts"] >= MAX_SEND_ATTEMPTS:  # given up: nothing will send it again
                await _fail_send(conn, cmd, job["id"], reconciliation=f"transport: {exc}; gave up after "
                                 f"{MAX_SEND_ATTEMPTS} tries, delivery uncertain", dead_error=str(exc))
                await notify(conn, cmd["actor_user_id"], "send_uncertain", "Message delivery is uncertain",
                             f"{cmd['session_title'] or cmd['native_session_id']}: the agent did not confirm after "
                             f"{MAX_SEND_ATTEMPTS} tries. Check the conversation before sending again.",
                             _link(cmd), f"cmd:{cmd['id']}:failed")
            else:
                await _retry(conn, job["id"], min(5 * 2 ** job["attempts"], 120), str(exc))
        return
    except (AuthFailed, ContractMismatch, UnsupportedCapability, NotFound, ConnectorError) as exc:
        async with pool.connection() as conn, conn.transaction():
            await _fail_send(conn, cmd, job["id"], reconciliation=exc.error_class, dead_error=exc.error_class)
            await notify(conn, cmd["actor_user_id"], "failure", "Message was not sent",
                         f"{cmd['session_title'] or cmd['native_session_id']}: {exc.error_class}", _link(cmd),
                         f"cmd:{cmd['id']}:failed")
        return

    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            """update message_commands set state = 'sent', native_run_id = %s, native_status = %s,
                   reconciliation = case when %s then 'native replay confirmed admission' else reconciliation end,
                   delivered_at = coalesce(delivered_at, now()), updated_at = now() where id = %s""",
            (admitted["run_id"], admitted.get("status"), admitted["replayed"], cmd["id"]))
        await conn.execute("update run_attempts set native_run_id = %s, native_state = %s, updated_at = now() where id = %s",
                           (admitted["run_id"], admitted.get("status"), cmd["attempt_id"]))
        if cmd["task_id"]:
            await conn.execute("update tasks set execution_state = 'running', native_run_id = %s, updated_at = now() "
                               "where id = %s", (admitted["run_id"], cmd["task_id"]))
        await _track(conn, cmd, "sent")
        await enqueue(conn, job["queue"], "poll_run", {"command_id": str(cmd["id"]), "polls": 0}, POLL_FAST)
        await _finish(conn, job["id"])


def _excerpt(status: dict) -> str:
    out = status.get("output")
    if isinstance(out, list):
        out = " ".join(str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in out)
    return (str(out) if out else "")[:1500]


async def handle_poll(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector, job: dict) -> None:
    payload = job["payload"]
    async with pool.connection() as conn:
        cmd = await _command(conn, payload["command_id"])
    if not cmd or not cmd["native_run_id"]:
        async with pool.connection() as conn:
            await _finish(conn, job["id"])
        return
    target = registry.target(cmd["integration_id"], cmd["profile_key"])
    try:
        status = await hermes.get_run(target, cmd["native_run_id"])
    except ConnectorError as exc:
        status = {"status": None, "_error": exc.error_class}

    native = status.get("status")
    polls = payload.get("polls", 0) + 1
    # Link the conversation as soon as the run names it, so a status check can go into it while the run is open.
    if not cmd["session_id"] and status.get("session_id"):
        cmd = await _link_new_session(pool, cmd, status["session_id"])
    title = cmd["session_title"] or cmd["native_session_id"]
    link = {"session_id": str(cmd["session_id"]) if cmd["session_id"] else None,
            "task_id": str(cmd["task_id"]) if cmd["task_id"] else None}
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("update message_commands set native_status = %s, updated_at = now() where id = %s",
                           (native or status.get("_error"), cmd["id"]))
        if native in TERMINAL:
            ok = native == "completed"
            await conn.execute("update message_commands set state = %s, updated_at = now() where id = %s",
                               ("acknowledged" if ok else "failed", cmd["id"]))
            await conn.execute("update run_attempts set native_state = %s, updated_at = now() where id = %s",
                               (native, cmd["attempt_id"]))
            if cmd["task_id"]:
                # A terminal event is a *reported* completion. Only the owner's Accept makes it verified (FR-024/025).
                await conn.execute(
                    """update tasks set execution_state = %s, result_excerpt = %s, updated_at = now(),
                           verification_status = case when %s and coalesce(done_by, '') <> 'owner' then 'review_required'
                           else verification_status end
                       where id = %s""",
                    ("completed_reported" if ok else ("cancelled" if native == "cancelled" else "failed"),
                     _excerpt(status), ok, cmd["task_id"]))
                if ok:
                    await record_plan_reply(conn, cmd["task_id"], _excerpt(status))
            await _track(conn, cmd, "replied" if ok else "failed")
            if ok:
                kind, head, link = _reply_notice(
                    cmd, link, default=("review_required", "Task ready for your review") if cmd["task_id"]
                    else ("completion_reported", "Agent replied"))
            else:
                kind, head = "failure", f"Agent run {native}"
            await notify(conn, cmd["actor_user_id"], kind, head, f"{cmd['profile_key']} · {title}", link,
                         f"cmd:{cmd['id']}:{native}")
            await _finish(conn, job["id"])
        elif polls >= POLL_LIMIT:
            await conn.execute("update message_commands set reconciliation = 'stopped polling; run still open' "
                               "where id = %s", (cmd["id"],))
            await _finish(conn, job["id"])
        else:
            await conn.execute(
                "update jobs set status = 'pending', payload = %s, run_after = now() + %s, updated_at = now() where id = %s",
                (json.dumps({**payload, "polls": polls}),
                 timedelta(seconds=POLL_FAST if polls < 20 else POLL_SLOW), job["id"]))
    if native == "completed":
        await _vault_reply(pool, cmd)


async def _vault_reply(pool, cmd: dict) -> None:
    """Release 3.2a: an agent's reply to an instruction the orchestrator started is an agent report in the owner's vault, written
    after the reply's commit (memvault never raises)."""
    if cmd.get("task_id") and cmd.get("task_origin") == "orchestrator":
        from . import memvault  # memvault imports channels -> registry; keep this module's imports light
        await memvault.hook(pool, cmd["actor_user_id"], "agent_report", cmd["task_id"])


async def _link_new_session(pool: AsyncConnectionPool, cmd: dict, native_session_id: str) -> dict:
    """A dispatched task opened a new native session: project it and link command and task to it."""
    async with pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            """insert into sessions (integration_id, profile_key, native_session_id, source, title, synced_at)
               values (%s, %s, %s, 'api_server', %s, now())
               on conflict (integration_id, profile_key, native_session_id) do update set synced_at = now()
               returning id""",
            (cmd["integration_id"], cmd["profile_key"], native_session_id, cmd["session_title"]))).fetchone()
        await conn.execute("update message_commands set session_id = %s where id = %s", (row["id"], cmd["id"]))
        if cmd["task_id"]:
            await conn.execute("update tasks set session_id = %s where id = %s", (row["id"], cmd["task_id"]))
    return {**cmd, "session_id": row["id"], "native_session_id": native_session_id}


async def dispatch_openclaw(pool: AsyncConnectionPool, job: dict, cmd: dict, text: str) -> None:
    """One Nova turn through the OpenClaw CLI. The CLI has no idempotency flag, so this is never retried
    automatically: a failure or timeout is surfaced to the owner instead of risking a second turn."""
    from .openclaw_cli import OpenClawError, run_agent_turn

    async with pool.connection() as conn:
        if cmd["task_id"]:
            await conn.execute("update tasks set execution_state = 'running', updated_at = now() where id = %s",
                               (cmd["task_id"],))
    try:
        result = await run_agent_turn(text, session_key=cmd["session_key"])
        state, native, excerpt, error = "acknowledged", "completed", result["text"], None
    except OpenClawError as exc:
        result, error = exc.raw, str(exc)
        state, native, excerpt = ("uncertain" if exc.timed_out else "failed"), exc.status, ""
    # Delivered only on evidence the agent took the message: its reply, or a run it answered (a runId) even with an
    # error status. An exit before that, a timeout or a bridge failure leaves it undelivered (final review P2).
    admitted = state == "acknowledged" or bool((result or {}).get("runId"))
    in_session = cmd["session_id"] is not None and not cmd["task_id"]  # a message sent from the Sessions screen
    env, agent = instance.openclaw_names()
    title = cmd["session_title"] or (f"{env} conversation" if in_session else f"{env} task")
    link = {"session_id": str(cmd["session_id"]) if cmd["session_id"] else None,
            "task_id": str(cmd["task_id"]) if cmd["task_id"] else None}
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            """update message_commands set state = %s, native_status = %s, native_run_id = %s, raw_result = %s,
                   reconciliation = %s, delivered_at = case when %s then coalesce(delivered_at, now()) end,
                   updated_at = now() where id = %s""",
            (state, native, (result or {}).get("runId"), json.dumps(result or {}), error, admitted, cmd["id"]))
        if cmd["task_id"]:
            await conn.execute(
                """update tasks set execution_state = %s, result_excerpt = %s, native_run_id = %s, updated_at = now(),
                       verification_status = case when %s and coalesce(done_by, '') <> 'owner' then 'review_required'
                           else verification_status end
                   where id = %s""",
                ("completed_reported" if state == "acknowledged" else "failed", excerpt[:1500],
                 (result or {}).get("runId"), state == "acknowledged", cmd["task_id"]))
            if state == "acknowledged":
                await record_plan_reply(conn, cmd["task_id"], excerpt[:1500])
        if state != "uncertain":  # an unknown outcome stays 'sent' until someone looks
            await _track(conn, cmd, "replied" if state == "acknowledged" else "failed")
        what = "message" if in_session else "task"
        if state == "acknowledged" and in_session:
            await notify(conn, cmd["actor_user_id"], "completion_reported", f"{agent} replied",
                         f"{env} · {agent} · {title}", link, f"cmd:{cmd['id']}:completed")
        elif state == "acknowledged":
            kind, head, link = _reply_notice(cmd, link, default=("review_required", "Task ready for your review"))
            await notify(conn, cmd["actor_user_id"], kind, head if kind != "agent_reply" else f"{agent} replied",
                         f"{env} · {agent} · {title}", link, f"cmd:{cmd['id']}:completed")
        else:
            await notify(conn, cmd["actor_user_id"], "send_uncertain" if state == "uncertain" else "failure",
                         f"{env} {what} did not finish" if state == "failed" else f"{env} {what} outcome unknown",
                         f"{agent} · {title}: {error}. It was not retried automatically.", link,
                         f"cmd:{cmd['id']}:{state}")
        await _finish(conn, job["id"])
    if state == "acknowledged":
        await _vault_reply(pool, cmd)


# --- email sends (release 3 Task 4) --------------------------------------------------------------------------------

EMAIL_LEASE = timedelta(minutes=15)  # longer than mail.SEND_TIMEOUT_S: a send in progress is never claimed twice
EMAIL_SEND_WINDOW = timedelta(hours=1)  # a Send tap older than this is never acted on (ask again)


async def _email_send(conn, send_id) -> dict | None:
    return await (await conn.execute(
        """select s.*, p.status as card_status, p.decided_at, p.expires_at, p.decided_device_id, p.payload,
                  p.thread_id, p.kind as card_kind, p.user_id as card_user_id
           from mail_sends s join proposals p on p.id = s.proposal_id where s.id = %s""", (send_id,))).fetchone()


def _email_link(s: dict) -> dict:
    return {"card_id": str(s["proposal_id"]), "send_id": str(s["id"]),
            "thread_id": str(s["thread_id"]) if s["thread_id"] else None}


async def _email_end(conn, s: dict, job_id: int, state: str, error: str, *, audit_action: str, outcome: str,
                     detail: dict, kind: str, title: str, body: str) -> None:
    """A send that is over without being sent (or with an uncertain outcome): the row's state, one audit row, one
    notice, and the job dead (never retried)."""
    await conn.execute("update mail_sends set state = %s, error = %s, updated_at = now() where id = %s",
                       (state, error[:300], s["id"]))
    await conn.execute(
        """insert into audit_log (actor_user_id, action, target, outcome, detail) values (%s, %s, %s, %s, %s)""",
        (s["user_id"], audit_action, str(s["id"]), outcome,
         json.dumps({"proposal_id": str(s["proposal_id"]), "account_id": str(s["account_id"]), **detail})))
    await notify(conn, s["user_id"], kind, title, body, _email_link(s), f"mail_send:{s['id']}:{state}")
    await _dead(conn, job_id, outcome)


async def _email_refusal(pool: AsyncConnectionPool, s: dict, job: dict, fields_out: dict) -> tuple | None:
    """Why a queued email must not go out: (state, error, audit action, outcome, detail, notice kind, title, body)."""
    from . import mail
    from .agent_tools import TermsUnreadable, load_all_personal_terms  # agent_tools imports this module

    if not mail.email_on():  # the switch as it is now, before anything else
        return ("refused", "email is turned off", "dispatch.refused", "email_off", {}, "failure",
                "Email was not sent", "Not sent: email is turned off in this installation. Nothing was sent.")
    payload = s["payload"] or {}
    digest = mail.send_digest(payload)
    try:
        if digest != bytes(s["content_digest"]):
            raise dispatch_sig.SignatureError("the card no longer matches what was approved")
        dispatch_sig.verify_email((job["payload"] or {}).get("sig"), send_id=s["id"], proposal_id=s["proposal_id"],
                                  account_id=s["account_id"], user_id=s["user_id"], authorised_by=s["device_id"],
                                  digest=digest.hex())
    except dispatch_sig.SignatureError as exc:
        log.error("refused unsigned or altered email send %s: %s", s["id"], exc)
        return ("refused", f"refused: {exc}", "dispatch.refused", "signature", {"reason": str(exc)}, "security",
                "Blocked an unauthorised email",
                "An email send was not signed by your Send tap, or its text changed after it, and was refused. "
                "Nothing was sent. Something may be writing to the command-center database.")
    # the signature proves who tapped; the card itself must still say approved, before it expired, by that device
    if s["card_kind"] != "email_send" or s["card_status"] != "approved" or s["decided_at"] is None \
            or s["decided_at"] >= s["expires_at"] or s["decided_device_id"] != s["device_id"] \
            or s["card_user_id"] != s["user_id"]:
        return ("refused", "the card was not approved in time", "dispatch.refused", "card_state",
                {"card_status": s["card_status"]}, "failure", "Email was not sent",
                f"Not sent: its card was not approved before it expired. Nothing was sent; ask {instance.orchestrator()} again.")
    if datetime.now(UTC) > s["decided_at"] + EMAIL_SEND_WINDOW:
        return ("refused", "approved too long ago", "dispatch.refused", "stale", {}, "failure", "Email was not sent",
                "Not sent: it was approved too long ago (over an hour) and never went out. Nothing was sent; "
                "ask again for a new card.")
    try:
        fields = mail.check_send(payload)
    except (ValueError, TypeError):
        return ("refused", "malformed card", "dispatch.refused", "malformed", {}, "failure", "Email was not sent",
                f"Not sent: the card's email is malformed. Nothing was sent; ask {instance.orchestrator()} again.")
    if str(s["account_id"]) != fields["account_id"]:
        return ("refused", "account mismatch", "dispatch.refused", "malformed", {}, "failure", "Email was not sent",
                "Not sent: the card's account does not match. Nothing was sent.")
    try:
        async with pool.connection() as conn:
            terms = await load_all_personal_terms(conn)
    except TermsUnreadable:
        return ("refused", "personal terms unreadable", "mail.blocked", "hard_rule",
                {"codes": ["personal_terms_unreadable"]}, "failure", "Email was not sent",
                "Not sent: a private-details list could not be read. An owner should open Settings → Private "
                "details and save it again. Nothing was sent.")
    text = f"{fields['subject']}\n{fields['body']}\n{' '.join([*fields['to'], *fields['cc'], *fields['bcc']])}"
    if codes := policy.hard_rule_violations(policy.hard_rule_text(text), terms):
        return ("refused", f"hard rules: {', '.join(codes)}", "mail.blocked", "hard_rule", {"codes": codes},
                "failure", "Email was not sent", f"Not sent: it contained {_codes_as_words(codes)}. Nothing was sent.")
    async with pool.connection() as conn:  # hard rule 1, second line
        forward = await mail.copies_received(conn, s["user_id"], f"{fields['subject']}\n{fields['body']}")
    if forward:
        return ("refused", "hard rules: forward (copies a received message)", "mail.blocked", "hard_rule",
                {"codes": ["forward"]}, "failure", "Email was not sent",
                "Not sent: it copies a received email, and emails are never forwarded. Nothing was sent.")
    fields_out.update(fields)
    return None


async def handle_send_email(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector, job: dict) -> None:
    """One approved Send card -> one SMTP send, at most once. Signature, digest, card state and the hard rules are
    checked first; a send that may have gone out (timeout after DATA, a crash, a reclaimed lease) is 'uncertain' and
    never retried."""
    from . import mail

    async with pool.connection() as conn:
        # first: the long lease, so no other worker reclaims the job during the checks or the send
        await conn.execute("update jobs set lease_until = now() + %s where id = %s", (EMAIL_LEASE, job["id"]))
        s = await _email_send(conn, (job["payload"] or {}).get("send_id"))
    if not s or s["state"] != "queued":
        async with pool.connection() as conn, conn.transaction():
            if s and s["state"] == "sending":  # a worker died mid-send (its lease ran out): it may have gone out
                await _email_end(conn, s, job["id"], "uncertain", "the send was interrupted",
                                 audit_action="mail.uncertain", outcome="interrupted", detail={},
                                 kind="send_uncertain", title="Email delivery is uncertain",
                                 body=f"From {s['payload'].get('account_address', 'your account')}: the send was "
                                      "interrupted. Check the Sent folder before sending it again.")
            else:
                await _finish(conn, job["id"])
        return
    fields: dict = {}
    if refusal := await _email_refusal(pool, s, job, fields):
        state, error, action, outcome, detail, kind, title, body = refusal
        log.warning("did not send email %s: %s", s["id"], error)
        async with pool.connection() as conn, conn.transaction():
            await _email_end(conn, s, job["id"], state, error, audit_action=action, outcome=outcome, detail=detail,
                             kind=kind, title=title, body=body)
        return
    async with pool.connection() as conn:
        account = await mail.get_account(conn, s["user_id"], s["account_id"], secret=True)
    try:
        if not account:
            raise mail.MailError("the email account was removed")
        c = mail.account_conn(account)
    except mail.MailError as exc:
        async with pool.connection() as conn, conn.transaction():
            await _email_end(conn, s, job["id"], "failed", str(exc), audit_action="mail.failed", outcome="account",
                             detail={}, kind="failure", title="Email was not sent",
                             body=f"Not sent: {exc}. Nothing was sent.")
        return
    message_id = mail.new_message_id(c.address)
    async with pool.connection() as conn, conn.transaction():
        claimed = await (await conn.execute(
            """update mail_sends set state = 'sending', message_id = %s, updated_at = now()
               where id = %s and state = 'queued' returning id""", (message_id, s["id"]))).fetchone()
        # the whole SMTP conversation fits inside this lease, so no other worker claims the job meanwhile
        await conn.execute("update jobs set lease_until = now() + %s where id = %s", (EMAIL_LEASE, job["id"]))
    if not claimed:
        async with pool.connection() as conn:
            await _finish(conn, job["id"])
        return
    who = s["payload"].get("account_address") or c.address
    try:
        await mail.send(c, fields["to"], fields["cc"], fields["bcc"], fields["subject"], fields["body"],
                        fields["in_reply_to"], fields["references"], message_id=message_id)
    except mail.SendFailed as exc:
        error = mail.safe_error(exc, c.password)
        async with pool.connection() as conn, conn.transaction():
            await _email_end(conn, s, job["id"], "failed", error, audit_action="mail.failed", outcome="smtp",
                             detail={"error": error}, kind="failure", title="Email was not sent",
                             body=f"From {who}: {error}. Nothing was sent.")
        return
    except Exception as exc:  # noqa: BLE001 - SendUncertain, a timeout, anything mid-send: it may have gone out
        error = mail.safe_error(exc, c.password)
        async with pool.connection() as conn, conn.transaction():
            await _email_end(conn, s, job["id"], "uncertain", error, audit_action="mail.uncertain",
                             outcome="uncertain", detail={"error": error}, kind="send_uncertain",
                             title="Email delivery is uncertain",
                             body=f"From {who}: {error}. It may have been sent; check the Sent folder before "
                                  "sending it again. It was not retried.")
        return
    now = datetime.now(UTC)
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("update mail_sends set state = 'sent', sent_at = %s, error = null, updated_at = now() "
                           "where id = %s", (now, s["id"]))
        await conn.execute(
            """insert into audit_log (actor_user_id, device_id, action, target, outcome, detail)
               values (%s, %s, 'mail.sent', %s, 'ok', %s)""",
            (s["user_id"], s["device_id"], str(s["id"]),
             json.dumps({"proposal_id": str(s["proposal_id"]), "account_id": str(s["account_id"]),
                         "message_id": message_id, "recipients": len(fields["to"]) + len(fields["cc"])
                         + len(fields["bcc"]), "reply": bool(fields["in_reply_to"])})))  # never the body
        await mail.record_sent(conn, account, message_id=message_id, to=fields["to"], cc=fields["cc"],
                               bcc=fields["bcc"], subject=fields["subject"], body=fields["body"],
                               in_reply_to=fields["in_reply_to"], references=fields["references"], at=now)
        await _finish(conn, job["id"])


async def _give_up_email(conn, job: dict, error: str) -> None:
    """A send_email job that crashed: never run again. If it got as far as 'sending' the email may be out."""
    async with conn.transaction():
        s = await _email_send(conn, (job["payload"] or {}).get("send_id"))
        if s and s["state"] in ("queued", "sending"):
            await _email_end(conn, s, job["id"], "uncertain" if s["state"] == "sending" else "failed",
                             f"internal error ({error})", audit_action="mail.uncertain" if s["state"] == "sending"
                             else "mail.failed", outcome="crashed", detail={"error": error},
                             kind="send_uncertain" if s["state"] == "sending" else "failure",
                             title="Email delivery is uncertain" if s["state"] == "sending"
                             else "Email was not sent",
                             body="The app hit an internal error while sending. Check the Sent folder before "
                                  "sending it again. It was not retried." if s["state"] == "sending"
                             else "The app hit an internal error before sending. Nothing was sent.")
        else:
            await _dead(conn, job["id"], error)


HANDLERS = {"send_message": handle_send, "poll_run": handle_poll, "send_email": handle_send_email}


async def run_once(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector) -> bool:
    job = await claim(pool)
    if not job:
        return False
    await run_job(pool, registry, hermes, job)
    return True


async def run_job(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector, job: dict) -> None:
    """Run one claimed job; a crash never stops the loop."""
    handler = HANDLERS.get(job["kind"])
    try:
        if handler is None:
            raise RuntimeError(f"unknown job kind {job['kind']}")
        await handler(pool, registry, hermes, job)
    except Exception as exc:  # never let one bad job stop the loop; it is retried after its lease expires
        log.exception("job %s (%s) crashed", job["id"], job["kind"])
        if job["kind"] == "send_email":  # an email is never retried: it may already be out
            async with pool.connection() as conn:
                await _give_up_email(conn, job, type(exc).__name__)
            return
        async with pool.connection() as conn, conn.transaction():
            if job["attempts"] < MAX_SEND_ATTEMPTS:
                await _retry(conn, job["id"], 30, type(exc).__name__)
            elif job["kind"] == "send_message":
                await _give_up_send(conn, job, type(exc).__name__)
            else:
                await _dead(conn, job["id"], type(exc).__name__)


async def _give_up_send(conn, job: dict, error: str) -> None:
    """A send_message job that kept crashing: dead, and its command and task failed, with one notice."""
    cmd = await _command(conn, (job["payload"] or {}).get("command_id"))
    if not cmd or cmd["state"] not in ("prepared", "uncertain"):
        await _dead(conn, job["id"], error)
        return
    await _fail_send(conn, cmd, job["id"], reconciliation=f"gave up after {job['attempts']} tries: {error}",
                     dead_error=error)
    await notify(conn, cmd["actor_user_id"], "failure", "Message was not sent",
                 f"{cmd['session_title'] or 'instruction'}: it could not be sent ({error}). Nothing was retried.",
                 _link(cmd), f"cmd:{cmd['id']}:failed")


async def tracker_sweep(pool: AsyncConnectionPool, registry: Registry, now: datetime | None = None) -> dict:
    """Orchestrator instructions (never their status checks, never morning plan tasks: the 18:00 run asks about
    those) delivered ('sent') with no reply for 2 h: the first
    time, send the agent the fixed task_status request into the instruction's own conversation (itself created with
    nudge_count = 1, so it is never checked on); after that, or when that is not possible (an approved card, no
    linked conversation yet, agent unreachable), mark the instruction stuck and tell the owner."""
    from .agent_tools import send_internal_instruction, send_state  # agent_tools imports this module: lazy import

    now = now or datetime.now(UTC)
    cutoff = now - TRACKER_NO_REPLY
    nudged = stuck = 0
    async with pool.connection() as conn:
        due = await (await conn.execute(
            """select id from tasks where origin = 'orchestrator' and tracker_state = 'sent' and nudge_of is null
                   and items is null and updated_at < %s order by updated_at""", (cutoff,))).fetchall()
    for d in due:
        async with pool.connection() as conn, conn.transaction():
            # Re-check under a row lock so two sweeps never nudge (or notify) the same instruction twice.
            t = await (await conn.execute(
                """select t.*, c.device_id, c.session_key, c.state as command_state,
                          c.updated_at as command_updated_at, c.reconciliation as command_reconciliation from tasks t
                       join message_commands c on c.id = t.message_command_id
                   where t.id = %s and t.origin = 'orchestrator' and t.tracker_state = 'sent' and t.nudge_of is null
                     and t.items is null and t.updated_at < %s
                   for update of t skip locked""", (d["id"], cutoff))).fetchone()
            if not t:
                continue
            if t["integration_id"] not in registry.integration_ids():
                continue  # the agent left the registry; nothing to send to
            title = t["title"] or "instruction"
            openclaw = registry.integration(t["integration_id"])["runtime_kind"] == "openclaw"
            # The original's own conversation: Hermes links it from the run (tasks.session_id); OpenClaw tasks run
            # under their fixed key agent:main:uacc-<task id>.
            session_key = f"agent:main:uacc-{t['id']}" if openclaw and t["session_key"] == f"agent:main:uacc-{t['id']}" \
                else None
            linked = bool(session_key) if openclaw else t["session_id"] is not None
            card = t["proposal_id"] is not None  # an approved card is never checked on automatically
            # Fix round 1: while the original run is still open, its conversation is busy; no status check.
            running = run_open(t["command_state"], t["command_updated_at"], t["command_reconciliation"], now)
            reachable = False
            if t["nudge_count"] == 0 and not card and linked and not running:  # the same gates request_from_agent applies
                # send_state's gate (enabled, reachable, contract), the one source of Can send; a status check is
                # free (not counted toward the cap) and waits in the queue while the agent is busy.
                reachable = (await send_state(conn, registry, t["integration_id"], t["profile_key"]))["gate_open"]
            if reachable:
                # The title is stored, never sent; the sent text is the fixed template only.
                await send_internal_instruction(
                    conn, registry, user_id=t["owner_user_id"], device_id=t["device_id"], thread_id=t["thread_id"],
                    integration_id=t["integration_id"], profile_key=t["profile_key"],
                    title=f"Status check: {title}"[:120], message=policy.render_request("task_status"),
                    nudge_count=1, nudge_of=t["id"], session_id=None if openclaw else t["session_id"],
                    session_key=session_key)
                await conn.execute("update tasks set nudge_count = 1, updated_at = %s where id = %s", (now, t["id"]))
                nudged += 1
            else:
                reason = "no reply after a status check" if t["nudge_count"] \
                    else "no reply; an approved card is not checked on automatically" if card \
                    else "no reply; no conversation to send a status check into yet" if not linked \
                    else "run still open" if running \
                    else "agent can't be reached"
                await conn.execute("update tasks set tracker_state = 'stuck', stuck_reason = %s, updated_at = %s "
                                   "where id = %s", (reason, now, t["id"]))
                body = f"{title}: no reply after a status check." if t["nudge_count"] \
                    else f"{title}: no reply. A status check is not sent automatically for an approved card." if card \
                    else f"{title}: no reply, and there is no conversation to send a status check into yet." \
                    if not linked \
                    else f"{title}: no reply, and its run is still open, so no status check was sent." if running \
                    else f"{title}: no reply, and the agent can't be reached for a status check."
                await post_agent_event(conn, t["id"], "stuck", body)
                await notify(conn, t["owner_user_id"], "failure",
                             f"{registry.display_name(t['integration_id'], t['profile_key'])} is stuck", body,
                             {"task_id": str(t["id"]), "thread_id": str(t["thread_id"]) if t["thread_id"] else None},
                             f"tracker-stuck:{t['id']}")
                stuck += 1
    return {"nudged": nudged, "stuck": stuck}


async def loop(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector) -> None:
    loop_clock = asyncio.get_running_loop().time
    next_sweep = loop_clock()
    while True:
        if loop_clock() >= next_sweep:
            next_sweep = loop_clock() + TRACKER_SWEEP_S
            try:
                await tracker_sweep(pool, registry)
            except Exception:  # a failed sweep must never stop job processing; it runs again next interval
                log.exception("tracker sweep crashed")
        if not await run_once(pool, registry, hermes):
            await asyncio.sleep(1)
