"""/api/v2/automations (Settings -> Automations: pause the 07:00 morning plan, the 18:00 evening report or the
Friday 17:00 weekly review; Release 3.5 Task 3: try a failed morning plan again, once) and /api/v2/playbooks (read
only: a playbook changes only through an approved `playbook` card). Per person; writes need the usual x-uacc-request
+ exact Origin (main.harden)."""
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool

from .. import audit, daily_runs, playbooks
from ..auth import Principal
from .deps import owner

router = APIRouter()


class PauseIn(BaseModel):
    name: Literal["morning_plan", "evening_report", "weekly_review"]
    paused: StrictBool


class RerunIn(BaseModel):
    name: Literal["morning_plan"]


def _enabled(request: Request) -> bool:
    return bool(getattr(request.app.state.settings, "automations_enabled", False))


async def _one(conn, request: Request, user_id, name: str) -> dict:
    a = daily_runs.AUTOMATIONS[name]
    return {"name": name, "label": a["label"], "at": a["at"], "cutoff": a["cutoff"],
            "paused": await daily_runs.is_paused(conn, user_id, name),
            # the scheduler's clock: "Try again" is offered by the same time rerun() checks
            "last_run": await daily_runs.last_run(conn, user_id, name, now=request.app.state.scheduler.now(),
                                                  enabled=_enabled(request))}


@router.get("/api/v2/automations")
async def automations(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        data = [await _one(conn, request, principal.user_id, n) for n in daily_runs.AUTOMATIONS]
    return {"enabled": _enabled(request), "data": data}


@router.patch("/api/v2/automations")
async def pause(body: PauseIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await daily_runs.set_paused(conn, principal.user_id, body.name, body.paused)
        await audit.record(conn, action="automation.pause" if body.paused else "automation.resume", outcome="ok",
                           actor_user_id=principal.user_id, device_id=principal.device_id, target=body.name)
        return await _one(conn, request, principal.user_id, body.name)


@router.post("/api/v2/automations/rerun", status_code=202)
async def rerun(body: RerunIn, request: Request, principal: Principal = Depends(owner)):
    """Today's failed morning plan once more, before 12:00 (Scheduler.rerun makes every check, atomically)."""
    refusal = await request.app.state.scheduler.rerun(body.name, principal.user_id)
    async with request.app.state.pool.connection() as conn:
        await audit.record(conn, action="automation.rerun", outcome="ok" if refusal is None else "refused",
                           actor_user_id=principal.user_id, device_id=principal.device_id, target=body.name,
                           detail=None if refusal is None else {"reason": refusal})
    if refusal is not None:
        return JSONResponse(status_code=409, content={"message": refusal})
    return {"started": True}


@router.get("/api/v2/playbooks")
async def list_playbooks(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        return {"data": await playbooks.listing(conn, principal.user_id, request.app.state.registry)}
