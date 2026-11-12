"""/api/v2/proposals: orchestrator cards -> owner approval (one tap) -> task for a main agent.

Rules: new session per task, one-time nonce, 24 h expiry. Approval is a tap in the signed-in session (the passkey
sign-in is the per-session check, owner decision 2026-11-08); a passkey added in the last 24 h cannot approve
(devices.approve_after). At most 30 card approvals per person a day. One card or orchestrator instruction is in
flight per agent: further ones wait in the worker queue, they are not refused. Nothing is dispatched without approval.

Release 3: cards have a kind. `agent_message` (every card before release 3) is approved as before. Other kinds are
approved by the function registered for them in APPROVERS (register_approver: email_send in Task 4, playbook and
morning_plan in Task 5); a kind without one is refused with 409, and `reminder` is never approvable (Done/Snooze).
`playbook` (uacc.playbooks.approve) makes the card's version the agent's active playbook; `morning_plan`
(uacc.daily_runs.approve_plan, body may carry per-agent edits in "agents") sends one combined message per agent.
`email_send` (Task 4) is approved by _approve_email_send: a tainted card needs {"confirm": true} (409
{"detail": {"confirm_required": true, "message"}} otherwise); the approval queues one signed send_email job.
Snooze hides a card from Decisions until then; it does not move its 24 h expiry, so a card snoozed past expiry comes
back expired ("Expired: ask again") and can never be approved.
"""
import hashlib
import logging
from datetime import UTC, datetime
from typing import Annotated, Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool

from .. import audit, dispatch_sig, policy, reminders, vault
from ..auth import Principal
from ..worker import enqueue
from .deps import current_principal, owner
from .. import instance

log = logging.getLogger("uacc.proposals")
router = APIRouter(prefix="/api/v2/proposals")

DAILY_CARD_CAP = 30  # card approvals per person per day
# An approved card is outside work the owner tapped: it gets the plain footer, not the internal "drafts only" one.
CARD_FOOTER = policy.CARD_FOOTER


class NonceIn(BaseModel):
    nonce: str = Field(min_length=16, max_length=100)


class PlanEditIn(BaseModel):
    """Task 5: the owner's edit of one agent's items on a morning plan card (an empty list sends that agent nothing)."""
    agent_key: str = Field(min_length=3, max_length=200)
    items: list[Annotated[str, Field(max_length=500)]] = Field(max_length=10)


class ApproveIn(NonceIn):
    confirm: StrictBool = False  # a real JSON boolean (no "yes"/1 coercion); the second tap some kinds need (Task 4: a tainted Send card); agent_message ignores it
    agents: list[PlanEditIn] | None = Field(default=None, max_length=20)  # morning_plan only: per-agent edits


class BatchApproveIn(BaseModel):
    nonces: dict[UUID, Annotated[str, Field(min_length=16, max_length=100)]] = Field(max_length=50)


class SnoozeIn(BaseModel):
    until: str = Field(min_length=1, max_length=40)  # 1h | evening | tomorrow | monday | ISO time (local if naive)


def nonce_hash(nonce: str) -> bytes:
    return hashlib.sha256(nonce.encode()).digest()


ASK_AGAIN = "Expired: ask again"


def ask_again(p: dict) -> bool:
    """Snoozed past its expiry: it comes back expired and the orchestrator must make a fresh card."""
    return p["status"] == "expired" and p.get("snoozed_until") is not None and p["snoozed_until"] >= p["expires_at"]


