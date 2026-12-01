"""Release 3.8 Task 1: Settings → Calendar's backend. Pond's own Google app (owner only, behind the passkey), connect
and disconnect (every signed-in person, their own calendar only; never the outside-hosted member), and the OAuth
callback (public: it authenticates by the single-use state alone, see calendar_google). The status never carries the
client secret, the client id (an owner sees its last 6 characters), a token or a code.

Release 3.8 Task 2: the Calendar screen's API, each person's own calendar only (no route takes another person's id):
GET /events (a range of the cache, synced first when older than STALE_S; a range outside the cached window read live
from Google and not stored), POST /events (the person's own Add form: check_fields, the primary calendar, guests
emailed only when asked), GET /calendars and PUT /calendars (which of their Google calendars are read).

Release 3.8 Task 3: GET /agents and PUT /agents/{integration_id}/{profile_key} (owner only): which main agents may see
the owner's own calendar (calendar_agent_access). An agent hosted outside Pond (runtime webhook) is switched on only
with confirm: its events leave this server.

Release 3.10 Task 8: Settings → Google (the section id stays `calendar`). The status carries Drive for
owners (`drive: {connected, status}`; members see no Drive state), and Connect takes an optional
`{"drive": true}` (owners only) that asks Drive by incremental consent."""
import logging
import secrets as pysecrets
from datetime import date, time, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .. import audit, calendar, calendar_google, scope, vault
from ..auth import Principal
from ..timeutil import at_local, local_date, now_utc
from .deps import owner, public, signed_in
from .people_routes import _require_verified

log = logging.getLogger("uacc.calendar")
router = APIRouter(prefix="/api/v2/calendar")
NO_APP = "Calendar is not set up yet: an owner adds Pond's Google app first."
DONE = "/#calendar?connected=1"
DONE_DRIVE = "/#calendar?connected=1&drive=1"  # Release 3.10 Task 12: the connection holds Drive too
ADD_DELETED = "This event was added before and then deleted in Google. Tap Add to calendar again to add it anew."
RECONNECT_ALL = "Pond's Google app was replaced: everyone must tap Connect again in Settings → Google."


def _error_url(code: str) -> str:
    return f"/#calendar?calendar_error={code}"


class GoogleApp(BaseModel):
    client_id: str
    client_secret: str


@router.get("/status")
async def status(request: Request, principal: Principal = Depends(signed_in)):
    async with request.app.state.pool.connection() as conn:
        client_id = await calendar_google.app_client_id(conn)
        row = await (await conn.execute(
            "select google_email, status, calendar_ids, last_synced_at, scopes from calendar_connections "
            "where user_id = %s",
            (principal.user_id,))).fetchone()
    is_owner = principal.role == "owner"
    drive = {}
    if is_owner:
        has = row is not None and calendar_google.DRIVE_SCOPE in (row["scopes"] or [])
        drive = {"drive": {"connected": has and row["status"] == "ok", "status": row["status"] if has else None}}
    return {**drive, "app_configured": client_id is not None, "connected": row is not None,
            "status": row["status"] if row else None, "google_email": row["google_email"] if row else None,
            "calendars": list(row["calendar_ids"]) if row else [],
            "last_synced_at": row["last_synced_at"].isoformat() if row and row["last_synced_at"] else None,
            "redirect_uri": calendar_google.redirect_uri(request.app.state.settings),
            "can_configure": is_owner,
            "client_id_hint": client_id[-6:] if is_owner and client_id else None}


@router.put("/google/app")
async def set_google_app(body: GoogleApp, request: Request, principal: Principal = Depends(owner)):
    _require_verified(principal)
    client_id, secret = body.client_id.strip(), body.client_secret.strip()
    if not client_id or not secret or len(client_id) > calendar_google.FIELD_MAX \
            or len(secret) > calendar_google.FIELD_MAX or any(c.isspace() for c in client_id + secret):
        raise HTTPException(422, "Paste the client ID and client secret from Google Cloud, without spaces.")
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await calendar_google.set_app(conn, client_id, secret, principal.user_id)
        # final fix I-2: a refresh token is bound to the app that issued it, so after a replacement every connection
        # must Connect again (said here, not discovered later as a silent "Google didn't answer")
        marked = await (await conn.execute(
            "update calendar_connections set status = 'reconnect' where status <> 'reconnect' returning 1")).fetchall()
        await audit.record(conn, action="calendar.app_set", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id,
                           detail={"client_id_hint": client_id[-6:], "reconnect_all": len(marked)})
    calendar_google.clear_cache()
    calendar.forget_live()
    return {"ok": True, "client_id_hint": client_id[-6:], "reconnect_all": len(marked),
            **({"message": RECONNECT_ALL} if marked else {})}


