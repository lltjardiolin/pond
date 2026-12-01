"""Release 3.10 Task 8: Drive by incremental consent (`drive.file` only) and the narrow Drive client. No test reaches
the real Google: calendar_google.HTTP is a FakeGoogle, which answers the Drive subset Pond uses and refuses any other
`q` (so a stray query fails the test)."""
import json
import logging
from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest

from uacc import calendar_google, drive_google
from uacc.calendar_google import DRIVE_SCOPE

from .fake_google import FOLDER_Q, FILES_Q
from .test_calendar_connect import CB, C, H, _drop_session, _one, _set_app

THREE = {*calendar_google.CALENDAR_SCOPES, DRIVE_SCOPE}


async def _start(client, body=None) -> dict:
    r = await client.post(f"{C}/google/connect", headers=H, **({"json": body} if body is not None else {}))
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    return {"url": url, **{k: v[0] for k, v in parse_qs(urlparse(url).query).items()}}


async def _callback(client, q, code="the-code"):
    session = client.cookies.get("uacc_session")
    _drop_session(client)
    r = await client.get(CB, params={"state": q["state"], "code": code})
    client.cookies.set("uacc_session", session)
    return r


# --- incremental consent -------------------------------------------------------------------------------------------

async def test_connect_with_drive_asks_three_scopes(app, client, signed_in, google):
    await _set_app(client)
    q = await _start(client, {"drive": True})
    assert set(q["scope"].split()) == THREE and q["include_granted_scopes"] == "true"
    row = await _one(app, "select wants_drive from calendar_oauth_states")
    assert row["wants_drive"] is True
    plain = await _start(client)  # no body: the calendar's two, as 3.8
    assert set(plain["scope"].split()) == set(calendar_google.CALENDAR_SCOPES)
    off = await _start(client, {"drive": False})
    assert DRIVE_SCOPE not in off["scope"]


async def test_first_connect_with_drive_gets_calendar_too(app, client, signed_in, google):
    await _set_app(client)
    q = await _start(client, {"drive": True})
    google.approve(q["url"])
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?connected=1&drive=1"
    row = await _one(app, "select status, scopes from calendar_connections where user_id = %s", signed_in["user_id"])
    assert row["status"] == "ok" and row["scopes"] == sorted(THREE)
    body = (await client.get(f"{C}/status")).json()
    assert body["connected"] is True and body["drive"] == {"connected": True, "status": "ok"}


async def test_drive_not_granted_says_so_and_calendar_keeps_working(app, client, connected, google):
    u = connected["user_id"]
    before = await _one(app, "select * from calendar_connections where user_id = %s", u)
    q = await _start(client, {"drive": True})
    google.approve(q["url"], drive=False)  # the person unticked Drive
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?calendar_error=drive_scope"
    after = await _one(app, "select * from calendar_connections where user_id = %s", u)
    assert after == before  # the connection is unchanged
    assert google.revoked == []  # a held connection's grant is never revoked
    body = (await client.get(f"{C}/status")).json()
    assert body["connected"] is True and body["status"] == "ok"
    assert body["drive"] == {"connected": False, "status": None}
    async with app.state.pool.connection() as conn:
        assert await calendar_google.drive_connected(conn, u) is False
    assert calendar_google.DRIVE_NOT_GRANTED == "Google did not grant Drive access; tap Connect again and allow Drive"


async def test_drive_refused_first_connect_stores_nothing_and_revokes(app, client, signed_in, google):
    await _set_app(client)
    q = await _start(client, {"drive": True})
    google.approve(q["url"], drive=False)
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?calendar_error=drive_scope"
    assert (await _one(app, "select count(*) as n from calendar_connections"))["n"] == 0
    assert google.revoked == [google.refresh_token]


async def test_calendar_refused_with_drive_asked_says_calendar(app, client, signed_in, google):
    """Release 3.10 Task 11: a Drive ask where the calendar was unticked is the calendar's refusal (scope), not Drive's."""
    await _set_app(client)
    q = await _start(client, {"drive": True})
    google.approve(q["url"])
    google.granted_scope = " ".join([calendar_google.CALENDAR_SCOPES[0], DRIVE_SCOPE])
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?calendar_error=scope"
    assert (await _one(app, "select count(*) as n from calendar_connections"))["n"] == 0


async def test_calendar_and_drive_both_refused_says_calendar(app, client, signed_in, google):
    """Release 3.10 Task 12: neither the calendar nor Drive granted is the calendar's refusal (scope): the callback
    tells a Drive refusal apart by its own error class, never by its words."""
    await _set_app(client)
    q = await _start(client, {"drive": True})
    google.approve(q["url"], drive=False)
    google.granted_scope = calendar_google.CALENDAR_SCOPES[0]  # one calendar permission only, and no Drive
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?calendar_error=scope"
    assert (await _one(app, "select count(*) as n from calendar_connections"))["n"] == 0