def _out(p: dict) -> dict:
    now = reminders.now()
    snoozed_until = p.get("snoozed_until")
    again = ask_again(p)
    return {"id": str(p["id"]), "kind": p.get("kind", "agent_message"), "payload": p.get("payload") or {},
            "turn_id": str(p["turn_id"]) if p["turn_id"] else None, "integration_id": p["integration_id"],
            "profile_key": p["profile_key"], "title": p["title"], "instructions": p["instructions"],
            "rationale": p["rationale"], "evidence_ids": p["evidence_ids"], "status": p["status"],
            # Evidence written by agents or third parties (sessions, messages, task results) can carry injected
            # instructions; the UI flags such suggestions for a closer read.
            "from_agent_content": any(str(e).startswith(("S:", "M:", "T:")) for e in (p["evidence_ids"] or [])),
            "refusal_reason": p["refusal_reason"], "expires_at": p["expires_at"], "decided_at": p["decided_at"],
            "task_id": str(p["task_id"]) if p["task_id"] else None, "created_at": p["created_at"],
            "snoozed_until": snoozed_until, "snoozed": bool(snoozed_until and snoozed_until > now),
            "ask_again": again, "label": ASK_AGAIN if again else None,
            # Shown back only to the owner, only while open; approving still needs the signed-in session.
            "nonce": vault.decrypt(p["nonce_ciphertext"]) if p["status"] == "proposed" else None}


@router.get("")
async def list_proposals(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        await conn.execute("update proposals set status = 'expired' where status = 'proposed' and expires_at <= now()")
        rows = await (await conn.execute(
            "select * from proposals where user_id = %s order by created_at desc limit 50",
            (principal.user_id,))).fetchall()
    return {"data": [_out(r) for r in rows]}


@router.get("/{proposal_id}")
async def get_proposal(proposal_id: UUID, request: Request, principal: Principal = Depends(current_principal)):
    """One of this person's cards with its conversation (thread_id), so a deep link (#orchestrator?card=<id>) opens
    even when no notice names it. Someone else's card or an unknown id is a 404."""
    async with request.app.state.pool.connection() as conn:
        await conn.execute("""update proposals set status = 'expired'
                              where id = %s and user_id = %s and status = 'proposed' and expires_at <= now()""",
                           (proposal_id, principal.user_id))
        p = await (await conn.execute("select * from proposals where id = %s and user_id = %s",
                                      (proposal_id, principal.user_id))).fetchone()
    if not p:
        raise HTTPException(404, "card not found")
    return {**_out(p), "thread_id": str(p["thread_id"]) if p["thread_id"] else None}


async def _open_proposal(conn, principal: Principal, proposal_id: UUID, nonce: str) -> dict:
    p = await (await conn.execute(
        """select * from proposals where id = %s and user_id = %s and nonce_hash = %s
           and status = 'proposed' and expires_at > now() for update""",
        (proposal_id, principal.user_id, nonce_hash(nonce)))).fetchone()
    if not p:
        raise HTTPException(409, "this suggestion is no longer open (expired, decided, or wrong code)")
    return p


async def _check_device(conn, principal: Principal) -> None:
    """A passkey added in the last 24 h cannot approve: a stolen session on a freshly enrolled device must not
    reach outside the company before the owner has had a day to notice the new passkey."""
    dev = await (await conn.execute("select approve_after from devices where id = %s", (principal.device_id,))).fetchone()
    if dev and dev["approve_after"] and dev["approve_after"] > datetime.now(UTC):
        raise HTTPException(403, "this passkey was added recently and can approve cards after "
                                 f"{dev['approve_after']:%Y-%m-%d %H:%M} UTC; use an older device")


async def check_daily_cap(conn, p: dict) -> None:
    """At most DAILY_CARD_CAP card approvals per person a day, of every kind; serialised per person."""
    await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"cards:{p['user_id']}",))
    today = (await (await conn.execute(
        "select count(*) as n from proposals where user_id = %s and status = 'approved' and decided_at > now() - interval '1 day'",
        (p["user_id"],))).fetchone())["n"]
    if today >= DAILY_CARD_CAP:
        raise HTTPException(429, f"daily limit of {DAILY_CARD_CAP} card approvals reached")


