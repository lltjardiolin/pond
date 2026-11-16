"""Release 3 Task 2: catch me up (what changed since Owner last looked, what waits for them, with ages). Built from
stored data only: no model call."""
import hashlib
import secrets as pysecrets
from datetime import UTC, datetime, timedelta

import pytest

from uacc import catchup, documents, vault

H = {"x-uacc-request": "1"}


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchall() if cur.description else None


async def _task(app, uid, title, state, updated_ago, snoozed_until=None):
    at = datetime.now(UTC) - updated_ago
    return str((await _rows(
        app, """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, origin, tracker_state,
                                  created_at, updated_at, snoozed_until)
                values (%s, 'hermes-test', 'wren', 'g', %s, 'orchestrator', %s, %s, %s, %s) returning id""",
        uid, title, state, at - timedelta(hours=1), at, snoozed_until))[0]["id"])


async def _card(app, uid, title, age, snoozed_until=None):
    nonce = pysecrets.token_urlsafe(24)
    created = datetime.now(UTC) - age
    return str((await _rows(
        app, """insert into proposals (user_id, kind, title, instructions, nonce_hash, nonce_ciphertext, status,
                                      expires_at, created_at, snoozed_until)
                values (%s, 'email_send', %s, 'i', %s, %s, 'proposed', %s, %s, %s) returning id""",
        uid, title, hashlib.sha256(nonce.encode()).digest(), vault.encrypt(nonce), created + timedelta(hours=24),
        created, snoozed_until))[0]["id"])


def _ids(items, kind):
    return [x["id"] for x in items if x["kind"] == kind]


async def test_catchup_lists_changed_and_waiting_with_ages(app, client, signed_in):
    uid = signed_in["user_id"]
    r = await client.post("/api/v2/catchup/seen", headers=H)
    assert r.status_code == 200
    seen = datetime.fromisoformat(r.json()["last_seen_at"])
    await _rows(app, "update catchup_seen set last_seen_at = %s where user_id = %s", seen - timedelta(hours=3), uid)
    before = await _task(app, uid, "old reply", "replied", timedelta(hours=5))  # before last look
    replied = await _task(app, uid, "Portal quote", "replied", timedelta(hours=1))
    done = await _task(app, uid, "Invoice sent", "done", timedelta(minutes=30))
    stuck = await _task(app, uid, "Metro quote", "stuck", timedelta(days=2))
    snoozed = await _task(app, uid, "Snoozed stuck", "stuck", timedelta(days=1),
                          snoozed_until=datetime.now(UTC) + timedelta(hours=2))
    async with app.state.pool.connection() as conn:
        doc = await documents.create(conn, uid, title="Q4 plan", body="x", source="loki", untrusted=False)
    card = await _card(app, uid, "Reply to Mark", timedelta(hours=4))
    hidden = await _card(app, uid, "Later", timedelta(hours=1), snoozed_until=datetime.now(UTC) + timedelta(hours=1))
    rem = str((await _rows(app, "insert into reminders (user_id, text, due_at) values (%s, 'Call Mark', %s) returning id",
                           uid, datetime.now(UTC) - timedelta(minutes=10)))[0]["id"])
    future = str((await _rows(app, "insert into reminders (user_id, text, due_at) values (%s, 'Later', %s) returning id",
                              uid, datetime.now(UTC) + timedelta(hours=10)))[0]["id"])

    body = (await client.get("/api/v2/catchup")).json()
    assert abs(datetime.fromisoformat(body["since"]) - (seen - timedelta(hours=3))) < timedelta(seconds=1)
    changed, waiting = body["changed"], body["waiting"]
    assert replied in _ids(changed, "agent_reply") and before not in _ids(changed, "agent_reply")
    assert done in _ids(changed, "tracker_done")
    assert doc["id"] in _ids(changed, "document")
    assert stuck not in _ids(changed, "tracker_stuck")  # stuck before the last look: it waits, it did not change
    reply = next(x for x in changed if x["id"] == replied)
    assert reply["agent"] == "Wren" and reply["title"] == "Portal quote" and 3500 <= reply["age_s"] <= 3700
    assert changed == sorted(changed, key=lambda x: x["age_s"])  # newest first

    assert _ids(waiting, "tracker_stuck") == [stuck] and snoozed not in [x["id"] for x in waiting]
    s = next(x for x in waiting if x["id"] == stuck)
    assert s["title"] == "Metro quote" and s["agent"] == "Wren" and 2 * 86400 - 60 <= s["age_s"] <= 2 * 86400 + 60
    c = next(x for x in waiting if x["id"] == card)
    assert c["card_kind"] == "email_send" and 4 * 3600 - 60 <= c["age_s"] <= 4 * 3600 + 60
    assert 20 * 3600 - 60 <= c["expires_in_s"] <= 20 * 3600 + 60
    assert hidden not in [x["id"] for x in waiting]
    assert rem in _ids(waiting, "reminder") and future not in [x["id"] for x in waiting]
    assert next(x for x in waiting if x["id"] == rem)["title"] == "Call Mark"
    assert waiting == sorted(waiting, key=lambda x: -x["age_s"])  # oldest first
    for item in changed + waiting:
        assert {"kind", "id", "title", "age_s"} <= set(item)

    # after "seen", nothing changed any more; what waits still waits
    await client.post("/api/v2/catchup/seen", headers=H)
    body = (await client.get("/api/v2/catchup")).json()
    assert not [x for x in body["changed"] if x["id"] in (replied, done, doc["id"])]
    assert stuck in [x["id"] for x in body["waiting"]]


