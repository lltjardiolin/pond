"""/api/v2/leads (Release 3.4, spec 18.1): the Leads list. Owners read and change every lead; the owner's own adds here are
source `owner`, saved and confirmed at once. A member reads only the confirmed leads of their ventures, without the
address; a direct read of another venture's, an untagged or a pending lead is a 403 audited as scope.denied, and an
outside-hosted account (the webhook agent, spec 18.0) gets no lead at all. A bad field is a 422 with the rule's text, a duplicate
name and company a 409 naming the existing lead; only a pending lead is ever deleted. "Save as lead?" on a Mail thread
(`POST /from-mail`) takes the address and the venture from the thread itself, never from the request."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .. import agent_tools, leads, scope
from ..connectors import apollo
from ..auth import Principal
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2/leads")

Status = Literal["active", "won", "lost", "parked"]


class LeadIn(BaseModel):
    name: str = Field(max_length=200)
    company: str = Field(default="", max_length=400)
    venture_id: UUID | None = None
    next_step: str = Field(default="", max_length=1000)
    email: str | None = Field(default=None, max_length=400)
    status: Status = "active"


class FromMailIn(BaseModel):
    """Only what the owner confirms: the name and company (prefilled from the thread's hints) and a next step. Any other
    field (an address, a venture) is ignored: those come from the thread."""
    account_id: UUID
    thread_key: str = Field(min_length=1, max_length=64)
    name: str = Field(max_length=200)
    company: str = Field(default="", max_length=400)
    next_step: str = Field(default="", max_length=1000)


class FromApolloIn(BaseModel):
    """Release 3.4 Task 12: "Save as lead" on one row of Apollo results in an orchestrator answer. The owner confirms the name and
    company (prefilled from the row); the Apollo id comes from the turn's own A: citation, never from the request."""
    turn_id: UUID
    citation: str = Field(pattern=r"^A:[A-Za-z0-9]{1,64}$")
    name: str = Field(max_length=200)
    company: str = Field(default="", max_length=400)
    venture_id: UUID | None = None
    next_step: str = Field(default="", max_length=1000)


class LeadPatch(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    company: str | None = Field(default=None, max_length=400)
    venture_id: UUID | None = None  # given as null it clears the venture
    next_step: str | None = Field(default=None, max_length=1000)
    status: Status | None = None


def _refused(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(404, "lead not found")
    if isinstance(exc, leads.LeadInvalid):
        return HTTPException(422, str(exc))
    return HTTPException(409, str(exc))  # LeadDuplicate, LeadConflict


@router.get("")
async def list_leads(request: Request, status: Status | None = None, venture: UUID | None = None,
                     stale_days: int | None = Query(default=None, ge=1, le=3650), mine: bool = False,
                     principal: Principal = Depends(signed_in)):
    pool = request.app.state.pool
    async with pool.connection() as conn:  # decide, then leave: scope.deny takes a connection of its own
        viewer = await scope.viewer_for(conn, principal)
        rows = None if viewer.outside_hosted else await leads.listing(
            conn, viewer, status=status, venture_id=venture, stale_days=stale_days,
            include_pending=viewer.is_owner, mine=mine)
    if rows is None:
        await scope.deny(pool, viewer, what="lead", target="leads")
    return {"leads": rows, "mine_hint": scope.mine_hint(viewer, mine)}


@router.get("/{lead_id}")
async def get_lead(lead_id: UUID, request: Request, principal: Principal = Depends(signed_in)):
    pool = request.app.state.pool
    async with pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        row = None if viewer.outside_hosted else await leads.row(conn, lead_id)
    if viewer.outside_hosted or (row is not None and not viewer.is_owner
                                 and (row["pending"] or not scope.venture_visible(viewer, row["venture_id"]))):
        await scope.deny(pool, viewer, what="lead", target=str(lead_id))
    if row is None:
        raise HTTPException(404, "lead not found")
    return {"lead": leads.out(row, owner=viewer.is_owner)}


@router.post("")
async def create_lead(body: LeadIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            lead = await leads.save(conn, principal.user_id, {**body.model_dump(), "source": "owner"}, pending=False)
        except (leads.LeadInvalid, leads.LeadDuplicate) as exc:
            raise _refused(exc) from None
    return {"lead": lead}


@router.post("/from-mail")
async def lead_from_mail(body: FromMailIn, request: Request, principal: Principal = Depends(owner)):
    """The owner's tap on "Save as lead?": the candidate is recomputed here (404 when the thread offers none), saved active
    with source mail, then its last contact is read from the mail dates."""
    async with request.app.state.pool.connection() as conn:
        cand = await leads.mail_candidate(conn, principal.user_id, body.account_id, body.thread_key)
        if cand is None:
            raise HTTPException(404, "this thread offers no lead")
        try:
            lead = await leads.save(conn, principal.user_id, {
                "name": body.name, "company": body.company, "next_step": body.next_step, "email": cand["email"],
                "venture_id": cand["venture"]["id"], "source": "mail"}, pending=False,
                outside_sources=["email"])  # Task 6 fix round 2: it came from a mail thread
        except (leads.LeadInvalid, leads.LeadDuplicate) as exc:
            raise _refused(exc) from None
    return {"lead": lead}


@router.post("/from-apollo")
async def lead_from_apollo(body: FromApolloIn, request: Request, principal: Principal = Depends(owner)):
    """The owner's tap on "Save as lead" under Apollo results: the row must be an A: citation of their own orchestrator turn whose
    results are still shown (not purged, under 24 hours). Saved active with source apollo and the turn's outside
    marks (apollo always, email too when the turn read mail), so it is kept from agents hosted outside the company like
    any lead from Apollo."""
    async with request.app.state.pool.connection() as conn:
        turn = await (await conn.execute(
            """select citations, tainted_by from orchestrator_turns where id = %s and user_id = %s
                  and apollo_purged_at is null
                  and created_at > now() - %s""",
            (body.turn_id, principal.user_id, apollo.PURGE_AFTER))).fetchone()
        cite = next((c for c in (turn["citations"] or []) if isinstance(c, dict) and c.get("id") == body.citation
                     and c.get("kind") == "apollo"), None) if turn else None
        if cite is None:
            raise HTTPException(404, "these Apollo results are no longer shown (they are removed after 24 hours)")
        try:
            lead = await leads.save(conn, principal.user_id, {
                "name": body.name, "company": body.company, "next_step": body.next_step, "venture_id": body.venture_id,
                "apollo_id": cite.get("apollo_id"), "source": "apollo"}, pending=False, turn_id=body.turn_id,
                # final review M-5: every outside mark of the turn (email too, if it read mail), apollo always
                outside_sources=sorted({"apollo", *agent_tools.outside_origins(
                    agent_tools.qualify(turn["tainted_by"], principal.user_id))}))
        except (leads.LeadInvalid, leads.LeadDuplicate) as exc:
            raise _refused(exc) from None
    return {"lead": lead}


@router.patch("/{lead_id}")
async def update_lead(lead_id: UUID, body: LeadPatch, request: Request, principal: Principal = Depends(owner)):
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    if not changes:
        raise HTTPException(422, "nothing to change")
    async with request.app.state.pool.connection() as conn:
        try:
            lead = await leads.update(conn, principal.user_id, lead_id, changes)
        except (LookupError, leads.LeadInvalid, leads.LeadDuplicate, leads.LeadConflict) as exc:
            raise _refused(exc) from None
    return {"lead": lead}


@router.post("/{lead_id}/confirm")
async def confirm_lead(lead_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            lead = await leads.confirm(conn, principal.user_id, lead_id)
        except (LookupError, leads.LeadConflict) as exc:
            raise _refused(exc) from None
    return {"lead": lead}


@router.delete("/{lead_id}")
async def discard_lead(lead_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Pending leads only (the owner did not want it); a confirmed lead is set to lost or parked instead (409)."""
    async with request.app.state.pool.connection() as conn:
        try:
            await leads.discard(conn, principal.user_id, lead_id)
        except (LookupError, leads.LeadConflict) as exc:
            raise _refused(exc) from None
    return {"ok": True}
