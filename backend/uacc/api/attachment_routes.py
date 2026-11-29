"""/api/v2/chat attachments (release 3.1, spec 15.1): upload a file to a conversation (an unsent chip until a message
carries it), download the original, Remove file, and the person's storage. Owner only; another person's file or
conversation is a 404. Save to Documents (Task 3) makes an untrusted document with source 'chat'. Delete conversation
and attachment_ids on a message are in chat_routes."""
import asyncio
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .. import attachments, audit, documents, memvault, vault
from ..auth import Principal
from .deps import owner

router = APIRouter(prefix="/api/v2/chat")
BODY_BYTES = attachments.FILE_BYTES + 64 * 1024  # one file plus the multipart framing
UPLOADS = 3  # uploads handled at once: each holds ~3 copies of up to 10 MB plus its ciphertext
_upload_slots: dict = {}  # per event loop


def _uploads() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _upload_slots:
        _upload_slots[loop] = asyncio.Semaphore(UPLOADS)
    return _upload_slots[loop]


class _InMemoryParser(MultiPartParser):
    # The upload is parsed from memory and never spooled to a temporary file: no plaintext copy on disk.
    spool_max_size = BODY_BYTES


TOO_BIG = "too big (10 MB per file)"


async def _body(request: Request, max_bytes: int = BODY_BYTES, too_big: str = TOO_BIG) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise HTTPException(413, too_big)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > max_bytes:
            raise HTTPException(413, too_big)
    return bytes(body)


async def read_upload(request: Request, max_bytes: int = BODY_BYTES, too_big: str = TOO_BIG) -> attachments.Upload:
    """The one file of a multipart upload (field `file`), parsed from memory: the whole body at most `max_bytes`
    (the file plus its framing; else 413 `too_big`). Chat's attachments, a skill's import (Release 3.9)."""
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise HTTPException(422, "send the file as multipart/form-data in the field 'file'")
    body = await _body(request, max_bytes, too_big)

    async def stream():
        yield body
    try:
        parser = _InMemoryParser(request.headers, stream(), max_files=1, max_fields=4, max_part_size=4096)
        parser.spool_max_size = max(max_bytes, BODY_BYTES)  # never spooled to a temporary file
        form = await parser.parse()
    except MultiPartException as exc:
        raise HTTPException(400, str(exc)) from None
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise HTTPException(422, "send the file as multipart/form-data in the field 'file'")
    try:
        return attachments.Upload(upload.filename or "", await upload.read())
    finally:
        await upload.close()


@router.post("/conversations/{conv_id}/attachments", status_code=201)
async def upload(conv_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """One file (multipart field `file`) as an unsent chip of the conversation: {attachment} without its text.
    413 at a cap (10 MB per file, 5 files or 25 MB per message, 300 MB stored), 415 for a type that is not supported,
    bytes that are not what the extension says, or macros/embedded objects (not stored); any other file that
    cannot be read is stored with status 'unreadable'."""
    pool = request.app.state.pool
    async with pool.connection() as conn:  # a foreign or missing conversation is refused before the body is read
        conv = await (await conn.execute("select 1 from chat_conversations where id = %s and user_id = %s",
                                         (conv_id, principal.user_id))).fetchone()
    if not conv:
        raise HTTPException(404, "conversation not found")
    async with _uploads():  # bounds the memory of uploads in flight (the body is read inside)
        file = await read_upload(request)
        async with pool.connection() as conn:
            try:
                row = await attachments.store(conn, principal.user_id, conv_id, file)
            except attachments.Refused as exc:
                raise HTTPException(exc.status, exc.message) from None
            # never the file name or its text in the audit log
            await audit.record(conn, action="chat.attachment_upload", outcome=row["status"],
                               actor_user_id=principal.user_id, device_id=principal.device_id, target=str(row["id"]),
                               detail={"conversation_id": str(conv_id), "kind": row["kind"], "size": row["size"]})
    return {"attachment": attachments.public(row)}


def _disposition(mime: str, name: str) -> str:
    fallback = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else "_" for ch in name) or "file"
    how = "inline" if mime in attachments.INLINE else "attachment"
    return f"{how}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


