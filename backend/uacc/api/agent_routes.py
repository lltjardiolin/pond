"""/api/v2/integrations and /api/v2/sessions: read side of the command center (PRD section 21)."""
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .. import audit
from ..auth import Principal
from .. import openclaw_sessions
from ..openclaw_cli import sendable
from ..connectors.base import ConnectorError
from ..registry import probe
from ..sessions_sync import ts as _ts, upsert_sessions
from .deps import current_principal, owner

router = APIRouter(prefix="/api/v2")

_HTTP_FOR_ERROR = {"not_found": 404, "auth_error": 502, "unreachable": 504, "busy": 503,
                   "unsupported_capability": 409, "contract_mismatch": 502}


def _fail(exc: ConnectorError) -> HTTPException:
    return HTTPException(_HTTP_FOR_ERROR.get(exc.error_class, 502), {"error_class": exc.error_class})


def _origin_hint(role: str | None, content) -> str | None:
    """Cron deliveries land in live Telegram sessions as user turns; label them (03 report, finding 3)."""
    if role == "user" and isinstance(content, str) and content.startswith("[Cron delivery:"):
        return "cron_delivery"
    return None


def _is_openclaw(state, integration_id: str) -> bool:
    """NORTHWIND is status-only for sends, but its main agent's sessions are readable through the CLI."""
    return state.registry.integration(integration_id)["runtime_kind"] == "openclaw"


@router.get("/integrations")
async def integrations(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        ints = await (await conn.execute("select * from integrations order by id")).fetchall()
        profs = await (await conn.execute(
            """select integration_id, profile_key, display_name, role_summary, connectivity,
                      capabilities_checked_at, (secret_ref is not null) as has_secret_ref
               from profiles order by integration_id, profile_key = 'default' desc, profile_key""")).fetchall()
    by_int: dict[str, list] = {}
    for p in profs:
        by_int.setdefault(p["integration_id"], []).append(p)
    reg = request.app.state.registry
    return {"data": [{**i, "profiles": by_int.get(i["id"], []),
                      "session_send": bool(reg.integration(i["id"]).get("session_send"))
                      if i["id"] in reg.integration_ids() else False} for i in ints]}


@router.post("/integrations/{integration_id}/probe")
async def probe_integration(integration_id: str, request: Request, principal: Principal = Depends(owner)):
    state = request.app.state
    if integration_id not in state.registry.integration_ids():
        raise HTTPException(404, "unknown integration")
    return await probe(state.pool, state.registry, state.hermes, integration_id)


@router.get("/sessions")
async def list_sessions(request: Request, integration_id: str, profile_key: str,
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        principal: Principal = Depends(current_principal)):
    state = request.app.state
    if state.registry.main_targets().get(integration_id) != profile_key:
        raise HTTPException(403, "only a company's main agent is managed by the command center")
    try:
        if _is_openclaw(state, integration_id):
            native = await openclaw_sessions.list_sessions(limit=limit, offset=offset)
        else:
            target = state.registry.target(integration_id, profile_key)
            native = await state.hermes.list_sessions(target, limit=limit, offset=offset)
    except ConnectorError as exc:
        raise _fail(exc) from None

    openclaw = _is_openclaw(state, integration_id)
    async with state.pool.connection() as conn, conn.transaction():
        pairs = await upsert_sessions(conn, integration_id, profile_key, native["data"])
    out = [{
        "id": str(row["id"]), "native_session_id": s["id"], "source": s.get("source"),
        "title": s.get("title"), "preview": s.get("preview"), "message_count": s.get("message_count"),
        "started_at": _ts(s.get("started_at")), "last_active_at": _ts(s.get("last_active")),
        "ended_at": _ts(s.get("ended_at")), "parent_native_session_id": s.get("parent_session_id"),
        "model": s.get("model"), "input_tokens": s.get("input_tokens"),
        "estimated_cost_usd": s.get("estimated_cost_usd"), "resume_verified": row["resume_verified"],
        "participants": s.get("participants"),
        "sendable": sendable(s["id"]) if openclaw else True,
    } for row, s in pairs]
    return {"data": out, "has_more": native.get("has_more", False), "observed_at": datetime.now(UTC)}


async def _session_row(request: Request, session_id: UUID) -> dict:
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute("select * from sessions where id = %s", (session_id,))).fetchone()
    if not row:
        raise HTTPException(404, "session not found")
    return row


@router.get("/sessions/{session_id}/messages")
async def session_messages(session_id: UUID, request: Request, principal: Principal = Depends(current_principal)):
    """Read-through: messages are fetched live and not cached server-side (privacy, PRD section 10)."""
    state = request.app.state
    row = await _session_row(request, session_id)
    if state.registry.main_targets().get(row["integration_id"]) != row["profile_key"]:
        raise HTTPException(403, "only a company's main agent is managed by the command center")
    try:
        if _is_openclaw(state, row["integration_id"]):
            native = await openclaw_sessions.get_messages(row["native_session_id"])
        else:
            target = state.registry.target(row["integration_id"], row["profile_key"])
            native = await state.hermes.get_messages(target, row["native_session_id"])
    except ConnectorError as exc:
        if exc.error_class == "not_found":
            async with state.pool.connection() as conn:
                await conn.execute("update sessions set stale = true where id = %s", (session_id,))
        raise _fail(exc) from None

    async with state.pool.connection() as conn:
        await audit.record(conn, action="session.read", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, integration_id=row["integration_id"],
                           profile_key=row["profile_key"], target=row["native_session_id"])
    messages = [{
        "native_message_id": m.get("id"), "role": m.get("role"), "content": m.get("content"),
        "timestamp": _ts(m.get("timestamp")), "display_kind": m.get("display_kind"),
        "origin_hint": _origin_hint(m.get("role"), m.get("content")), "sender_label": m.get("sender_label"),
    } for m in native["data"]]
    return {"session": {"id": str(row["id"]), "integration_id": row["integration_id"],
                        "profile_key": row["profile_key"], "native_session_id": row["native_session_id"],
                        "live_tip_native_session_id": native["session_id"], "source": row["source"],
                        "title": row["title"], "resume_verified": row["resume_verified"]},
            "data": messages, "observed_at": datetime.now(UTC)}