async def test_drive_refusal_is_its_own_error_class():
    exc = calendar_google.DriveNotGranted()
    assert isinstance(exc, calendar_google.GoogleError) and exc.code == "forbidden"
    assert exc.words == calendar_google.DRIVE_NOT_GRANTED
    # the same words in a plain GoogleError are not a Drive refusal
    assert not isinstance(calendar_google.GoogleError("forbidden", calendar_google.DRIVE_NOT_GRANTED),
                          calendar_google.DriveNotGranted)


async def test_connect_without_drive_redirects_plain(app, client, signed_in, google):
    await _set_app(client)
    q = await _start(client)
    google.approve(q["url"])
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?connected=1"


async def test_drive_added_keeps_sync_state(app, client, connected, google):
    u = connected["user_id"]
    async with app.state.pool.connection() as conn:
        await conn.execute("""update calendar_connections set sync_tokens = '{"primary": "sync-7"}',
                                  full_synced_on = current_date, last_synced_at = now(),
                                  calendar_ids = '{primary,team@example.com}' where user_id = %s""", (u,))
        await conn.execute("insert into calendar_events (user_id, calendar_id, google_id, title) "
                           "values (%s, 'primary', 'g1', 'Kept')", (u,))
    before = await _one(app, "select * from calendar_connections where user_id = %s", u)
    q = await _start(client, {"drive": True})
    google.approve(q["url"])
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?connected=1&drive=1"
    row = await _one(app, "select * from calendar_connections where user_id = %s", u)
    assert row["sync_tokens"] == {"primary": "sync-7"} and row["full_synced_on"] == before["full_synced_on"]
    assert row["last_synced_at"] == before["last_synced_at"] and row["calendar_ids"] == before["calendar_ids"]
    assert row["status"] == "ok" and row["scopes"] == sorted(THREE)
    assert (await _one(app, "select count(*) as n from calendar_events where user_id = %s", u))["n"] == 1
    audit = await _one(app, "select detail, actor_user_id from audit_log where action = 'google.scopes' "
                            "order by id desc limit 1")
    assert audit["actor_user_id"] == u and sorted(audit["detail"]["scopes"]) == sorted(THREE)
    assert set(audit["detail"]) == {"scopes"}
    text = json.dumps(audit["detail"])
    for secret in (google.refresh_token, *google.issued, "the-code"):
        assert secret not in text
    body = (await client.get(f"{C}/status")).json()
    assert body["drive"] == {"connected": True, "status": "ok"}
    async with app.state.pool.connection() as conn:
        assert await calendar_google.drive_connected(conn, u) is True


async def test_reconnect_other_account_still_resets(app, client, connected, google):
    u = connected["user_id"]
    async with app.state.pool.connection() as conn:
        await conn.execute("""update calendar_connections set sync_tokens = '{"primary": "sync-7"}'
                              where user_id = %s""", (u,))
    google.calendars = [{"id": "other@example.com", "primary": True}]
    q = await _start(client, {"drive": True})
    google.approve(q["url"])
    await _callback(client, q)
    row = await _one(app, "select * from calendar_connections where user_id = %s", u)
    assert row["google_email"] == "other@example.com" and row["sync_tokens"] == {}


async def test_calendar_only_reconnect_keeps_drive_granted_earlier(app, client, connected, google):
    """include_granted_scopes: Google answers every scope granted so far, so a plain Calendar reconnect keeps Drive."""
    google.granted_scope = " ".join(sorted(THREE))
    q = await _start(client)
    await _callback(client, q)
    row = await _one(app, "select scopes from calendar_connections where user_id = %s", connected["user_id"])
    assert row["scopes"] == sorted(THREE)


async def test_drive_connect_hook_runs_after_drive_granted(app, client, connected, google, monkeypatch):
    seen = []

    async def hook(user_id):
        seen.append(user_id)

    monkeypatch.setattr(calendar_google, "on_drive_connected", hook)
    q = await _start(client)  # calendar only: no hook
    await _callback(client, q)
    assert seen == []
    q = await _start(client, {"drive": True})
    google.approve(q["url"])
    await _callback(client, q)
    assert seen == [connected["user_id"]]


async def test_reconnect_status_words(app, client, connected, google):
    u = connected["user_id"]
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set status = 'reconnect', scopes = %s where user_id = %s",
                           (sorted(THREE), u))
        assert await calendar_google.drive_connected(conn, u) is False
    body = (await client.get(f"{C}/status")).json()
    assert body["drive"] == {"connected": False, "status": "reconnect"}
    assert calendar_google.WORDS["invalid_grant"] == "Google access ended. Connect again in Settings → Google."
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as err:
            await drive_google.ensure_folder(conn, u, "decks")
    assert err.value.code == "invalid_grant" and err.value.words.startswith("Google access ended. Connect again")
    assert not [r for r in google.requests if "/drive/" in r.url.path]


