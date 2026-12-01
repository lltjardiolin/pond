"""Sending, tasks and notifications (PRD 8.2-8.4, 14.1)."""
import hashlib
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import audit, deliveries, dispatch_sig, memvault, ventures
from ..openclaw_cli import sendable
from ..auth import Principal
from ..worker import enqueue
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2")
DAILY_SEND_CAP = 30  # direct messages per day (approved tasks have their own cap)


class SendIn(BaseModel):
    client_command_id: UUID
    text: str = Field(min_length=1, max_length=20000)
    track_as_task: bool = False
    goal: str | None = Field(default=None, max_length=500)
    acceptance: list[str] = Field(default_factory=list, max_length=10)


class RejectIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


def _command_out(c: dict) -> dict:
    return {"id": str(c["id"]), "client_command_id": str(c["client_command_id"]), "state": c["state"],
            "native_run_id": c["native_run_id"], "native_status": c["native_status"],
            "reconciliation": c["reconciliation"], "created_at": c["created_at"], "updated_at": c["updated_at"]}


@router.post("/sessions/{session_id}/messages", status_code=202)
async def send(session_id: UUID, body: SendIn, request: Request, principal: Principal = Depends(owner)):
    """Persist the command first, then let the worker dispatch it. A client retry with the same
    client_command_id returns the existing command instead of sending again (FR-013)."""
    pool = request.app.state.pool
    digest = hashlib.sha256(body.text.encode()).digest()
    async with pool.connection() as conn, conn.transaction():
        s = await (await conn.execute(
            """select s.*, i.send_verified, i.contract_state, i.connectivity as int_conn, i.status_only,
                      i.main_profile, p.connectivity as prof_conn
               from sessions s join integrations i on i.id = s.integration_id
               join profiles p on p.integration_id = s.integration_id and p.profile_key = s.profile_key
               where s.id = %s""", (session_id,))).fetchone()
        if not s:
            raise HTTPException(404, "session not found")

        existing = await (await conn.execute(
            "select * from message_commands where actor_user_id = %s and client_command_id = %s",
            (principal.user_id, body.client_command_id))).fetchone()
        if existing:
            if existing["session_id"] != session_id or existing["content_digest"] != digest:
                raise HTTPException(409, "client_command_id already used for a different message")
            return {"command": _command_out(existing), "replayed": True}
        if not principal.verified:
            raise HTTPException(401, {"step_up_required": True,
                                      "message": "confirm with your passkey to send (valid for 10 minutes)"})
        sent_today = (await (await conn.execute(
            """select count(*) as n from message_commands where actor_user_id = %s
               and (mode = 'session' or (mode = 'openclaw_cli' and session_id is not null))
               and created_at > now() - interval '1 day'""", (principal.user_id,))).fetchone())["n"]
        if sent_today >= DAILY_SEND_CAP:
            raise HTTPException(429, f"daily limit of {DAILY_SEND_CAP} direct messages reached")

        integ = request.app.state.registry.integration(s["integration_id"])
        openclaw = integ["runtime_kind"] == "openclaw" and integ.get("session_send", False)
        reason = ("only a company's main agent can be messaged" if s["profile_key"] != s["main_profile"]
                  else "this conversation can't be continued from here (automation session)"
                  if openclaw and not sendable(s["native_session_id"])
                  else "this environment is status-only" if s["status_only"] and not openclaw
                  else "sending is not verified for this environment yet" if not s["send_verified"] and not openclaw
                  else "agent version differs from the tested contract"
                  if s["contract_state"] != "ok" and not s["status_only"]
                  else "the environment is not online" if s["int_conn"] != "online"
                  else "this profile is not reachable" if s["prof_conn"] != "online" else None)
        if reason:
            raise HTTPException(409, reason)

        cmd = await (await conn.execute(
            """insert into message_commands (client_command_id, actor_user_id, device_id, session_id, content_digest,
                                             integration_id, profile_key, mode, session_key, authority, effect)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'owner', 'internal') returning *""",
            (body.client_command_id, principal.user_id, principal.device_id, session_id, digest,
             s["integration_id"], s["profile_key"], "openclaw_cli" if openclaw else "session",
             s["native_session_id"] if openclaw else None))).fetchone()
        await conn.execute(
            "insert into run_attempts (message_command_id, idempotency_key) values (%s, %s)",
            (cmd["id"], f"uacc-{body.client_command_id}"))
        task_id = None
        if body.track_as_task:
            # Release 3.7 (spec Part 1): the agent's single venture, else Shared
            venture_id = await ventures.task_venture_id(conn, f"{s['integration_id']}:{s['profile_key']}")
            task_id = (await (await conn.execute(
                """insert into tasks (owner_user_id, integration_id, profile_key, session_id, goal, acceptance,
                                      execution_state, verification_status, message_command_id, venture_id)
                   values (%s, %s, %s, %s, %s, %s, 'queued', 'pending_evidence', %s, %s) returning id""",
                (principal.user_id, s["integration_id"], s["profile_key"], session_id,
                 body.goal or body.text[:200], json.dumps(body.acceptance), cmd["id"], venture_id))).fetchone())["id"]
        sig = dispatch_sig.sign(command_id=cmd["id"], integration_id=s["integration_id"], profile_key=s["profile_key"],
                                mode="openclaw_cli" if openclaw else "session",
                                session_id=None if openclaw else session_id,
                                session_key=s["native_session_id"] if openclaw else None, text=body.text,
                                authorised_by=principal.device_id, authority=cmd["authority"], effect=cmd["effect"])
        await enqueue(conn, s["integration_id"], "send_message",
                      {"command_id": str(cmd["id"]), "text": body.text, "sig": sig})
        await audit.record(conn, action="message.send", outcome="queued", actor_user_id=principal.user_id,
                           device_id=principal.device_id, integration_id=s["integration_id"],
                           profile_key=s["profile_key"], target=s["native_session_id"],
                           detail={"command_id": str(cmd["id"]), "task_id": str(task_id) if task_id else None,
                                   "chars": len(body.text)})
    return {"command": _command_out(cmd), "task_id": str(task_id) if task_id else None, "replayed": False}


