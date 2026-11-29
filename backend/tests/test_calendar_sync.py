"""Release 3.8 Task 2: the calendar cache (a 7-days-back / 30-days-ahead window, full and incremental reads, the
daily full re-read), the scheduler's sync of every connected user, busy blocks, adding an event, choosing calendars,
and the calendar API (each person's own events only; a range outside the cache read live from Google, not stored).
No test reaches the real Google: calendar_google.HTTP is a FakeGoogle."""
import asyncio
import inspect
import json
import logging
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta

import httpx
import pytest
from psycopg.types.json import Jsonb

from uacc import calendar, calendar_google, vault
from uacc.api import calendar_routes
from uacc.timeutil import LOCAL_TZ, at_local, local_date

from .conftest import connect_user, insert_person, sign_in_as

H = {"x-uacc-request": "1"}
C = "/api/v2/calendar"


async def _all(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def _one(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def _sync(app, user_id, now=None) -> str:
    async with app.state.pool.connection() as conn:
        return await calendar.sync_user(conn, user_id, now or datetime.now(UTC))


def _timed(day: date, start: str, end: str, **extra) -> dict:
    s, e = at_local(day, time.fromisoformat(start)), at_local(day, time.fromisoformat(end))
    return {"summary": "Meeting", "start": {"dateTime": s.isoformat()}, "end": {"dateTime": e.isoformat()}, **extra}


def _all_day(day: date, **extra) -> dict:
    return {"summary": "Holiday", "start": {"date": day.isoformat()},
            "end": {"date": (day + timedelta(days=1)).isoformat()}, **extra}


def _list_requests(google, *, sync: bool | None = None) -> list[httpx.Request]:
    out = [r for r in google.requests if r.method == "GET" and r.url.path.endswith("/events")]
    if sync is not None:
        out = [r for r in out if ("syncToken" in r.url.params) == sync]
    return out


def _today() -> date:
    return local_date(datetime.now(UTC))


# --- the pure helpers ----------------------------------------------------------------------------------------------

def test_strip_html():
    assert calendar.strip_html("<p>Agenda<br>1. x</p>") == "Agenda\n1. x"
    assert calendar.strip_html("Tom &amp; Jerry &lt;3") == "Tom & Jerry <3"
    assert calendar.strip_html("<b>bold</b> <script>alert(1)</script>text") == "bold text"
    assert calendar.strip_html("<p>a</p><p>b</p><p></p><p></p><p>c</p>") == "a\nb\n\nc"
    assert calendar.strip_html(None) == ""
    assert calendar.strip_html("plain") == "plain"
    assert calendar.strip_html("<script/>x</script>after") == "after"  # self-closing script still hides its text
    assert calendar.strip_html("<style/>p{color:red}</style>ok") == "ok"
    assert calendar.strip_html("Meet <John at 5") == "Meet <John at 5"  # a bare "<word" is text, not a lost tag
    assert calendar.strip_html("a <b c and more") == "a <b c and more"
    assert calendar.strip_html("x<5 and y>3") == "x<5 and y>3"
    assert calendar.strip_html("<!-- note -->seen") == "seen"


def test_row_from_google_cancelled_and_all_day():
    assert calendar.row_from_google("primary", {"id": "x", "status": "cancelled"}) is None
    assert calendar.row_from_google("primary", {"id": "x", "summary": "no times"}) is None
    row = calendar.row_from_google("primary", {"id": "x", "summary": "Off", "start": {"date": "2026-11-20"},
                                               "end": {"date": "2026-11-21"}})
    assert row["all_day"] and row["start_date"] == date(2026, 11, 20) and row["end_date"] == date(2026, 11, 21)
    assert row["starts_at"] == datetime(2026, 11, 20, tzinfo=LOCAL_TZ)
    assert row["ends_at"] == datetime(2026, 11, 21, tzinfo=LOCAL_TZ)


def test_check_fields():
    ok = calendar.check_fields({"title": " Call ", "start": "2026-11-20T15:00", "end": "2026-11-20T15:30",
                                "guests": ["A@Example.com", "a@example.com", " b@example.org "]})
    assert ok["title"] == "Call" and ok["guests"] == ["a@example.com", "b@example.org"]
    assert ok["start"] == datetime(2026, 11, 20, 15, tzinfo=LOCAL_TZ) and not ok["all_day"]
    day = calendar.check_fields({"title": "Off", "start": "2026-11-20", "all_day": True})
    assert day["all_day"] and day["start"] == date(2026, 11, 20) and day["end"] == date(2026, 11, 21)
    bad = [
        {"title": "", "start": "2026-11-20T15:00", "end": "2026-11-20T16:00"},
        {"title": "x" * 201, "start": "2026-11-20T15:00", "end": "2026-11-20T16:00"},
        {"title": "x", "start": "2026-11-20T15:00", "end": "2026-11-20T15:00"},
        {"title": "x", "start": "2026-11-20T15:00", "end": "2026-11-20T14:00"},
        {"title": "x", "start": "2026-11-01T15:00", "end": "2026-11-16T15:00"},  # more than 14 days
        {"title": "x", "start": "soon", "end": "2026-11-20T16:00"},
        {"title": "x", "start": "2026-11-20T15:00", "end": "2026-11-20T16:00", "guests": ["not-an-email"]},
        {"title": "x", "start": "2026-11-20T15:00", "end": "2026-11-20T16:00",
         "guests": [f"g{i}@example.com" for i in range(51)]},
        {"title": "x", "start": "2026-11-20T15:00", "end": "2026-11-20T16:00", "location": "l" * 301},
        {"title": "x", "start": "2026-11-20T15:00", "end": "2026-11-20T16:00", "notes": "n" * 4001},
    ]
    for raw in bad:
        with pytest.raises(ValueError):
            calendar.check_fields(raw)


# --- sync ----------------------------------------------------------------------------------------------------------

async def test_full_sync_fills_window_and_strips_html(app, connected, google):
    today, uid = _today(), connected["user_id"]
    google.page_size = 2  # every page is read
    agenda = google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00", summary="Agenda",
                                                description="<p>Agenda<br>1. x</p>"))
    long = google.add_event("primary", _timed(today + timedelta(days=2), "10:00", "11:00",
                                              description="d" * 5000))
    crowd = google.add_event("primary", _timed(today + timedelta(days=3), "10:00", "11:00", attendees=[
        {"email": f"p{i}@example.com", "responseStatus": "accepted"} for i in range(60)]))
    google.add_event("primary", _timed(today - timedelta(days=3), "09:00", "09:30"))
    far = google.add_event("primary", _timed(today + timedelta(days=40), "10:00", "11:00"))
    assert await _sync(app, uid) == "ok"
    rows = {r["google_id"]: r for r in await _all(app, "select * from calendar_events where user_id = %s", uid)}
    assert len(rows) == 4 and far["id"] not in rows
    assert rows[agenda["id"]]["description"] == "Agenda\n1. x"
    assert rows[long["id"]]["description"] == "d" * calendar.DESCRIPTION_CHARS
    assert len(rows[crowd["id"]]["attendees"]) == calendar.ATTENDEES_MAX
    assert rows[crowd["id"]]["attendees"][0] == {"email": "p0@example.com", "response": "accepted"}
    full = _list_requests(google, sync=False)
    assert len(full) == 2  # 4 events in the window, 2 per page
    assert all(r.url.params["singleEvents"] == "true" and r.url.params["maxResults"] == "250" for r in full)
    assert "timeMin" in full[0].url.params and "timeMax" in full[0].url.params
    conn_row = await _one(app, "select * from calendar_connections where user_id = %s", uid)
    assert conn_row["sync_tokens"]["primary"].startswith("sync-")
    assert conn_row["full_synced_on"] == _today() and conn_row["last_synced_at"] is not None


