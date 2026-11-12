"""/api/v2/people/*: who can sign in. Any owner can invite a person, cancel an invite, and disable or re-enable
another person. Nobody can disable themselves, so there is always at least one owner who can sign in.
Inviting, disabling and enabling need a recent passkey check (the 10-minute verified window).
Each person also keeps a private list of personal details the orchestrator must never send to an agent."""
import json
import secrets as pysecrets
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from .. import agent_tools, audit, memvault, policy, vault
from ..auth import Principal, _sha
from .deps import current_principal, owner

router = APIRouter(prefix="/api/v2/people")

INVITE_TTL = timedelta(hours=24)
MAX_OPEN_INVITES = 5
MAX_PRIVATE_TERMS = 50


def _clean_name(v: str) -> str:
    v = " ".join(v.split())
    if not v:
        raise ValueError("a name is required")
    return v


class NameIn(BaseModel):
    display_name: str = Field(max_length=60)

    @field_validator("display_name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean_name(v)


InviteIn = NameIn


class PrivateTermsIn(BaseModel):
    terms: list[str] = Field(max_length=MAX_PRIVATE_TERMS)

    @field_validator("terms")
    @classmethod
    def _terms(cls, v: list[str]) -> list[str]:
        out, seen = [], set()
        for t in v:
            t = t.strip()
            if not policy.MIN_TERM_CHARS <= len(t) <= 120:
                raise ValueError(f"each term must be {policy.MIN_TERM_CHARS}-120 characters")
            if t.lower() not in seen:  # matching ignores case, so case-only repeats are duplicates
                seen.add(t.lower())
                out.append(t)
        return out


def _require_verified(principal: Principal) -> None:
    if not principal.verified:
        raise HTTPException(401, {"step_up_required": True, "message": "confirm with your passkey first"})


@router.get("")
async def people(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        users = await (await conn.execute(
            """select u.id, u.display_name, u.role, u.created_at, u.disabled_at, u.vault_enabled,
                      (select count(*) from vault_notes n where n.user_id = u.id) as vault_notes,
                      count(d.id) filter (where d.revoked_at is null) as devices,
                      max(d.last_used_at) as last_sign_in
               from users u left join devices d on d.user_id = u.id
               group by u.id order by u.created_at""")).fetchall()
        invites = await (await conn.execute(
            """select i.id, i.display_name, i.created_at, i.expires_at, u.display_name as created_by_name
               from invites i join users u on u.id = i.created_by
               where i.used_at is null and i.revoked_at is null and i.expires_at > now()
               order by i.created_at desc""")).fetchall()
    return {"data": [{**u, "id": str(u["id"]), "me": u["id"] == principal.user_id} for u in users],
            "invites": [{**i, "id": str(i["id"])} for i in invites]}


@router.post("/invites")
async def create_invite(body: InviteIn, request: Request, principal: Principal = Depends(owner)):
    _require_verified(principal)
    token = pysecrets.token_urlsafe(24)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        open_count = (await (await conn.execute(
            "select count(*) as n from invites where used_at is null and revoked_at is null and expires_at > now()"
        )).fetchone())["n"]
        if open_count >= MAX_OPEN_INVITES:
            raise HTTPException(409, f"{MAX_OPEN_INVITES} invites are already open; cancel one first")
        row = await (await conn.execute(
            """insert into invites (token_hash, display_name, role, created_by, expires_at)
               values (%s, %s, 'owner', %s, now() + %s) returning id, expires_at""",
            (_sha(token), body.display_name, principal.user_id, INVITE_TTL))).fetchone()
        await audit.record(conn, action="invite.create", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"display_name": body.display_name})
    origin = request.app.state.settings.origin
    # The code is shown once; only its hash is stored.
    return {"id": str(row["id"]), "code": token, "link": f"{origin}/?invite={token}",
            "expires_at": row["expires_at"].isoformat()}


@router.delete("/invites/{invite_id}")
async def cancel_invite(invite_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "update invites set revoked_at = now() where id = %s and used_at is null and revoked_at is null "
            "returning id", (invite_id,))).fetchone()
        if not row:
            raise HTTPException(404, "invite not found or already used")
        await audit.record(conn, action="invite.cancel", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(invite_id))
    return {"ok": True}