class ConnectIn(BaseModel):
    drive: bool = False


@router.post("/google/connect")
async def connect(request: Request, response: Response, body: ConnectIn | None = None,
                  principal: Principal = Depends(signed_in)):
    """Google's consent URL, and the browser binding: a random value in an HttpOnly, Secure, SameSite=Lax cookie scoped
    to the callback path (Lax comes back on Google's top-level redirect; the state row keeps its hash). Pond is only
    served over https (the tailnet origin), so the cookie is always Secure."""
    settings = request.app.state.settings
    async with request.app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        if viewer.outside_hosted:
            raise HTTPException(403, "This sign-in cannot connect a calendar.")
        drive = bool(body and body.drive)
        if drive and principal.role != "owner":
            raise HTTPException(403, "Only an owner saves files to Drive.")
        if await calendar_google.app_client_id(conn) is None:
            raise HTTPException(409, NO_APP)
        browser = pysecrets.token_urlsafe(32)
        url = await calendar_google.start_auth(conn, settings, principal.user_id, principal.device_id,
                                               browser=browser, drive=drive)
    response.set_cookie(calendar_google.BROWSER_COOKIE, browser, max_age=calendar_google.STATE_MINUTES * 60,
                        httponly=True, secure=True, samesite="lax",
                        path=calendar_google.CALLBACK_PATH)
    return {"url": url}


def _redirect(url: str) -> RedirectResponse:
    out = RedirectResponse(url, status_code=303)
    out.delete_cookie(calendar_google.BROWSER_COOKIE, path=calendar_google.CALLBACK_PATH, httponly=True,
                      secure=True, samesite="lax")
    return out


@router.get("/google/callback", dependencies=[Depends(public)])
async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
    """Google's redirect back. No session cookie arrives here (SameSite=Strict); the single-use state authenticates,
    and only in the browser that tapped Connect (its Lax binding cookie). The binding cookie is cleared either way."""
    browser = request.cookies.get(calendar_google.BROWSER_COOKIE, "")
    async with request.app.state.pool.connection() as conn:
        if error or not code:
            # spend the state either way, so the link cannot be used again
            row = await calendar_google.use_state(conn, state, browser)
            if row is None:
                return _redirect(_error_url("state"))
            return _redirect(_error_url("denied" if error == "access_denied" else "google"))
        try:
            user_id = await calendar_google.finish_auth(conn, request.app.state.settings, state, code,
                                                        browser=browser)
        except calendar_google.StateError:
            return _redirect(_error_url("state"))
        except calendar_google.GoogleError as exc:
            log.info("calendar connect failed: %s", exc.code)
            reason = {"forbidden": "scope", "unavailable": "unavailable"}.get(exc.code, "google")
            if isinstance(exc, calendar_google.DriveNotGranted):
                reason = "drive_scope"  # Release 3.10: the calendar was granted, only Drive was refused
            return _redirect(_error_url(reason))
        drive_on = await calendar_google.drive_connected(conn, user_id)
    hook = calendar_google.on_drive_connected
    if drive_on and hook is not None:
        try:  # the deliveries waiting for Drive (Task 9); the connection stands whatever happens here
            await hook(user_id)
        except Exception as exc:  # noqa: BLE001 - logged by type only
            log.warning("drive catch-up after connect failed: %s", type(exc).__name__)
    return _redirect(DONE_DRIVE if drive_on else DONE)