async def test_incremental_uses_sync_token_and_drops_cancelled(app, connected, google):
    today, uid = _today(), connected["user_id"]
    keep = google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00"))
    gone = google.add_event("primary", _timed(today + timedelta(days=1), "12:00", "13:00"))
    assert await _sync(app, uid) == "ok"
    google.add_event("primary", {**gone, "status": "cancelled"})
    new = google.add_event("primary", _timed(today + timedelta(days=2), "10:00", "11:00", summary="New"))
    moved = google.add_event("primary", _timed(today + timedelta(days=45), "10:00", "11:00", id=keep["id"]))
    before = len(google.requests)
    assert await _sync(app, uid) == "ok"
    incremental = [r for r in google.requests[before:] if r.url.path.endswith("/events")]
    assert len(incremental) == 1 and incremental[0].url.params["syncToken"].startswith("sync-")
    assert "timeMin" not in incremental[0].url.params
    ids = {r["google_id"] for r in await _all(app, "select google_id from calendar_events where user_id = %s", uid)}
    assert ids == {new["id"]}  # cancelled deleted, the event moved 45 days ahead left the window
    assert moved["id"] == keep["id"]


async def test_410_falls_back_to_full_read(app, connected, google):
    today, uid = _today(), connected["user_id"]
    first = google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00"))
    assert await _sync(app, uid) == "ok"
    async with app.state.pool.connection() as conn:  # a stray row the full read must replace
        await conn.execute("insert into calendar_events (user_id, calendar_id, google_id, title, starts_at, ends_at) "
                           "values (%s, 'primary', 'stray', 'x', now(), now() + interval '1 hour')", (uid,))
    google.gone = True
    second = google.add_event("primary", _timed(today + timedelta(days=2), "10:00", "11:00"))
    before = len(google.requests)
    assert await _sync(app, uid) == "ok"
    reads = [r for r in google.requests[before:] if r.url.path.endswith("/events")]
    assert ["syncToken" in r.url.params for r in reads] == [True, False]
    ids = {r["google_id"] for r in await _all(app, "select google_id from calendar_events where user_id = %s", uid)}
    assert ids == {first["id"], second["id"]}


async def test_new_local_day_forces_full_read(app, connected, google):
    uid, today = connected["user_id"], _today()
    google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00"))
    late = at_local(today, time(23, 59))
    assert await _sync(app, uid, late) == "ok"
    before = len(google.requests)
    assert await _sync(app, uid, late + timedelta(seconds=30)) == "ok"  # same local day: incremental
    assert ["syncToken" in r.url.params for r in _list_requests(google)[-1:]] == [True]
    assert len(google.requests) > before
    assert await _sync(app, uid, late + timedelta(minutes=2)) == "ok"  # 00:01 the next local day: full read
    assert "syncToken" not in _list_requests(google)[-1].url.params
    row = await _one(app, "select full_synced_on from calendar_connections where user_id = %s", uid)
    assert row["full_synced_on"] == today + timedelta(days=1)


