"""/api/v2/connections: the connector's consent and connection list on the tailnet app (Settings -> Connections and
/connect?req=<id>). A pending request is unbound: any owner sees it, and the one who approves it (with the 10-minute
passkey step-up) owns the connection. As with cards, a passkey added in the last 24 h cannot approve (403). A decided
request cannot be decided again; another person's connection is a 404. Revoke is instant (it also stops the
connection's ask tool questions) and needs no step-up."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import connector_auth as ca
from ..auth import Principal
from .deps import owner

router = APIRouter(prefix="/api/v2/connections")


def _not_found() -> HTTPException:
    return HTTPException(404, "connection request not found or expired")


def _decided(exc: ca.RequestDecided) -> HTTPException:
    """409 with how and when it was answered (server time), so the consent page can say "Approved at 3:12 PM"."""
    return HTTPException(409, {"message": "this connection request was already answered", **exc.view()})


@router.get("")
async def list_connections(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        return {"data": await ca.list_connections(conn, principal.user_id), "pending": await ca.list_pending(conn)}


@router.get("/pending/{req_id}")
async def get_pending(req_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            return await ca.get_request(conn, req_id)
        except ca.RequestNotFound:
            raise _not_found() from None
        except ca.RequestDecided as exc:
            raise _decided(exc) from None


@router.post("/pending/{req_id}/approve")
async def approve(req_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:  # an unknown or answered request is a 404/409 before the step-up question
            await ca.get_request(conn, req_id)
        except ca.RequestNotFound:
            raise _not_found() from None
        except ca.RequestDecided as exc:
            raise _decided(exc) from None
        try:  # the card rule (a passkey under 24 h old cannot approve), before the step-up question too
            await ca.check_device(conn, principal.device_id)
        except ca.DeviceRefused as exc:
            raise HTTPException(403, str(exc)) from None
        if not principal.verified:
            raise HTTPException(401, {"step_up_required": True,
                                      "message": "confirm with your passkey first (valid for 10 minutes)"})
        try:
            async with conn.transaction():
                return await ca.approve(conn, req_id, user_id=principal.user_id, device_id=principal.device_id)
        except ca.DeviceRefused as exc:
            raise HTTPException(403, str(exc)) from None
        except ca.RequestNotFound:
            raise _not_found() from None
        except ca.RequestDecided as exc:
            raise _decided(exc) from None


@router.post("/pending/{req_id}/deny")
async def deny(req_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            async with conn.transaction():
                decided_at = await ca.deny(conn, req_id, user_id=principal.user_id, device_id=principal.device_id)
        except ca.RequestNotFound:
            raise _not_found() from None
        except ca.RequestDecided as exc:
            raise _decided(exc) from None
    return {"ok": True, "decided_at": decided_at}


@router.delete("/{connection_id}")
async def revoke(connection_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        done = await ca.revoke_own(conn, principal.user_id, connection_id, device_id=principal.device_id)
    if not done:
        raise HTTPException(404, "connection not found")
    return {"ok": True}