@router.get("/commands/{command_id}")
async def command(command_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        c = await (await conn.execute("select * from message_commands where id = %s and actor_user_id = %s",
                                      (command_id, principal.user_id))).fetchone()
    if not c:
        raise HTTPException(404, "command not found")
    return {"command": _command_out(c)}


@router.get("/tasks")
async def tasks(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select t.*, s.title as session_title, s.native_session_id, p.display_name as profile_name,
                      i.display_name as integration_name
               from tasks t join profiles p on p.integration_id = t.integration_id and p.profile_key = t.profile_key
               join integrations i on i.id = t.integration_id left join sessions s on s.id = t.session_id
               where t.owner_user_id = %s order by t.created_at desc limit 200""",
            (principal.user_id,))).fetchall()
        files = await deliveries.for_tasks(conn, [r["id"] for r in rows], principal.user_id)
        drive = await deliveries.drive_state(conn, principal.user_id) if files else None
    out = {"data": [{**r, "id": str(r["id"]), "session_id": str(r["session_id"]) if r["session_id"] else None,
                     "message_command_id": None, "owner_user_id": None,
                     "deliveries": files.get(str(r["id"]), [])} for r in rows]}
    if drive is not None:  # Release 3.10 Task 12: what the viewer's Drive needs, for a waiting delivery's line
        out["drive"] = drive
    return out


async def _decide(request: Request, principal: Principal, task_id: UUID, accept: bool, reason: str | None):
    """Owner review. Only a completed_reported task in review_required can be decided, exactly once."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            """update tasks set verification_status = %s, decided_at = now(), decision_reason = %s, updated_at = now()
               where id = %s and owner_user_id = %s and execution_state = 'completed_reported'
                 and verification_status = 'review_required' returning id, integration_id, profile_key""",
            ("verified" if accept else "rejected", reason, task_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(409, "task is not awaiting review")
        await audit.record(conn, action="task.accept" if accept else "task.reject", outcome="ok",
                           actor_user_id=principal.user_id, device_id=principal.device_id,
                           integration_id=row["integration_id"], profile_key=row["profile_key"], target=str(task_id),
                           detail={"reason": reason} if reason else {})
    # Release 3.2a (M2): Accept makes the agent report VERIFIED in the vault now (after the commit; never raises)
    await memvault.hook(request.app.state.pool, principal.user_id, "agent_report", task_id)
    return {"ok": True}


@router.post("/tasks/{task_id}/accept")
async def accept(task_id: UUID, request: Request, principal: Principal = Depends(owner)):
    return await _decide(request, principal, task_id, True, None)


@router.post("/tasks/{task_id}/reject")
async def reject(task_id: UUID, body: RejectIn, request: Request, principal: Principal = Depends(owner)):
    return await _decide(request, principal, task_id, False, body.reason)


@router.get("/tracker")
async def tracker(request: Request, state: str | None = None, principal: Principal = Depends(owner)):
    """Instructions the orchestrator gave agents for this user, newest first."""
    registry = request.app.state.registry
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select id, title, integration_id, profile_key, tracker_state, result_excerpt, created_at, updated_at,
                      thread_id, snoozed_until, request_kind, session_round
               from tasks where owner_user_id = %s and origin = 'orchestrator'
                 and (%s::text is null or tracker_state = %s)
               order by created_at desc limit 200""", (principal.user_id, state, state))).fetchall()

    return {"data": [{"id": str(r["id"]), "title": r["title"],
                      "agent": registry.display_name(r["integration_id"], r["profile_key"]),
                      "integration_id": r["integration_id"],
                      "tracker_state": r["tracker_state"], "result_excerpt": r["result_excerpt"],
                      "created_at": r["created_at"], "updated_at": r["updated_at"], "snoozed_until": r["snoozed_until"],
                      "thread_id": str(r["thread_id"]) if r["thread_id"] else None,
                      # Release 3.7 Task 6: a round 2-3 of an agent session is labelled as such (null otherwise)
                      "session_round": r["session_round"] if r["request_kind"] == "session_round" else None,
                      # polish (M-E): an outside agent's session summary is labelled too
                      "session_summary": r["request_kind"] == "session_summary"}
                     for r in rows]}


# A member only ever gets these kinds; anything else in their table is from days they were an owner (final review M-4:
# a demoted owner's agent-reply, card and failure notices carry owner text a member session must not read).
MEMBER_NOTICE_KINDS = ["board_change", "security"]


@router.get("/notifications")
async def notifications(request: Request, principal: Principal = Depends(signed_in)):
    kinds = None if principal.role == "owner" else MEMBER_NOTICE_KINDS
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            "select * from notifications where user_id = %s and (%s::text[] is null or kind = any(%s::text[])) "
            "order by created_at desc limit 100", (principal.user_id, kinds, kinds))).fetchall()
        unread = (await (await conn.execute(
            "select count(*) as n from notifications where user_id = %s and read_at is null "
            "and (%s::text[] is null or kind = any(%s::text[]))", (principal.user_id, kinds, kinds))).fetchone())["n"]
    return {"data": [{**r, "user_id": None} for r in rows], "unread": unread}


@router.post("/notifications/read-all")
async def read_all(request: Request, principal: Principal = Depends(signed_in)):
    async with request.app.state.pool.connection() as conn:
        await conn.execute("update notifications set read_at = now() where user_id = %s and read_at is null",
                           (principal.user_id,))
    return {"ok": True}
