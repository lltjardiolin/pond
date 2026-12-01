"""Release 3.10 Task 9: the automatic save of a delivered file to its owner's
Google Drive. The helper is the fake one over real temporary folders (tests/fake_sandbox.py) and Google is FakeGoogle
(tests/fake_google.py): no test reaches Docker, Claude or the network."""
import asyncio
import json
import os
import uuid

import pytest

from uacc import brand, calendar_google, deliveries, drive_google, drive_save, sandbox as sbx, timeutil

from .conftest import insert_person, sign_in_as
from .test_deliveries import PDF, PPTX, _deliver, _ensure, _one, _put
from .test_drive_google import _callback, _start

H = {"x-uacc-request": "1"}
S = "/api/v2/pond"
BIG = b"PK\x03\x04" + os.urandom(3 * 2**20)  # more than one 1 MiB read of the sandbox file


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(drive_google, "RETRY_WAIT_S", 0)


@pytest.fixture(autouse=True)
async def _clean(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from venture_brand_notes")
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from venture_brand_notes")
        await conn.execute("delete from notifications where kind in ('file_ready', 'file_saved', 'file_wait')")


async def _row(app, delivery_id):
    return await _one(app, "select * from pond_deliveries where id = %s", uuid.UUID(str(delivery_id)))


async def _notices(app, delivery_id) -> list[dict]:
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(
            "select kind, title, body, link, dedupe_key from notifications where link->>'delivery' = %s order by id",
            (str(delivery_id),))).fetchall()


async def _audits(app, action, delivery_id) -> list[dict]:
    async with app.state.pool.connection() as conn:
        return await (await conn.execute("select * from audit_log where action = %s and target = %s order by id",
                                         (action, str(delivery_id)))).fetchall()


def _drive_requests(google) -> list[str]:
    return [p for p in google.paths() if p.startswith(("/drive/", "/upload/drive/"))]


def _pond_files(google) -> dict:
    return {fid: f for fid, f in google.drive_files.items() if f["appProperties"].get("pond") == "file"}


def _folders(google, kind) -> list[str]:
    return [fid for fid, f in google.drive_files.items()
            if f["appProperties"].get("pond") == "folder" and f["appProperties"].get("kind") == kind]


async def _delivered(app, ctx, sandbox, rel="out/a.pptx", data=PPTX, **kw) -> dict:
    aid = ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox, aid, rel, data)
    out = await _deliver(ctx, path=rel, **kw)
    assert "delivered" in out, out
    return out["delivered"]


async def _venture_title(app, slug="northwind") -> str:
    return (await _one(app, "select title from ventures where slug = %s", slug))["title"]


# --- the automatic save ---------------------------------------------------------------------------------------------

async def test_hooks_are_wired(app):
    assert deliveries.on_delivered is drive_save.enqueue
    assert calendar_google.on_drive_connected is drive_save.catch_up
    assert drive_save.POOL is app.state.pool


async def test_clean_delivery_saves_into_pond_decks(app, studio_ctx, sandbox_with_studio, connected_drive, google):
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    assert d["marked"] is False
    await drive_save.drain()
    row = await _row(app, d["id"])
    assert row["status"] == "saved" and row["saved_at"] is not None and row["error"] is None
    f = google.drive_files[row["drive_file_id"]]
    assert row["drive_link"] == f"https://drive.google.com/file/d/{row['drive_file_id']}/view"
    assert bytes(f["data"]) == PPTX
    day = timeutil.local_date(row["created_at"])
    assert f["name"] == f"{day:%Y-%m-%d} {await _venture_title(app)} - Globex pitch.pptx"
    assert f["mimeType"] == drive_google.MIME[".pptx"]
    assert f["appProperties"] == {"pond": "file", "agent": str(studio_ctx.pond.agent_id), "delivery_id": d["id"]}
    decks, root = _folders(google, "decks"), _folders(google, "root")
    assert f["parents"] == decks and google.drive_files[decks[0]]["name"] == "Decks"
    assert google.drive_files[decks[0]]["parents"] == root and google.drive_files[root[0]]["name"] == "Pond"
    notes = await _notices(app, d["id"])
    assert [(n["kind"], n["body"]) for n in notes] == [("file_ready", "Saving to your Drive…"),
                                                       ("file_saved", "Saved to your Drive")]
    assert notes[1]["title"] == "Your deck is ready: Globex pitch"
    assert notes[1]["link"]["drive_link"] == row["drive_link"] and notes[1]["link"]["delivery"] == d["id"]
    a = (await _audits(app, "drive.saved", d["id"]))[0]
    assert a["detail"] == {"delivery_id": d["id"], "drive_file_id": row["drive_file_id"], "size": len(PPTX),
                           "kind": "deck"}
    assert "Globex" not in json.dumps(a["detail"])
    # a PDF goes to Decks too, a second deck of the same name gets " (2)"
    p = await _delivered(app, studio_ctx, sandbox_with_studio, rel="out/a.pdf", data=PDF, kind="pdf")
    again = await _delivered(app, studio_ctx, sandbox_with_studio)
    await drive_save.drain()
    pdf = google.drive_files[(await _row(app, p["id"]))["drive_file_id"]]
    second = google.drive_files[(await _row(app, again["id"]))["drive_file_id"]]
    assert pdf["parents"] == decks and pdf["name"].endswith("Globex pitch.pdf")
    assert second["name"] == f"{day:%Y-%m-%d} {await _venture_title(app)} - Globex pitch (2).pptx"