async def _check_caps(conn, p: dict) -> dict:
    # Serialize approvals per agent (shared with message_agent's daily cap); the per-person cap and lock were taken
    # by _approve_one before the kind's approver ran.
    await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (p["integration_id"],))
    integ = await (await conn.execute("select * from integrations where id = %s", (p["integration_id"],))).fetchone()
    if not integ or integ["main_profile"] != p["profile_key"]:
        raise HTTPException(409, "target is not a company's main agent")
    # agent_tools.send_state, the one source of Can send (message_agent's rule: enabled, online always, and a full
    # (not status-only) agent also needs a matching contract). No busy check: card commands carry authority 'card'
    # and wait in the worker queue while the agent works; the cap was counted when the card was made.
    from .. import agent_tools  # agent_tools imports the worker and (lazily) this module; keep this import lazy

    state = await agent_tools.send_state(conn, None, p["integration_id"], p["profile_key"], integ=integ)
    if state["code"] == "not_enabled":
        raise HTTPException(409, f"dispatch to {integ['display_name']} is not enabled yet")
    if not state["gate_open"]:
        raise HTTPException(409, f"{integ['display_name']} is not reachable or its version changed")
    return {**integ, "send_state": state}


async def consume_card(conn, principal: Principal, p: dict, task_id: UUID | None = None) -> None:
    """Mark an open card approved (exactly once). Every approver calls this inside the card's transaction."""
    consumed = await (await conn.execute(
        """update proposals set status = 'approved', decided_at = now(), decided_device_id = %s, task_id = %s
           where id = %s and status = 'proposed' returning id""",
        (principal.device_id, task_id, p["id"]))).fetchone()
    if not consumed:
        raise HTTPException(409, "already decided")


async def _approve_agent_message(conn, principal: Principal, p: dict, opts: dict) -> dict:
    """The original card: a message to a company's main agent -> task + signed card command + worker job."""
    device_id = principal.device_id
    integ = await _check_caps(conn, p)
    chat_conv = p.get("chat_conversation_id")
    # Release 3.1 Task 8: a card the owner made by tagging an agent in Chat is a tracked instruction too (its reply is
    # posted back into the conversation), with no orchestrator thread.
    origin = "orchestrator" if p["thread_id"] or chat_conv else "proposal"
    task = await (await conn.execute(
        """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, acceptance,
                              execution_state, verification_status, proposal_id, origin, thread_id,
                              chat_conversation_id, from_chat)
           values (%s, %s, %s, %s, %s, '[]', 'queued', 'pending_evidence', %s, %s, %s, %s, %s) returning id""",
        (principal.user_id, p["integration_id"], p["profile_key"], p["instructions"][:500], p["title"],
         p["id"], origin, p["thread_id"], chat_conv, bool(p.get("from_chat")) or chat_conv is not None))).fetchone()
    if chat_conv:
        # Spec 15.6: the owner's own words from Chat go out with the standing TASK footer (drafts, never sends).
        text = p["instructions"] + policy.TASK_FOOTER
    else:
        # E3 (owner decision 2026-11-09): a lead email or follow-up card carries its exact draft; say it is approved as is.
        # Fix round 1 (task 14): only for emails and replies, not brief/post/remind.
        draft_send = policy.is_draft_send(p["instructions"])
        text = (policy.DRAFT_APPROVAL_PREFIX if draft_send else "") + p["instructions"] + CARD_FOOTER
    openclaw = integ["runtime_kind"] == "openclaw"
    mode = "openclaw_cli" if openclaw else "new_session"
    session_key = f"agent:main:uacc-{task['id']}" if openclaw else None
    effect = p["effect"] or "external"  # a card from before effect classes: it needed a tap, so outside work
    cmd = await (await conn.execute(
        """insert into message_commands (client_command_id, actor_user_id, device_id, session_id, content_digest,
                                         integration_id, profile_key, mode, session_key, authority, effect)
           values (gen_random_uuid(), %s, %s, null, %s, %s, %s, %s, %s, 'card', %s) returning id""",
        (principal.user_id, device_id, hashlib.sha256(text.encode()).digest(), p["integration_id"],
         p["profile_key"], mode, session_key, effect))).fetchone()
    await conn.execute("update tasks set message_command_id = %s where id = %s", (cmd["id"], task["id"]))
    await conn.execute("insert into run_attempts (task_id, message_command_id, idempotency_key) values (%s, %s, %s)",
                       (task["id"], cmd["id"], f"uacc-task-{task['id']}"))
    await consume_card(conn, principal, p, task["id"])
    sig = dispatch_sig.sign(command_id=cmd["id"], integration_id=p["integration_id"], profile_key=p["profile_key"],
                            mode=mode, session_id=None, session_key=session_key, text=text,
                            authorised_by=device_id, authority="card", effect=effect)
    await enqueue(conn, p["integration_id"], "send_message", {"command_id": str(cmd["id"]), "text": text, "sig": sig})
    await audit.record(conn, action="proposal.approve", outcome="dispatched", actor_user_id=principal.user_id,
                       device_id=device_id, integration_id=p["integration_id"], profile_key=p["profile_key"],
                       target=str(p["id"]), detail={"task_id": str(task["id"]), "title": p["title"],
                                                    "effect": effect, "batch_id": str(p["batch_id"] or "")})
    # Release 3.1: approved while the agent is busy says so (the card was counted toward the cap when it was made,
    # so only busy applies here): it waits in the queue and goes when the agent is free, never failing silently.
    state = integ["send_state"]
    busy = state["busy_since"] is not None
    return {"task_id": str(task["id"]),
            "can_send": {"ok": not busy, "code": "busy" if busy else None, "reason": next(c["text"] for c in state["checks"] if c["key"] == "busy")
                         if busy else None, "busy_since": state["busy_since"]}}