async def test_a_second_sync_at_once_waits_for_none(app, connected, google):
    """While one sync holds the person's sync lock, another answers at once without asking Google."""
    uid = connected["user_id"]
    async with app.state.pool.connection() as holder, holder.transaction():
        await holder.execute("select pg_advisory_xact_lock(hashtext('calendar.sync'), hashtext(%s::text))", (uid,))
        assert await _sync(app, uid) == "ok"
        assert not google.requests
    assert await _sync(app, uid) == "ok"
    assert google.requests


async def test_sync_on_a_production_connection_commits(app, connected, google):
    """Production's pool is not autocommit: a sync commits its rows, and a grant Google ended leaves the 'reconnect'
    mark committed too (sync_user answers, never raises a GoogleError out of its transaction)."""
    import psycopg
    from psycopg.rows import dict_row
    uid = connected["user_id"]
    google.add_event("primary", _timed(_today() + timedelta(days=1), "10:00", "11:00"))
    for invalid in (False, True):
        google.invalid_grant = invalid
        calendar_google.clear_cache()
        async with await psycopg.AsyncConnection.connect(app.state.settings.dsn(), row_factory=dict_row) as raw:
            assert raw.autocommit is False
            async with raw:  # the pool's pattern: commit on a clean exit
                await raw.execute("select 1")
                result = await calendar.sync_user(raw, uid, datetime.now(UTC) + timedelta(days=1 if invalid else 0))
            assert result == ("reconnect" if invalid else "ok")
        row = await _one(app, "select status from calendar_connections where user_id = %s", uid)
        assert row["status"] == ("reconnect" if invalid else "ok")
        assert len(await _all(app, "select 1 from calendar_events where user_id = %s", uid)) == 1


async def test_sync_all_one_user_failing_does_not_stop_others(app, google, monkeypatch, caplog):
    today = _today()
    google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00"))
    a, b, c = [await insert_person(app, "owner", n) for n in ("A", "B", "C")]
    for person in (a, b, c):
        await connect_user(app, google, person["user_id"])
    async with app.state.pool.connection() as conn:  # A's grant was revoked at Google
        await conn.execute("update calendar_connections set refresh_ciphertext = %s where user_id = %s",
                           (vault.encrypt("revoked"), a["user_id"]))
    real = calendar.sync_user

    async def flaky(conn, user_id, now):
        if user_id == b["user_id"]:
            raise RuntimeError("Meeting with the secret client")
        return await real(conn, user_id, now)

    monkeypatch.setattr(calendar, "sync_user", flaky)
    with caplog.at_level(logging.INFO, logger="uacc.calendar"):
        await calendar.sync_all(app.state.pool, datetime.now(UTC))
    states = {r["user_id"]: r for r in await _all(app, "select * from calendar_connections")}
    assert states[a["user_id"]]["status"] == "reconnect"
    assert states[c["user_id"]]["last_synced_at"] is not None
    assert len(await _all(app, "select 1 from calendar_events where user_id = %s", c["user_id"])) == 1
    text = caplog.text
    assert str(b["user_id"]) in text and "secret client" not in text and "Meeting" not in text


async def test_reconnect_status_on_invalid_grant(app, client, connected, google):
    google.invalid_grant = True
    r = await client.get(f"{C}/events")
    assert r.status_code == 200, r.text
    assert r.json() == {"events": [], "status": "reconnect"}
    row = await _one(app, "select status from calendar_connections where user_id = %s", connected["user_id"])
    assert row["status"] == "reconnect"
    r = await client.post(f"{C}/events", headers=H, json={"title": "x", "start": "2026-11-20T10:00",
                                                          "end": "2026-11-20T11:00"})
    assert r.status_code == 409 and "Connect again" in r.json()["detail"]


async def test_events_route_not_connected(app, client, signed_in, google):
    r = await client.get(f"{C}/events")
    assert r.status_code == 200 and r.json() == {"events": [], "status": "not_connected"}


# --- the API -------------------------------------------------------------------------------------------------------

async def _cached(app, user_id, google_id, title, day_offset=1):
    start = at_local(_today() + timedelta(days=day_offset), time(10))
    async with app.state.pool.connection() as conn:
        await conn.execute(
            """insert into calendar_events (user_id, calendar_id, google_id, title, starts_at, ends_at, attendees)
               values (%s, 'primary', %s, %s, %s, %s, %s)""",
            (user_id, google_id, title, start, start + timedelta(hours=1), Jsonb([])))
        await conn.execute("update calendar_connections set last_synced_at = now(), full_synced_on = %s "
                           "where user_id = %s", (_today(), user_id))


async def test_events_route_is_own_only(app, client, connected, member_connected, google):
    await _cached(app, connected["user_id"], "owner-ev", "Owner's call")
    await _cached(app, member_connected["user_id"], "member-ev", "Member's call")
    r = await client.get(f"{C}/events", params={"user_id": str(connected["user_id"])})  # the member's cookie
    assert r.status_code == 200, r.text
    body = r.json()
    assert [e["title"] for e in body["events"]] == ["Member's call"] and body["status"] == "ok"
    assert set(body["events"][0]) == {"id", "title", "start", "end", "all_day", "start_date", "end_date",
                                      "location", "description", "attendees", "organizer_email", "html_link"}
    sign_in_as(client, connected)
    r = await client.get(f"{C}/events")
    assert [e["title"] for e in r.json()["events"]] == ["Owner's call"]
    assert not google.requests  # both caches were fresh: Google was not asked
    # no route takes another person's id: the only inputs are the range and the event body
    params = set(inspect.signature(calendar_routes.events).parameters) - {"request", "principal"}
    assert params == {"from_", "days"}


