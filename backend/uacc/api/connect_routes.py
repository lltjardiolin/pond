"""/api/v2/connect: Settings -> Connections for outside connectors (Release 3.4 Task 7, spec 18.3). Owner only.

GET lists the catalog with this person's state. POST /{id}/card makes a Connect card (the same card the orchestrator's
connect_service makes). POST /{id}/key approves that card by entering the key: it needs the 10-minute passkey window,
the key is checked once with the service (a free call, not counted toward the cap) with no database connection held,
and it is stored (uacc.connect.save_key) only when the service accepts it. DELETE /{id} disconnects (passkey window).
The key is never echoed, logged or audited: the body is validated by hand, since FastAPI's 422 would echo it back.
"""
import json
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import audit, connect
from ..auth import Principal
from . import proposal_routes
from .deps import owner

log = logging.getLogger("uacc.connect")
router = APIRouter(prefix="/api/v2/connect")


def _entry(request: Request, connector_id: str) -> dict:
    entry = (getattr(request.app.state, "catalog", None) or {}).get(connector_id)
    if entry is None:
        raise HTTPException(404, "no such connector")
    return entry


def _require_verified(principal: Principal) -> None:
    if not principal.verified:
        raise HTTPException(401, {"step_up_required": True, "message": "confirm with your passkey first"})


@router.get("")
async def list_connectors(request: Request, principal: Principal = Depends(owner)):
    catalog = getattr(request.app.state, "catalog", None) or {}
    async with request.app.state.pool.connection() as conn:
        data = [await connect.status(conn, principal.user_id, e) for e in catalog.values()]
    return {"data": data}


@router.post("/{connector_id}/card")
async def make_card(connector_id: str, request: Request, principal: Principal = Depends(owner)):
    entry = _entry(request, connector_id)
    async with request.app.state.pool.connection() as conn:
        card = await connect.make_card(conn, entry, principal.user_id, device_id=principal.device_id)
    return {"ok": True, "card": proposal_routes._out(card)}


async def _key_body(request: Request) -> tuple[UUID, str]:
    try:
        body = json.loads(await request.body() or b"null")
    except ValueError:
        raise HTTPException(422, "body must be JSON") from None
    if not isinstance(body, dict) or set(body) - {"card_id", "key"}:
        raise HTTPException(422, "body must be an object with card_id and key")
    try:
        card_id = UUID(str(body.get("card_id")))
    except ValueError:
        raise HTTPException(422, "card_id must be a card id") from None
    key = body.get("key")
    if problem := connect.key_problem(key):
        raise HTTPException(422, problem)
    return card_id, key


@router.post("/{connector_id}/key")
async def enter_key(connector_id: str, request: Request, principal: Principal = Depends(owner)):
    _require_verified(principal)
    entry = _entry(request, connector_id)
    card_id, key = await _key_body(request)
    pool, settings = request.app.state.pool, request.app.state.settings
    async with pool.connection() as conn:
        await proposal_routes._check_device(conn, principal)
        if not await connect.open_card(conn, principal.user_id, card_id, connector_id):
            raise HTTPException(409, "this Connect card is no longer open (expired, decided, or not yours)")
    # The one check with the service, holding no database connection (it can take up to 15 s).
    outcome, problem = "accepted", None
    try:
        await connect.validate(request.app.state.outside_http, entry, key)
    except connect.KeyRefused:
        outcome, problem = "refused", (422, f"{entry['name']} refused this key; nothing was stored")
    except connect.CheckFailed:
        outcome, problem = "check_failed", (502, f"{entry['name']} could not be reached to check this key; nothing "
                                                 "was stored")
    async with pool.connection() as conn:
        if problem:
            await audit.record(conn, action="connect.key", outcome=outcome, actor_user_id=principal.user_id,
                               device_id=principal.device_id, target=str(card_id),
                               detail={"connector": connector_id})
            await conn.commit()  # the refusal's audit row stays although the request fails
            raise HTTPException(*problem)
        stored = False
        try:
            async with conn.transaction():
                card = await connect.open_card(conn, principal.user_id, card_id, connector_id, lock=True)
                if not card:
                    raise HTTPException(409, "this Connect card is no longer open (expired, decided, or not yours)")
                await proposal_routes.consume_card(conn, principal, card)
                last4 = await connect.save_key(conn, settings, principal.user_id, connector_id, key)
                stored = True
                await audit.record(conn, action="connect.key", outcome="connected", actor_user_id=principal.user_id,
                                   device_id=principal.device_id, target=str(card_id),
                                   detail={"connector": connector_id})
        except BaseException:
            if stored:  # the file was written but the transaction did not commit: no key without its row
                connect._shred(connect.key_path(settings, connector_id, principal.user_id))
            raise
    return {"ok": True, "connector": connector_id, "connected": True, "last4": last4}


@router.delete("/{connector_id}")
async def disconnect(connector_id: str, request: Request, principal: Principal = Depends(owner)):
    _require_verified(principal)
    _entry(request, connector_id)
    async with request.app.state.pool.connection() as conn:
        was = await connect.disconnect(conn, request.app.state.settings, principal.user_id, connector_id)
        await audit.record(conn, action="connect.disconnect", outcome="disconnected" if was else "not_connected",
                           actor_user_id=principal.user_id, device_id=principal.device_id,
                           detail={"connector": connector_id})
    return {"ok": True, "connector": connector_id, "was_connected": was}
