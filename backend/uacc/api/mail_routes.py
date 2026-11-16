"""/api/v2/mail: email accounts, needs-reply triage, thread reader, "No reply needed" and VIPs (spec 14.5).

Owner only, each person their own: another person's account or thread is a 404. Adding or deleting an account, and
testing an unsaved one (it carries a password), need the 10-minute passkey step-up. The app password goes straight
to the vault: it is never in a response, a log line, an audit row or an error (bodies that carry it are validated by
hand so a 422 can never echo it back). While email is off on the server, anything that connects answers 409.
"""
import re
import time
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictInt, ValidationError

from .. import audit, leads, mail, mail_presets
from ..auth import Principal
from .deps import owner

router = APIRouter(prefix="/api/v2/mail")

ADDRESS = re.compile(r"^[^@\s<>\"(),;:\\\[\]]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?"
                     r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$")
HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
KEY = re.compile(r"^[0-9a-f]{32}$")
TEST_EVERY_S = 5.0
SYNC_EVERY_S = 30.0
_last_test: dict[UUID, float] = {}
_last_sync: dict[UUID, float] = {}


def now() -> datetime:
    return datetime.now(UTC)


class AccountIn(BaseModel):
    address: str = Field(max_length=320)
    provider: str = Field(max_length=40)
    password: str = Field(min_length=1, max_length=512)
    username: str | None = Field(default=None, max_length=320)  # default: the address
    imap_host: str | None = Field(default=None, max_length=253)
    imap_port: StrictInt | None = Field(default=None, ge=1, le=65535)
    smtp_host: str | None = Field(default=None, max_length=253)
    smtp_port: StrictInt | None = Field(default=None, ge=1, le=65535)
    smtp_security: str | None = Field(default=None, max_length=10)


class SavedTestIn(BaseModel):
    account_id: UUID


class VipIn(BaseModel):
    address: str = Field(max_length=320)


class NoReplyIn(BaseModel):
    no_reply_needed: bool = True


def _need_step_up(principal: Principal) -> None:
    if not principal.verified:
        raise HTTPException(401, {"step_up_required": True, "message": "confirm with your passkey first"})


def _require_on(request: Request) -> None:
    if not request.app.state.settings.email_enabled:
        raise HTTPException(409, "email is turned off on this server")


def _rate(table: dict, user_id: UUID, every: float) -> None:
    t = time.monotonic()
    if t - table.get(user_id, -1e9) < every:
        raise HTTPException(429, "wait a few seconds and try again")
    table[user_id] = t


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "body must be JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(422, "body must be a JSON object")
    return body


def _account_in(body: dict) -> AccountIn:
    """Validate by hand: FastAPI's 422 would echo the input (the password) back."""
    try:
        return AccountIn.model_validate(body)
    except ValidationError as exc:
        fields = sorted({str(e["loc"][0]) for e in exc.errors() if e.get("loc")})
        raise HTTPException(422, f"check these fields: {', '.join(fields) or 'body'}") from None


def _conn_from(a: AccountIn) -> tuple[mail.Conn, str]:
    address = a.address.strip().lower()
    if not ADDRESS.match(address):
        raise HTTPException(422, "address is not a valid email address")
    provider = a.provider.strip().lower()
    for host in (a.imap_host, a.smtp_host):
        if host is not None and not HOST.match(host.strip()):
            raise HTTPException(422, "host names may only use letters, digits, dots and hyphens")
    try:
        server = mail_presets.resolve(provider, address, imap_host=(a.imap_host or "").strip().lower() or None,
                                      imap_port=a.imap_port, smtp_host=(a.smtp_host or "").strip().lower() or None,
                                      smtp_port=a.smtp_port,
                                      smtp_security=(a.smtp_security or "").strip().lower() or None)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    password = a.password
    if provider in mail_presets.STRIP_SPACES:
        password = re.sub(r"\s+", "", password)
    else:
        password = password.strip()
    if not password:
        raise HTTPException(422, "check these fields: password")
    username = (a.username or "").strip() or address
    return mail.Conn(address, server["imap_host"], server["imap_port"], server["smtp_host"], server["smtp_port"],
                     server["smtp_security"], username, password), provider


async def _audit(conn, principal: Principal, action: str, outcome: str = "ok", target=None, **detail) -> None:
    await audit.record(conn, action=action, outcome=outcome, actor_user_id=principal.user_id,
                       device_id=principal.device_id, target=str(target) if target else None, detail=detail)


@router.get("/presets")
async def presets(principal: Principal = Depends(owner)):
    return {"data": mail_presets.public()}


@router.get("/accounts")
async def accounts(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        rows = await mail.list_accounts(conn, principal.user_id)
    return {"enabled": request.app.state.settings.email_enabled, "data": [mail.account_out(r) for r in rows],
            "presets": mail_presets.public()}


@router.post("/accounts")
async def add_account(request: Request, principal: Principal = Depends(owner)):
    _need_step_up(principal)
    _require_on(request)
    c, provider = _conn_from(_account_in(await _json_body(request)))
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await mail.create_account(conn, principal.user_id, c, provider)
        if row is None:
            raise HTTPException(409, "this address is already added")
        await _audit(conn, principal, "mail.account.add", target=row["id"], address=c.address, provider=provider)
    return mail.account_out(row)


@router.delete("/accounts/{account_id}")
async def remove_account(account_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Deletes the account, its stored mail, threads and contacts (allowed even while email is off)."""
    _need_step_up(principal)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await mail.get_account(conn, principal.user_id, account_id)
        if row is None or not await mail.delete_account(conn, principal.user_id, account_id):
            raise HTTPException(404, "account not found")
        await _audit(conn, principal, "mail.account.delete", target=account_id, address=row["address"])
    return {"deleted": True}


@router.post("/accounts/test")
async def test_account(request: Request, principal: Principal = Depends(owner)):
    """A real IMAP and SMTP sign-in, nothing sent. Body: an unsaved account (step-up, it carries a password) or
    {"account_id"} for a saved one."""
    _require_on(request)
    body = await _json_body(request)
    if set(body) == {"account_id"}:
        try:
            saved = SavedTestIn.model_validate(body)
        except ValidationError:
            raise HTTPException(422, "check these fields: account_id") from None
        async with request.app.state.pool.connection() as conn:
            row = await mail.get_account(conn, principal.user_id, saved.account_id, secret=True)
        if row is None:
            raise HTTPException(404, "account not found")
        _rate(_last_test, principal.user_id, TEST_EVERY_S)
        try:
            c = mail.account_conn(row)
        except mail.MailError as exc:
            raise HTTPException(409, str(exc)) from None
        provider, address = row["provider"], row["address"]
    else:
        _need_step_up(principal)
        c, provider = _conn_from(_account_in(body))
        _rate(_last_test, principal.user_id, TEST_EVERY_S)
        address = c.address
    result = await mail.test_connection(c, provider)
    ok = result["imap"] == "ok" and result["smtp"] == "ok"
    async with request.app.state.pool.connection() as conn:
        await _audit(conn, principal, "mail.account.test", "ok" if ok else "failed", address=address,
                     imap=result["imap"], smtp=result["smtp"])
    return result


@router.post("/accounts/{account_id}/sync", status_code=202)
async def sync_now(account_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Start a sync of one account now (Settings "Sync now") -> 202 {"started": true}. It runs in the background;
    the UI polls GET /accounts for last_sync_at / last_error. A sync already running for it is left alone."""
    _require_on(request)
    async with request.app.state.pool.connection() as conn:
        if await mail.get_account(conn, principal.user_id, account_id) is None:
            raise HTTPException(404, "account not found")
    _rate(_last_sync, principal.user_id, SYNC_EVERY_S)
    mail.start_account_sync(request.app.state.pool, account_id, now())
    return {"started": True}


@router.get("/needs-reply")
async def needs_reply(request: Request, account_id: UUID | None = None, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        if account_id is not None and await mail.get_account(conn, principal.user_id, account_id) is None:
            raise HTTPException(404, "account not found")
        data = await mail.needs_reply(conn, principal.user_id, now(), account_id=account_id)
    return {"enabled": request.app.state.settings.email_enabled, "data": data, "count": len(data)}


@router.get("/threads/{key}")
async def thread(key: str, request: Request, principal: Principal = Depends(owner)):
    if not KEY.match(key):
        raise HTTPException(404, "thread not found")
    async with request.app.state.pool.connection() as conn:
        t = await mail.thread_view(conn, principal.user_id, key)
        if t is not None:  # Release 3.4: "Save as lead?" (spec 18.1), null when the thread offers none
            t["lead_candidate"] = await leads.mail_candidate(conn, principal.user_id, UUID(t["account_id"]), key)
    if t is None:
        raise HTTPException(404, "thread not found")
    return t


@router.post("/threads/{key}/no-reply")
async def no_reply(key: str, request: Request, body: NoReplyIn | None = None,
                   principal: Principal = Depends(owner)):
    """Mark "No reply needed" (or undo with {"no_reply_needed": false}). A new message in the thread clears it."""
    value = body.no_reply_needed if body else True
    if not KEY.match(key):
        raise HTTPException(404, "thread not found")
    async with request.app.state.pool.connection() as conn, conn.transaction():
        if not await mail.set_no_reply(conn, principal.user_id, key, value):
            raise HTTPException(404, "thread not found")
        await _audit(conn, principal, "mail.no_reply", target=key, no_reply_needed=value)
    return {"ok": True, "no_reply_needed": value}


async def _vips(conn, user_id) -> list[dict]:
    rows = await (await conn.execute("select address, created_at from mail_vips where user_id = %s order by address",
                                     (user_id,))).fetchall()
    return [{"address": r["address"], "created_at": r["created_at"].isoformat()} for r in rows]


def _vip_address(raw: str) -> str:
    address = mail.norm_addr(raw)
    if not ADDRESS.match(address):
        raise HTTPException(422, "address is not a valid email address")
    return address


@router.get("/vips")
async def vips(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        return {"data": await _vips(conn, principal.user_id)}


@router.post("/vips")
async def add_vip(body: VipIn, request: Request, principal: Principal = Depends(owner)):
    address = _vip_address(body.address)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("insert into mail_vips (user_id, address) values (%s, %s) on conflict do nothing",
                           (principal.user_id, address))
        await _audit(conn, principal, "mail.vip.add", address=address)
        return {"data": await _vips(conn, principal.user_id)}


@router.delete("/vips")
async def remove_vip(body: VipIn, request: Request, principal: Principal = Depends(owner)):
    address = _vip_address(body.address)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        cur = await conn.execute("delete from mail_vips where user_id = %s and address = %s",
                                 (principal.user_id, address))
        if cur.rowcount:
            await _audit(conn, principal, "mail.vip.remove", address=address)
        return {"data": await _vips(conn, principal.user_id)}


def _send_out(s: dict) -> dict:
    return {"id": str(s["id"]), "proposal_id": str(s["proposal_id"]), "account_id": str(s["account_id"]),
            "state": s["state"], "error": s["error"], "message_id": s["message_id"],
            "created_at": s["created_at"].isoformat(), "updated_at": s["updated_at"].isoformat(),
            "sent_at": s["sent_at"].isoformat() if s["sent_at"] else None}


@router.get("/sends")
async def send_for_card(proposal_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The send an approved Send card made (the card shows its state after a reload); 404 if none of this person's."""
    async with request.app.state.pool.connection() as conn:
        s = await (await conn.execute(
            """select id, proposal_id, account_id, state, error, message_id, created_at, updated_at, sent_at
               from mail_sends where proposal_id = %s and user_id = %s order by created_at desc limit 1""",
            (proposal_id, principal.user_id))).fetchone()
    if not s:
        raise HTTPException(404, "send not found")
    return _send_out(s)


@router.get("/sends/{send_id}")
async def send_status(send_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Where an approved Send card is (Task 4): queued | sending | sent | failed | uncertain | refused. Never the
    email itself (the card shows it)."""
    async with request.app.state.pool.connection() as conn:
        s = await (await conn.execute(
            """select id, proposal_id, account_id, state, error, message_id, created_at, updated_at, sent_at
               from mail_sends where id = %s and user_id = %s""", (send_id, principal.user_id))).fetchone()
    if not s:
        raise HTTPException(404, "send not found")
    return _send_out(s)
