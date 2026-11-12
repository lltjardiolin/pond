"""/api/v2/memory/*: Settings → Memory, the Vault panel (Release 3.2a, spec 19.3 and 19.4).

- GET  /vault: the signed-in person's own vault (notes per kind, links, last reconcile, refused notes with their
  reasons, notes holding [amount], the graph's last run and today's use against the limits, the model, a rebuild in
  progress, the week's "not found" count, ICM not installed).
- POST /vault/rebuild: an owner rewrites their own vault from the database, after a recent passkey check; it runs
  in the background and search keeps the old notes until it is done. Audited `vault.rebuild`.
- POST /not-found: the 19.4 counter for one of the person's own orchestrator turns (the same check the answer post-check
  runs; each turn counts once a week).
Switching a person's vault on or off stays PUT /api/v2/people/{id}/vault (Task 1)."""
import asyncio
import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .. import audit, memvault
from ..auth import Principal
from .deps import current_principal, owner

router = APIRouter(prefix="/api/v2/memory")

# The orchestrator's answer says the records do not show something (19.4); English only, like the prompts.
NOT_FOUND = re.compile(
    r"\b(?:can(?:no|['’])t|could(?:n['’]t| not)|unable to|did(?:n['’]t| not))\s+(?:find|verify|confirm|locate|see)\b"
    r"|\bno (?:record|records|note|notes|mention)\b"
    r"|\b(?:not|nothing) (?:in|on) (?:the |my |your |our )?(?:records?|notes|memory|vault)\b",
    re.IGNORECASE)


def not_found_queries(answer: str | None, steps) -> list[str]:
    """The search_memory queries of a turn that found nothing, when its answer says the records do not show
    something; else []. A cut result ("0 memory hits (2 more not shown)") found something and does not count."""
    if not answer or not NOT_FOUND.search(answer):
        return []
    out = []
    for s in steps or []:
        if not isinstance(s, dict) or s.get("tool") != "search_memory" or not s.get("ok"):
            continue
        q = (s.get("args") or {}).get("query") if isinstance(s.get("args"), dict) else None
        if s.get("summary") == "0 memory hits" and isinstance(q, str) and q.strip():
            out.append(q)
    return out


async def post_check(pool, user_id, turn_id, answer: str | None, steps) -> bool:
    """Count one turn for 19.4 when it qualifies. Never raises: a failure (a rebuild holding the row lock past
    the lock timeout included) is logged and the turn is not counted."""
    queries = not_found_queries(answer, steps)
    if not queries:
        return False
    try:
        async with pool.connection() as conn:
            return await memvault.count_not_found(conn, user_id, turn_id, queries)
    except Exception:
        memvault.log.warning("vault not-found count skipped for turn %s", turn_id, exc_info=True)
        return False


_post_checks: set[asyncio.Task] = set()


def schedule_post_check(pool, user_id, turn_id, answer: str | None, steps) -> asyncio.Task | None:
    """After the orchestrator's answer is stored: the 19.4 count off the request path (I2), so the reply never waits on it."""
    if not not_found_queries(answer, steps):
        return None
    task = asyncio.get_running_loop().create_task(post_check(pool, user_id, turn_id, answer, steps))
    _post_checks.add(task)
    task.add_done_callback(_post_checks.discard)
    return task


@router.get("/vault")
async def vault_status(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        st = await memvault.status(conn, principal.user_id)
        me = await (await conn.execute("select display_name from users where id = %s",
                                       (principal.user_id,))).fetchone()
    return {**st, "name": me["display_name"] if me else None}


@router.post("/vault/rebuild", status_code=202)
async def rebuild(request: Request, principal: Principal = Depends(owner)):
    if not principal.verified:
        raise HTTPException(401, {"step_up_required": True, "message": "confirm with your passkey first"})
    pool = request.app.state.pool
    # claimed before any await (M6): of two quick clicks one starts, the other gets 409, and only one is audited
    if not memvault.claim_rebuild(principal.user_id, ""):
        raise HTTPException(409, "a rebuild is already running")
    try:
        async with pool.connection() as conn, conn.transaction():
            me = await (await conn.execute("select display_name from users where id = %s",
                                           (principal.user_id,))).fetchone()
            if not await memvault.enabled(conn, principal.user_id):
                raise HTTPException(409, "your memory vault is off")
            await audit.record(conn, action="vault.rebuild", outcome="started", actor_user_id=principal.user_id,
                               device_id=principal.device_id, target=str(principal.user_id))
        memvault.REBUILDS[principal.user_id]["by"] = me["display_name"] if me else ""
        memvault.start_rebuild(pool, principal.user_id, "", claimed=True)
    except BaseException:
        memvault.release_rebuild(principal.user_id)
        raise
    return {"ok": True, "rebuilding": memvault.rebuild_state(principal.user_id)}


class NotFoundIn(BaseModel):
    turn_id: UUID


@router.post("/not-found")
async def not_found(body: NotFoundIn, request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        turn = await (await conn.execute(
            "select id, answer, steps from orchestrator_turns where id = %s and user_id = %s",
            (body.turn_id, principal.user_id))).fetchone()
    if not turn:
        raise HTTPException(404, "turn not found")
    counted = await post_check(request.app.state.pool, principal.user_id, turn["id"], turn["answer"], turn["steps"])
    async with request.app.state.pool.connection() as conn:
        week = await memvault.not_found_week(conn, principal.user_id)
    return {"counted": counted, "not_found_week": week}
