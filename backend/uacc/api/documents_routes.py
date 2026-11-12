"""/api/v2/documents: the owner's Documents store in the app (list/search, read, write, version history, delete and
"written by me"). Saves here are source 'app'. Another person's or a deleted document is a 404."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import audit, documents, memvault
from ..auth import Principal
from .deps import owner

router = APIRouter(prefix="/api/v2/documents")


class DocumentIn(BaseModel):
    title: str = Field(max_length=2000)
    body: str = ""  # size is checked in UTF-8 bytes by the store (413 when over)
    channel_id: UUID | None = None


class DocumentPatch(BaseModel):
    title: str | None = Field(default=None, max_length=2000)
    body: str | None = None
    expected_version: int = Field(ge=1)


class MineIn(BaseModel):
    expected_version: int = Field(ge=1)  # the version the owner read: a newer one is a 409, nothing cleared


def _not_found() -> HTTPException:
    return HTTPException(404, "document not found")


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
                         principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        data = await documents.search(conn, principal.user_id, q[:200], limit=limit, channel_id=channel_id)
    return {"data": data}


@router.post("")
async def create_document(body: DocumentIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            doc = await documents.create(conn, principal.user_id, title=body.title, body=body.body, source="app",
                                         untrusted=False, channel_id=body.channel_id)
        except documents.DocumentTooLarge as exc:
            raise HTTPException(413, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        await _audit(conn, principal, "document.create", doc, version=1, source="app")
    await memvault.hook(request.app.state.pool, principal.user_id, "document", doc["id"])  # after the commit
    return doc


@router.get("/{doc_id}")
async def read_document(doc_id: UUID, request: Request, section: int | None = None,
                        principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            return await documents.get(conn, principal.user_id, doc_id, section=section)
        except documents.DocumentNotFound:
            raise _not_found() from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None


@router.patch("/{doc_id}")
async def update_document(doc_id: UUID, body: DocumentPatch, request: Request,
                          principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            doc = await documents.update(conn, principal.user_id, doc_id, title=body.title, body=body.body,
                                         expected_version=body.expected_version, source="app", untrusted=False)
        except documents.DocumentNotFound:
            raise _not_found() from None
        except documents.VersionConflict as exc:
            return await _conflict(conn, principal, "document.update", doc_id, body.expected_version, exc)
        except documents.DocumentTooLarge as exc:
            raise HTTPException(413, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        await _audit(conn, principal, "document.update", doc, version=doc["version"], source="app")
    await memvault.hook(request.app.state.pool, principal.user_id, "document", doc["id"])
    return doc


@router.delete("/{doc_id}")
async def delete_document(doc_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            await documents.delete(conn, principal.user_id, doc_id)
        except documents.DocumentNotFound:
            raise _not_found() from None
        await _audit(conn, principal, "document.delete", {"id": str(doc_id)})
    await memvault.hook(request.app.state.pool, principal.user_id, "document", doc_id)  # the note goes now
    return {"deleted": True}


@router.get("/{doc_id}/versions")
async def document_versions(doc_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            return {"data": await documents.versions(conn, principal.user_id, doc_id)}
        except documents.DocumentNotFound:
            raise _not_found() from None


@router.get("/{doc_id}/versions/{version}")
async def document_version(doc_id: UUID, version: int, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        try:
            return await documents.version_body(conn, principal.user_id, doc_id, version)
        except documents.DocumentNotFound:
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
    await memvault.hook(request.app.state.pool, principal.user_id, "document", doc["id"])
    return doc
