"""/api/v2/people/*: who can sign in. Any owner can invite a person (as an owner or a member), cancel an invite,
disable or re-enable another person, and change another person's role. Nobody can disable themselves or change their
own role, and the last enabled owner is never made a member, so there is always at least one owner who can sign in.
Inviting, disabling, enabling and role changes need a recent passkey check (the 10-minute verified window).
Each person also keeps a private list of personal details the orchestrator must never send to an agent.

Release 3.4 (spec 18.4): an owner assigns each person ventures (active ones only) and marks a member outside-hosted
(the webhook agent's sign-in: never an owner); an invite carries both and accepting it applies them. For a member the ventures are
the data boundary (scope.Viewer); an owner's own are only their saved "My ventures" filter (PUT /people/me/ventures).
"""
import json
import secrets as pysecrets
from datetime import timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from .. import agent_tools, audit, memvault, policy, vault
from ..auth import Principal, _sha
from .deps import owner, signed_in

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


Role = Literal["owner", "member"]


MAX_VENTURES = 50


class InviteIn(NameIn):
    role: Role = "member"
    venture_ids: list[UUID] = Field(default_factory=list, max_length=MAX_VENTURES)
    outside_hosted: bool = False


class PersonIn(BaseModel):
    role: Role | None = None
    venture_ids: list[UUID] | None = Field(default=None, max_length=MAX_VENTURES)
    outside_hosted: bool | None = None


class MyVenturesIn(BaseModel):
    venture_ids: list[UUID] = Field(max_length=MAX_VENTURES)


async def _active_ventures(conn, ids: list[UUID]) -> list[UUID]:
    """The ids, de-duplicated in order, when every one is an active venture; 422 otherwise."""
    ids = list(dict.fromkeys(ids))
    found = {r["id"] for r in await (await conn.execute(
        "select id from ventures where id = any(%s::uuid[]) and archived_at is null", (ids,))).fetchall()}
    if len(found) != len(ids):
        raise HTTPException(422, "each venture must be an active venture")
    return ids


async def _assign(conn, principal: Principal, user_id: UUID, ids: list[UUID]) -> None:
    """Replace the person's ventures (already checked active), audited with the count only."""
    await conn.execute("delete from user_ventures where user_id = %s", (user_id,))
    for v in ids:
        await conn.execute("insert into user_ventures (user_id, venture_id) values (%s, %s)", (user_id, v))
    await audit.record(conn, action="person.ventures", outcome="ok", actor_user_id=principal.user_id,
                       device_id=principal.device_id, target=str(user_id), detail={"ventures": len(ids)})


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
            """select u.id, u.display_name, u.role, u.created_at, u.disabled_at, u.vault_enabled, u.outside_hosted,
                      array(select uv.venture_id::text from user_ventures uv join ventures v on v.id = uv.venture_id
                            where uv.user_id = u.id and v.archived_at is null order by v.position, v.created_at)
                          as venture_ids,
                      (select count(*) from vault_notes n where n.user_id = u.id) as vault_notes,
                      count(d.id) filter (where d.revoked_at is null) as devices,
                      max(d.last_used_at) as last_sign_in
               from users u left join devices d on d.user_id = u.id
               group by u.id order by u.created_at""")).fetchall()
        invites = await (await conn.execute(
            """select i.id, i.display_name, i.role, i.created_at, i.expires_at, i.outside_hosted,
                      array(select x::text from unnest(i.venture_ids) x) as venture_ids,
                      u.display_name as created_by_name
               from invites i join users u on u.id = i.created_by
               where i.used_at is null and i.revoked_at is null and i.expires_at > now()
               order by i.created_at desc""")).fetchall()
    return {"data": [{**u, "id": str(u["id"]), "me": u["id"] == principal.user_id} for u in users],
            "invites": [{**i, "id": str(i["id"])} for i in invites]}


@router.post("/invites")
async def create_invite(body: InviteIn, request: Request, principal: Principal = Depends(owner)):
    _require_verified(principal)
    if body.outside_hosted and body.role == "owner":
        raise HTTPException(422, "an owner cannot be outside-hosted")
    token = pysecrets.token_urlsafe(24)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        venture_ids = await _active_ventures(conn, body.venture_ids)
        open_count = (await (await conn.execute(
            "select count(*) as n from invites where used_at is null and revoked_at is null and expires_at > now()"
        )).fetchone())["n"]
        if open_count >= MAX_OPEN_INVITES:
            raise HTTPException(409, f"{MAX_OPEN_INVITES} invites are already open; cancel one first")
        row = await (await conn.execute(
            """insert into invites (token_hash, display_name, role, created_by, expires_at, venture_ids, outside_hosted)
               values (%s, %s, %s, %s, now() + %s, %s, %s) returning id, expires_at""",
            (_sha(token), body.display_name, body.role, principal.user_id, INVITE_TTL, venture_ids,
             body.outside_hosted))).fetchone()
        await audit.record(conn, action="invite.create", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"display_name": body.display_name, "role": body.role,
                                   "ventures": len(venture_ids), "outside_hosted": body.outside_hosted})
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
async def rename_me(body: NameIn, request: Request, principal: Principal = Depends(signed_in)):
    async with request.app.state.pool.connection() as conn:
        await conn.execute("update users set display_name = %s where id = %s", (body.display_name, principal.user_id))
        await audit.record(conn, action="person.rename", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, detail={"display_name": body.display_name})
    return {"ok": True}


