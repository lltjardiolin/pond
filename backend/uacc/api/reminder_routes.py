"""/api/v2/reminders (the owner's own reminders: list, add, edit, delete, done, snooze) and /api/v2/tasks/{id}/snooze
(tracker items). Every reminder is the signed-in person's own: someone else's or a deleted one is a 404."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import audit, reminders
from ..auth import Principal
from .deps import current_principal, owner
from .proposal_routes import SnoozeIn

router = APIRouter(prefix="/api/v2")


class ReminderIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    due_at: str | None = Field(default=None, max_length=40)  # same forms as create_reminder; none = next 09:00


class ReminderPatch(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=500)
    due_at: str | None = Field(default=None, min_length=1, max_length=40)


def _not_found() -> HTTPException:
    return HTTPException(404, "reminder not found")


def _not_open() -> HTTPException:
    return HTTPException(409, "this reminder is not open")


@router.get("/reminders")
async def list_reminders(request: Request, status: Literal["open", "done", "all"] = "open",
                         principal: Principal = Depends(current_principal)):
    now = reminders.now()
    async with request.app.state.pool.connection() as conn:
        rows = await reminders.list_for(conn, principal.user_id, status)
    return {"data": [reminders.out(r, now) for r in rows]}


@router.post("/reminders")
async def add_reminder(body: ReminderIn, request: Request, principal: Principal = Depends(current_principal)):
    now = reminders.now()
    try:
        due = reminders.parse_due(body.due_at, now)
        text = reminders.clean_text(body.text)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await reminders.create(conn, principal.user_id, text, due)
        await audit.record(conn, action="reminder.create", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]), detail={"due_at": due.isoformat()})
    return reminders.out(row, now)


@router.patch("/reminders/{reminder_id}")
async def edit_reminder(reminder_id: UUID, body: ReminderPatch, request: Request,
                        principal: Principal = Depends(current_principal)):
    now = reminders.now()
    try:
        due = reminders.parse_due(body.due_at, now) if body.due_at is not None else None
        if body.text is not None:
            reminders.clean_text(body.text)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        try:
            row = await reminders.update(conn, principal.user_id, reminder_id, text=body.text, due_at=due)
        except reminders.NotFound:
            raise _not_found() from None
        except reminders.NotOpen:
            raise _not_open() from None
    return reminders.out(row, now)


@router.delete("/reminders/{reminder_id}")
async def delete_reminder(reminder_id: UUID, request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        try:
            await reminders.delete(conn, principal.user_id, reminder_id)
        except reminders.NotFound:
            raise _not_found() from None
        await audit.record(conn, action="reminder.delete", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(reminder_id))
    return {"deleted": True}


@router.post("/reminders/{reminder_id}/done")
async def reminder_done(reminder_id: UUID, request: Request, principal: Principal = Depends(current_principal)):
    now = reminders.now()
    async with request.app.state.pool.connection() as conn, conn.transaction():
        try:
            row = await reminders.mark_done(conn, principal.user_id, reminder_id, now)
        except reminders.NotFound:
            raise _not_found() from None
        except reminders.NotOpen:
            raise _not_open() from None
    return reminders.out(row, now)


@router.post("/reminders/{reminder_id}/snooze")
async def reminder_snooze(reminder_id: UUID, body: SnoozeIn, request: Request,
                          principal: Principal = Depends(current_principal)):
    now = reminders.now()
    try:
        until = reminders.snooze_until(body.until, now)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        try:
            row = await reminders.snooze(conn, principal.user_id, reminder_id, until)
        except reminders.NotFound:
            raise _not_found() from None
        except reminders.NotOpen:
            raise _not_open() from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    return reminders.out(row, now)


@router.post("/tasks/{task_id}/snooze")
async def task_snooze(task_id: UUID, body: SnoozeIn, request: Request, principal: Principal = Depends(owner)):
    """Snooze a tracker item: it leaves "Waiting for you" (catch me up) until then."""
    now = reminders.now()
    try:
        until = reminders.snooze_until(body.until, now)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "update tasks set snoozed_until = %s where id = %s and owner_user_id = %s "
            "returning id, integration_id, profile_key", (until, task_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "task not found")
        await audit.record(conn, action="task.snooze", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, integration_id=row["integration_id"],
                           profile_key=row["profile_key"], target=str(task_id), detail={"until": until.isoformat()})
    return {"ok": True, "id": str(task_id), "snoozed_until": until}