async def test_marked_waits_clean_saves(app, client, studio_ctx, sandbox_with_studio, connected_drive, google):
    studio_ctx.tainted_by.append("email")
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    assert d["marked"] is True
    await drive_save.drain()
    assert (await _row(app, d["id"]))["status"] == "ready"
    assert _drive_requests(google) == []
    notes = await _notices(app, d["id"])
    assert [(n["kind"], n["body"]) for n in notes] == [("file_ready", "Made with outside text: tap to save it")]
    # a direct call without the tap still waits (and says so once)
    assert await drive_save.save(uuid.UUID(d["id"]), tapped=False) == {"status": "ready", "waits": drive_save.WAIT_TAP}
    assert _drive_requests(google) == []
    r = await client.post(f"{S}/deliveries/{d['id']}/save", headers=H)
    assert r.status_code == 202 and r.json() == {"status": "saving"}
    await drive_save.drain()
    row = await _row(app, d["id"])
    assert row["status"] == "saved" and row["drive_file_id"] in google.drive_files
    a = (await _audits(app, "drive.saved", d["id"]))[0]
    assert a["actor_user_id"] == studio_ctx.user_id
    # the owner's own brand note: the delivery saves alone
    studio_ctx.tainted_by.remove("email")
    v = await _one(app, "select id from ventures where slug = 'northwind'")
    async with app.state.pool.connection() as conn:
        await brand.save_note(conn, v["id"], "Voice: plain and warm.", studio_ctx.user_id, via="screen")
    owners = await _delivered(app, studio_ctx, sandbox_with_studio, title="The owner note deck")
    await drive_save.drain()
    assert owners["marked"] is False and (await _row(app, owners["id"]))["status"] == "saved"
    # a note an agent wrote: the delivery waits
    async with app.state.pool.connection() as conn:
        await conn.execute("update venture_brand_notes set outside_sources = '{brand}' where venture_id = %s",
                           (v["id"],))
    agents = await _delivered(app, studio_ctx, sandbox_with_studio, title="Agent note deck")
    await drive_save.drain()
    assert agents["marked"] is True and (await _row(app, agents["id"]))["status"] == "ready"


async def test_not_connected_then_catch_up(app, client, studio_ctx, sandbox_with_studio, connected, google):
    plain = await _delivered(app, studio_ctx, sandbox_with_studio, title="Waits for Drive")
    await drive_save.drain()
    assert (await _row(app, plain["id"]))["status"] == "ready"
    notes = await _notices(app, plain["id"])
    # F10: never "Saving to your Drive…" while Drive is not connected
    assert [(n["kind"], n["body"]) for n in notes] == [("file_ready", "Connect Drive to save")]
    assert await drive_save.save(uuid.UUID(plain["id"]), tapped=False) == {"status": "ready",
                                                                            "waits": "Connect Drive to save"}
    assert [n["kind"] for n in await _notices(app, plain["id"])] == ["file_ready", "file_wait"]
    r = await client.post(f"{S}/deliveries/{plain['id']}/save", headers=H)
    assert r.status_code == 409 and r.json()["detail"]["message"] == "Connect Drive to save"
    studio_ctx.tainted_by.append("email")
    marked = await _delivered(app, studio_ctx, sandbox_with_studio, title="Outside text")
    studio_ctx.tainted_by.remove("email")
    # a save that failed for want of Drive is saved again too; one that failed otherwise is not
    lost = await _delivered(app, studio_ctx, sandbox_with_studio, title="Lost access")
    other = await _delivered(app, studio_ctx, sandbox_with_studio, title="Changed file")
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_deliveries set status = 'failed', error = %s where id = %s",
                           (drive_google.ENDED, uuid.UUID(lost["id"])))
        await conn.execute("update pond_deliveries set status = 'failed', error = %s where id = %s",
                           (drive_save.CHANGED_BEFORE, uuid.UUID(other["id"])))
    assert _drive_requests(google) == []
    q = await _start(client, {"drive": True})  # Drive granted through Settings → Google
    google.approve(q["url"])
    r = await _callback(client, q)
    assert r.headers["location"] == "/#calendar?connected=1&drive=1"
    await drive_save.drain()
    assert (await _row(app, plain["id"]))["status"] == "saved"
    assert (await _row(app, lost["id"]))["status"] == "saved"
    assert (await _row(app, other["id"]))["status"] == "failed"
    assert (await _row(app, marked["id"]))["status"] == "ready"
    assert len(_pond_files(google)) == 2


