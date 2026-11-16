"""/api/v2/catchup (catch me up: what changed since the last look, what waits, with ages; no model call) and
/api/v2/decisions (every open, unsnoozed card, oldest first, with a count). Each person sees only their own."""
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from .. import agent_tools, catchup, reminders
from ..timeutil import LOCAL_TZ
from ..auth import Principal
from .deps import owner
from .proposal_routes import _out as card_out
from .proposal_routes import expire_lazily, with_venture_options

router = APIRouter(prefix="/api/v2")


@router.get("/catchup")
async def get_catchup(request: Request, principal: Principal = Depends(owner)):
    now = reminders.now()
    async with request.app.state.pool.connection() as conn:
        await expire_lazily(conn, principal.user_id)
        return await catchup.build(conn, principal.user_id, now, request.app.state.registry)


class SeenIn(BaseModel):
    at: datetime | None = None  # the `now` of the catch-up the owner saw; later changes stay "changed" next time


@router.post("/catchup/seen")
async def catchup_seen(request: Request, body: SeenIn | None = None,
                       principal: Principal = Depends(owner)):
    now = reminders.now()
    at = body.at if body and body.at else now
    if at.tzinfo is None:
        at = at.replace(tzinfo=LOCAL_TZ)
    async with request.app.state.pool.connection() as conn:
        seen = await catchup.mark_seen(conn, principal.user_id, min(at, now))
    return {"last_seen_at": seen.isoformat()}


def _decision(p: dict, now: datetime) -> dict:
    # The same card fields the orchestrator's conversation shows (why it needs a tap, what the turn had read, where it lives), so
    # the Decisions screen renders the card exactly as the orchestrator does.
    return {**card_out(p), "effect": p["effect"], "reason": p["reason"], "taint_source": p["taint_source"],
            "batch_id": str(p["batch_id"]) if p["batch_id"] else None,
            "thread_id": str(p["thread_id"]) if p["thread_id"] else None,
            "age_s": max(0, int((now - p["created_at"]).total_seconds())),
            "expires_in_s": max(0, int((p["expires_at"] - now).total_seconds()))}


@router.get("/decisions/count")
async def decisions_count(request: Request, principal: Principal = Depends(owner)):
    """Just the badge: how many open, unsnoozed cards wait for this person."""
    now = reminders.now()
    async with request.app.state.pool.connection() as conn:
        await expire_lazily(conn, principal.user_id)
        return {"count": await catchup.decision_count(conn, principal.user_id, now)}


@router.get("/decisions")
async def decisions(request: Request, principal: Principal = Depends(owner)):
    """data: open cards of every kind that are not snoozed, oldest first (with the nonce, so the UI can approve);
    ask_again: cards snoozed past their expiry that came back ("Expired: ask again", never approvable);
    snoozed: open cards still inside their snooze (hidden from data until then), soonest back first."""
    now = reminders.now()
    async with request.app.state.pool.connection() as conn:
        await expire_lazily(conn, principal.user_id)
        rows = await catchup.decision_rows(conn, principal.user_id, now)
        again = await catchup.ask_again_rows(conn, principal.user_id, now)
        snoozed = await catchup.snoozed_rows(conn, principal.user_id, now)
        rows = await with_venture_options(conn, rows)
        snoozed = await with_venture_options(conn, snoozed)
        count = await catchup.decision_count(conn, principal.user_id, now)
        # Release 3.1: a card whose agent cannot be sent to right now says so, from the same send_state as the board.
        states = {}
        for p in rows:
            key = (p["integration_id"], p["profile_key"])
            if p["integration_id"] and key not in states \
                    and p["integration_id"] in request.app.state.registry.integration_ids():
                st = await agent_tools.send_state(conn, request.app.state.registry, *key)
                states[key] = {k: st[k] for k in ("ok", "code", "reason", "sent_today", "cap", "busy_since")}
    return {"data": [{**_decision(p, now), "can_send": states.get((p["integration_id"], p["profile_key"]))}
                     for p in rows], "count": count,
            "ask_again": [_decision(p, now) for p in again], "snoozed": [_decision(p, now) for p in snoozed]}
