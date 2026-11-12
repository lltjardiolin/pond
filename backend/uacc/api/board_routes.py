"""/api/v2/board (the "What's happening" board: one card per main agent with its three indicators, from stored data
only, no model call), /api/v2/tasks/{id}/confirm (the owner's Confirm done / Not done: the only owner path to
"confirmed"; no tool reaches it) and /api/v2/tasks/{id}/ask-status (the fixed status request, same gates as
request_from_agent). Each person sees and acts on only their own orchestrator instructions: anything else is a 404."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import board, memvault, reminders
from ..agent_tools import TermsUnreadable
from ..auth import Principal
from .deps import current_principal, owner

router = APIRouter(prefix="/api/v2")


@router.get("/board")
async def get_board(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        return await board.build(conn, request.app.state.registry, principal.user_id, reminders.now())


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