EMAIL_CONFIRM_TEXT = "Written after reading an email: check the recipients, then confirm Send"


async def _approve_email_send(conn, principal: Principal, p: dict, opts: dict) -> dict:
    """Task 4: the Send card. A tainted card needs the second tap (opts.confirm; a batch approve passes none). The
    approval signs the card payload exactly as approved and queues one send_email job; the worker sends it."""
    from .. import mail  # mail imports the worker; keep the route module's imports light

    if not mail.email_on():  # the installation's switch, read now: the card stays open
        raise HTTPException(409, "email is turned off in this installation; nothing was sent")
    payload = p.get("payload") or {}
    tainted = bool(payload.get("tainted")) or bool(p.get("taint_source"))
    if tainted and opts.get("confirm") is not True:
        raise HTTPException(409, {"confirm_required": True, "message": EMAIL_CONFIRM_TEXT})
    try:
        fields = mail.check_send(payload)
    except (ValueError, TypeError):
        raise HTTPException(409, f"this Send card is malformed and cannot be sent; ask {instance.orchestrator()} for a new one") from None
    account = await mail.get_account(conn, principal.user_id, UUID(fields["account_id"]))
    if not account:
        raise HTTPException(409, "the email account of this card was removed")
    await consume_card(conn, principal, p)
    digest = mail.send_digest(payload)
    send = await (await conn.execute(
        """insert into mail_sends (proposal_id, user_id, account_id, device_id, content_digest)
           values (%s, %s, %s, %s, %s) returning id""",
        (p["id"], principal.user_id, account["id"], principal.device_id, digest))).fetchone()
    sig = dispatch_sig.sign_email(send_id=send["id"], proposal_id=p["id"], account_id=account["id"],
                                  user_id=principal.user_id, authorised_by=principal.device_id, digest=digest.hex())
    await enqueue(conn, "mail", "send_email", {"send_id": str(send["id"]), "sig": sig})
    await audit.record(conn, action="proposal.approve", outcome="queued", actor_user_id=principal.user_id,
                       device_id=principal.device_id, target=str(p["id"]),
                       detail={"kind": "email_send", "send_id": str(send["id"]), "account_id": str(account["id"]),
                               "recipients": len(fields["to"]) + len(fields["cc"]) + len(fields["bcc"]),
                               "new_addresses": len(payload.get("new_addresses") or []), "tainted": tainted,
                               "confirmed": opts.get("confirm") is True})  # never the subject or body
    return {"send_id": str(send["id"])}


