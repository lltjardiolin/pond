"""/api/v2/ventures (Settings -> Ventures, Release 3.3): the instance-wide list of ventures with their main agents and
mail addresses. Owners read and change it; a member reads only their own ventures (Release 3.4). A conflict (agent
or address already mapped elsewhere, or the title taken) or a bad title is a 422 with the reason; the audit trail
records ids and counts only."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import scope, ventures
from ..auth import Principal
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2/ventures")


class VentureIn(BaseModel):
    title: str = Field(max_length=60)
    agent_keys: list[str] = Field(default_factory=list, max_length=ventures.MAX_AGENTS)
    mail_addresses: list[str] = Field(default_factory=list, max_length=ventures.MAX_ADDRESSES)
    position: int | None = Field(default=None, ge=0, le=10_000)


class VenturePatch(BaseModel):
    title: str | None = Field(default=None, max_length=60)
    agent_keys: list[str] | None = Field(default=None, max_length=ventures.MAX_AGENTS)
    mail_addresses: list[str] | None = Field(default=None, max_length=ventures.MAX_ADDRESSES)
    position: int | None = Field(default=None, ge=0, le=10_000)


@router.get("")
async def list_ventures(request: Request, mine: bool = False, principal: Principal = Depends(signed_in)):
    """Owners see the whole list with the mail addresses (each venture's, their own accounts and the unmapped ones);
    mine=1 shows only their saved ventures. A member (Release 3.4) gets only their own active ventures and those
    ventures' agents: no addresses (a count), no archived ones, no unmapped, no edit controls."""
    registry = request.app.state.registry
    is_owner = principal.role == "owner"
    async with request.app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        rows = await ventures.listing(conn, include_archived=True)
        own = [r["address"].lower() for r in await (await conn.execute(
            "select address from mail_accounts where user_id = %s order by created_at",
            (principal.user_id,))).fetchall()] if is_owner else []
    active = [r for r in rows if r["archived_at"] is None]
    mains = ventures.main_agent_keys(registry)
    mapped_addresses = {a for r in active for a in r["mail_addresses"]}
    agents = sorted(({"agent_key": k, "agent": name} for k, name in mains.items()), key=lambda a: a["agent"].lower())

    def shown(r: dict) -> dict:
        return {**r, "mail_addresses": list(r["mail_addresses"]) if is_owner else [],
                "mail_accounts": len(r["mail_addresses"])}

    if not is_owner:
        return {"ventures": [shown(r) for r in active if scope.venture_visible(viewer, r["id"])],
                "archived": [], "agents": [a for a in agents if a["agent_key"] in viewer.agent_keys],
                "addresses": [], "can_edit": False}
    return {"ventures": [shown(r) for r in active if scope.venture_shown(viewer, r["id"], mine=mine)],
            "mine_hint": scope.mine_hint(viewer, mine),
            "archived": sorted((shown(r) for r in rows if r["archived_at"] is not None),
                               key=lambda r: r["archived_at"], reverse=True),
            "agents": agents, "addresses": own, "can_edit": is_owner,
            # every main agent counts, the planner included (they are a normal agent of one venture, the operator)
            "unmapped": {"agents": ventures.unmapped_agent_keys(active, registry),
                         "addresses": [a for a in own if a not in mapped_addresses]}}


async def _save(request: Request, principal: Principal, venture_id: UUID | None, data: dict) -> dict:
    async with request.app.state.pool.connection() as conn:
        try:
            v = await ventures.save(conn, principal, venture_id, data, registry=request.app.state.registry)
        except LookupError:
            raise HTTPException(404, "venture not found") from None
        except ventures.VentureInvalid as exc:
            raise HTTPException(422, str(exc)) from None
    return {"venture": v}


@router.post("")
async def create_venture(body: VentureIn, request: Request, principal: Principal = Depends(owner)):
    return await _save(request, principal, None, body.model_dump(exclude_none=True))


@router.patch("/{venture_id}")
async def update_venture(venture_id: UUID, body: VenturePatch, request: Request,
                         principal: Principal = Depends(owner)):
    return await _save(request, principal, venture_id, body.model_dump(exclude_none=True))


@router.post("/{venture_id}/archive")
async def archive_venture(venture_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            v = await ventures.archive(conn, principal, venture_id)
        except LookupError:
            raise HTTPException(404, "venture not found") from None
    return {"venture": v}


@router.post("/{venture_id}/restore")
async def restore_venture(venture_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Un-archive: refused (422) when an active venture has the same title (any case), or one of its agents or
    addresses."""
    async with request.app.state.pool.connection() as conn:
        try:
            v = await ventures.restore(conn, principal, venture_id, registry=request.app.state.registry)
        except LookupError:
            raise HTTPException(404, "venture not found") from None
        except ventures.VentureInvalid as exc:
            raise HTTPException(422, str(exc)) from None
    return {"venture": v}
