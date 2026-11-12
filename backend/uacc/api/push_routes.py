"""/api/v2/push: phone push for the signed-in person and this device (spec 14.1). Turn on = subscribe this browser;
Send a test; quiet hours and per-kind on/off. Writes need the usual x-uacc-request + exact Origin (main.harden); no
step-up: nothing here reaches outside the company, and the push text is counts only."""
import time
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictBool, StrictInt

from .. import audit, push
from ..auth import Principal
from ..timeutil import parse_hhmm
from .deps import current_principal

router = APIRouter(prefix="/api/v2/push")
TEST_EVERY_S = 10  # "Send a test" at most once per 10 seconds per person (in memory: one app process)
_last_test: dict = {}


class Keys(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class SubscriptionIn(BaseModel):
    endpoint: str = Field(max_length=1024)
    keys: Keys


class SubscriptionOut(BaseModel):
    endpoint: str | None = Field(default=None, max_length=1024)  # none: every subscription of this device


class MuteIn(BaseModel):
    minutes: StrictInt = Field(ge=0, le=push.MUTE_MAX_MINUTES)  # 0 unmutes


class PrefsIn(BaseModel):
    quiet_start: str | None = Field(default=None, max_length=5)
    quiet_end: str | None = Field(default=None, max_length=5)
    kinds: dict[str, StrictBool] | None = None


def _require_on(request: Request) -> None:
    if not request.app.state.settings.push_enabled:
        raise HTTPException(409, "phone push is turned off on this server")


def _prefs_out(prefs: dict) -> dict:
    muted = prefs["muted_until"]
    if muted is not None and muted <= datetime.now(UTC):  # a mute that has ended is no mute (not "until yesterday")
        muted = None
    return {"quiet_start": prefs["quiet_start"].strftime("%H:%M"), "quiet_end": prefs["quiet_end"].strftime("%H:%M"),
            "kinds": prefs["kinds"], "muted_until": muted.isoformat() if muted else None}


@router.get("/key")
async def key(request: Request, principal: Principal = Depends(current_principal)):
    enabled = request.app.state.settings.push_enabled
    return {"enabled": enabled, "key": push.public_key_b64() if enabled else None}


@router.post("/subscription")
async def subscribe(body: SubscriptionIn, request: Request, principal: Principal = Depends(current_principal)):
    _require_on(request)
    try:
        push.validate_subscription(body.endpoint, body.keys.p256dh, body.keys.auth,
                                   request.app.state.settings.push_hosts)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await push.save_subscription(conn, principal.user_id, principal.device_id, body.endpoint,
                                     body.keys.p256dh, body.keys.auth)
        await audit.record(conn, action="push.subscribe", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(principal.device_id))
    return {"ok": True}


@router.get("/subscription")
async def subscription_state(request: Request, endpoint: str = Query(max_length=1024),
                             principal: Principal = Depends(current_principal)):
    """{"mine": bool}: whether this browser's endpoint is registered for the signed-in person on this device. Only
    ever answers about the caller's own rows, never whose it is otherwise."""
    async with request.app.state.pool.connection() as conn:
        return {"mine": await push.is_mine(conn, principal.user_id, principal.device_id, endpoint)}


@router.delete("/subscription")
async def unsubscribe(request: Request, body: SubscriptionOut | None = None,
                      principal: Principal = Depends(current_principal)):
    endpoint = body.endpoint if body else None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        removed = await push.remove_subscriptions(conn, principal.user_id, endpoint=endpoint,
                                                  device_id=principal.device_id)
        await audit.record(conn, action="push.unsubscribe", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(principal.device_id),
                           detail={"removed": removed})
    return {"ok": True, "removed": removed}


@router.post("/test")
async def send_test(request: Request, principal: Principal = Depends(current_principal)):
    """Send a test: straight away to each of this person's subscriptions (no batching, no quiet hours)."""
    _require_on(request)
    state = request.app.state
    last = _last_test.get(principal.user_id)
    if last is not None and time.monotonic() - last < TEST_EVERY_S:
        raise HTTPException(429, "wait a few seconds before sending another test")
    _last_test[principal.user_id] = time.monotonic()
    result = await push.deliver(state.pool, state.push_http, state.settings, principal.user_id, push.TEST_MESSAGE,
                                datetime.now(UTC))
    async with state.pool.connection() as conn:
        await audit.record(conn, action="push.test", outcome="ok" if result["sent"] else "failed",
                           actor_user_id=principal.user_id, device_id=principal.device_id, detail=result)
    return result


@router.get("/prefs")
async def get_prefs(request: Request, principal: Principal = Depends(current_principal)):
    async with request.app.state.pool.connection() as conn:
        return _prefs_out(await push.get_prefs(conn, principal.user_id))


@router.put("/prefs")
async def put_prefs(body: PrefsIn, request: Request, principal: Principal = Depends(current_principal)):
    try:
        start = parse_hhmm(body.quiet_start) if body.quiet_start is not None else None
        end = parse_hhmm(body.quiet_end) if body.quiet_end is not None else None
        async with request.app.state.pool.connection() as conn:
            await push.set_prefs(conn, principal.user_id, quiet_start=start, quiet_end=end, kinds=body.kinds)
            return _prefs_out(await push.get_prefs(conn, principal.user_id))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/mute")
async def mute(body: MuteIn, request: Request, principal: Principal = Depends(current_principal)):
    """The notification's "Mute 1 hour" action (the service worker posts minutes=60); 0 unmutes. Pushes wait like
    quiet hours, then one summary."""
    until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes else None
    async with request.app.state.pool.connection() as conn:
        await push.set_mute(conn, principal.user_id, until)
        return _prefs_out(await push.get_prefs(conn, principal.user_id))