async def test_member_sees_no_drive_and_cannot_ask_for_it(app, client, member_connected, google):
    body = (await client.get(f"{C}/status")).json()
    assert "drive" not in body
    r = await client.post(f"{C}/google/connect", headers=H, json={"drive": True})
    assert r.status_code == 403


async def test_no_drive_scope_is_refused_before_google(app, connected, google):
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as err:
            await drive_google.ensure_folder(conn, connected["user_id"], "decks")
    assert err.value.code == "forbidden" and "Settings → Google" in err.value.words
    assert google.requests == []


# --- the narrow client ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/drive/v3/permissions", "/drive/v3/files/x/permissions", "/drive/v3/drives",
                                  "/drive/v3/about", "https://evil/drive/v3/files", "/calendar/v3/x",
                                  "/drive/v3/files/permissions", "/drive/v3/files/../about", "/drive/v3/files/a b"])
async def test_call_refuses_paths(app, connected, google, path):
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as err:
            await drive_google._call(conn, connected["user_id"], "GET", path, params={"fields": "id"})
    assert err.value.code == "bad_request"
    assert google.requests == []


async def test_call_needs_fields_and_a_fixed_q(app, connected_drive, google):
    u = connected_drive["user_id"]
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError):
            await drive_google._call(conn, u, "GET", drive_google.FILES, params={})
        with pytest.raises(calendar_google.GoogleError):
            await drive_google._call(conn, u, "GET", drive_google.FILES,
                                     params={"fields": "files(id)", "q": "name contains 'x'"})
    assert google.requests == []


async def test_call_retries_once_after_401(app, connected_drive, google):
    u = connected_drive["user_id"]
    async with app.state.pool.connection() as conn:
        root = await drive_google.ensure_folder(conn, u, "root")
        google.expire_access()
        resp = await drive_google._call(conn, u, "GET", f"{drive_google.FILES}/{root}", params={"fields": "id"})
    assert resp.status_code == 200 and resp.json() == {"id": root}


async def _folder_qs(google) -> list[str]:
    return [r.url.params["q"] for r in google.requests if "q" in r.url.params]


async def test_folders_made_once_and_followed_by_id(app, connected_drive, google):
    u = connected_drive["user_id"]
    async with app.state.pool.connection() as conn:
        decks = await drive_google.ensure_folder(conn, u, "decks")
        rows = {r["kind"]: r["folder_id"] for r in await (await conn.execute(
            "select kind, folder_id from drive_folders where user_id = %s", (u,))).fetchall()}
    root = rows["root"]
    assert rows == {"root": root, "decks": decks}
    assert google.drive_files[root]["name"] == "Pond" and google.drive_files[root]["parents"] == []
    assert google.drive_files[root]["appProperties"] == {"pond": "folder", "kind": "root"}
    assert google.drive_files[root]["mimeType"] == drive_google.FOLDER_MIME
    assert google.drive_files[decks]["name"] == "Decks" and google.drive_files[decks]["parents"] == [root]
    assert google.drive_files[decks]["appProperties"] == {"pond": "folder", "kind": "decks"}
    made = len(google.drive_files)
    async with app.state.pool.connection() as conn:
        assert await drive_google.ensure_folder(conn, u, "decks") == decks  # stored: one get, no create
    assert len(google.drive_files) == made
    # the owner renames and moves the folder: saves follow it by id
    google.drive_files[decks]["name"] = "My decks"
    google.drive_files[decks]["parents"] = ["elsewhere"]
    async with app.state.pool.connection() as conn:
        assert await drive_google.ensure_folder(conn, u, "decks") == decks
    # the stored row is lost but the folder stands: found by its appProperties, not made again
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from drive_folders where user_id = %s and kind = 'decks'", (u,))
        assert await drive_google.ensure_folder(conn, u, "decks") == decks
    assert len(google.drive_files) == made
    # they trash it: Pond finds none and makes a new one in its root
    google.trash(decks)
    async with app.state.pool.connection() as conn:
        again = await drive_google.ensure_folder(conn, u, "decks")
        stored = await (await conn.execute("select folder_id from drive_folders where user_id = %s and kind = 'decks'",
                                           (u,))).fetchone()
    assert again != decks and stored["folder_id"] == again and google.drive_files[again]["parents"] == [root]
    for q in await _folder_qs(google):
        assert q in {FOLDER_Q.format(kind=k) for k in drive_google.FOLDERS}, q
    # every request named its fields
    assert all(r.url.params.get("fields") for r in google.requests if "/drive/" in r.url.path)


