"""/api/v2/integrations and /api/v2/sessions: read side of the command center (PRD section 21).

Release 3.4 (spec 18.4): a member gets only the agents of their ventures (scope.Viewer); a sessions read of any other
agent, or by an outside-hosted member at all, is a 403 audited as scope.denied. An owner's mine=1 narrows the
integrations list to their saved ventures (it hides, never refuses)."""
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .. import audit, scope
from ..auth import Principal
from .. import openclaw_sessions
from ..openclaw_cli import sendable
from ..connectors.base import ConnectorError
from ..registry import probe
from ..sessions_sync import has_sessions, ts as _ts, upsert_sessions
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2")

# A member (and the outside-hosted account) gets statuses, not where an agent lives or which software runs it
# (final review M-3: no operator or version fields either; connectivity, contract_state and last_error_class stay).
MEMBER_HIDDEN = frozenset({"base_url", "host", "webhook_contract_sha256", "operator", "pinned_version",
                           "connector_version", "observed_version"})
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
async def integrations(request: Request, mine: bool = False, principal: Principal = Depends(signed_in)):
    async with request.app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        ints = await (await conn.execute("select * from integrations order by id")).fetchall()
        profs = await (await conn.execute(
            """select integration_id, profile_key, display_name, role_summary, connectivity,
                      capabilities_checked_at, (secret_ref is not null) as has_secret_ref
               from profiles order by integration_id, profile_key = 'default' desc, profile_key""")).fetchall()
    if scope.filtering(viewer, mine):  # only the profiles the viewer's ventures map, and their companies
        profs = [p for p in profs if f"{p['integration_id']}:{p['profile_key']}" in viewer.agent_keys]
        ints = [i for i in ints if any(p["integration_id"] == i["id"] for p in profs)]
    by_int: dict[str, list] = {}
    for p in profs:
        by_int.setdefault(p["integration_id"], []).append(p)
    reg = request.app.state.registry
    # Release 3.9: Pond's profiles rows keep archived agents (tasks reference them); the list shows the live ones
    by_int["pond"] = [p for p in by_int.get("pond", []) if reg.is_main("pond", p["profile_key"])]
    if not viewer.is_owner:  # a member gets statuses, not where an agent lives (never a URL, spec 17.0a)
        ints = [{k: v for k, v in i.items() if k not in MEMBER_HIDDEN} for i in ints]
    return {"data": [{**i, "profiles": by_int.get(i["id"], []),
                      "session_send": bool(reg.integration(i["id"]).get("session_send"))
                      if i["id"] in reg.integration_ids() else False} for i in ints],
            "mine_hint": scope.mine_hint(viewer, mine)}


@router.post("/integrations/{integration_id}/probe")
async def probe_integration(integration_id: str, request: Request, principal: Principal = Depends(owner)):
    state = request.app.state
    if integration_id not in state.registry.integration_ids():
        raise HTTPException(404, "unknown integration")
    return await probe(state.pool, state.registry, state.hermes, integration_id)


@router.get("/sessions")
async def list_sessions(request: Request, integration_id: str, profile_key: str,
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        principal: Principal = Depends(signed_in)):
    state = request.app.state
    # the audit names a known main agent only, never the caller's own text
    known = state.registry.is_main(integration_id, profile_key)
    await _check_scope(request, principal, integration_id, profile_key,
                       f"{integration_id}:{profile_key}" if known else "unknown agent")
    if not known:
        raise HTTPException(403, "only a company's main agent is managed by the command center")
    if not has_sessions(state.registry.integration(integration_id)):  # a webhook agent: nothing to list
        return {"data": [], "has_more": False, "observed_at": datetime.now(UTC)}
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
        if principal.role != "owner":  # the planner's all-venture weekly conversation is never a member's
            hidden = await _owner_only_sessions(conn, [row["id"] for row, _ in pairs])
            pairs = [(row, s) for row, s in pairs if row["id"] not in hidden]
    out = [{
        "id": str(row["id"]), "native_session_id": s["id"], "source": s.get("source"),
        "title": s.get("title"), "preview": s.get("preview"), "message_count": s.get("message_count"),
        "started_at": _ts(s.get("started_at")), "last_active_at": _ts(s.get("last_active")),
        "ended_at": _ts(s.get("ended_at")), "parent_native_session_id": s.get("parent_session_id"),
        "model": s.get("model"), "input_tokens": s.get("input_tokens"),
        # no amount reaches a member (spec 18.0)
        "estimated_cost_usd": s.get("estimated_cost_usd") if principal.role == "owner" else None,
        "resume_verified": row["resume_verified"],
        "participants": s.get("participants"),
        "sendable": sendable(s["id"]) if openclaw else True,
    } for row, s in pairs]
    return {"data": out, "has_more": native.get("has_more", False), "observed_at": datetime.now(UTC)}