async def test_catch_up_only_queues(app, studio_ctx, sandbox_with_studio, connected_drive, google, monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    first = await _delivered(app, studio_ctx, sandbox_with_studio, title="First")
    second = await _delivered(app, studio_ctx, sandbox_with_studio, title="Second")
    gate, order = asyncio.Event(), []
    real = drive_save._upload

    async def held(row):
        order.append(str(row["id"]))
        await gate.wait()
        return await real(row)
    monkeypatch.setattr(drive_save, "_upload", held)
    n = await asyncio.wait_for(calendar_google.on_drive_connected(connected_drive["user_id"]), 2)
    assert n == 2 and _drive_requests(google) == []  # queued, nothing uploaded in the hook
    await asyncio.sleep(0.05)
    assert order == [first["id"]]  # oldest first, one at a time
    gate.set()
    await drive_save.drain()
    assert order == [first["id"], second["id"]]
    assert {(await _row(app, x["id"]))["status"] for x in (first, second)} == {"saved"}
    assert await drive_save.catch_up(connected_drive["user_id"]) == 0


async def test_catch_up_never_retries_a_row_that_just_failed(app, studio_ctx, sandbox_with_studio, connected_drive,
                                                              google, monkeypatch):
    """Final review M7: catch_up queued two rows; while the first saved, another save of the second failed (a
    connection word). The queue does not try that row again: it saves a row only while it is as it was queued."""
    monkeypatch.setattr(deliveries, "on_delivered", None)
    first = await _delivered(app, studio_ctx, sandbox_with_studio, title="First")
    second = await _delivered(app, studio_ctx, sandbox_with_studio, title="Second")
    gate, order = asyncio.Event(), []
    real = drive_save._upload

    async def held(row):
        order.append(str(row["id"]))
        await gate.wait()
        return await real(row)
    monkeypatch.setattr(drive_save, "_upload", held)
    assert await drive_save.catch_up(connected_drive["user_id"]) == 2
    await asyncio.sleep(0.05)
    assert order == [first["id"]]
    async with app.state.pool.connection() as conn:  # the second one's other save just failed
        await conn.execute("update pond_deliveries set status = 'failed', error = %s where id = %s",
                           (drive_save.CONNECT, second["id"]))
    gate.set()
    await drive_save.drain()
    assert order == [first["id"]]
    assert (await _row(app, first["id"]))["status"] == "saved"
    assert (await _row(app, second["id"]))["status"] == "failed"


async def test_reconnect_words(app, client, studio_ctx, sandbox_with_studio, connected_drive, google):
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set status = 'reconnect' where user_id = %s",
                           (connected_drive["user_id"],))
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    await drive_save.drain()
    assert (await _row(app, d["id"]))["status"] == "ready"
    notes = await _notices(app, d["id"])
    assert [(n["kind"], n["body"]) for n in notes] == [("file_ready", "Google access ended. Connect again")]
    out = await drive_save.save(uuid.UUID(d["id"]), tapped=False)
    assert out == {"status": "ready", "waits": "Google access ended. Connect again"}
    assert (await _notices(app, d["id"]))[-1]["body"] == drive_save.RECONNECT
    r = await client.post(f"{S}/deliveries/{d['id']}/save", headers=H)
    assert r.status_code == 409 and r.json()["detail"]["message"] == "Google access ended. Connect again"
    assert await drive_save.catch_up(connected_drive["user_id"]) == 0
    assert _drive_requests(google) == []