async def test_trashed_root_makes_a_new_tree(app, connected_drive, google):
    u = connected_drive["user_id"]
    async with app.state.pool.connection() as conn:
        decks = await drive_google.ensure_folder(conn, u, "decks")
        root = await drive_google.ensure_folder(conn, u, "root")
        google.trash(root)  # Drive trashes what is in it too
        new_decks = await drive_google.ensure_folder(conn, u, "decks")
        new_root = await drive_google.ensure_folder(conn, u, "root")
    assert new_root != root and new_decks != decks and google.drive_files[new_decks]["parents"] == [new_root]


async def test_children_names_lists_pond_files_only(app, connected_drive, google):
    u = connected_drive["user_id"]
    async with app.state.pool.connection() as conn:
        decks = await drive_google.ensure_folder(conn, u, "decks")
        google.page_size_drive = 2
        for i in range(5):
            google.add_drive_file(f"f{i}.pptx", decks)
        google.add_drive_file("not ours.pptx", decks, app_properties={})
        google.add_drive_file("gone.pptx", decks, trashed=True)
        names = await drive_google.children_names(conn, u, decks)
        assert names == {f"f{i}.pptx" for i in range(5)}
        with pytest.raises(calendar_google.GoogleError):
            await drive_google.children_names(conn, u, "x' or name contains '")
    lists = [r for r in google.requests if r.url.params.get("q", "").endswith("trashed = false")
             and "in parents" in r.url.params["q"]]
    assert len(lists) == 3
    for r in lists:
        assert r.url.params["q"] == FILES_Q.format(folder=decks)
        assert r.url.params["pageSize"] == "1000" and r.url.params["fields"] == "nextPageToken,files(name)"


async def test_children_names_stops_after_five_pages(app, connected_drive, google):
    u = connected_drive["user_id"]
    async with app.state.pool.connection() as conn:
        decks = await drive_google.ensure_folder(conn, u, "decks")
        google.page_size_drive = 1
        for i in range(8):
            google.add_drive_file(f"f{i}.pptx", decks)
        names = await drive_google.children_names(conn, u, decks)
    assert len(names) == 5


# --- names ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("title,expected", [("Globex pitch", "2026-11-30 KESTREL - Globex pitch.pptx"),
                                            ("a/b\\c:d", "2026-11-30 KESTREL - a b c d.pptx"),
                                            ("..hidden", "2026-11-30 KESTREL - hidden.pptx"),
                                            ("  tabs\tand\nlines  ", "2026-11-30 KESTREL - tabs and lines.pptx"),
                                            ("Q3 v1.2 - final", "2026-11-30 KESTREL - Q3 v1.2 - final.pptx"),
                                            # final review M8: the stem never ends in a dot ("Deck v1..pptx")
                                            ("Deck v1.", "2026-11-30 KESTREL - Deck v1.pptx"),
                                            ("Deck v1 . -", "2026-11-30 KESTREL - Deck v1.pptx"),
                                            ("x" * 58 + ".yz", "2026-11-30 KESTREL - " + "x" * 58 + ".pptx")])
def test_drive_name(title, expected):
    assert drive_google.drive_name(date(2026, 11, 30), "KESTREL", title, ".pptx", set()) == expected


def test_drive_name_without_venture_and_empty_title():
    assert drive_google.drive_name(date(2026, 11, 30), None, "Plan", ".docx", set()) == "2026-11-30 Plan.docx"
    assert drive_google.drive_name(date(2026, 11, 30), "", "Plan", ".pdf", set()) == "2026-11-30 Plan.pdf"
    assert drive_google.drive_name(date(2026, 11, 30), "/:", "***", ".mp4", set()) == "2026-11-30 Untitled.mp4"
    with pytest.raises(ValueError):
        drive_google.drive_name(date(2026, 11, 30), None, "Plan", ".exe", set())


def test_drive_name_clash_and_length():
    day = date(2026, 11, 30)
    first = drive_google.drive_name(day, "KESTREL", "Globex pitch", ".pptx", set())
    second = drive_google.drive_name(day, "KESTREL", "Globex pitch", ".pptx", {first})
    assert second == "2026-11-30 KESTREL - Globex pitch (2).pptx"
    third = drive_google.drive_name(day, "KESTREL", "Globex pitch", ".pptx", {first, second})
    assert third == "2026-11-30 KESTREL - Globex pitch (3).pptx"
    long = drive_google.drive_name(day, "KESTREL", "x" * 300, ".pptx", set())
    assert long.endswith(".pptx") and len(long.removesuffix(".pptx")) == 80
    clash = drive_google.drive_name(day, "KESTREL", "x" * 300, ".pptx", {long})
    assert clash.endswith(" (2).pptx") and len(clash.removesuffix(".pptx")) == 80
    taken = {first} | {f"2026-11-30 KESTREL - Globex pitch ({n}).pptx" for n in range(2, 100)}
    with pytest.raises(calendar_google.GoogleError):
        drive_google.drive_name(day, "KESTREL", "Globex pitch", ".pptx", taken)