async def test_catchup_is_per_person_and_needs_sign_in(app, client, signed_in):
    other = (await _rows(app, "insert into users (display_name, role) values ('Other', 'owner') returning id"))[0]["id"]
    theirs = await _task(app, other, "Their reply", "replied", timedelta(minutes=5))
    their_card = await _card(app, other, "Their card", timedelta(hours=1))
    body = (await client.get("/api/v2/catchup")).json()
    ids = [x["id"] for x in body["changed"] + body["waiting"]]
    assert theirs not in ids and their_card not in ids
    assert (await client.post("/api/v2/catchup/seen")).status_code == 403  # header required
    client.cookies.clear()
    assert (await client.get("/api/v2/catchup")).status_code == 401


async def test_first_visit_defaults_to_last_24_hours(app, client):
    uid = (await _rows(app, "insert into users (display_name, role) values ('New', 'owner') returning id"))[0]["id"]
    async with app.state.pool.connection() as conn:
        since = await catchup.last_seen(conn, uid, datetime.now(UTC))
    assert timedelta(hours=23, minutes=59) < datetime.now(UTC) - since < timedelta(hours=24, minutes=1)


async def test_providers_are_pluggable(app, client, signed_in, monkeypatch):
    async def mail(w):
        return [{"kind": "mail", "id": "m1", "title": "Mark: proposal?", "at": w.now - timedelta(minutes=2)}]

    async def waiting_mail(w):
        return [{"kind": "mail_needs_reply", "id": "m2", "title": "Ana", "age_s": 999999}]
    monkeypatch.setattr(catchup, "CHANGED_PROVIDERS", [*catchup.CHANGED_PROVIDERS, mail])
    monkeypatch.setattr(catchup, "WAITING_PROVIDERS", [*catchup.WAITING_PROVIDERS, waiting_mail])
    body = (await client.get("/api/v2/catchup")).json()
    m = next(x for x in body["changed"] if x["id"] == "m1")
    assert 100 <= m["age_s"] <= 140 and "at" in m
    assert body["waiting"][0]["id"] == "m2"


async def test_m2_seen_at_keeps_later_changes(app, client, signed_in):
    uid = signed_in["user_id"]
    body = (await client.get("/api/v2/catchup")).json()
    shown_at = body["now"]
    later = await _task(app, uid, "Arrived while reading", "replied", timedelta(0))  # after the GET
    r = await client.post("/api/v2/catchup/seen", headers=H, json={"at": shown_at})
    assert r.status_code == 200
    assert datetime.fromisoformat(r.json()["last_seen_at"]) == datetime.fromisoformat(shown_at)
    body = (await client.get("/api/v2/catchup")).json()
    assert later in [x["id"] for x in body["changed"]]
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()  # a future `at` is clamped to now
    r = await client.post("/api/v2/catchup/seen", headers=H, json={"at": future})
    assert datetime.fromisoformat(r.json()["last_seen_at"]) <= datetime.now(UTC)


async def test_catchup_reports_done_wording_and_board_links(app, client, signed_in):
    """Release 3.1: an agent's done is "<Agent> reports done" (AGENT-REPORTED) until Owner confirms it; every tracker
    line deep-links into the board (#agents?item=<task>)."""
    uid = signed_in["user_id"]
    await client.post("/api/v2/catchup/seen", headers=H)
    await _rows(app, "update catchup_seen set last_seen_at = now() - interval '2 hours' where user_id = %s", uid)
    agent_done = await _task(app, uid, "Stark brief", "done", timedelta(minutes=20))
    await _rows(app, "update tasks set done_by = 'agent' where id = %s", agent_done)
    owner_done = await _task(app, uid, "ORBIT price list", "done", timedelta(minutes=10))
    await _rows(app, "update tasks set done_by = 'owner', confirmed_at = now() where id = %s", owner_done)
    legacy_done = await _task(app, uid, "Old mark", "done", timedelta(minutes=5))  # before 3.1: the orchestrator's mark
    stuck = await _task(app, uid, "the tender portal re-upload", "stuck", timedelta(days=2))
    await _rows(app, "update tasks set stuck_reason = 'no reply after a status check', nudge_count = 1 where id = %s",
                stuck)
    body = (await client.get("/api/v2/catchup")).json()
    by_id = {x["id"]: x for x in body["changed"] if x["kind"] == "tracker_done"}
    assert by_id[agent_done]["line"] == "Wren reports done: Stark brief"
    assert by_id[agent_done]["label"] == "AGENT-REPORTED" and by_id[agent_done]["by"] == "agent"
    assert by_id[legacy_done]["line"] == "Wren reports done: Old mark" and by_id[legacy_done]["by"] == "agent"
    assert by_id[owner_done]["line"] == "You confirmed done: ORBIT price list"
    assert by_id[owner_done]["label"] == "OWNER-CONFIRMED"
    assert by_id[agent_done]["link"] == f"#agents?item={agent_done}"
    waiting = {(x["kind"], x["id"]): x for x in body["waiting"]}
    assert ("reported_done", agent_done) in waiting and ("reported_done", owner_done) not in waiting
    s = waiting[("tracker_stuck", stuck)]
    assert s["reason"] == "no reply after a status check" and s["link"] == f"#agents?item={stuck}"
    assert s["line"] == "Wren stuck: the tender portal re-upload" and s["nudges"] == 1
    for x in body["changed"] + body["waiting"]:
        if x.get("line") and "done" in x["line"]:
            assert " reports done" in x["line"] or x["line"].startswith("You confirmed done"), x