async def test_events_route_range_and_days(app, client, connected, google):
    today = _today()
    google.add_event("primary", _all_day(today + timedelta(days=2), summary="Off"))
    google.add_event("primary", _timed(today + timedelta(days=2), "09:00", "10:00", summary="Early"))
    google.add_event("primary", _timed(today + timedelta(days=20), "09:00", "10:00", summary="Later"))
    r = await client.get(f"{C}/events")  # default: today and the next 14 days
    body = r.json()
    assert body["status"] == "ok" and body["last_synced_at"]
    assert [e["title"] for e in body["events"]] == ["Off", "Early"]  # all-day first on its day
    assert body["events"][0]["all_day"] and body["events"][0]["start_date"] == (today + timedelta(days=2)).isoformat()
    assert body["events"][1]["start"].endswith("+08:00")
    r = await client.get(f"{C}/events", params={"from": (today + timedelta(days=19)).isoformat(), "days": 2})
    assert [e["title"] for e in r.json()["events"]] == ["Later"]
    for days in (0, 43):
        assert (await client.get(f"{C}/events", params={"days": days})).status_code == 422
    for bad in ("tomorrow", "9999-12-31", "0001-01-01"):
        assert (await client.get(f"{C}/events", params={"from": bad})).status_code == 422


async def test_events_route_reads_live_outside_window(app, client, connected, google):
    today, uid = _today(), connected["user_id"]
    month = today + timedelta(days=60)
    google.add_event("primary", _timed(month + timedelta(days=3), "10:00", "11:00", summary="Far",
                                       description="<p>Bring<br>the deck</p>" + "z" * 5000,
                                       attendees=[{"email": f"p{i}@example.com"} for i in range(60)]))
    google.add_event("primary", _timed(month + timedelta(days=50), "10:00", "11:00", summary="Too far"))
    r = await client.get(f"{C}/events", params={"from": month.isoformat(), "days": 42})
    assert r.status_code == 200, r.text
    events = r.json()["events"]
    assert [e["title"] for e in events] == ["Far"]
    assert events[0]["description"].startswith("Bring\nthe deck")
    assert len(events[0]["description"]) == calendar.DESCRIPTION_CHARS
    assert len(events[0]["attendees"]) == calendar.ATTENDEES_MAX
    reads = _list_requests(google, sync=False)
    assert reads and reads[-1].url.params["timeMin"].startswith(
        at_local(month, time(0)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"))
    stored = await _all(app, "select title from calendar_events where user_id = %s", uid)
    assert "Far" not in {s["title"] for s in stored}  # read live, not stored
    # the live read's own fetched time, not the cache's last sync
    fetched = datetime.fromisoformat(r.json()["last_synced_at"])
    assert abs((datetime.now(UTC) - fetched).total_seconds()) < 30 and r.json()["status"] == "ok"
    # the same range again within STALE_S is answered from memory, without asking Google
    n = len(google.requests)
    again = await client.get(f"{C}/events", params={"from": month.isoformat(), "days": 42})
    assert again.json() == r.json() and len(google.requests) == n
    # the past is read live too
    google.add_event("primary", _timed(today - timedelta(days=30), "10:00", "11:00", summary="Old"))
    r = await client.get(f"{C}/events", params={"from": (today - timedelta(days=31)).isoformat(), "days": 3})
    assert [e["title"] for e in r.json()["events"]] == ["Old"]


async def test_add_event_no_email_by_default(app, client, connected, google):
    day = (_today() + timedelta(days=1)).isoformat()
    body = {"title": "Call with Ana", "start": f"{day}T15:00", "end": f"{day}T15:30", "location": "Zoom",
            "notes": "Pricing", "guests": ["Ana@Example.com"]}
    r = await client.post(f"{C}/events", headers=H, json=body)
    assert r.status_code == 201, r.text
    posts = [q for q in google.requests if q.method == "POST" and q.url.path.endswith("/events")]
    assert len(posts) == 1 and posts[0].url.params["sendUpdates"] == "none"
    assert posts[0].url.path == "/calendar/v3/calendars/primary/events"
    sent = json.loads(posts[0].content)
    assert sent["summary"] == "Call with Ana" and sent["attendees"] == [{"email": "ana@example.com"}]
    assert sent["start"] == {"dateTime": f"{day}T15:00:00+08:00", "timeZone": "Etc/GMT-8"}  # the suite's UTC+8 instance
    gid = r.json()["event"]["google_id"]
    cached = await _one(app, "select * from calendar_events where google_id = %s", gid)
    assert cached["title"] == "Call with Ana" and cached["user_id"] == connected["user_id"]
    r = await client.post(f"{C}/events", headers=H, json={**body, "email_guests": True})
    assert r.status_code == 201, r.text
    posts = [q for q in google.requests if q.method == "POST" and q.url.path.endswith("/events")]
    assert posts[-1].url.params["sendUpdates"] == "all"
    audits = await _all(app, "select detail from audit_log where action = 'calendar.event_added' and "
                             "actor_user_id = %s order by id", connected["user_id"])
    assert [a["detail"]["emailed"] for a in audits] == [False, True]
    assert audits[0]["detail"] == {"event_id": gid, "guests": 1, "emailed": False, "via": "screen"}
    assert all("Ana" not in json.dumps(a["detail"]) and "Pricing" not in json.dumps(a["detail"]) for a in audits)


async def test_add_event_with_id_is_idempotent(app, connected, google):
    uid = connected["user_id"]
    day = _today() + timedelta(days=1)
    fields = calendar.check_fields({"title": "Once", "start": f"{day}T09:00", "end": f"{day}T09:30"})
    async with app.state.pool.connection() as conn:
        one = await calendar.add_event(conn, uid, fields, event_id="abc0123456789")
        two = await calendar.add_event(conn, uid, fields, event_id="abc0123456789")
    assert one["google_id"] == two["google_id"] == "abc0123456789"
    assert len(google.events["primary"]) == 1
    assert len(await _all(app, "select 1 from calendar_events where user_id = %s", uid)) == 1
    with pytest.raises(ValueError):
        async with app.state.pool.connection() as conn:
            await calendar.add_event(conn, uid, fields, event_id="NOT-base32hex!")


async def test_change_event_patches_with_etag(app, connected, google):
    uid = connected["user_id"]
    ev = google.add_event("primary", _timed(_today() + timedelta(days=1), "10:00", "11:00", summary="Old"))
    etag = ev["etag"]
    async with app.state.pool.connection() as conn:
        out = await calendar.change_event(conn, uid, ev["id"], etag, {"title": "New"})
        assert out["title"] == "New" and out["etag"] != etag
        with pytest.raises(calendar_google.GoogleError) as err:
            await calendar.change_event(conn, uid, ev["id"], etag, {"title": "Again"})
    assert err.value.code == "precondition"
    patch = next(q for q in google.requests if q.method == "PATCH")
    assert patch.headers["if-match"] == etag and patch.url.params["sendUpdates"] == "none"
    assert json.loads(patch.content) == {"summary": "New"}


async def test_add_event_rejects_bad_fields(app, client, connected, google):
    day = (_today() + timedelta(days=1)).isoformat()
    good = {"title": "x", "start": f"{day}T15:00", "end": f"{day}T16:00"}
    for bad in ({**good, "end": f"{day}T15:00"}, {**good, "guests": ["bad@"]},
                {**good, "guests": [f"g{i}@example.com" for i in range(51)]}):
        r = await client.post(f"{C}/events", headers=H, json=bad)
        assert r.status_code == 422, r.text
        assert isinstance(r.json()["detail"], str)
    assert not [q for q in google.requests if q.method == "POST" and q.url.path.endswith("/events")]


async def test_choose_calendars_validates_ids(app, client, connected, google):
    uid = connected["user_id"]
    team = "team@group.calendar.google.com"
    google.calendars.append({"id": team, "summary": "Team", "accessRole": "reader"})
    r = await client.get(f"{C}/calendars")
    assert r.status_code == 200, r.text
    cals = r.json()["calendars"]
    assert [(c["id"], c["name"], c["chosen"]) for c in cals] == [("primary", google.email, True), (team, "Team", False)]
    for bad in (["nope@example.com"], ["primary", "x" * 400], []):
        r = await client.put(f"{C}/calendars", headers=H, json={"ids": bad})
        assert r.status_code == 422, (bad, r.text)
    r = await client.put(f"{C}/calendars", headers=H, json={"ids": ["primary", team, google.email]})
    assert r.status_code == 200 and r.json()["ids"] == ["primary", team]  # the primary's own id is "primary"
    google.add_event(team, _timed(_today() + timedelta(days=1), "10:00", "11:00", summary="Standup"))
    assert await _sync(app, uid) == "ok"
    assert (await _one(app, "select count(*) n from calendar_events where calendar_id = %s", team))["n"] == 1
    r = await client.put(f"{C}/calendars", headers=H, json={"ids": ["primary"]})
    assert r.status_code == 200
    assert (await _one(app, "select count(*) n from calendar_events where calendar_id = %s", team))["n"] == 0
    row = await _one(app, "select calendar_ids, sync_tokens from calendar_connections where user_id = %s", uid)
    assert list(row["calendar_ids"]) == ["primary"] and team not in row["sync_tokens"]


async def test_busy_blocks_times_only(app, connected, google):
    uid, today = connected["user_id"], _today()
    google.add_event("primary", _timed(today, "10:00", "11:00", summary="Secret deal", location="HQ"))
    google.add_event("primary", _all_day(today, summary="Conference"))
    google.add_event("primary", _timed(today, "10:30", "10:45"))  # inside 10-11: merged
    google.add_event("primary", _timed(today, "11:00", "11:30"))  # touches 10-11: merged
    google.add_event("primary", _timed(today, "14:00", "15:00"))
    google.add_event("primary", _timed(today, "14:30", "16:00"))  # overlaps 14-15: merged
    google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00"))
    assert await _sync(app, uid) == "ok"
    async with app.state.pool.connection() as conn:
        blocks = await calendar.busy_blocks(conn, uid, today)
    assert blocks == [{"start": "10:00", "end": "11:30"}, {"start": "14:00", "end": "16:00"}, {"all_day": True}]
    assert "title" not in json.dumps(blocks) and "Secret" not in json.dumps(blocks)


async def test_events_between_query_and_limit(app, connected, google):
    uid, today = connected["user_id"], _today()
    google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00", summary="Lunch",
                                       location="Riverside"))
    google.add_event("primary", _timed(today + timedelta(days=1), "12:00", "13:00", summary="Demo",
                                       description="with 100%_ off"))
    assert await _sync(app, uid) == "ok"
    start, end = at_local(today, time(0)), at_local(today + timedelta(days=7), time(0))
    async with app.state.pool.connection() as conn:
        assert [e["title"] for e in await calendar.events_between(conn, uid, start, end, "riverside")] == ["Lunch"]
        assert [e["title"] for e in await calendar.events_between(conn, uid, start, end, "100%_")] == ["Demo"]
        assert [e["title"] for e in await calendar.events_between(conn, uid, start, end, "%")] == ["Demo"]
        assert len(await calendar.events_between(conn, uid, start, end, limit=1)) == 1