async def _owner_only_sessions(conn, ids) -> set:
    """Sessions a member never reads whatever their ventures: the conversation of a weekly_scorecard request (the
    planner's reply covers every venture). Matched from dispatch on, failing closed: by the task's or its command's
    linked session, and while neither is linked yet (before the run names its session) for a request at most 2 days
    old that was not refused before admission, any session of that agent that started from 5 minutes before the
    request to 2 days after it, or whose start is unknown."""
    rows = await (await conn.execute(
        """select s.id from sessions s where s.id = any(%s) and exists (
               select 1 from tasks t left join message_commands c on c.id = t.message_command_id
               where t.request_kind = 'weekly_scorecard'
                 and (t.session_id = s.id or c.session_id = s.id
                      or (t.session_id is null and c.session_id is null
                          and t.created_at > now() - interval '2 days'
                          and not (c.state = 'failed' and c.native_run_id is null and c.delivered_at is null)
                          and t.integration_id = s.integration_id and t.profile_key = s.profile_key
                          and (s.started_at is null
                               or s.started_at between t.created_at - interval '5 minutes'
                                                   and t.created_at + interval '2 days'))))""",
        (list(ids),))).fetchall()
    return {r["id"] for r in rows}


async def _check_scope(request: Request, principal: Principal, integration_id: str | None, profile_key: str | None,
                       target: str, *, session_id: UUID | None = None) -> None:
    """Sessions are agent-written text: a member reads only their ventures' agents, an outside-hosted member none.
    A refusal is one scope.denied audit row (ids only) and a 403. integration_id None: an unknown session (the caller
    answers 404, except to an outside-hosted member, who is refused first)."""
    if principal.role == "owner":
        return
    pool = request.app.state.pool
    async with pool.connection() as conn:  # decide, then leave: scope.deny takes a connection of its own
        viewer = await scope.viewer_for(conn, principal)
        refused = viewer.outside_hosted or (integration_id is not None
                                            and not scope.agent_visible(viewer, integration_id, profile_key or "")) \
            or (session_id is not None and bool(await _owner_only_sessions(conn, [session_id])))
    if refused:
        await scope.deny(pool, viewer, what="session", target=target)


async def _session_row(request: Request, session_id: UUID) -> dict:
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute("select * from sessions where id = %s", (session_id,))).fetchone()
    if not row:
        raise HTTPException(404, "session not found")
    return row


@router.get("/sessions/{session_id}/messages")
async def session_messages(session_id: UUID, request: Request, principal: Principal = Depends(signed_in)):
    """Read-through: messages are fetched live and not cached server-side (privacy, PRD section 10)."""
    state = request.app.state
    if principal.role != "owner":  # an outside-hosted member is refused before any lookup
        async with state.pool.connection() as conn:
            row = await (await conn.execute("select integration_id, profile_key from sessions where id = %s",
                                            (session_id,))).fetchone()
        await _check_scope(request, principal, row["integration_id"] if row else None,
                           row["profile_key"] if row else None, str(session_id), session_id=session_id if row else None)
    row = await _session_row(request, session_id)
    if not state.registry.is_main(row["integration_id"], row["profile_key"]):
        raise HTTPException(403, "only a company's main agent is managed by the command center")
    if not has_sessions(state.registry.integration(row["integration_id"])):
        raise HTTPException(404, "session not found")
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