@router.get("/me/ventures")
async def my_ventures(request: Request, principal: Principal = Depends(signed_in)):
    """The caller's assigned active ventures: a member's boundary (read only), an owner's saved filter."""
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select v.id, v.slug, v.title from user_ventures uv join ventures v on v.id = uv.venture_id
               where uv.user_id = %s and v.archived_at is null order by v.position, v.created_at""",
            (principal.user_id,))).fetchall()
    return {"venture_ids": [str(r["id"]) for r in rows],
            "ventures": [{**r, "id": str(r["id"])} for r in rows], "can_edit": principal.role == "owner"}


@router.put("/me/ventures")
async def set_my_ventures(body: MyVenturesIn, request: Request, principal: Principal = Depends(signed_in)):
    """An owner saves their "My ventures" filter. A member's ventures are set by an owner only (403)."""
    if principal.role != "owner":
        raise HTTPException(403, "an owner assigns your ventures")
    async with request.app.state.pool.connection() as conn, conn.transaction():
        ids = await _active_ventures(conn, body.venture_ids)
        await _assign(conn, principal, principal.user_id, ids)
    return {"venture_ids": [str(v) for v in ids]}


@router.get("/me/private-terms")
async def my_private_terms(request: Request, principal: Principal = Depends(owner)):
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
                               principal: Principal = Depends(owner)):
    _require_verified(principal)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("update users set personal_terms_ciphertext = %s where id = %s",
                           (vault.encrypt(json.dumps(body.terms)), principal.user_id))
        # Only the count is audited; the terms themselves never leave the encrypted column.
        await audit.record(conn, action="person.private_terms", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, detail={"count": len(body.terms)})
    await memvault.hook_reconcile(request.app.state.pool, principal.user_id)  # the vault is redacted again now
    return {"terms": body.terms, "masked": False}


@router.patch("/{user_id}")
async def change_person(user_id: UUID, body: PersonIn, request: Request, principal: Principal = Depends(owner)):
    """An owner changes another person's role, ventures (active ones only) or outside-hosted flag (members only; making
    someone an owner clears it). Takes effect on that person's next request (the role and the Viewer are read with the
    session each time)."""
    _require_verified(principal)
    if body.role is None and body.venture_ids is None and body.outside_hosted is None:
        raise HTTPException(422, "nothing to change")
    if body.role is not None and user_id == principal.user_id:
        raise HTTPException(409, "you cannot change your own role")
    if body.role == "owner" and body.outside_hosted:
        raise HTTPException(422, "an owner cannot be outside-hosted")
    async with request.app.state.pool.connection() as conn, conn.transaction():
        # The enabled owners are locked first, so two demotions at once cannot leave nobody who can manage people.
        owners = {r["id"] for r in await (await conn.execute(
            "select id from users where role = 'owner' and disabled_at is null order by id for update")).fetchall()}
        row = await (await conn.execute("select role, outside_hosted from users where id = %s for update",
                                        (user_id,))).fetchone()
        if not row:
            raise HTTPException(404, "person not found")
        old = row["role"]
        new = body.role or old
        if body.outside_hosted and new == "owner":
            raise HTTPException(422, "an owner cannot be outside-hosted")
        if body.venture_ids is not None:
            await _assign(conn, principal, user_id, await _active_ventures(conn, body.venture_ids))
        if new != old:
            if old == "owner" and not owners - {user_id}:
                raise HTTPException(409, "the last enabled owner cannot be made a member")
            await conn.execute("update users set role = %s, outside_hosted = outside_hosted and %s = 'member' "
                               "where id = %s", (new, new, user_id))
            if new == "member":  # final review M-4: their owner-days notices are marked read (and hidden, below)
                await conn.execute("update notifications set read_at = now() where user_id = %s and read_at is null",
                                   (user_id,))
            await audit.record(conn, action="person.role", outcome="ok", actor_user_id=principal.user_id,
                               device_id=principal.device_id, target=str(user_id),
                               detail={"old_role": old, "new_role": new})
        if body.outside_hosted is not None and body.outside_hosted != row["outside_hosted"]:
            await conn.execute("update users set outside_hosted = %s where id = %s", (body.outside_hosted, user_id))
            await audit.record(conn, action="person.outside_hosted", outcome="on" if body.outside_hosted else "off",
                               actor_user_id=principal.user_id, device_id=principal.device_id, target=str(user_id))
    return {"ok": True, "role": new}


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