async def test_ensure_fresh_skips_a_fresh_cache(app, connected, google):
    uid = connected["user_id"]
    now = datetime.now(UTC)
    assert await calendar.ensure_fresh(app.state.pool, uid, now) == "ok"
    n = len(google.requests)
    assert await calendar.ensure_fresh(app.state.pool, uid, now + timedelta(seconds=60)) == "ok"
    assert len(google.requests) == n
    assert await calendar.ensure_fresh(app.state.pool, uid, now + timedelta(seconds=calendar.STALE_S + 1)) == "ok"
    assert len(google.requests) > n


def test_scheduler_registers_calendar_sync():
    from uacc import main
    src = inspect.getsource(main)
    assert 'sched.register("calendar.sync", calendar.SYNC_EVERY_S, lambda now: calendar.schedule_sync(pool, now))' \
        in src
    assert "await calendar.stop()" in src
    assert calendar_routes.router.prefix == C


# --- fix round 1 -----------------------------------------------------------------------------------------------------

TEAM = "team@group.calendar.google.com"


async def test_unshared_secondary_calendar_is_dropped_not_a_failure(app, connected, google):
    uid, today = connected["user_id"], _today()
    google.calendars.append({"id": TEAM, "summary": "Team"})
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set calendar_ids = %s where user_id = %s",
                           (["primary", TEAM], uid))
    google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00", summary="Mine"))
    google.add_event(TEAM, _timed(today + timedelta(days=1), "12:00", "13:00", summary="Standup"))
    assert await _sync(app, uid) == "ok"
    assert len(await _all(app, "select 1 from calendar_events where user_id = %s", uid)) == 2
    for status in (404, 403):
        google.calendar_errors[TEAM] = status
        async with app.state.pool.connection() as conn:
            await conn.execute("update calendar_connections set calendar_ids = %s, last_synced_at = null "
                               "where user_id = %s", (["primary", TEAM], uid))
        later = datetime.now(UTC) + timedelta(days=1)  # a new local day: a full read of every calendar
        assert await _sync(app, uid, later) == "ok"
        row = await _one(app, "select * from calendar_connections where user_id = %s", uid)
        assert list(row["calendar_ids"]) == ["primary"] and TEAM not in row["sync_tokens"]
        assert row["status"] == "ok" and row["last_synced_at"] == later
        assert row["full_synced_on"] == local_date(later)
        titles = [r["title"] for r in await _all(app, "select title from calendar_events where user_id = %s", uid)]
        assert titles == ["Mine"]
    audits = await _all(app, "select detail, actor_user_id from audit_log where action = "
                             "'calendar.calendar_dropped' and target = %s order by id", str(uid))
    assert audits[0]["detail"] == {"calendars": 1, "events": 1}
    assert audits[0]["actor_user_id"] == uid  # final fix R-3: grouped with the person on the audit screen
    assert "Team" not in json.dumps([a["detail"] for a in audits])