@router.get("/attachments/{att_id}")
async def download(att_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The original, to its owner only, while it exists (410 after Remove file). Only PNG/JPEG are inline."""
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "select kind, mime, name, original_ciphertext from chat_attachments where id = %s and user_id = %s",
            (att_id, principal.user_id))).fetchone()
    if not row:
        raise HTTPException(404, "file not found")
    if row["original_ciphertext"] is None:
        raise HTTPException(410, "this file was removed")
    try:
        data = await asyncio.to_thread(vault.decrypt_bytes, row["original_ciphertext"])
    except RuntimeError:
        raise HTTPException(503, "this file cannot be decrypted") from None
    mime = row["mime"] if row["mime"] in attachments.MIME.values() else "application/octet-stream"
    if mime in ("text/markdown", "text/csv"):
        mime = "text/plain"
    return Response(data, media_type=mime, headers={
        "Content-Disposition": _disposition(mime, row["name"]),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })


@router.get("/attachments/{att_id}/text")
async def text(att_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Open text (Figma 55:6212): exactly what Claude and ChatGPT read from the file, as JSON (never HTML), to its
    owner only; it stays after Remove file. 422 for an image or a file that could not be read (no text)."""
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            f"select {attachments.PUBLIC_COLUMNS}, text from chat_attachments where id = %s and user_id = %s",
            (att_id, principal.user_id))).fetchone()
    if not row:
        raise HTTPException(404, "file not found")
    if row["kind"] in attachments.IMAGES:
        raise HTTPException(422, "an image has no text to show")
    if row["status"] == "unreadable":
        raise HTTPException(422, f"Couldn't read: {row['error'] or 'could not be read'}; there is no text to show")
    out = {"id": str(row["id"]), "name": row["name"], "kind": row["kind"], "status": row["status"],
           "summary": attachments.summary(row), "cut": row["status"] == "cut", "text": row["text"] or ""}
    return JSONResponse(out, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/attachments/{att_id}")
async def remove(att_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """An unsent chip: the row goes ({deleted: true}). A sent one: Remove file, the original goes and the chip and
    its extracted text stay ({attachment} with removed: true)."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "select id, message_id, original_deleted_at from chat_attachments where id = %s and user_id = %s "
            "for update", (att_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "file not found")
        if row["message_id"] is None:
            await conn.execute("delete from chat_attachments where id = %s", (att_id,))
            await audit.record(conn, action="chat.attachment_delete", outcome="ok", actor_user_id=principal.user_id,
                               device_id=principal.device_id, target=str(att_id))
            return {"deleted": True}
        if row["original_deleted_at"] is None:
            await conn.execute(
                """update chat_attachments set original_ciphertext = null, original_deleted_at = now()
                   where id = %s""", (att_id,))
            await audit.record(conn, action="chat.attachment_remove_file", outcome="ok",
                               actor_user_id=principal.user_id, device_id=principal.device_id, target=str(att_id))
        out = await (await conn.execute(f"select {attachments.PUBLIC_COLUMNS} from chat_attachments where id = %s",
                                        (att_id,))).fetchone()
    return {"attachment": attachments.public(out)}


@router.post("/attachments/{att_id}/save-document", status_code=201)
async def save_document(att_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Save to Documents (spec 15.1): a new document titled with the file name whose body is the extracted text,
    source 'chat', always untrusted (the orchestrator reading it taints the turn; "Written by me" clears it). Text over the
    store's 200 KB is cut to fit and ends with "[cut; the rest is not shown]", as does a file cut when it was read.
    The document as the Documents API returns it, with `similar` (near-duplicate titles). 422 for an image or a
    file that could not be read (no text)."""
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "select id, name, kind, status, error, text from chat_attachments where id = %s and user_id = %s",
            (att_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "file not found")
        try:
            body = attachments.document_body(row, documents.MAX_BODY_BYTES)
            doc = await documents.create(conn, principal.user_id, title=row["name"], body=body, source="chat",
                                         untrusted=True)
        except ValueError as exc:  # NotSavable, or a title/body the store refuses
            raise HTTPException(422, str(exc)) from None
        # never the file name or its text in the audit log
        await audit.record(conn, action="document.create", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=doc["id"],
                           detail={"version": 1, "source": "chat", "attachment_id": str(att_id)})
    await memvault.hook(request.app.state.pool, principal.user_id, "document", doc["id"])  # after the commit
    return doc


@router.get("/storage")
async def storage(request: Request, principal: Principal = Depends(owner)):
    """Bytes of stored originals of the 300 MB (Settings > Chat). `conversations`: the ten conversations holding the
    most, {id, title, used, files}, so the owner knows which to delete or clean up."""
    async with request.app.state.pool.connection() as conn:
        u = await attachments.usage(conn, principal.user_id)
        rows = await (await conn.execute(
            """select c.id, c.title, sum(a.size)::bigint as used, count(*) as files
               from chat_attachments a join chat_conversations c on c.id = a.conversation_id
               where a.user_id = %s and a.original_ciphertext is not null
               group by c.id, c.title order by used desc, c.id limit 10""", (principal.user_id,))).fetchall()
    return {"used": u["stored"], "cap": attachments.STORAGE_BYTES, "files": u["files"],
            "conversations": [{"id": str(r["id"]), "title": r["title"], "used": r["used"], "files": r["files"]}
                              for r in rows]}