# --- the resumable upload ------------------------------------------------------------------------------------------

def _data(n: int) -> bytes:
    return bytes((i * 7 + 3) % 251 for i in range(n))


async def _chunks(data: bytes, piece: int = 1 << 20):
    for i in range(0, len(data), piece):
        yield data[i:i + piece]


async def _upload(app, u, data, *, chunks=None, name="2026-11-30 Pitch.pptx"):
    async with app.state.pool.connection() as conn:
        folder = await drive_google.ensure_folder(conn, u, "decks")
        return folder, await drive_google.upload(
            conn, u, folder_id=folder, name=name, mime=drive_google.MIME[".pptx"], size=len(data),
            chunks=chunks if chunks is not None else _chunks(data),
            app_properties={"pond": "file", "agent": "Chaser", "delivery_id": "d1"})


def _puts(google) -> list:
    return [r for r in google.requests if r.method == "PUT"]


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(drive_google, "RETRY_WAIT_S", 0)


async def test_upload_in_chunks(app, connected_drive, google):
    data = _data(drive_google.CHUNK * 2 + 12345)
    folder, out = await _upload(app, connected_drive["user_id"], data)
    f = google.drive_files[out["id"]]
    assert bytes(f["data"]) == data and f["parents"] == [folder] and f["name"] == "2026-11-30 Pitch.pptx"
    assert f["appProperties"] == {"pond": "file", "agent": "Chaser", "delivery_id": "d1"}
    assert out == {"id": out["id"], "webViewLink": f"https://drive.google.com/file/d/{out['id']}/view",
                   "size": len(data)}
    puts = _puts(google)
    assert [p.headers["content-range"] for p in puts] == [
        f"bytes 0-{drive_google.CHUNK - 1}/{len(data)}",
        f"bytes {drive_google.CHUNK}-{2 * drive_google.CHUNK - 1}/{len(data)}",
        f"bytes {2 * drive_google.CHUNK}-{len(data) - 1}/{len(data)}"]
    assert all("authorization" not in p.headers for p in puts)  # the session URL is the credential
    start = next(r for r in google.requests if r.method == "POST" and r.url.path == drive_google.UPLOAD)
    assert start.url.params["uploadType"] == "resumable" and start.url.params["fields"] == drive_google.FIELDS
    assert start.headers["x-upload-content-type"] == drive_google.MIME[".pptx"]
    assert start.headers["x-upload-content-length"] == str(len(data))
    assert json.loads(start.content)["name"] == "2026-11-30 Pitch.pptx"
    assert "Pitch" not in "".join(f"{k}{v}" for k, v in start.headers.items())  # the title is never a header


async def test_exact_multiple_still_ends_with_a_final_chunk(app, connected_drive, google):
    data = _data(drive_google.CHUNK * 2)
    _, out = await _upload(app, connected_drive["user_id"], data)
    assert bytes(google.drive_files[out["id"]]["data"]) == data
    assert len(_puts(google)) == 2


async def test_last_chunk_waits_for_the_end_of_the_stream(app, connected_drive, google):
    """The final PUT goes only after the iterator is exhausted, so a FileChanged raised at its end
    (deliveries.stream's hash check) means Drive never gets the whole file."""
    data = _data(drive_google.CHUNK + 1000)

    class Changed(Exception):
        pass

    async def changed():
        async for piece in _chunks(data):
            yield piece
        raise Changed()

    with pytest.raises(Changed):
        await _upload(app, connected_drive["user_id"], data, chunks=changed())
    assert len(_puts(google)) == 1  # the first full chunk only; the last was held
    assert not [f for f in google.drive_files.values() if f["mimeType"] != drive_google.FOLDER_MIME]


async def test_stream_longer_or_shorter_than_size_is_refused(app, connected_drive, google):
    data = _data(5000)
    with pytest.raises(calendar_google.GoogleError):
        await _upload(app, connected_drive["user_id"], data, chunks=_chunks(data + b"x"))
    with pytest.raises(calendar_google.GoogleError):
        await _upload(app, connected_drive["user_id"], data, chunks=_chunks(data[:-1]))
    assert not [f for f in google.drive_files.values() if f["mimeType"] != drive_google.FOLDER_MIME]


@pytest.mark.parametrize("fault", ["5xx", "drop"])
async def test_resumable_upload_resumes(app, connected_drive, google, fault):
    data = _data(drive_google.CHUNK * 2 + 777)
    google.drive_faults = ["ok", fault, fault]  # one per chunk PUT, in order; a drop keeps half a chunk
    _, out = await _upload(app, connected_drive["user_id"], data)
    assert bytes(google.drive_files[out["id"]]["data"]) == data and google.drive_faults == []
    queries = [p for p in _puts(google) if p.headers["content-range"] == f"bytes */{len(data)}"]
    assert len(queries) == 2