@router.delete("/connection")
async def disconnect(request: Request, principal: Principal = Depends(signed_in)):
    """Delete this person's connection, cached events and agent grants, then revoke at Google (best effort)."""
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            row = await (await conn.execute(
                "delete from calendar_connections where user_id = %s returning refresh_ciphertext",
                (principal.user_id,))).fetchone()
            await conn.execute("delete from calendar_events where user_id = %s", (principal.user_id,))
            await conn.execute("delete from calendar_agent_access where user_id = %s", (principal.user_id,))
            await conn.execute("delete from calendar_oauth_states where user_id = %s", (principal.user_id,))
            if row is not None:
                await audit.record(conn, action="calendar.disconnected", outcome="ok",
                                   actor_user_id=principal.user_id, device_id=principal.device_id,
                                   target=str(principal.user_id))
        calendar_google.clear_cache(principal.user_id)
        calendar.forget_live(principal.user_id)
    if row is not None:
        try:
            refresh = vault.decrypt(row["refresh_ciphertext"])
        except RuntimeError:
            refresh = None
        if refresh:
            await calendar_google.revoke(refresh)
    return {"ok": True, "disconnected": row is not None}


# --- Release 3.8 Task 2: the Calendar screen ----------------------------------------------------------------------

DEFAULT_DAYS = 15  # today and the next 14 days
YEARS_MAX = 10  # how far from today the screen may browse


class EventIn(BaseModel):
    title: str = Field("", max_length=1000)
    start: str = Field("", max_length=40)
    end: str | None = Field(None, max_length=40)
    all_day: bool = False
    location: str = Field("", max_length=1000)
    notes: str = Field("", max_length=10000)
    guests: list[str] = Field(default_factory=list, max_length=200)
    email_guests: bool = False
    # the form's own id for this submit: the Google event id is derived from it, so a double submit is one event
    request_id: UUID | None = None


class CalendarsIn(BaseModel):
    ids: list[str] = Field(max_length=calendar.CALENDARS_MAX * 2)


async def _connection_status(conn, user_id) -> str:
    row = await (await conn.execute("select status from calendar_connections where user_id = %s",
                                    (user_id,))).fetchone()
    return "not_connected" if row is None else row["status"]


@router.get("/events")
async def events(request: Request, principal: Principal = Depends(signed_in),
                 from_: date | None = Query(None, alias="from"),
                 days: int = Query(DEFAULT_DAYS, ge=1, le=calendar.SCREEN_DAYS_MAX)):
    """The person's own events from `from` (a local date, default today) for `days` days."""
    pool, now = request.app.state.pool, now_utc()
    first = from_ or local_date(now)
    if abs((first - local_date(now)).days) > YEARS_MAX * 366:
        raise HTTPException(422, f"Pick a date within {YEARS_MAX} years of today.")
    start = at_local(first, time(0))
    end = at_local(first + timedelta(days=days), time(0))
    lo, hi = calendar.window(now)
    if start >= lo and end <= hi:
        status = await calendar.ensure_fresh_bounded(pool, principal.user_id, now)
        if status in ("reconnect", "not_connected"):
            return {"events": [], "status": status}
        async with pool.connection() as conn:
            rows = await calendar.events_between(conn, principal.user_id, start, end,
                                                 limit=calendar.SCREEN_EVENTS_MAX)
            synced = await (await conn.execute(
                "select last_synced_at from calendar_connections where user_id = %s",
                (principal.user_id,))).fetchone()
    else:  # outside the cached window: read live from Google (remembered in memory for STALE_S), not stored
        failure = None
        async with pool.connection() as conn:
            status = await _connection_status(conn, principal.user_id)
            if status != "ok":
                return {"events": [], "status": status}
            try:
                live = await calendar.events_live(conn, principal.user_id, first, days)
            except calendar_google.GoogleError as exc:
                failure = exc
        if failure is not None:
            log.info("calendar live read failed for user %s: %s", principal.user_id, failure.code)
            if failure.code == "invalid_grant":
                return {"events": [], "status": "reconnect"}
            return {"events": [], "status": "error", "last_synced_at": None}
        rows, status = live["events"], live["status"]  # "ok" or "partial"
        synced = {"last_synced_at": live["fetched_at"]}  # when this live read was fetched, not the cache's sync
    last = synced["last_synced_at"] if synced else None
    return {"events": [calendar.public_event(r) for r in rows], "status": status,
            "last_synced_at": last.isoformat() if last else None}


