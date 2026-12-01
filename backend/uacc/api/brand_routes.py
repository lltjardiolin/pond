"""/api/v2/ventures/{venture_id}/brand (Release 3.10 Task 4): Settings -> Ventures -> <venture> ->
Brand. Owners only (members see nothing of brand notes or logos). PUT is the owner's own words: saved directly, no card,
no mark (memvault.looks_secret checked). The logo is one PNG or JPG of at most 2 MB, parsed from memory, sniffed,
sealed, and served inline with no caching. Audit rows carry the venture id and a logo's size only (uacc.brand)."""
import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .. import brand, vault
from ..auth import Principal
from .attachment_routes import _uploads, read_upload
from .deps import owner

router = APIRouter(prefix="/api/v2/ventures/{venture_id}/brand")
LOGO_BODY = brand.LOGO_BYTES + 64 * 1024  # the logo plus the multipart framing


class NoteIn(BaseModel):
    text: str = Field(max_length=20_000)  # the 4,000-character rule answers in its own words (brand.check_text)


async def _venture(conn, venture_id: UUID) -> dict:
    v = await (await conn.execute("select id, slug, title, agent_keys from ventures where id = %s "
                                  "and archived_at is null", (venture_id,))).fetchone()
    if v is None:
        raise HTTPException(404, "venture not found")
    return {**v, "id": str(v["id"])}


def _out(row: dict | None, agent: str | None) -> dict:
    has_text = bool(row and row["text"])
    return {"text": row["text"] if row else "", "written_by": brand.written_by(row, agent),
            "outside": has_text and bool(row["outside_sources"]),
            "updated_at": row["updated_at"].isoformat() if has_text else None, "stale": brand.is_stale(row),
            "agent": agent, "logo": brand.logo_info(row)}


@router.get("")
async def get_brand(venture_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        v = await _venture(conn, venture_id)
        row = await brand.note(conn, v["id"])
        agent = await brand.main_agent_name(conn, request.app.state.registry, v)
    return _out(row, agent)


@router.put("")
async def put_brand(venture_id: UUID, body: NoteIn, request: Request, principal: Principal = Depends(owner)):
    """The owner's own note: saved as typed (trimmed), no mark; 422 over 4,000 characters or with a key in it."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        v = await _venture(conn, venture_id)
        await conn.execute("select 1 from ventures where id = %s for update", (v["id"],))
        try:
            row = await brand.save_note(conn, v["id"], body.text, principal.user_id, via="screen")
        except brand.BrandInvalid as exc:
            raise HTTPException(exc.status, exc.words) from None
        agent = await brand.main_agent_name(conn, request.app.state.registry, v)
    return _out(row, agent)


@router.post("/logo")
async def put_logo(venture_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """One file (multipart field `file`): 413 over 2 MB, 422 unless it is a PNG or JPG by its name and its bytes."""
    async with request.app.state.pool.connection() as conn:
        await _venture(conn, venture_id)  # an unknown venture is refused before the body is read
    async with _uploads():
        file = await read_upload(request, LOGO_BODY, brand.LOGO_TOO_BIG)
        ext = file.name.rsplit(".", 1)[-1] if "." in file.name else ""
        async with request.app.state.pool.connection() as conn, conn.transaction():
            v = await _venture(conn, venture_id)
            try:
                logo = await brand.save_logo(conn, v["id"], file.data, ext, principal.user_id)
            except brand.BrandInvalid as exc:
                raise HTTPException(exc.status, exc.words) from None
    return {"logo": logo}


@router.get("/logo")
async def get_logo(venture_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        v = await _venture(conn, venture_id)
        row = await brand.note(conn, v["id"])
    if not row or row["logo_ciphertext"] is None or row["logo_mime"] not in ("image/png", "image/jpeg"):
        raise HTTPException(404, "no logo")
    try:
        data = await asyncio.to_thread(vault.decrypt_bytes, row["logo_ciphertext"])
    except RuntimeError:
        raise HTTPException(503, "this logo cannot be decrypted") from None
    ext = "png" if row["logo_mime"] == "image/png" else "jpg"
    return Response(data, media_type=row["logo_mime"], headers={
        "Content-Disposition": f'inline; filename="logo.{ext}"', "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"})


@router.delete("/logo")
async def delete_logo(venture_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        v = await _venture(conn, venture_id)
        await brand.drop_logo(conn, v["id"], principal.user_id)
    return {"logo": None}