async def test_upload_refuses_foreign_session_url(app, connected_drive, google):
    google.drive_faults = ["bad_location"]
    data = _data(1000)
    with pytest.raises(calendar_google.GoogleError) as err:
        await _upload(app, connected_drive["user_id"], data)
    assert err.value.code == "unavailable"
    assert _puts(google) == []


@pytest.mark.parametrize("location", [
    "https://www.googleapis.com.evil.example/upload/drive/v3/files?uploadType=resumable&upload_id=x",
    "http://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=x",
    "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
    "https://www.googleapis.com:8443/upload/drive/v3/files?uploadType=resumable&upload_id=x",
    "https://user@www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=x",
    "https://www.googleapis.com/drive/v3/files/x/permissions?upload_id=x",
    "/upload/drive/v3/files?uploadType=resumable&upload_id=x",
])
async def test_session_url_shapes_refused(app, connected_drive, google, location):
    google.session_location = location
    with pytest.raises(calendar_google.GoogleError) as err:
        await _upload(app, connected_drive["user_id"], _data(1000))
    assert err.value.code == "unavailable" and _puts(google) == []


async def test_upload_gives_up_after_five_tries(app, connected_drive, google):
    google.drive_faults = ["5xx"] * 20
    data = _data(1000)
    with pytest.raises(calendar_google.GoogleError) as err:
        await _upload(app, connected_drive["user_id"], data)
    assert err.value.code == "unavailable"
    sends = [p for p in _puts(google) if not p.headers["content-range"].startswith("bytes */")]
    assert len(sends) == drive_google.TRIES


async def test_expired_session_says_save_again(app, connected_drive, google):
    google.drive_faults = ["expire"]
    with pytest.raises(calendar_google.GoogleError) as err:
        await _upload(app, connected_drive["user_id"], _data(1000))
    assert err.value.code == "gone" and err.value.words == "The upload expired."


async def test_upload_has_a_time_limit(app, connected_drive, google, monkeypatch):
    monkeypatch.setattr(drive_google, "SAVE_LIMIT_S", 0)
    with pytest.raises(calendar_google.GoogleError) as err:
        await _upload(app, connected_drive["user_id"], _data(1000))
    assert err.value.code == "unavailable" and _puts(google) == []


async def test_no_token_or_body_logged(app, connected_drive, google, caplog):
    caplog.set_level(logging.DEBUG)
    data = b"SECRET-FILE-BYTES-" + _data(drive_google.CHUNK + 10)
    google.drive_faults = ["drop", "5xx"]
    _, out = await _upload(app, connected_drive["user_id"], data, name="2026-11-30 Confidential plan.pptx")
    text = caplog.text
    for secret in (google.refresh_token, *google.issued, *google.upload_ids, "SECRET-FILE-BYTES", "Confidential",
                   "Bearer", "upload_id"):
        assert secret not in text
    assert out["id"]


# --- Fix round 1: Drive's own words for Google's answers -----------------------------------------------------------

CALENDAR_WORDS = ("calendar", "event", "organize", "Settings → Calendar")
BANNED = ("scope", "OAuth", "image", "Remotion", "pptxgenjs")


def _clean_words(words: str) -> None:
    for w in CALENDAR_WORDS + BANNED:
        assert w.lower() not in words.lower(), words


async def _upload_fails(app, u, data=None):
    with pytest.raises(calendar_google.GoogleError) as err:
        await _upload(app, u, data if data is not None else _data(1000))
    _clean_words(err.value.words)
    return err.value


async def test_full_drive_says_so(app, connected_drive, google):
    google.start_faults = ["quota"]
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "forbidden" and err.words == drive_google.FULL
    google.drive_faults = ["quota"]  # on a chunk too
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.words == "Your Google Drive is full. Free some space first."


@pytest.mark.parametrize("fault", ["rate", "429"])
async def test_rate_limit_is_retried_and_succeeds(app, connected_drive, google, fault):
    data = _data(drive_google.CHUNK + 50)
    google.start_faults = [fault, fault]
    google.drive_faults = ["ok", fault, fault]
    _, out = await _upload(app, connected_drive["user_id"], data)
    assert bytes(google.drive_files[out["id"]]["data"]) == data
    assert google.start_faults == [] and google.drive_faults == []


@pytest.mark.parametrize("where", ["start", "chunk"])
async def test_rate_limit_that_lasts_says_busy(app, connected_drive, google, where):
    if where == "start":
        google.start_faults = ["rate"] * 20
    else:
        google.drive_faults = ["rate"] * 20
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "unavailable" and err.words == "Google Drive is busy; wait a few minutes."
    if where == "start":
        starts = [r for r in google.requests if r.method == "POST" and r.url.path == drive_google.UPLOAD]
        assert len(starts) == drive_google.TRIES


