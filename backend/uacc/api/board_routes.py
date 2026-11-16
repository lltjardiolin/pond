"""/api/v2/board (the "What's happening" board: one card per main agent with its three indicators, from stored data
only, no model call), /api/v2/tasks/{id}/confirm (the owner's Confirm done / Not done: the only owner path to
"confirmed"; no tool reaches it) and /api/v2/tasks/{id}/ask-status (the fixed status request, same gates as
request_from_agent). Each owner sees and acts on only their own orchestrator instructions: anything else is a 404. A member (Release 3.4)
reads the board of their ventures' agents only and acts on nothing.
Release 3.3 Task 10: /api/v2/agents/{integration_id}/webhook-test (Test connection: a webhook agent's continuity test,
hook_routes.start_connection_test)."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import audit, board, memvault, reminders, scope
from ..agent_tools import TermsUnreadable
from ..auth import Principal
from . import hook_routes
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2")


@router.get("/board")
async def get_board(request: Request, mine: bool = False, principal: Principal = Depends(signed_in)):
    """An owner's board (mine=1: only the agents of their saved ventures); a member's: their ventures' agents only,
    read only (board.build)."""
    async with request.app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        return await board.build(conn, request.app.state.registry, viewer, reminders.now(), mine=mine)


class ConfirmIn(BaseModel):
    done: bool
    item: int | None = Field(default=None, ge=1, le=20)


@router.post("/tasks/{task_id}/confirm")
async def confirm_task(task_id: UUID, body: ConfirmIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        try:
            out = await board.confirm(conn, principal, task_id, body.done, body.item)
        except board.BoardError as exc:
            raise HTTPException(exc.status, exc.detail) from None
    # Release 3.2a: Confirm done makes the agent report VERIFIED in the vault (after the commit; never raises)
    await memvault.hook(request.app.state.pool, principal.user_id, "agent_report", task_id)
    return out


@router.post("/tasks/{task_id}/ask-status")
async def ask_status(task_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        try:
            return await board.ask_status(conn, request.app.state.registry, principal, task_id)
        except board.BoardError as exc:
            raise HTTPException(exc.status, exc.detail) from None
        except TermsUnreadable as exc:
            raise HTTPException(409, str(exc)) from None


@router.post("/agents/{integration_id}/webhook-test")
async def webhook_test(integration_id: str, request: Request, principal: Principal = Depends(owner)):
    """Test connection (spec 17.0a): owner only, with the app's own header and origin (main.harden); five fixed rounds
    to a webhook agent, the one send allowed while its send_verified is false. Refusals are audited too."""
    state = request.app.state
    try:
        async with state.pool.connection() as conn, conn.transaction():
            return await hook_routes.start_connection_test(conn, state.registry, principal, integration_id)
    except HTTPException as exc:
        async with state.pool.connection() as conn:
            await audit.record(conn, action="webhook.test", outcome="refused", actor_user_id=principal.user_id,
                               device_id=principal.device_id, integration_id=None, target=integration_id[:100],
                               detail={"status": exc.status_code})
        raise
