"""/api/v2/documents: each person's Documents store in the app (list/search, read, write, version history, delete and
"written by me"). Saves here are source 'app'. Another person's or a deleted document is a 404.

Release 3.4 (spec 18.4): members keep their own documents here as owners do. An owner tags their documents with a
venture (PATCH venture_id; null clears) and may list only their saved ventures' (mine=1). A member also lists and
reads the owners' trusted documents of their ventures (`shared: true`, read only); changing one, reading its versions,
or reading any other existing document that is not theirs is a 403 audited as scope.denied. An outside-hosted member
gets no documents at all (Ruling C, spec 18.0): every route here refuses it. "Written by me" stays owner-only."""
from contextlib import asynccontextmanager
from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import audit, documents, memvault, scope
from ..auth import Principal
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2/documents")


class DocumentIn(BaseModel):
    title: str = Field(max_length=2000)
    body: str = ""  # size is checked in UTF-8 bytes by the store (413 when over)
    channel_id: UUID | None = None


class DocumentPatch(BaseModel):
    title: str | None = Field(default=None, max_length=2000)
    body: str | None = None
    venture_id: UUID | None = None  # owners only; given as null it clears the tag
    expected_version: int = Field(ge=1)


class MineIn(BaseModel):
    expected_version: int = Field(ge=1)  # the version the owner read: a newer one is a 409, nothing cleared


def _not_found() -> HTTPException:
    return HTTPException(404, "document not found")


async def reader(request: Request, principal: Principal = Depends(signed_in)) -> Principal:
    """signed_in, except that an outside-hosted account (the webhook agent, spec 18.0) gets no documents at all, not even their
    own: every documents route refuses it (403, audited as scope.denied). Decided on a connection that is released
    before the refusal is written (scope.deny takes its own)."""
    if principal.role != "owner":
        pool = request.app.state.pool
        async with pool.connection() as conn:
            viewer = await scope.viewer_for(conn, principal)
        if viewer.outside_hosted:
            await scope.deny(pool, viewer, what="document", target=_target(request.path_params.get("doc_id")))
    return principal


def _target(raw) -> str:
    """The audit target of a refused documents request: a document id only when it is one (never the URL's text)."""
    if raw is None:
        return "documents"
    try:
        return str(UUID(str(raw)))
    except ValueError:
        return "invalid id"


class _Refuse(Exception):
    """A member asked for an existing document that is not theirs: refused once the route's connection is released
    (_doc_conn), so a refusal never holds two pool connections."""

    def __init__(self, viewer: scope.Viewer, doc_id: UUID):
        super().__init__("refused")
        self.viewer, self.doc_id = viewer, doc_id


@asynccontextmanager
async def _doc_conn(request: Request):
    """The route's pool connection; a _Refuse raised inside becomes scope.deny after the connection is back."""
    pool = request.app.state.pool
    try:
        async with pool.connection() as conn:
            yield conn
    except _Refuse as refusal:
        await scope.deny(pool, refusal.viewer, what="document", target=str(refusal.doc_id))


async def _not_yours(conn, principal: Principal, doc_id: UUID) -> NoReturn:
    """Not the caller's own document: for a member, an existing one is refused (_Refuse: 403 and one scope.denied
    row, written after the connection is released); anything else is a 404."""
    if principal.role != "owner" and await documents.exists(conn, doc_id):
        raise _Refuse(await scope.viewer_for(conn, principal), doc_id)
    raise _not_found()


async def _hook(request: Request, principal: Principal, doc_id) -> None:
    """The memory vault is the orchestrator's, so owners' documents only (after the commit; never raises)."""
    if principal.role == "owner":
        await memvault.hook(request.app.state.pool, principal.user_id, "document", doc_id)


async def _audit(conn, principal: Principal, action: str, doc: dict, outcome: str = "ok", **detail) -> None:
    """Never the body: only the id, version and what kind of change."""
    await audit.record(conn, action=action, outcome=outcome, actor_user_id=principal.user_id,
                       device_id=principal.device_id, target=doc["id"], detail=detail)


async def _conflict(conn, principal: Principal, action: str, doc_id: UUID, expected: int,
                    exc: documents.VersionConflict) -> JSONResponse:
    """409 with the current version, title and body; audited without the text."""
    await _audit(conn, principal, action, {"id": str(doc_id)}, outcome="conflict", expected_version=expected,
                 current_version=exc.current["current_version"])
    return JSONResponse(exc.current, status_code=409)


@router.get("")
async def list_documents(request: Request, q: str = "", channel_id: UUID | None = None, limit: int = 20,
                         mine: bool = False, principal: Principal = Depends(reader)):
    async with request.app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        shared = viewer.venture_ids if not viewer.is_owner else None  # outside-hosted never gets here (reader)
        own_filter = viewer.venture_ids if viewer.is_owner and scope.filtering(viewer, mine) else None
        data = await documents.search(conn, principal.user_id, q[:200], limit=limit, channel_id=channel_id,
                                      shared_ventures=shared, ventures=own_filter)
    return {"data": data, "mine_hint": scope.mine_hint(viewer, mine)}