# Extension point for later tasks: kind -> async approver(conn, principal, card_row, opts) -> dict merged into the
# approve response. opts is the request body ({"nonce", "confirm"}; {} in a batch approve). It runs inside the card's
# own transaction with the row locked (open, unexpired, nonce matched) and after the per-person daily cap
# (check_daily_cap) has passed. It must call consume_card; if the card is not 'approved' when it returns, everything
# it did is rolled back (500). Raise HTTPException to refuse (rolled back too).
Approver = Callable[[object, Principal, dict, dict], Awaitable[dict]]
APPROVERS: dict[str, Approver] = {"agent_message": _approve_agent_message, "email_send": _approve_email_send}
NOT_APPROVABLE = {"reminder": "a reminder is marked done or snoozed, not approved"}


# Release 3.2a: called after an approved card's transaction committed (the memory vault's write-through for playbook
# and morning_plan cards). (conn, principal, card, approver result) -> None; it must never raise.
AFTER_APPROVE: dict[str, Callable[..., Awaitable[None]]] = {}


def register_after_approve(kind: str, fn) -> None:
    AFTER_APPROVE[kind] = fn


def register_approver(kind: str, fn: Approver) -> None:
    if kind in NOT_APPROVABLE or kind not in ("email_send", "playbook", "morning_plan"):
        raise ValueError(f"cards of kind {kind!r} cannot have an approver")
    APPROVERS[kind] = fn


async def _approve_one(conn, principal: Principal, proposal_id: UUID, nonce: str, opts: dict | None = None) -> dict:
    """Approve one card; returns its approver's result ({"task_id": ...} for agent_message). Raises HTTPException
    on refusal. Call it with no transaction open on `conn`: then this is the card's own committed transaction and
    its locks are released when it returns."""
    async with conn.transaction():
        p = await _open_proposal(conn, principal, proposal_id, nonce)
        approver = APPROVERS.get(p["kind"])
        if approver is None:
            raise HTTPException(409, NOT_APPROVABLE.get(p["kind"], f"cards of kind {p['kind']} cannot be approved yet"))
        await check_daily_cap(conn, p)  # every kind, before its approver (fail closed: not the handler's job)
        result = await approver(conn, principal, p, opts or {})
        row = await (await conn.execute("select status from proposals where id = %s", (p["id"],))).fetchone()
        if not row or row["status"] != "approved":  # an approver that forgot consume_card: undo everything it did
            raise HTTPException(500, f"the approver for {p['kind']} cards did not record the approval")
    if (after := AFTER_APPROVE.get(p["kind"])) is not None:
        try:  # after the card's commit: the card is approved whatever happens here (memvault hooks)
            await after(conn, principal, p, result)
        except Exception:
            log.exception("after-approval hook for %s card %s failed", p["kind"], p["id"])
    return result