@router.post("/events", status_code=201)
async def add_event(body: EventIn, request: Request, principal: Principal = Depends(signed_in)):
    """The person's own Add form: an event on their primary calendar (201). Google emails the guests only when
    `email_guests` is set. With `request_id` the Google event id is derived from it: a second submit of the same form
    answers the event already written ("existing": true, no second audit row). An event written at Google whose cache
    write failed is still answered (the next sync caches it). The audit row has the event id and counts, never the
    title."""
    raw = body.model_dump()
    email_guests = raw.pop("email_guests")
    request_id = raw.pop("request_id")
    try:
        fields = calendar.check_fields(raw)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    failure = None
    async with request.app.state.pool.connection() as conn:
        status = await _connection_status(conn, principal.user_id)
        if status == "not_connected":
            raise HTTPException(409, calendar.NOT_CONNECTED)
        if status != "ok":
            raise HTTPException(409, calendar_google.WORDS["invalid_grant"])
        try:
            ev = await calendar.add_event(
                conn, principal.user_id, fields, email_guests=email_guests,
                event_id=calendar.event_id_for(request_id) if request_id else None)
        except calendar_google.GoogleError as exc:
            failure = exc
        else:
            if not ev["existing"]:
                await audit.record(conn, action="calendar.event_added", outcome="ok",
                                   actor_user_id=principal.user_id, device_id=principal.device_id,
                                   target=str(principal.user_id),
                                   detail={"event_id": ev["google_id"], "guests": len(fields["guests"]),
                                           "emailed": bool(email_guests and fields["guests"]), "via": "screen"})
    if failure is not None:
        log.info("calendar add failed for user %s: %s", principal.user_id, failure.code)
        if isinstance(failure, calendar.EventDeleted):
            # final fix: the same submit (request_id) of an event deleted in Google since: plain words, not a 502;
            # the form takes a new request id for its next tap
            raise HTTPException(409, ADD_DELETED)
        raise HTTPException(409 if failure.code == "invalid_grant" else 502, failure.words)
    return {"ok": True, "existing": ev["existing"],
            "event": {**calendar.public_event(ev), "google_id": ev["google_id"]}}


async def _calendar_list(conn, user_id) -> tuple[list[dict] | None, calendar_google.GoogleError | None]:
    status = await _connection_status(conn, user_id)
    if status == "not_connected":
        raise HTTPException(409, calendar.NOT_CONNECTED)
    if status != "ok":
        raise HTTPException(409, calendar_google.WORDS["invalid_grant"])
    try:
        return await calendar.calendar_list(conn, user_id), None
    except calendar_google.GoogleError as exc:
        return None, exc


def _google_failure(user_id, exc: calendar_google.GoogleError) -> HTTPException:
    log.info("calendar list failed for user %s: %s", user_id, exc.code)
    return HTTPException(409 if exc.code == "invalid_grant" else 502, exc.words)


@router.get("/calendars")
async def calendars(request: Request, principal: Principal = Depends(signed_in)):
    """The person's Google calendars (names from calendarList) and which are read."""
    async with request.app.state.pool.connection() as conn:
        cals, failure = await _calendar_list(conn, principal.user_id)
        row = await (await conn.execute("select calendar_ids from calendar_connections where user_id = %s",
                                        (principal.user_id,))).fetchone()
    if failure is not None:
        raise _google_failure(principal.user_id, failure)
    chosen = list(row["calendar_ids"]) if row else []
    return {"calendars": [{"id": c["id"], "name": c["name"], "primary": c["primary"], "chosen": c["id"] in chosen}
                          for c in cals], "chosen": chosen}