async def test_unavailable_calendar_is_still_an_error(app, connected, google):
    uid = connected["user_id"]
    google.calendars.append({"id": TEAM, "summary": "Team"})
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set calendar_ids = %s where user_id = %s",
                           (["primary", TEAM], uid))
    google.calendar_errors[TEAM] = 503
    assert await _sync(app, uid) == "error"
    row = await _one(app, "select calendar_ids, last_synced_at from calendar_connections where user_id = %s", uid)
    assert list(row["calendar_ids"]) == ["primary", TEAM] and row["last_synced_at"] is None
    google.calendar_errors["primary"] = 404  # the primary calendar is never dropped
    assert await _sync(app, uid) == "error"
    assert "primary" in (await _one(app, "select calendar_ids from calendar_connections where user_id = %s",
                                    uid))["calendar_ids"]


async def test_scheduled_sync_runs_in_the_background_one_at_a_time(app, google, monkeypatch):
    from uacc import scheduler
    a, b = [await insert_person(app, "owner", n) for n in ("A", "B")]
    for person in (a, b):
        await connect_user(app, google, person["user_id"])
    gate, started, done = asyncio.Event(), [], []

    async def slow(conn, user_id, now):
        started.append(user_id)
        if user_id == a["user_id"]:
            await gate.wait()  # A's Google never answers until the test lets it
        done.append(user_id)
        return "ok"

    monkeypatch.setattr(calendar, "sync_user", slow)
    monkeypatch.setattr(calendar, "USER_SYNC_TIMEOUT_S", 0.3)
    sched = scheduler.Scheduler(app.state.pool)
    sched.register("calendar.sync", 1, lambda now: calendar.schedule_sync(app.state.pool, now))
    try:
        t0 = datetime.now(UTC)
        loop = asyncio.get_running_loop()
        began = loop.time()
        await sched.tick(t0)
        assert loop.time() - began < 0.2  # the tick does not wait on the sync
        first = calendar._RUN
        assert first is not None and not first.done()
        await asyncio.sleep(0.05)
        await sched.tick(t0 + timedelta(seconds=2))  # due again while the first run is in flight: skipped
        assert calendar._RUN is first and started == [a["user_id"]]
        await asyncio.wait_for(first, 2)  # A is abandoned after USER_SYNC_TIMEOUT_S, then B runs
        assert started == [a["user_id"], b["user_id"]] and done == [b["user_id"]]
        await sched.tick(t0 + timedelta(seconds=4))  # the next tick starts a new run
        assert calendar._RUN is not first
        gate.set()
        await asyncio.wait_for(calendar._RUN, 2)
    finally:
        gate.set()
        await calendar.stop()