async def test_rate_limit_retries_stop_at_the_save_limit(app, connected_drive, google, monkeypatch):
    monkeypatch.setattr(drive_google, "RETRY_WAIT_S", 1000)  # the first wait would pass the 15 minutes
    google.start_faults = ["rate"] * 20
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.words == drive_google.BUSY
    starts = [r for r in google.requests if r.method == "POST" and r.url.path == drive_google.UPLOAD]
    assert len(starts) == 1


async def test_other_403_says_refused(app, connected_drive, google):
    google.start_faults = ["403"]
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "forbidden"
    assert err.words == "Google Drive refused this save. If it happens again, reconnect Google in Settings → Google."


async def test_gone_folder_at_start_is_found_again(app, connected_drive, google):
    u = connected_drive["user_id"]
    data = _data(1000)
    async with app.state.pool.connection() as conn:
        decks = await drive_google.ensure_folder(conn, u, "decks")
    del google.drive_files[decks]  # deleted for good in Drive: the start answers 404
    async with app.state.pool.connection() as conn:
        out = await drive_google.upload(conn, u, folder_id=decks, name="n.pptx", mime=drive_google.MIME[".pptx"],
                                        size=len(data), chunks=_chunks(data), app_properties={"pond": "file"})
        stored = await (await conn.execute("select folder_id from drive_folders where user_id = %s and kind = 'decks'",
                                           (u,))).fetchone()
    new = stored["folder_id"]
    assert new != decks and google.drive_files[out["id"]]["parents"] == [new]
    assert google.drive_files[new]["name"] == "Decks"


async def test_gone_folder_twice_says_no_such_folder(app, connected_drive, google):
    google.start_faults = ["404", "404"]
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "not_found" and err.words == "Google Drive has no such folder."
    google.start_faults = ["404"]
    async with app.state.pool.connection() as conn:  # a folder id Pond never stored: no second start
        with pytest.raises(calendar_google.GoogleError) as e:
            await drive_google.upload(conn, connected_drive["user_id"], folder_id="notstored", name="n.pptx",
                                      mime=drive_google.MIME[".pptx"], size=3, chunks=_chunks(b"abc"),
                                      app_properties={})
    assert e.value.words == drive_google.NO_FOLDER


async def test_expired_session_on_chunk_and_query_say_save_again(app, connected_drive, google):
    google.drive_faults = ["5xx"]
    real = google._status

    def gone(sess):
        return google._drive_error(410, "Gone")

    google._status = gone
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "gone" and err.words == drive_google.GONE
    google._status = real


async def test_401_after_the_refresh_says_connect_again(app, connected_drive, google):
    google.start_faults = ["401", "401"]
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "forbidden" and err.words == "Google access ended. Connect again in Settings → Google."


async def test_link_off_drive_is_a_bad_answer(app, connected_drive, google):
    google.bad_link = True
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "unavailable" and err.words == drive_google.BAD_ANSWER


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 410, 412, 429, 500, 503])
@pytest.mark.parametrize("reason", [None, "storageQuotaExceeded", "userRateLimitExceeded", "rateLimitExceeded",
                                    "insufficientFilePermissions", "notFound"])
def test_no_calendar_words_in_any_drive_error(status, reason):
    import httpx
    body = {"error": {"code": status, "message": "x"}}
    if reason:
        body["error"]["errors"] = [{"reason": reason}]
    for missing in (drive_google.NO_FILE, drive_google.NO_FOLDER):
        err = drive_google.drive_error(httpx.Response(status, json=body), missing=missing)
        # 3.8's reconnect words are the only ones shared (the ruling: a 401 after the refresh says connect again)
        assert err.words not in {v for k, v in calendar_google.WORDS.items() if k != "invalid_grant"}
        _clean_words(err.words)
    assert drive_google.drive_error(httpx.Response(status, content=b"not json")).words


def test_drive_client_does_not_use_calendar_status_words():
    source = open(drive_google.__file__).read()
    assert "_status_error" not in source and "WORDS[" not in source


async def test_refresh_failures_use_drive_words(app, connected_drive, google):
    google.refresh_status = 503
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as err:
            await drive_google.ensure_folder(conn, connected_drive["user_id"], "decks")
    _clean_words(err.value.words)
    assert err.value.words == drive_google.DOWN


async def test_not_connected_at_all_uses_drive_words(app, signed_in, google):
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as err:
            await drive_google.ensure_folder(conn, signed_in["user_id"], "decks")
    assert err.value.words == calendar_google.DRIVE_NOT_CONNECTED
    _clean_words(err.value.words)


# --- Task 9 carry-ins: request quotas are busy, the deadline holds after a wait and reaches the folder re-find --------

