"""/api/v2/automations (Settings -> Automations: pause the 07:00 morning plan or the 18:00 evening report) and
/api/v2/playbooks (read only: a playbook changes only through an approved `playbook` card). Per person; writes need
the usual x-uacc-request + exact Origin (main.harden)."""
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, StrictBool

from .. import audit, daily_runs, playbooks
from ..auth import Principal
from .deps import current_principal, owner

router = APIRouter()


class PauseIn(BaseModel):
    name: Literal["morning_plan", "evening_report"]
    paused: StrictBool


async def _one(conn, user_id, name: str) -> dict:
    a = daily_runs.AUTOMATIONS[name]
    return {"name": name, "label": a["label"], "at": a["at"], "cutoff": a["cutoff"],
            "paused": await daily_runs.is_paused(conn, user_id, name),
            "last_run": await daily_runs.last_run(conn, user_id, name)}


@router.get("/api/v2/automations")
async def automations(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        data = [await _one(conn, principal.user_id, n) for n in daily_runs.AUTOMATIONS]
    return {"enabled": bool(getattr(request.app.state.settings, "automations_enabled", False)), "data": data}


@router.patch("/api/v2/automations")
async def pause(body: PauseIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await daily_runs.set_paused(conn, principal.user_id, body.name, body.paused)
        await audit.record(conn, action="automation.pause" if body.paused else "automation.resume", outcome="ok",
                           actor_user_id=principal.user_id, device_id=principal.device_id, target=body.name)
        return await _one(conn, principal.user_id, body.name)


@router.get("/api/v2/playbooks")
async def list_playbooks(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        return {"data": await playbooks.listing(conn, principal.user_id, request.app.state.registry)}