async def test_live_read_skips_a_failing_calendar_partial(app, client, connected, google):
    uid, today = connected["user_id"], _today()
    google.calendars.append({"id": TEAM, "summary": "Team"})
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set calendar_ids = %s where user_id = %s",
                           (["primary", TEAM], uid))
    month = today + timedelta(days=90)
    google.add_event("primary", _timed(month + timedelta(days=1), "10:00", "11:00", summary="Mine"))
    google.add_event(TEAM, _timed(month + timedelta(days=1), "12:00", "13:00", summary="Team thing"))
    google.calendar_errors[TEAM] = 503
    r = await client.get(f"{C}/events", params={"from": month.isoformat(), "days": 7})
    assert r.json()["status"] == "partial" and [e["title"] for e in r.json()["events"]] == ["Mine"]
    google.calendar_errors["primary"] = 503  # every calendar failing: "error" (and nothing remembered)
    r = await client.get(f"{C}/events", params={"from": (month + timedelta(days=1)).isoformat(), "days": 7})
    assert r.json() == {"events": [], "status": "error", "last_synced_at": None}


async def test_live_read_sorts_before_the_cap(app, connected, google, monkeypatch):
    uid, today = connected["user_id"], _today()
    month = today + timedelta(days=90)
    google.page_size = 2
    for offset in (5, 1, 4, 2, 3):  # Google's page order is not start order
        google.add_event("primary", _timed(month + timedelta(days=offset), "10:00", "11:00", summary=f"d{offset}"))
    async with app.state.pool.connection() as conn:
        live = await calendar.events_live(conn, uid, month, 7, limit=2)
    assert [e["title"] for e in live["events"]] == ["d1", "d2"]


async def test_add_event_request_id_makes_one_event(app, client, connected, google):
    day = (_today() + timedelta(days=1)).isoformat()
    rid = "6a1b5bde-0f1c-4b9e-9a59-0d6c3f1e2a77"
    body = {"title": "Once", "start": f"{day}T09:00", "end": f"{day}T09:30", "request_id": rid}
    one = await client.post(f"{C}/events", headers=H, json=body)
    two = await client.post(f"{C}/events", headers=H, json=body)
    assert one.status_code == two.status_code == 201, (one.text, two.text)
    assert one.json()["existing"] is False and two.json()["existing"] is True
    gid = one.json()["event"]["google_id"]
    assert gid == two.json()["event"]["google_id"] == calendar.event_id_for(uuid.UUID(rid))
    assert re.fullmatch(r"[0-9a-v]{26}", gid)
    assert len(google.events["primary"]) == 1
    audits = await _all(app, "select 1 from audit_log where action = 'calendar.event_added' and actor_user_id = %s",
                        connected["user_id"])
    assert len(audits) == 1
    assert (await client.post(f"{C}/events", headers=H, json={**body, "request_id": "nope"})).status_code == 422


async def test_add_event_cache_failure_still_answers_the_event(app, client, connected, google, monkeypatch, caplog):
    import psycopg

    async def broken(conn, user_id, row):
        raise psycopg.errors.QueryCanceled("canceled")

    monkeypatch.setattr(calendar, "_upsert", broken)
    day = (_today() + timedelta(days=1)).isoformat()
    with caplog.at_level(logging.WARNING, logger="uacc.calendar"):
        r = await client.post(f"{C}/events", headers=H, json={"title": "Kept at Google", "start": f"{day}T09:00",
                                                              "end": f"{day}T09:30"})
    assert r.status_code == 201, r.text
    assert r.json()["event"]["id"] is None and r.json()["event"]["google_id"] in google.events["primary"]
    assert "cache write failed" in caplog.text and "Kept at Google" not in caplog.text
    audits = await _all(app, "select 1 from audit_log where action = 'calendar.event_added' and actor_user_id = %s",
                        connected["user_id"])
    assert len(audits) == 1  # the transaction stayed usable after the failed cache write


async def test_calendar_list_reads_every_page_and_never_cuts_an_id(app, client, connected, google):
    long_id = "x" * 400 + "@group.calendar.google.com"  # longer than the old 320 cut, under the 1024 limit
    too_long = "y" * 1100 + "@group.calendar.google.com"
    google.calendars += [{"id": f"c{i}@group.calendar.google.com", "summary": f"C{i}"} for i in range(4)]
    google.calendars += [{"id": long_id, "summary": "Long"}, {"id": too_long, "summary": "Too long"}]
    google.calendar_list_page_size = 2
    r = await client.get(f"{C}/calendars")
    ids = [c["id"] for c in r.json()["calendars"]]
    assert ids[0] == "primary" and len(ids) == 6 and long_id in ids and too_long not in ids
    r = await client.put(f"{C}/calendars", headers=H, json={"ids": ["primary", long_id]})
    assert r.status_code == 200 and r.json()["ids"] == ["primary", long_id]


# --- final fix round ---------------------------------------------------------------------------------------------