@router.post("/{proposal_id}/approve")
async def approve(proposal_id: UUID, body: ApproveIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        await _check_device(conn, principal)
        await conn.commit()  # end the read transaction: the approval below commits (and unlocks) on its own
        result = await _approve_one(conn, principal, proposal_id, body.nonce, body.model_dump(exclude_none=True))
    return {"ok": True, **result}


@router.post("/batch/{batch_id}/approve")
async def approve_batch(batch_id: UUID, body: BatchApproveIn, request: Request, principal: Principal = Depends(owner)):
    """Approve all: every open card of the batch owned by this person, each in its own committed transaction (no
    outer transaction, so each card's row and advisory locks are released before the next card). One refusal (cap,
    unreachable agent, wrong code, already decided) skips that card and leaves the others approved; a card approved
    on its own meanwhile is skipped as already decided."""
    approved, skipped, tasks = [], [], {}
    async with request.app.state.pool.connection() as conn:
        await _check_device(conn, principal)
        rows = await (await conn.execute(
            """select id from proposals where batch_id = %s and user_id = %s and status = 'proposed'
               and expires_at > now() order by created_at, id""", (batch_id, principal.user_id))).fetchall()
        await conn.commit()  # end the read transaction before any card is approved
        for r in rows:
            nonce = body.nonces.get(r["id"])
            if not nonce:
                skipped.append({"id": str(r["id"]), "reason": "no code for this card"})
                continue
            try:
                result = await _approve_one(conn, principal, r["id"], nonce)
                approved.append(str(r["id"]))
                if (result or {}).get("task_id"):
                    tasks[str(r["id"])] = str(result["task_id"])
            except HTTPException as exc:
                skipped.append({"id": str(r["id"]), "reason": str(exc.detail)})
    # The task each approved card made (Chat polls for the agents' replies by task; final review P2).
    return {"approved": approved, "skipped": skipped, "tasks": tasks}


@router.post("/{proposal_id}/dismiss")
async def dismiss(proposal_id: UUID, body: NonceIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        p = await _open_proposal(conn, principal, proposal_id, body.nonce)
        await conn.execute("update proposals set status = 'dismissed', decided_at = now() where id = %s", (p["id"],))
        await audit.record(conn, action="proposal.dismiss", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(p["id"]))
    return {"ok": True}


@router.post("/{proposal_id}/snooze")
async def snooze(proposal_id: UUID, body: SnoozeIn, request: Request, principal: Principal = Depends(owner)):
    """Hide an open card from Decisions until `until`. The 24 h expiry does not move: snoozed past it, the card
    comes back expired ("Expired: ask again"). No nonce needed: snoozing decides nothing."""
    now = reminders.now()
    try:
        until = reminders.snooze_until(body.until, now)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        p = await (await conn.execute("select * from proposals where id = %s and user_id = %s for update",
                                      (proposal_id, principal.user_id))).fetchone()
        if not p:
            raise HTTPException(404, "card not found")
        if p["status"] != "proposed" or p["expires_at"] <= now:
            raise HTTPException(409, "this card is no longer open")
        p = await (await conn.execute("update proposals set snoozed_until = %s where id = %s returning *",
                                      (until, p["id"]))).fetchone()
        past = until >= p["expires_at"]
        await audit.record(conn, action="proposal.snooze", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(p["id"]),
                           detail={"until": until.isoformat(), "past_expiry": past, "kind": p["kind"]})
    return {"ok": True, "snoozed_until": until, "past_expiry": past, "card": _out(p)}


@router.post("/{proposal_id}/clear")
async def clear(proposal_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Take an "Expired: ask again" card off Decisions (it becomes dismissed). Only such a card."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await expire_lazily(conn, principal.user_id, proposal_id)
        p = await (await conn.execute("select * from proposals where id = %s and user_id = %s for update",
                                      (proposal_id, principal.user_id))).fetchone()
        if not p:
            raise HTTPException(404, "card not found")
        if not ask_again(p):
            raise HTTPException(409, "only an expired, snoozed card can be cleared")
        await conn.execute("update proposals set status = 'dismissed', decided_at = now() where id = %s", (p["id"],))
        await audit.record(conn, action="proposal.clear", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(p["id"]))
    return {"ok": True}


async def expire_lazily(conn, user_id, proposal_id: UUID | None = None) -> None:
    """Cards past their 24 h become 'expired' when read (no sweeper)."""
    await conn.execute(
        """update proposals set status = 'expired' where user_id = %s and status = 'proposed' and expires_at <= now()
           and (%s::uuid is null or id = %s)""", (user_id, proposal_id, proposal_id))