@router.put("/calendars")
async def choose_calendars(body: CalendarsIn, request: Request, principal: Principal = Depends(signed_in)):
    """Which calendars are read: ids from the person's own calendarList ("primary", or its own id, for the primary
    one). Calendars dropped lose their cached events and sync tokens; the next read syncs again."""
    uid = principal.user_id
    async with request.app.state.pool.connection() as conn:
        cals, failure = await _calendar_list(conn, uid)  # Google first, before the row is locked
        if failure is None:
            alias = {c["google_id"]: c["id"] for c in cals} | {c["id"]: c["id"] for c in cals}
            ids: list[str] = []
            for raw in body.ids:
                cal_id = alias.get(raw) if isinstance(raw, str) else None
                if cal_id is None:
                    raise HTTPException(422, "Pick calendars from your Google account.")
                if cal_id not in ids:
                    ids.append(cal_id)
            if not ids:
                raise HTTPException(422, "Pick at least one calendar.")
            if len(ids) > calendar.CALENDARS_MAX:
                raise HTTPException(422, f"Pick at most {calendar.CALENDARS_MAX} calendars.")
            async with conn.transaction():
                row = await (await conn.execute(
                    "select calendar_ids, sync_tokens from calendar_connections where user_id = %s for update",
                    (uid,))).fetchone()
                if row is None:
                    raise HTTPException(409, calendar.NOT_CONNECTED)
                dropped = [c for c in row["calendar_ids"] if c not in ids]
                tokens = {k: v for k, v in (row["sync_tokens"] or {}).items() if k in ids}
                await conn.execute("delete from calendar_events where user_id = %s and calendar_id = any(%s)",
                                   (uid, dropped))
                await conn.execute(
                    """update calendar_connections set calendar_ids = %s, sync_tokens = %s, last_synced_at = null
                       where user_id = %s""",
                    (ids, Jsonb(tokens), uid))
                await audit.record(conn, action="calendar.calendars_chosen", outcome="ok", actor_user_id=uid,
                                   device_id=principal.device_id, target=str(uid),
                                   detail={"count": len(ids), "dropped": len(dropped)})
    if failure is not None:
        raise _google_failure(uid, failure)
    return {"ok": True, "ids": ids}


# --- Release 3.8 Task 3: who may see the owner's calendar ---------------------------------------------------------

class AccessIn(BaseModel):
    access: Literal["off", "read"]
    confirm: bool = False


POND_CALENDAR_HERE = "{name}'s calendar switch is the Calendar group on its Tools tab."


def _outside_words(name: str) -> str:
    return f"{name} is hosted outside Pond; your events will leave this server."


@router.get("/agents")
async def calendar_agents(request: Request, principal: Principal = Depends(owner)):
    """The main agents with this owner's switch for each ("off" unless turned on) and whether it is hosted outside
    Pond (its switch needs a confirm). Release 3.9 final review: not the Pond agents, whose calendar switch is the
    Calendar group on their Tools tab (it sets the grant with the group, so the two never disagree)."""
    registry = request.app.state.registry
    async with request.app.state.pool.connection() as conn:
        have = await calendar.grants(conn, principal.user_id)
    out = []
    for iid, pkey in sorted(registry.main_agents().values(), key=lambda t: registry.display_name(*t).lower()):
        if registry.runtime_kind(iid) == "pond":
            continue
        out.append({"integration_id": iid, "profile_key": pkey, "agent": registry.display_name(iid, pkey),
                    "company": registry.integration(iid)["display_name"],
                    "access": have.get(f"{iid}:{pkey}", "off"),
                    "outside": registry.runtime_kind(iid) == "webhook"})
    return {"agents": out}


@router.put("/agents/{integration_id}/{profile_key}")
async def set_calendar_agent(integration_id: str, profile_key: str, body: AccessIn, request: Request,
                             principal: Principal = Depends(owner)):
    """Switch "Can see your calendar" for one main agent, for this owner's own calendar. An agent hosted outside
    Pond needs confirm: true to be switched on (409 {confirm_required, message} otherwise) and the passkey step-up
    (401 {step_up_required} otherwise); switching off needs neither. Release 3.9: a Pond agent is refused 409 here:
    its switch is the Calendar group on its Tools tab, which sets the grant too."""
    registry = request.app.state.registry
    if (integration_id, profile_key) not in set(registry.main_agents().values()):
        raise HTTPException(404, "No such agent.")
    name = registry.display_name(integration_id, profile_key)
    if registry.runtime_kind(integration_id) == "pond":
        raise HTTPException(409, POND_CALENDAR_HERE.format(name=name))
    if body.access == "read" and registry.runtime_kind(integration_id) == "webhook":
        if not body.confirm:
            raise HTTPException(409, {"confirm_required": True, "message": _outside_words(name)})
        _require_verified(principal)  # the passkey step-up, as People: the events leave this server
    async with request.app.state.pool.connection() as conn, conn.transaction():
        out = await calendar.set_access(conn, principal.user_id, integration_id, profile_key, body.access,
                                        principal.user_id, principal.device_id)
    return {**out, "integration_id": integration_id, "profile_key": profile_key, "name": name}