async def test_sync_all_sweeps_everyones_expired_connect_states(app, google, signed_in):
    """M-8: a Connect state of a person who never taps Connect again is deleted a day after it expired."""
    a = await insert_person(app, "owner", "Never Again")
    now = datetime.now(UTC)
    async with app.state.pool.connection() as conn:
        for person, expired in ((a, timedelta(days=2)), (signed_in, timedelta(hours=1))):
            await conn.execute(
                """insert into calendar_oauth_states (state_hash, user_id, device_id, browser_hash,
                                                      verifier_ciphertext, expires_at)
                   values (%s, %s, %s, %s, %s, %s)""",
                (uuid.uuid4().bytes, person["user_id"], person["device_id"], b"b", b"v", now - expired))
    await calendar.sync_all(app.state.pool, now)
    left = [r["user_id"] for r in await _all(app, "select user_id from calendar_oauth_states")]
    assert left == [signed_in["user_id"]]  # expired under a day ago: kept


async def test_a_run_that_fails_before_syncing_anyone_is_logged(app, google, monkeypatch, caplog):
    """Task 2 parked: an exception out of sync_all itself (the user list) is logged by its done-callback."""
    class Broken:
        def connection(self):
            raise RuntimeError("pool gone: postgresql://uacc:secret@db")
    with caplog.at_level(logging.WARNING, logger="uacc.calendar"):
        task = await calendar.schedule_sync(Broken(), datetime.now(UTC))
        with pytest.raises(RuntimeError):
            await task
        await asyncio.sleep(0)  # the done-callback runs on the next loop pass
    assert "the run failed before syncing anyone: RuntimeError" in caplog.text and "secret" not in caplog.text
    calendar._RUN = None


async def test_sync_all_timeout_log_says_what_timed_out(app, google, monkeypatch, caplog):
    """Task 2 parked: the bound and a timeout raised inside the sync are logged apart, by user id only."""
    a, b = [await insert_person(app, "owner", n) for n in ("Slow", "Socket")]
    for person in (a, b):
        await connect_user(app, google, person["user_id"])

    async def fake(conn, user_id, now):
        if user_id == a["user_id"]:
            await asyncio.sleep(5)
        raise TimeoutError("read timed out talking to Bearer x")

    monkeypatch.setattr(calendar, "sync_user", fake)
    monkeypatch.setattr(calendar, "USER_SYNC_TIMEOUT_S", 0.1)
    with caplog.at_level(logging.WARNING, logger="uacc.calendar"):
        await calendar.sync_all(app.state.pool, datetime.now(UTC))
    assert f"user {a['user_id']}'s sync ran past the 0.1 s bound" in caplog.text
    assert f"user {b['user_id']}'s sync failed on a timeout inside it (TimeoutError)" in caplog.text
    assert "Bearer" not in caplog.text


async def test_events_route_does_not_wait_on_a_slow_google(app, client, connected, google, monkeypatch):
    """M-4: GET /events bounds the refresh (USER_SYNC_TIMEOUT_S) and answers "error" from the cache."""
    uid, today = connected["user_id"], _today()
    google.add_event("primary", _timed(today + timedelta(days=1), "10:00", "11:00", summary="Cached"))
    assert await _sync(app, uid) == "ok"
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set last_synced_at = now() - interval '1 hour' "
                           "where user_id = %s", (uid,))

    async def hang(conn, user_id, now):
        await asyncio.sleep(5)

    monkeypatch.setattr(calendar, "sync_user", hang)
    monkeypatch.setattr(calendar, "USER_SYNC_TIMEOUT_S", 0.1)
    r = await client.get(f"{C}/events")
    assert r.status_code == 200
    assert r.json()["status"] == "error" and [e["title"] for e in r.json()["events"]] == ["Cached"]


async def test_resubmitting_an_add_whose_event_was_deleted_is_plain_words(app, client, connected, google):
    """Task 2 parked: the same request_id after the event was deleted at Google is a 409 in plain words, not 502."""
    day = (_today() + timedelta(days=1)).isoformat()
    body = {"title": "Once", "start": f"{day}T09:00", "end": f"{day}T09:30",
            "request_id": "1b7e2c55-3a3f-4c1e-8f43-2f7d2d0b9a11"}
    one = await client.post(f"{C}/events", headers=H, json=body)
    assert one.status_code == 201, one.text
    google.events["primary"][one.json()["event"]["google_id"]]["status"] = "cancelled"  # deleted in Google
    again = await client.post(f"{C}/events", headers=H, json=body)
    assert again.status_code == 409 and again.json()["detail"] == calendar_routes.ADD_DELETED


async def test_a_failed_live_read_is_remembered_briefly(app, client, connected, google):
    """Task 2 parked: a range whose live read failed is not asked of Google again on every render."""
    month = _today() + timedelta(days=90)
    google.calendar_errors["primary"] = 503
    params = {"from": month.isoformat(), "days": 7}
    first = await client.get(f"{C}/events", params=params)
    assert first.json()["status"] == "error"
    reads = len(_list_requests(google))
    google.calendar_errors.clear()
    second = await client.get(f"{C}/events", params=params)
    assert second.json()["status"] == "error" and len(_list_requests(google)) == reads  # answered from memory
    for key, (when, err) in list(calendar._LIVE_FAILED.items()):
        calendar._LIVE_FAILED[key] = (when - calendar.LIVE_FAILED_S, err)
    third = await client.get(f"{C}/events", params=params)
    assert third.json()["status"] == "ok" and len(_list_requests(google)) > reads