async def test_file_changed_or_gone_before_save(app, client, studio_ctx, sandbox_with_studio, connected_drive,
                                                google, monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    aid = studio_ctx.pond.agent_id
    changed = await _delivered(app, studio_ctx, sandbox_with_studio, rel="out/c.pptx")
    _put(sandbox_with_studio, aid, "out/c.pptx", PPTX + b"more")
    out = await drive_save.save(uuid.UUID(changed["id"]), tapped=False)
    assert out == {"status": "failed", "error": drive_save.CHANGED_BEFORE}
    assert drive_save.CHANGED_BEFORE == "The file changed since it was made; ask the agent to hand it over again."
    row = await _row(app, changed["id"])
    assert row["status"] == "failed" and row["error"] == drive_save.CHANGED_BEFORE
    assert (await _notices(app, changed["id"]))[-1]["body"] == (
        "The file changed since it was made; ask the agent to hand it over again.")
    assert (await _audits(app, "drive.save_failed", changed["id"]))[0]["detail"] == {
        "delivery_id": changed["id"], "code": "changed_before", "kind": "deck"}
    gone = await _delivered(app, studio_ctx, sandbox_with_studio, rel="out/g.pptx")
    os.remove(sandbox_with_studio["env"].root / "work" / str(aid) / "out" / "g.pptx")
    out = await drive_save.save(uuid.UUID(gone["id"]), tapped=False)
    assert out == {"status": "failed", "error": "The file is no longer in the agent's files."}
    wiped = await _delivered(app, studio_ctx, sandbox_with_studio, rel="out/w.pptx")
    r = await client.post(f"{S}/agents/{aid}/files/wipe", headers=H)
    assert r.status_code == 200, r.text
    out = await drive_save.save(uuid.UUID(wiped["id"]), tapped=False)
    assert out == {"status": "failed", "error": drive_save.GONE}
    assert _drive_requests(google) == [] and _pond_files(google) == {}
    # Task 12 fix round 1: a retry cannot fix these: their code is kept, no Save it again (the row, the notice, the
    # route); a failure a retry can fix keeps it
    for d, code in ((changed, "changed_before"), (gone, "gone"), (wiped, "gone")):
        assert (await _row(app, d["id"]))["error_code"] == code
        assert (await _notices(app, d["id"]))[-1]["link"]["final"] is True
    listed = {x["id"]: x for x in (await client.get(f"{S}/agents/{aid}/deliveries")).json()["deliveries"]}
    assert listed[changed["id"]]["can_save"] is False and listed[gone["id"]]["can_save"] is False
    r = await client.post(f"{S}/deliveries/{changed['id']}/save", headers=H)
    assert r.status_code == 409 and r.json()["detail"]["message"] == drive_save.CHANGED_BEFORE
    assert drive_save.FINAL_CODES == {"changed_before", "gone"}


async def test_changed_during_upload(app, studio_ctx, sandbox_with_studio, connected_drive, google, monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    aid = studio_ctx.pond.agent_id
    d = await _delivered(app, studio_ctx, sandbox_with_studio, data=BIG)
    real = drive_google.children_names
    path = sandbox_with_studio["env"].root / "work" / str(aid) / "out" / "a.pptx"

    async def rewrite_then_list(conn, user_id, folder_id, *, deadline=None):
        with open(path, "r+b") as f:  # the same file, its last bytes rewritten after Pond opened it
            f.seek(len(BIG) - 10)
            f.write(b"0123456789")
        return await real(conn, user_id, folder_id, deadline=deadline)
    monkeypatch.setattr(drive_google, "children_names", rewrite_then_list)
    out = await drive_save.save(uuid.UUID(d["id"]), tapped=False)
    assert out == {"status": "failed", "error": "The file changed while it was saved."}
    assert _pond_files(google) == {}  # the last chunk was never sent
    assert (await _audits(app, "drive.save_failed", d["id"]))[0]["detail"]["code"] == "changed_during"


async def test_one_save_at_a_time_per_owner(app, studio_ctx, sandbox_with_studio, connected_drive, google,
                                            monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    a = await _delivered(app, studio_ctx, sandbox_with_studio, rel="out/a.pptx", data=BIG, title="One")
    b = await _delivered(app, studio_ctx, sandbox_with_studio, rel="out/b.pptx", data=BIG, title="Two")
    real_folder, real_names = drive_google.ensure_folder, drive_google.children_names

    async def slow_folder(*args, **kw):  # room for the other save to run in between, were it allowed to
        await asyncio.sleep(0.05)
        return await real_folder(*args, **kw)

    async def slow_names(*args, **kw):
        await asyncio.sleep(0.05)
        return await real_names(*args, **kw)
    monkeypatch.setattr(drive_google, "ensure_folder", slow_folder)
    monkeypatch.setattr(drive_google, "children_names", slow_names)
    # two saves at once, before Pond has any Drive folder
    await asyncio.gather(*(drive_save.save(uuid.UUID(x["id"]), tapped=False) for x in (a, b)))
    assert {(await _row(app, x["id"]))["status"] for x in (a, b)} == {"saved"}
    assert google.max_open_sessions == 1  # the uploads never overlapped
    assert len(_folders(google, "root")) == 1 and len(_folders(google, "decks")) == 1  # one Pond folder
    assert len(_pond_files(google)) == 2
    assert drive_save._QUEUES == {} and drive_save._WAITING == {}


async def test_two_owners_save_side_by_side(app, studio_agent, studio_ctx, sandbox_with_studio, connected_drive,
                                            second_owner, google, monkeypatch):
    """The turn is per owner: Kim's save does not wait for the owner's."""
    from .conftest import connect_user, studio_turn_ctx
    await connect_user(app, google, second_owner["user_id"], email="kim@example.com")
    async with app.state.pool.connection() as conn:
        await conn.execute("update calendar_connections set scopes = %s where user_id = %s",
                           (sorted({*calendar_google.CALENDAR_SCOPES, calendar_google.DRIVE_SCOPE}),
                            second_owner["user_id"]))
    gate = asyncio.Event()
    real = drive_save._upload

    async def held(row):
        if row["title"] == "Held":
            await gate.wait()
        return await real(row)
    monkeypatch.setattr(drive_save, "_upload", held)
    owners = await _delivered(app, studio_ctx, sandbox_with_studio, title="Held")
    kims_ctx = await studio_turn_ctx(app, second_owner, studio_agent)
    kims = await _delivered(app, kims_ctx, sandbox_with_studio, rel="out/l.pptx", title="Not held")
    for _ in range(100):
        if (await _row(app, kims["id"]))["status"] == "saved":
            break
        await asyncio.sleep(0.02)
    assert (await _row(app, kims["id"]))["status"] == "saved"
    assert (await _row(app, owners["id"]))["status"] == "saving"
    gate.set()
    await drive_save.drain()
    assert (await _row(app, owners["id"]))["status"] == "saved"


async def test_save_has_a_time_limit(app, studio_ctx, sandbox_with_studio, connected_drive, google, monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    monkeypatch.setattr(drive_save, "SAVE_LIMIT_S", 0.2)
    d = await _delivered(app, studio_ctx, sandbox_with_studio)

    async def slow(conn, user_id, folder_id, *, deadline=None):
        await asyncio.sleep(5)
        return set()
    monkeypatch.setattr(drive_google, "children_names", slow)
    out = await drive_save.save(uuid.UUID(d["id"]), tapped=False)
    assert out == {"status": "failed", "error": "The save took too long."}
    assert (await _row(app, d["id"]))["status"] == "failed"
    assert (await _audits(app, "drive.save_failed", d["id"]))[0]["detail"]["code"] == "timeout"
    assert (await _notices(app, d["id"]))[-1]["body"] == "The save took too long."


async def test_restart_marks_saving_failed(app, studio_ctx, sandbox_with_studio, monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_deliveries set status = 'saving' where id = %s", (uuid.UUID(d["id"]),))
    assert await drive_save.sweep_interrupted(app.state.pool) == 1
    row = await _row(app, d["id"])
    assert row["status"] == "failed" and row["error"] == "Pond restarted while saving."
    assert (await _notices(app, d["id"]))[-1]["body"] == drive_save.RESTARTED
    assert (await _audits(app, "drive.save_failed", d["id"]))[0]["detail"] == {
        "delivery_id": d["id"], "code": "restarted", "kind": "deck"}
    assert await drive_save.sweep_interrupted(app.state.pool) == 0


async def test_startup_queues_the_ready_rows_a_restart_left(app, studio_ctx, sandbox_with_studio, connected_drive,
                                                            google, monkeypatch):
    """Last round (A2): the automatic saves live in memory, so a restart loses queued `ready` rows. At start, after
    the saving->failed sweep, every owner with Drive connected gets catch_up: unmarked ready rows are saved (oldest
    first), a marked row still waits for the tap, and a row the sweep failed needs a tap too."""
    import inspect

    from uacc import main
    monkeypatch.setattr(deliveries, "on_delivered", None)  # as after a restart: nothing was queued in this process
    first = await _delivered(app, studio_ctx, sandbox_with_studio, title="First")
    second = await _delivered(app, studio_ctx, sandbox_with_studio, title="Second")
    interrupted = await _delivered(app, studio_ctx, sandbox_with_studio, title="Interrupted")
    studio_ctx.tainted_by.append("email")
    marked = await _delivered(app, studio_ctx, sandbox_with_studio, title="Marked")
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_deliveries set status = 'saving' where id = %s",
                           (uuid.UUID(interrupted["id"]),))
    assert await drive_save.startup(app.state.pool) == {"failed": 1, "queued": 2}
    await drive_save.drain()
    assert (await _row(app, first["id"]))["status"] == "saved"
    assert (await _row(app, second["id"]))["status"] == "saved"
    assert (await _row(app, interrupted["id"]))["status"] == "failed"
    assert (await _row(app, marked["id"]))["status"] == "ready"
    # main's start runs it (after the other sweeps), not the bare sweep
    src = inspect.getsource(main)
    assert "await drive_save.startup(pool)" in src and "await drive_save.sweep_interrupted(pool)" not in src


async def test_startup_without_drive_queues_nothing(app, studio_ctx, sandbox_with_studio, connected, monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    assert await drive_save.startup(app.state.pool) == {"failed": 0, "queued": 0}
    await drive_save.drain()
    assert (await _row(app, d["id"]))["status"] == "ready"


async def test_save_route_owner_only(app, client, signed_in, second_owner, studio_ctx, sandbox_with_studio,
                                     connected_drive, google):
    studio_ctx.tainted_by.append("email")
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    url = f"{S}/deliveries/{d['id']}/save"
    sign_in_as(client, second_owner)  # Kim may not save the owner's delivery to anyone's Drive
    r = await client.post(url, headers=H)
    assert r.status_code == 404
    r = await client.post(f"{S}/deliveries/{uuid.uuid4()}/save", headers=H)
    assert r.status_code == 404
    member = await insert_person(app, "member", "Member")
    sign_in_as(client, member)
    r = await client.post(url, headers=H)
    assert r.status_code == 403
    sign_in_as(client, signed_in)
    r = await client.post(url, headers=H)
    assert r.status_code == 202
    await drive_save.drain()
    r = await client.post(url, headers=H)
    assert r.status_code == 409 and r.json()["detail"]["message"] == "Already saved to your Drive."
    assert (await _row(app, d["id"]))["status"] == "saved"


async def test_failed_save_can_retry_without_duplicate(app, client, studio_ctx, sandbox_with_studio,
                                                       connected_drive, google):
    google.start_faults = ["403"]
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    await drive_save.drain()
    row = await _row(app, d["id"])
    assert row["status"] == "failed" and row["error"] == drive_google.REFUSED
    assert (await _notices(app, d["id"]))[-1]["body"] == drive_google.REFUSED
    assert (await _audits(app, "drive.save_failed", d["id"]))[0]["detail"] == {
        "delivery_id": d["id"], "code": "forbidden", "kind": "deck"}
    listed = (await client.get(f"{S}/agents/{studio_ctx.pond.agent_id}/deliveries")).json()["deliveries"]
    assert listed[0]["can_save"] is True and listed[0]["error"] == drive_google.REFUSED
    r = await client.post(f"{S}/deliveries/{d['id']}/save", headers=H)
    assert r.status_code == 202
    await drive_save.drain()
    assert (await _row(app, d["id"]))["status"] == "saved"
    assert len(_pond_files(google)) == 1
    # a saved row never gets a second Drive file, and a row already saving is left alone
    assert await drive_save.save(uuid.UUID(d["id"]), tapped=True) == {"status": "saved"}
    other = await _delivered(app, studio_ctx, sandbox_with_studio, title="Other")
    await drive_save.drain()
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_deliveries set status = 'saving' where id = %s", (uuid.UUID(other["id"]),))
    before = len(google.requests)
    assert await drive_save.save(uuid.UUID(other["id"]), tapped=True) == {"status": "saving"}
    r = await client.post(f"{S}/deliveries/{other['id']}/save", headers=H)
    assert r.status_code == 202 and r.json() == {"status": "saving"}
    assert len(google.requests) == before and len(_pond_files(google)) == 2


# --- the wipe race (carry-in): a delivery's mark and its row agree with the files it opened ----------------------

async def test_wipe_during_delivery_waits_for_the_row(app, client, studio_ctx, sandbox_with_studio,
                                                      connected_drive, google, monkeypatch):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    await sbx.mark_workspace(app.state.pool, aid, ["email"])  # outside text reached its files earlier
    real, wipes = sbx.open_file, []

    async def open_then_wipe(agent_id, path):
        opened = await real(agent_id, path)
        if not wipes:  # the file is open: the owner wipes the agent's files now
            wipes.append(asyncio.create_task(client.post(f"{S}/agents/{aid}/files/wipe", headers=H)))
            await asyncio.sleep(0.3)
            assert not wipes[0].done()  # the wipe waits for the delivery's row
        return opened
    monkeypatch.setattr(sbx, "open_file", open_then_wipe)
    out = await _deliver(studio_ctx)
    r = await wipes[0]
    assert r.status_code == 200
    d = out["delivered"]
    assert d["marked"] is True  # the marks of the files it opened, not the wiped workspace's
    await drive_save.drain()
    assert (await _row(app, d["id"]))["status"] == "ready" and _drive_requests(google) == []
    async with app.state.pool.connection() as conn:
        assert await sbx.workspace_marks(conn, aid) == []


async def test_delivery_during_wipe_opens_after_it(app, client, studio_ctx, sandbox_with_studio, connected_drive,
                                                   google, monkeypatch):
    aid = studio_ctx.pond.agent_id
    await _ensure(aid)
    _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)
    await sbx.mark_workspace(app.state.pool, aid, ["email"])
    real_wipe, started = sbx.wipe, asyncio.Event()

    async def slow_wipe(agent_id):
        started.set()
        await asyncio.sleep(0.3)
        return await real_wipe(agent_id)
    monkeypatch.setattr(sbx, "wipe", slow_wipe)
    wipe = asyncio.create_task(client.post(f"{S}/agents/{aid}/files/wipe", headers=H))
    await started.wait()
    out = await _deliver(studio_ctx)  # waits for the wipe, then finds no file
    assert (await wipe).status_code == 200
    assert "error" in out and "delivered" not in out
    assert (await _one(app, "select count(*) as n from pond_deliveries where agent_id = %s", aid))["n"] == 0
    assert _drive_requests(google) == []


# --- Tasks and Catch-up ---------------------------------------------------------------------------------------------

async def test_tasks_and_catchup_show_deliveries(app, client, signed_in, studio_ctx, sandbox_with_studio,
                                                 second_owner):
    aid = studio_ctx.pond.agent_id
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from catchup_seen where user_id = %s", (signed_in["user_id"],))
        task = (await (await conn.execute(
            """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, origin)
               values (%s, 'pond', %s, 'make a deck', 'Make a deck', 'orchestrator') returning id""",
            (signed_in["user_id"], str(aid)))).fetchone())["id"]
    studio_ctx.pond.task_id = task
    ready = await _delivered(app, studio_ctx, sandbox_with_studio, title="Globex pitch")
    saved = await _delivered(app, studio_ctx, sandbox_with_studio, title="Saved deck")
    studio_ctx.tainted_by.append("email")
    waiting = await _delivered(app, studio_ctx, sandbox_with_studio, title="Outside deck")
    link = "https://drive.google.com/file/d/abc/view"
    async with app.state.pool.connection() as conn:
        await conn.execute("""update pond_deliveries set status = 'saved', drive_file_id = 'abc', drive_link = %s,
                                  saved_at = now() where id = %s""", (link, uuid.UUID(saved["id"])))
    r = await client.get("/api/v2/tasks")
    assert r.status_code == 200
    row = next(t for t in r.json()["data"] if t["id"] == str(task))
    base = {"kind": "deck", "error": None, "mine": True}
    assert row["deliveries"] == [
        {**base, "id": ready["id"], "title": "Globex pitch", "status": "ready", "marked": False, "can_save": False},
        {**base, "id": saved["id"], "title": "Saved deck", "status": "saved", "marked": False, "can_save": False,
         "drive_link": link},
        {**base, "id": waiting["id"], "title": "Outside deck", "status": "ready", "marked": True, "can_save": True}]
    assert r.json()["drive"] in ("ok", "connect", "reconnect")  # Task 12: what the viewer's Drive needs
    others = [t for t in r.json()["data"] if t["id"] != str(task)]
    assert all(t["deliveries"] == [] for t in others)
    r = await client.get("/api/v2/catchup")
    assert r.status_code == 200
    items = {i["id"]: i for i in r.json()["changed"] if i["kind"].startswith("file_")}
    assert items[ready["id"]]["kind"] == "file_ready" and items[ready["id"]]["line"] == "Ready: Globex pitch"
    assert items[saved["id"]]["kind"] == "file_saved"
    assert items[saved["id"]]["line"] == "Saved to your Drive: Saved deck" and items[saved["id"]]["drive_link"] == link
    assert items[waiting["id"]]["kind"] == "file_wait"
    assert items[waiting["id"]]["line"] == "Waiting for your tap: Outside deck"
    sign_in_as(client, second_owner)  # another owner's catch-up does not list them
    r = await client.get("/api/v2/catchup")
    assert not [i for i in r.json()["changed"] if i["kind"].startswith("file_")]
    sign_in_as(client, signed_in)


# --- fix round 1 -----------------------------------------------------------------------------------------------------

@pytest.fixture
async def prod_pool(settings, monkeypatch):
    """A pool like production's (not autocommit) for drive_save."""
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool
    pool = AsyncConnectionPool(settings.dsn(), min_size=1, max_size=4, open=False, kwargs={"row_factory": dict_row})
    await pool.open()
    monkeypatch.setattr(drive_save, "POOL", pool)
    yield pool
    await pool.close()


async def test_no_open_transaction_during_upload(app, studio_ctx, sandbox_with_studio, connected_drive, google,
                                                 prod_pool, monkeypatch):
    """The save's connection is not left inside a transaction while it uploads: a refresh token Google rotates
    mid-upload is committed at once and holds no lock on the person's connection row."""
    import psycopg
    monkeypatch.setattr(deliveries, "on_delivered", None)
    d = await _delivered(app, studio_ctx, sandbox_with_studio, data=BIG)
    u = connected_drive["user_id"]
    before = (await _one(app, "select refresh_ciphertext from calendar_connections where user_id = %s",
                         u))["refresh_ciphertext"]
    real, seen = drive_google.upload, {}

    async def watched(conn, user_id, *, chunks, **kw):
        calendar_google.clear_cache(user_id)  # the start asks Google for a fresh token: a rotated one comes back
        google.rotate_refresh = True

        async def checked():
            first = True
            async for chunk in chunks:
                if first:
                    first = False
                    seen["status"] = conn.info.transaction_status
                    async with app.state.pool.connection() as other:
                        await other.execute("set lock_timeout = '500ms'")
                        try:
                            async with other.transaction():
                                await other.execute("select 1 from calendar_connections where user_id = %s "
                                                    "for update", (user_id,))
                            seen["locked"] = False
                        except psycopg.errors.LockNotAvailable:
                            seen["locked"] = True
                        row = await (await other.execute("select refresh_ciphertext from calendar_connections "
                                                         "where user_id = %s", (user_id,))).fetchone()
                        seen["rotated"] = row["refresh_ciphertext"] != before
                yield chunk
        return await real(conn, user_id, chunks=checked(), **kw)
    monkeypatch.setattr(drive_google, "upload", watched)
    out = await drive_save.save(uuid.UUID(d["id"]), tapped=False)
    assert out["status"] == "saved", out
    assert seen == {"status": psycopg.pq.TransactionStatus.IDLE, "locked": False, "rotated": True}
    async with prod_pool.connection() as conn:  # the connection went back as the pool hands them out
        assert conn.autocommit is False


async def test_a_connection_left_in_a_transaction_is_closed_not_pooled(app, studio_ctx, sandbox_with_studio,
                                                                       connected_drive, google, prod_pool,
                                                                       monkeypatch):
    """Final review M6: the save's connection runs in autocommit; when it ends inside a transaction (unreachable
    today: every transaction in the save ends), it is closed rather than handed back with autocommit on."""
    import psycopg
    monkeypatch.setattr(deliveries, "on_delivered", None)
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    seen = {}

    async def left_open(conn, row, first, gen, deadline):
        seen["conn"] = conn
        await conn.execute("begin")
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS
        raise drive_google.GoogleError("unavailable", drive_google.BUSY)
    monkeypatch.setattr(drive_save, "_upload_on", left_open)
    out = await drive_save.save(uuid.UUID(d["id"]), tapped=False)
    assert out["status"] == "failed"
    assert seen["conn"].closed
    async with prod_pool.connection() as conn:  # whatever the pool hands out now is as it hands them out
        assert conn.autocommit is False


FAILURE_WORDS = [drive_google.GONE, drive_google.TOO_LONG, drive_google.SIZE_CHANGED, drive_google.FULL,
                 drive_google.BUSY, drive_google.REFUSED, drive_google.NO_FOLDER, drive_google.NO_FILE,
                 drive_google.DOWN, drive_google.BAD, drive_google.BAD_ANSWER, drive_save.RESTARTED,
                 drive_save.CHANGED_BEFORE, drive_save.CHANGED_DURING, drive_save.GONE]


@pytest.mark.parametrize("words", FAILURE_WORDS)
def test_failure_body_is_the_words_alone(words):
    """Task 12 (one rule): a failed save's notice and push say its words alone; "Save it again" is only the tap
    button's label, so no failure's words say it (never twice on screen or in a push)."""
    assert drive_save.failure_body(words) == words
    assert "save it again" not in words.lower()
    assert drive_save.AGAIN == "Save it again"


async def test_restart_body_says_save_again_once(app, studio_ctx, sandbox_with_studio, monkeypatch):
    monkeypatch.setattr(deliveries, "on_delivered", None)
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    async with app.state.pool.connection() as conn:
        await conn.execute("update pond_deliveries set status = 'saving' where id = %s", (uuid.UUID(d["id"]),))
    await drive_save.sweep_interrupted(app.state.pool)
    assert (await _notices(app, d["id"]))[-1]["body"] == "Pond restarted while saving."


async def test_drive_connecting_while_a_delivery_is_recorded(app, studio_ctx, sandbox_with_studio, connected,
                                                             google, monkeypatch):
    """Drive connects after deliver_file read the state but before its row was stored: catch_up saw no row, so the
    delivery starts its own save once stored."""
    real = deliveries.drive_state

    async def then_connect(conn, user_id):
        state = await real(conn, user_id)
        async with app.state.pool.connection() as other:
            await other.execute("update calendar_connections set scopes = %s where user_id = %s",
                                (sorted({*calendar_google.CALENDAR_SCOPES, calendar_google.DRIVE_SCOPE}), user_id))
        monkeypatch.setattr(deliveries, "drive_state", real)
        assert await drive_save.catch_up(user_id) == 0  # the row is not stored yet
        return state
    monkeypatch.setattr(deliveries, "drive_state", then_connect)
    d = await _delivered(app, studio_ctx, sandbox_with_studio)
    await drive_save.drain()
    assert (await _row(app, d["id"]))["status"] == "saved"
    studio_ctx.tainted_by.append("email")  # a marked one still waits
    monkeypatch.setattr(deliveries, "drive_state", then_connect)
    m = await _delivered(app, studio_ctx, sandbox_with_studio, title="Outside")
    await drive_save.drain()
    assert (await _row(app, m["id"]))["status"] == "ready"


async def test_wipe_between_mark_and_command_keeps_the_mark(app, client, studio_agent, sandbox_with_studio,
                                                            connected_drive, google, monkeypatch):
    """A turn that read outside text marks the workspace, then runs a command; a wipe that lands in between must not
    leave the files the command writes unmarked."""
    from uacc import agent_tools
    from .conftest import studio_turn_ctx
    signed = {"user_id": connected_drive["user_id"], "device_id": connected_drive["device_id"]}
    aid = studio_agent["id"]
    await _ensure(aid)
    tainted = await studio_turn_ctx(app, signed, studio_agent)
    tainted.tainted_by.append("email")
    real_exec = sbx._exec

    async def wipe_then_exec(ctx, command, timeout_s):
        r = await client.post(f"{S}/agents/{aid}/files/wipe", headers=H)  # the owner wipes after the mark was written
        assert r.status_code == 200, r.text
        await sbx.ensure(aid)
        _put(sandbox_with_studio, aid, "out/a.pptx", PPTX)  # what the command writes from the email
        return await real_exec(ctx, command, timeout_s)
    monkeypatch.setattr(sbx, "_exec", wipe_then_exec)
    out = await agent_tools.call_tool(tainted, "run_command", {"command": "echo hi"})
    assert "error" not in out, out
    async with app.state.pool.connection() as conn:
        assert await sbx.workspace_marks(conn, aid) == ["email"]
    monkeypatch.setattr(sbx, "_exec", real_exec)
    clean = await studio_turn_ctx(app, signed, studio_agent)
    d = (await _deliver(clean))["delivered"]
    await drive_save.drain()
    assert d["marked"] is True and (await _row(app, d["id"]))["status"] == "ready"
    assert _drive_requests(google) == []


async def test_writes_after_a_wipe_keep_the_mark(app, client, studio_agent, sandbox_with_studio, connected_drive,
                                                 monkeypatch):
    """write_file and edit_file re-apply the mark after they write, too."""
    from uacc import agent_tools
    from .conftest import studio_turn_ctx
    signed = {"user_id": connected_drive["user_id"], "device_id": connected_drive["device_id"]}
    aid = studio_agent["id"]
    await _ensure(aid)
    ctx = await studio_turn_ctx(app, signed, studio_agent)
    ctx.tainted_by.append("apollo")
    real_write = sbx.write_bytes

    async def wipe_then_write(agent_id, path, data, *a, **kw):
        async with app.state.pool.connection() as conn:
            await sbx.clear_workspace_marks(conn, agent_id)  # what a wipe in between leaves
        return await real_write(agent_id, path, data, *a, **kw)
    monkeypatch.setattr(sbx, "write_bytes", wipe_then_write)
    assert "error" not in await agent_tools.call_tool(ctx, "write_file", {"path": "out/n.md", "text": "old"})
    async with app.state.pool.connection() as conn:
        assert await sbx.workspace_marks(conn, aid) == ["apollo"]
    assert "error" not in await agent_tools.call_tool(ctx, "edit_file", {"path": "out/n.md", "old_text": "old",
                                                                         "new_text": "new"})
    async with app.state.pool.connection() as conn:
        assert await sbx.workspace_marks(conn, aid) == ["apollo"]
