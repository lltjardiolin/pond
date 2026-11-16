"""/api/v2/ideas (Release 3.4, spec 18.2): the Ideas list. Owners read and change every idea; the owner's own adds here are
saved and confirmed at once. A member reads only the confirmed ideas of their ventures (an idea with no venture is
owner-only); the outside-hosted account (the webhook agent, spec 18.0) gets no Ideas at all: a 403 and one `scope.denied` row, as
with Leads (the listing's outside-hosted filter stays as defence in depth). A bad field is a 422 with the rule's text (an amount included); a linked document must be the
owner's own; only a pending idea is ever deleted."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import ideas, scope
from ..auth import Principal
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2/ideas")

Kind = Literal["money", "webapp"]
Status = Literal["active", "parked", "done"]


class IdeaIn(BaseModel):
    title: str = Field(max_length=400)
    kind: Kind
    next_step: str = Field(default="", max_length=1000)
    venture_id: UUID | None = None
    document_id: UUID | None = None


class IdeaPatch(BaseModel):
    title: str | None = Field(default=None, max_length=400)
    kind: Kind | None = None
    next_step: str | None = Field(default=None, max_length=1000)
    venture_id: UUID | None = None  # given as null it clears the venture
    document_id: UUID | None = None  # given as null it clears the link
    status: Status | None = None


def _refused(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(404, "idea not found")
    if isinstance(exc, ideas.IdeaInvalid):
        return HTTPException(422, str(exc))
    return HTTPException(409, str(exc))  # IdeaConflict


@router.get("")
async def list_ideas(request: Request, status: Status | None = None, venture: UUID | None = None, mine: bool = False,
                     principal: Principal = Depends(signed_in)):
    pool = request.app.state.pool
    async with pool.connection() as conn:  # decide, then leave: scope.deny takes a connection of its own
        viewer = await scope.viewer_for(conn, principal)
        rows = None if viewer.outside_hosted else await ideas.listing(
            conn, viewer, status=status, venture_id=venture, include_pending=viewer.is_owner, mine=mine)
    if rows is None:  # final review I-1: the outside-hosted account (the webhook agent) gets no Ideas at all, as with Leads
        await scope.deny(pool, viewer, what="idea", target="ideas")
    return {"ideas": rows, "mine_hint": scope.mine_hint(viewer, mine)}


@router.post("")
async def create_idea(body: IdeaIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            idea = await ideas.save(conn, principal.user_id, body.model_dump(), pending=False)
        except ideas.IdeaInvalid as exc:
            raise _refused(exc) from None
    return {"idea": idea}


@router.patch("/{idea_id}")
async def update_idea(idea_id: UUID, body: IdeaPatch, request: Request, principal: Principal = Depends(owner)):
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    if not changes:
        raise HTTPException(422, "nothing to change")
    async with request.app.state.pool.connection() as conn:
        try:
            idea = await ideas.update(conn, principal.user_id, idea_id, changes)
        except (LookupError, ideas.IdeaInvalid, ideas.IdeaConflict) as exc:
            raise _refused(exc) from None
    return {"idea": idea}


@router.post("/{idea_id}/confirm")
async def confirm_idea(idea_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            idea = await ideas.confirm(conn, principal.user_id, idea_id)
        except (LookupError, ideas.IdeaConflict) as exc:
            raise _refused(exc) from None
    return {"idea": idea}


@router.delete("/{idea_id}")
async def discard_idea(idea_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Pending ideas only (the owner did not want it); a confirmed idea is set to done or parked instead (409)."""
    async with request.app.state.pool.connection() as conn:
        try:
            await ideas.discard(conn, principal.user_id, idea_id)
        except (LookupError, ideas.IdeaConflict) as exc:
            raise _refused(exc) from None
    return {"ok": True}