@router.post("")
async def create_document(body: DocumentIn, request: Request, principal: Principal = Depends(reader)):
    async with request.app.state.pool.connection() as conn:
        try:
            doc = await documents.create(conn, principal.user_id, title=body.title, body=body.body, source="app",
                                         untrusted=False, channel_id=body.channel_id)
        except documents.DocumentTooLarge as exc:
            raise HTTPException(413, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        await _audit(conn, principal, "document.create", doc, version=1, source="app")
    await _hook(request, principal, doc["id"])  # after the commit
    return doc


@router.get("/{doc_id}")
async def read_document(doc_id: UUID, request: Request, section: int | None = None,
                        principal: Principal = Depends(reader)):
    async with _doc_conn(request) as conn:
        try:
            try:
                return {**await documents.get(conn, principal.user_id, doc_id, section=section), "shared": False}
            except documents.DocumentNotFound:
                if principal.role == "owner":
                    raise
                viewer = await scope.viewer_for(conn, principal)
                if viewer.outside_hosted:
                    raise
                return await documents.shared_get(conn, principal.user_id, doc_id, viewer.venture_ids,
                                                  section=section)
        except documents.DocumentNotFound:
            await _not_yours(conn, principal, doc_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None


@router.patch("/{doc_id}")
async def update_document(doc_id: UUID, body: DocumentPatch, request: Request,
                          principal: Principal = Depends(reader)):
    tag = "venture_id" in body.model_fields_set
    if tag and principal.role != "owner":
        raise HTTPException(422, "only an owner tags a document with a venture")
    text = body.title is not None or body.body is not None
    if not tag and not text:
        raise HTTPException(422, "nothing to change: give a title, a body or a venture")
    async with _doc_conn(request) as conn:
        try:
            async with conn.transaction():
                if tag:  # first, at the version read; it makes no new version
                    doc = await documents.set_venture(conn, principal.user_id, doc_id, body.venture_id,
                                                      expected_version=body.expected_version)
                if text:
                    doc = await documents.update(conn, principal.user_id, doc_id, title=body.title, body=body.body,
                                                 expected_version=body.expected_version, source="app",
                                                 untrusted=False)
        except documents.DocumentNotFound:
            await _not_yours(conn, principal, doc_id)
        except documents.VersionConflict as exc:
            return await _conflict(conn, principal, "document.update", doc_id, body.expected_version, exc)
        except documents.DocumentTooLarge as exc:
            raise HTTPException(413, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if tag:
            await _audit(conn, principal, "document.venture", doc, venture_id=doc["venture_id"])
        if text:
            await _audit(conn, principal, "document.update", doc, version=doc["version"], source="app")
    await _hook(request, principal, doc["id"])
    return doc


@router.delete("/{doc_id}")
async def delete_document(doc_id: UUID, request: Request, principal: Principal = Depends(reader)):
    async with _doc_conn(request) as conn:
        try:
            await documents.delete(conn, principal.user_id, doc_id)
        except documents.DocumentNotFound:
            await _not_yours(conn, principal, doc_id)
        await _audit(conn, principal, "document.delete", {"id": str(doc_id)})
    await _hook(request, principal, doc_id)  # the note goes now
    return {"deleted": True}


@router.get("/{doc_id}/versions")
async def document_versions(doc_id: UUID, request: Request, principal: Principal = Depends(reader)):
    async with _doc_conn(request) as conn:
        try:
            return {"data": await documents.versions(conn, principal.user_id, doc_id)}
        except documents.DocumentNotFound:
            await _not_yours(conn, principal, doc_id)


@router.get("/{doc_id}/versions/{version}")
async def document_version(doc_id: UUID, version: int, request: Request, principal: Principal = Depends(reader)):
    async with _doc_conn(request) as conn:
        try:
            return await documents.version_body(conn, principal.user_id, doc_id, version)
        except documents.DocumentNotFound:
            if principal.role != "owner":  # not their document at all: refused like any other read
                try:
                    await documents.get(conn, principal.user_id, doc_id)
                except documents.DocumentNotFound:
                    await _not_yours(conn, principal, doc_id)
            raise HTTPException(404, "version not found") from None


@router.post("/{doc_id}/mine")
async def mark_mine(doc_id: UUID, body: MineIn, request: Request, principal: Principal = Depends(owner)):
    """"Written by me": clears the untrusted flag on the version the owner saw (expected_version; a newer one is a
    409 with the current text). Needs a passkey confirmation in the last 10 minutes."""
    async with request.app.state.pool.connection() as conn:
        try:  # an unknown document is a 404 before the step-up question
            await documents.get(conn, principal.user_id, doc_id)
        except documents.DocumentNotFound:
            raise _not_found() from None
        if not principal.verified:
            raise HTTPException(401, {"step_up_required": True,
                                      "message": "confirm with your passkey first (valid for 10 minutes)"})
        try:
            doc = await documents.mark_mine(conn, principal.user_id, doc_id, expected_version=body.expected_version)
        except documents.DocumentNotFound:
            raise _not_found() from None
        except documents.VersionConflict as exc:
            return await _conflict(conn, principal, "document.mine", doc_id, body.expected_version, exc)
        await _audit(conn, principal, "document.mine", doc, version=doc["version"])
    await _hook(request, principal, doc["id"])
    return doc