@router.post("/me/name")
async def rename_me(body: NameIn, request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        await conn.execute("update users set display_name = %s where id = %s", (body.display_name, principal.user_id))
        await audit.record(conn, action="person.rename", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, detail={"display_name": body.display_name})
    return {"ok": True}


@router.get("/me/private-terms")
async def my_private_terms(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        try:
            terms = await agent_tools.load_personal_terms(conn, principal.user_id)
        except agent_tools.ToolError:
            raise HTTPException(409, "your private list cannot be read; save it again") from None
    if principal.verified:
        return {"terms": terms, "masked": False}
    # Outside the 10-minute verified window only the first 2 characters of each term are shown.
    return {"terms": [t[:2] + "\u2026" for t in terms], "masked": True}


@router.put("/me/private-terms")
async def set_my_private_terms(body: PrivateTermsIn, request: Request,
                               principal: Principal = Depends(current_principal)):
    _require_verified(principal)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("update users set personal_terms_ciphertext = %s where id = %s",
                           (vault.encrypt(json.dumps(body.terms)), principal.user_id))
        # Only the count is audited; the terms themselves never leave the encrypted column.
        await audit.record(conn, action="person.private_terms", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, detail={"count": len(body.terms)})
    await memvault.hook_reconcile(request.app.state.pool, principal.user_id)  # the vault is redacted again now
    return {"terms": body.terms, "masked": False}


@router.post("/{user_id}/disable")
async def disable(user_id: UUID, request: Request, principal: Principal = Depends(owner)):
    _require_verified(principal)
    if user_id == principal.user_id:
        raise HTTPException(409, "you cannot disable yourself")
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "update users set disabled_at = now() where id = %s and disabled_at is null returning display_name",
            (user_id,))).fetchone()
        if not row:
            raise HTTPException(404, "person not found or already disabled")
        # Their open sessions end in the same transaction; their passkeys stay, so re-enabling restores them.
        await conn.execute("update web_sessions set revoked_at = now() where user_id = %s and revoked_at is null",
                           (user_id,))
        # and their phones get no more pushes: subscriptions and unsent pushes go too (they turn push on again
        # after being re-enabled)
        await conn.execute("delete from push_outbox where user_id = %s and sent_at is null", (user_id,))
        await conn.execute("delete from push_subscriptions where user_id = %s", (user_id,))
        await audit.record(conn, action="person.disable", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(user_id))
    await memvault.hook_purge(request.app.state.pool, user_id)  # Release 3.2a: their vault folder goes with them
    return {"ok": True}


@router.post("/{user_id}/enable")
async def enable(user_id: UUID, request: Request, principal: Principal = Depends(owner)):
    _require_verified(principal)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "update users set disabled_at = null where id = %s and disabled_at is not null returning id",
            (user_id,))).fetchone()
        if not row:
            raise HTTPException(404, "person not found or not disabled")
        await audit.record(conn, action="person.enable", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(user_id))
    return {"ok": True}


class VaultIn(BaseModel):
    enabled: bool


@router.put("/{user_id}/vault")
async def set_vault(user_id: UUID, body: VaultIn, request: Request, principal: Principal = Depends(owner)):
    """Release 3.2a (spec 19.1): an owner switches a person's memory vault on or off (Settings -> People). On writes
    the whole vault from the database now; off removes the folder and its index now."""
    _require_verified(principal)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute("update users set vault_enabled = %s where id = %s returning id",
                                        (body.enabled, user_id))).fetchone()
        if not row:
            raise HTTPException(404, "person not found")
        await audit.record(conn, action="person.vault", outcome="on" if body.enabled else "off",
                           actor_user_id=principal.user_id, device_id=principal.device_id, target=str(user_id))
    if body.enabled:
        await memvault.hook_rebuild(request.app.state.pool, user_id)
    else:
        await memvault.hook_purge(request.app.state.pool, user_id)
    return {"ok": True, "vault_enabled": body.enabled}
