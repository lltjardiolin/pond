"""/api/v2/auth/* and /api/v2/devices/*."""
import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .. import auth, instance
from ..auth import COOKIE, Principal, principal_from_request
from .deps import ROLES, public, signed_in

router = APIRouter(prefix="/api/v2")


class RegisterOptionsIn(BaseModel):
    bootstrap_token: str | None = None
    invite_token: str | None = Field(default=None, max_length=200)


class RegisterVerifyIn(BaseModel):
    challenge_id: UUID
    credential: dict
    label: str = Field(default="Device", max_length=80)
    bootstrap_token: str | None = None
    invite_token: str | None = Field(default=None, max_length=200)


class StepUpVerifyIn(BaseModel):
    challenge_id: UUID
    credential: dict


class LoginVerifyIn(BaseModel):
    challenge_id: UUID
    credential: dict


@router.get("/auth/status", dependencies=[Depends(public)])
async def status(request: Request):
    pool = request.app.state.pool
    principal = await principal_from_request(pool, request)
    async with pool.connection() as conn:
        has_owner = (await (await conn.execute("select count(*) as n from users")).fetchone())["n"] > 0
        me = principal and await (await conn.execute("select display_name, outside_hosted from users where id = %s",
                                                     (principal.user_id,))).fetchone()
    return {"authenticated": principal is not None, "has_owner": has_owner,
            "device_id": str(principal.device_id) if principal else None,
            # A stable per-person id: the app keys its per-person browser storage by it.
            "user_id": str(principal.user_id) if principal else None,
            "verified": bool(principal and principal.verified),
            "display_name": me["display_name"] if me else None, "role": principal.role if principal else None,
            # Release 3.4: an outside-hosted account (a webhook agent's sign-in) gets no Documents, Sessions or Leads;
            # the nav hides them
            "outside_hosted": bool(me and me["outside_hosted"] and principal.role == "member"),
            # The instance's wall clock (every time the app shows uses it) and, signed in, the connector address.
            "instance": {"utc_offset_minutes": instance.get().utc_offset_minutes,
                         "timezone_label": instance.get().timezone_label,
                         "voice_lang": instance.get().voice_lang,
                         "orchestrator_name": instance.orchestrator(), "orchestrator_tag": instance.orchestrator_tag(),
                         "connector_url": (request.app.state.settings.public_url.rstrip("/") + "/mcp")
                         if principal and request.app.state.settings.public_url else None}}


def _no_invite_while_signed_in(principal: Principal | None, invite_token: str | None) -> None:
    # An invite makes a NEW account; on a signed-in device it would be ambiguous whose passkey this is.
    if principal and invite_token:
        raise HTTPException(409, "you are signed in: open the invite on the new person's own device, or sign out first")


@router.post("/auth/register/options", dependencies=[Depends(public)])
async def register_options(body: RegisterOptionsIn, request: Request):
    principal = await principal_from_request(request.app.state.pool, request)
    _no_invite_while_signed_in(principal, body.invite_token)
    # Spec 18.4: owners and members add passkeys to their OWN account only (the challenge is bound to the session's
    # user and checked again at verify); no request names another account.
    if principal and principal.role not in ROLES:
        raise HTTPException(403, "not allowed for your role")
    return await auth.registration_options(request.app.state.pool, request.app.state.settings,
                                           principal=principal, bootstrap_token=body.bootstrap_token,
                                           invite_token=body.invite_token)


@router.post("/auth/register/verify", dependencies=[Depends(public)])
async def register_verify(body: RegisterVerifyIn, request: Request):
    principal = await principal_from_request(request.app.state.pool, request)
    _no_invite_while_signed_in(principal, body.invite_token)
    device_id = await auth.registration_verify(
        request.app.state.pool, request.app.state.settings, principal=principal,
        challenge_id=str(body.challenge_id), credential=body.credential, label=body.label,
        bootstrap_token=body.bootstrap_token, invite_token=body.invite_token)
    return {"device_id": str(device_id)}


_login_hits: list[float] = []


@router.post("/auth/login/options", dependencies=[Depends(public)])
async def login_options(request: Request):
    now = time.monotonic()
    _login_hits[:] = [t for t in _login_hits if now - t < 60]
    if len(_login_hits) >= 30:
        raise HTTPException(429, "too many sign-in attempts; wait a minute")
    _login_hits.append(now)
    return await auth.login_options(request.app.state.pool, request.app.state.settings)


@router.post("/auth/login/verify", dependencies=[Depends(public)])
async def login_verify(body: LoginVerifyIn, request: Request, response: Response):
    settings = request.app.state.settings
    token, expires = await auth.login_verify(request.app.state.pool, settings, challenge_id=str(body.challenge_id),
                                             credential=body.credential,
                                             user_agent=request.headers.get("user-agent"))
    response.set_cookie(COOKIE, token, expires=expires, httponly=True, secure=settings.cookie_secure,
                        samesite="strict", path="/")
    return {"ok": True, "expires_at": expires.isoformat()}


@router.post("/auth/logout", dependencies=[Depends(signed_in)])
async def logout(request: Request, response: Response):
    await auth.logout(request.app.state.pool, request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.post("/auth/stepup/options")
async def stepup_options(request: Request, principal: Principal = Depends(signed_in)):
    return await auth.stepup_options(request.app.state.pool, request.app.state.settings, principal)


@router.post("/auth/stepup/verify")
async def stepup_verify(body: StepUpVerifyIn, request: Request, principal: Principal = Depends(signed_in)):
    await auth.stepup_verify(request.app.state.pool, request.app.state.settings, principal, str(body.challenge_id),
                             body.credential)
    return {"ok": True}


@router.get("/devices")
async def devices(request: Request, principal: Principal = Depends(signed_in)):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select id, label, created_at, last_used_at, revoked_at from devices
               where user_id = %s order by created_at""", (principal.user_id,))).fetchall()
    return {"data": [{**r, "id": str(r["id"]), "current": r["id"] == principal.device_id} for r in rows]}


@router.delete("/devices/{device_id}")
async def revoke(device_id: UUID, request: Request, principal: Principal = Depends(signed_in)):
    await auth.revoke_device(request.app.state.pool, principal, device_id)
    return {"ok": True}