@pytest.mark.parametrize("fault", ["quotaExceeded", "dailyLimit", "sharingRate"])
def test_request_quotas_are_busy_not_full(fault):
    import httpx
    status, message, reason = google_faults()[fault]
    resp = httpx.Response(status, json={"error": {"code": status, "message": message, "errors": [{"reason": reason}]}})
    err = drive_google.drive_error(resp)
    assert err.code == "unavailable" and err.words == drive_google.BUSY
    assert drive_google.QUOTA_REASONS == frozenset({"storageQuotaExceeded"})


def google_faults():
    from .fake_google import FakeGoogle
    return FakeGoogle._FAULTS


@pytest.mark.parametrize("fault", ["quotaExceeded", "dailyLimit", "sharingRate"])
async def test_request_quotas_are_retried_like_rate_limits(app, connected_drive, google, fault):
    data = _data(drive_google.CHUNK + 50)
    google.start_faults = [fault, fault]
    google.drive_faults = ["ok", fault]
    _, out = await _upload(app, connected_drive["user_id"], data)
    assert bytes(google.drive_files[out["id"]]["data"]) == data
    assert google.start_faults == [] and google.drive_faults == []


@pytest.mark.parametrize("fault", ["quotaExceeded", "dailyLimit", "sharingRate"])
async def test_request_quota_that_lasts_says_busy(app, connected_drive, google, fault):
    google.start_faults = [fault] * 20
    err = await _upload_fails(app, connected_drive["user_id"])
    assert err.code == "unavailable" and err.words == drive_google.BUSY


async def test_start_retry_timeout_is_cut_to_the_deadline(app, connected_drive, google, monkeypatch):
    monkeypatch.setattr(drive_google, "SAVE_LIMIT_S", 2.0)
    monkeypatch.setattr(drive_google, "RETRY_WAIT_S", 0.3)
    google.start_faults = ["rate", "rate"]
    real, seen = calendar_google._send, []

    async def send(method, url, *, timeout=calendar_google.TIMEOUT_S, **kw):
        if method == "POST" and url.startswith(drive_google.API + drive_google.UPLOAD):
            seen.append(timeout)
        return await real(method, url, timeout=timeout, **kw)
    monkeypatch.setattr(calendar_google, "_send", send)
    data = _data(1000)
    await _upload(app, connected_drive["user_id"], data)
    assert len(seen) == 3
    assert seen[0] <= 2.0
    assert seen[1] <= 2.0 - 0.3 + 0.05 and seen[2] <= 2.0 - 0.9 + 0.05  # waits of 0.3 then 0.6 came off
    assert seen[0] > seen[1] > seen[2] > 0


async def test_call_sends_nothing_past_the_deadline(app, connected_drive, google):
    import time
    async with app.state.pool.connection() as conn:
        with pytest.raises(calendar_google.GoogleError) as err:
            await drive_google.ensure_folder(conn, connected_drive["user_id"], "decks",
                                             deadline=time.monotonic() - 1)
    assert err.value.words == drive_google.TOO_LONG
    assert not [r for r in google.requests if r.url.path.startswith("/drive/")]


async def test_folder_refind_gets_the_save_deadline(app, connected_drive, google, monkeypatch):
    import time
    u = connected_drive["user_id"]
    async with app.state.pool.connection() as conn:
        decks = await drive_google.ensure_folder(conn, u, "decks")
    del google.drive_files[decks]
    real, seen = drive_google.ensure_folder, []

    async def spy(conn, user_id, kind, *, deadline=None):
        seen.append(deadline)
        return await real(conn, user_id, kind, deadline=deadline)
    monkeypatch.setattr(drive_google, "ensure_folder", spy)
    mine = time.monotonic() + 120
    async with app.state.pool.connection() as conn:
        await drive_google.upload(conn, u, folder_id=decks, name="n.pptx", mime=drive_google.MIME[".pptx"], size=3,
                                  chunks=_chunks(b"abc"), app_properties={"pond": "file"}, deadline=mine)
    assert seen and seen[0] == mine
    seen.clear()
    async with app.state.pool.connection() as conn:
        decks = (await (await conn.execute("select folder_id from drive_folders where user_id = %s and kind = 'decks'",
                                           (u,))).fetchone())["folder_id"]
    del google.drive_files[decks]
    before = time.monotonic()
    async with app.state.pool.connection() as conn:  # no deadline given: the upload's own 15 minutes
        await drive_google.upload(conn, u, folder_id=decks, name="m.pptx", mime=drive_google.MIME[".pptx"], size=3,
                                  chunks=_chunks(b"abc"), app_properties={"pond": "file"})
    assert seen and before + drive_google.SAVE_LIMIT_S - 1 < seen[0] <= time.monotonic() + drive_google.SAVE_LIMIT_S
