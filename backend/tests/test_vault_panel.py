"""Release 3.2a Task 4: Settings → Memory → Vault panel routes (GET /api/v2/memory/vault, rebuild, the 19.4 counter)
and the People list's per-person vault note count."""
import asyncio
import json
from datetime import UTC, datetime

import pytest

from uacc import memvault
from uacc.api import memory_routes

from .test_memvault import (DOCS, H, _doc, _result_json, _rows, graphify_on, on, temp_master,  # noqa: F401
                            vault_root)

VAULT = "/api/v2/memory/vault"


def _today() -> str:
    """Today in local time as the panel's refusal label names it ("12 Nov")."""
    from uacc.timeutil import to_local
    d = to_local()
    return f"{d.day} {d.strftime('%b')}"


async def _status(client) -> dict:
    r = await client.get(VAULT)
    assert r.status_code == 200, r.text
    return r.json()


async def _wait_rebuild(uid, timeout=10.0):
    for _ in range(int(timeout / 0.02)):
        if memvault.rebuild_state(uid) is None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("rebuild did not finish")


async def test_vault_off_shows_off_and_icm_not_installed(app, client, signed_in):
    st = await _status(client)
    assert st["enabled"] is False and st["icm"] == {"installed": False}
    assert st["name"] == "Owner" and "counts" not in st and st["rebuilding"] is None


async def test_empty_vault(app, client, on):
    async with app.state.pool.connection() as conn:
        await memvault.reconcile(conn, on["user_id"])
    st = await _status(client)
    assert st["enabled"] is True
    assert {k: st["counts"][k] for k in memvault.ROW_KINDS} == {k: 0 for k in memvault.ROW_KINDS}
    # I1: the seven venture stubs are always there; "Empty" is decided on records only
    assert st["counts"]["venture"] == 7 and st["notes"] >= 7 and st["row_notes"] == 0
    assert st["refused"] == [] and st["hidden"] == [] and st["last_reconcile"]
    g = st["graph"]
    assert g["graphify"] is False and g["last_result"] is None
    assert g["today"]["runs"] == 0 and g["limits"] == {"notes_per_run": 200, "runs_per_day": 3, "model": "qwen3:4b",
                                                    "nightly_hour": 3}


async def test_populated_vault_counts_refusals_and_hidden_amounts(app, client, on):
    """Review Focus 2 in the panel: the refused document is listed with its reason, never with its secret; a
    document whose amount was replaced is listed as "Amount hidden", not as a refusal."""
    await _doc(client, "Portal login for Halcyon Supply", "user owner\npassword: hunter22x")
    await _doc(client, "Site deploy steps", "export OPENAI_KEY=sk-abcdefghijklmnop1234")
    await _doc(client, "sk-abcdefghijklmnop5678", "the title is the key")
    await _doc(client, "Laptop quote for the Harbor office", "Quoted PHP 45,000 for two units.")
    await _doc(client, "Weekly plan", "Call the supplier on Monday.")
    st = await _status(client)
    assert st["counts"]["document"] == 2 and st["notes"] >= 2 and st["links"] >= 0
    # fix round 2 (R1): a refused note never shows its title, only the kind, the record's date and the reason
    assert sorted(r["reason"] for r in st["refused"]) == ["access_key", "access_key", "password"]
    assert {r["title"] for r in st["refused"]} == {f"A document from {_today()}"}
    assert st["row_notes"] == 2
    assert all(r["kind"] == "document" and r["db_id"] for r in st["refused"])
    assert [h["title"] for h in st["hidden"]] == ["Laptop quote for the Harbor office"]
    text = json.dumps(st)
    for leak in ("hunter22x", "sk-abcdefghijklmnop", "45,000", "Portal login", "Halcyon", "Site deploy"):
        assert leak not in text


async def test_graph_failed_keeps_last_good_run(app, client, on, graphify_on):
    uid = on["user_id"]
    _result_json(uid)  # a good run
    async with app.state.pool.connection() as conn:
        await memvault.reconcile(conn, uid, now=datetime(2026, 11, 12, 20, 0, tzinfo=UTC))
    _result_json(uid, at="2026-11-13T19:30:05+00:00", day="2026-11-14", ok=False, exit_code=1, duration_s=7000.0,
                 notes=88)
    async with app.state.pool.connection() as conn:
        await memvault.reconcile(conn, uid, now=datetime(2026, 11, 13, 21, 0, tzinfo=UTC))
        g = await memvault.graph_status(conn, uid, datetime(2026, 11, 13, 21, 0, tzinfo=UTC))
    assert g["graphify"] is True and g["graphify_version"] == "0.9.106"
    r = g["last_result"]
    assert r["ok"] is False and r["exit_code"] == 1 and r["duration_s"] == 7000.0
    assert r["last_good"] == {"at": "2026-11-12T19:30:05+00:00", "notes": 37, "duration_s": 812.4}
    assert g["today"] == {"day": "2026-11-14", "runs": 1, "notes": 88}  # a failed run counts toward the 3


async def test_daily_limit_reached_shows_in_status(app, client, on, graphify_on):
    uid = on["user_id"]
    _result_json(uid, ok=False, exit_code=None, notes=0, requests=0, refused_reason="daily_run_limit", day_runs=3,
                 day_notes=200)
    now = datetime(2026, 11, 12, 20, 0, tzinfo=UTC)
    async with app.state.pool.connection() as conn:
        await memvault.reconcile(conn, uid, now=now)
        g = await memvault.graph_status(conn, uid, now)
    assert g["last_result"]["refused_reason"] == "daily_run_limit"
    assert g["today"]["runs"] == 3 and g["today"]["notes"] == 200


async def test_rebuild_needs_a_recent_passkey_check(app, client, on):
    await _rows(app, "update web_sessions set verified_until = null where user_id = %s", on["user_id"])
    r = await client.post(f"{VAULT}/rebuild", headers=H)
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert memvault.rebuild_state(on["user_id"]) is None


async def test_rebuild_refused_when_vault_is_off(app, client, signed_in):
    r = await client.post(f"{VAULT}/rebuild", headers=H)
    assert r.status_code == 409


async def test_rebuild_runs_in_the_background_and_search_keeps_old_notes(app, client, on, monkeypatch):
    uid = on["user_id"]
    await _doc(client, "Tender notes", "The Metro tender closes Friday.")
    gate, entered = asyncio.Event(), asyncio.Event()
    real_store = memvault._store

    async def slow_store(conn, ctx, d, udir):
        entered.set()
        await gate.wait()
        return await real_store(conn, ctx, d, udir)

    monkeypatch.setattr(memvault, "_store", slow_store)
    r = await client.post(f"{VAULT}/rebuild", headers=H)
    assert r.status_code == 202, r.text
    await asyncio.wait_for(entered.wait(), 5)
    st = await _status(client)
    assert st["rebuilding"]["by"] == "Owner" and st["rebuilding"]["total"] >= 1
    assert (await client.post(f"{VAULT}/rebuild", headers=H)).status_code == 409  # one at a time
    async with app.state.pool.connection() as conn:  # mid-rebuild: the old index is still what search reads
        hits = await memvault.search(conn, uid, "Metro tender")
    assert [h["title"] for h in hits] == ["Tender notes"]
    gate.set()
    await _wait_rebuild(uid)
    st = await _status(client)
    assert st["rebuilding"] is None and st["counts"]["document"] == 1 and st["rebuild_failed_at"] is None
    (a,) = await _rows(app, "select outcome, target from audit_log where action = 'vault.rebuild' and target = %s",
                       str(uid))
    assert a["outcome"] == "started" and a["target"] == str(uid)


async def test_failed_rebuild_keeps_the_old_notes(app, client, on, monkeypatch):
    uid = on["user_id"]
    await _doc(client, "Tender notes", "The Metro tender closes Friday.")

    async def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(memvault, "_store", boom)
    assert (await client.post(f"{VAULT}/rebuild", headers=H)).status_code == 202
    await _wait_rebuild(uid)
    st = await _status(client)
    assert st["rebuild_failed_at"] and st["counts"]["document"] == 1
    memvault.REBUILD_FAILED.pop(uid, None)


async def test_people_list_has_vault_note_counts(app, client, on):
    await _doc(client, "Weekly plan", "Call the supplier on Monday.")
    r = await client.get("/api/v2/people", headers=H)
    me = next(p for p in r.json()["data"] if p["me"])
    assert me["vault_enabled"] is True and me["vault_notes"] >= 1


# --- the 19.4 "not found" counter -----------------------------------------------------------------------------

def test_not_found_queries():
    steps = [{"tool": "search_memory", "args": {"query": "Metro tender"}, "ok": True, "summary": "0 memory hits"},
             {"tool": "search_memory", "args": {"query": "cut"}, "ok": True,
              "summary": "0 memory hits (2 more not shown)"},
             {"tool": "search_documents", "args": {"query": "x"}, "ok": True, "summary": "0 documents"}]
    assert memory_routes.not_found_queries("I couldn't find a record of the tender.", steps) == ["Metro tender"]
    assert memory_routes.not_found_queries("There is nothing in the records about it.", steps) == ["Metro tender"]
    assert memory_routes.not_found_queries("The tender closes Friday.", steps) == []
    assert memory_routes.not_found_queries("I can't verify that.", steps[1:]) == []


async def _turn(app, uid, answer, query, summary="0 memory hits"):
    steps = [{"tool": "search_memory", "args": {"query": query}, "ok": True, "summary": summary}]
    (t,) = await _rows(app, """insert into orchestrator_turns (user_id, model, question, answer, steps)
                               values (%s, 'm', 'q', %s, %s) returning id""", uid, answer, json.dumps(steps))
    return t["id"]


async def test_not_found_counts_once_when_the_note_was_there(app, client, on):
    uid = on["user_id"]
    await _doc(client, "Government tender", "Quote for the Metro procurement, due Friday.")
    t1 = await _turn(app, uid, "I couldn't find anything on the Metro tender quote.", "Metro tender quote")
    r = await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t1)})
    assert r.status_code == 200 and r.json() == {"counted": True, "not_found_week": 1}
    again = await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t1)})
    assert again.json() == {"counted": False, "not_found_week": 1}  # each turn once
    t2 = await _turn(app, uid, "I couldn't find anything on that.", "warehouse lease renewal")  # really not there
    assert (await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t2)})).json()["counted"] \
        is False
    t3 = await _turn(app, uid, "The quote is due Friday.", "Metro tender quote")  # the answer found it
    assert (await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t3)})).json()["counted"] \
        is False
    assert (await _status(client))["not_found_week"] == 1


async def test_not_found_rolls_over_weekly_and_refuses_other_peoples_turns(app, client, on):
    uid = on["user_id"]
    await _doc(client, "Government tender", "Quote for the Metro procurement, due Friday.")
    t1 = await _turn(app, uid, "I couldn't find that.", "Metro tender")
    async with app.state.pool.connection() as conn:
        assert await memvault.count_not_found(conn, uid, t1, ["Metro tender"], now=datetime(2026, 11, 9, 2, tzinfo=UTC))
        assert await memvault.not_found_week(conn, uid, now=datetime(2026, 11, 15, 15, tzinfo=UTC)) == 1  # Sun
        assert await memvault.not_found_week(conn, uid, now=datetime(2026, 11, 15, 16, tzinfo=UTC)) == 0  # Mon
        assert await memvault.count_not_found(conn, uid, t1, ["Metro tender"], now=datetime(2026, 11, 16, 2, tzinfo=UTC))
    (other,) = await _rows(app, "insert into users (display_name, role) values ('Kim', 'owner') returning id")
    t_other = await _turn(app, other["id"], "I couldn't find that.", "Metro tender")
    r = await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t_other)})
    assert r.status_code == 404


async def test_not_found_with_vault_off_counts_nothing(app, client, signed_in):
    t = await _turn(app, signed_in["user_id"], "I couldn't find that.", "Metro tender")
    r = await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t)})
    assert r.status_code == 200 and r.json() == {"counted": False, "not_found_week": 0}


@pytest.mark.parametrize("kind", ["password", "access_key"])
def test_reason_names(kind):
    text = "password: x" if kind == "password" else "OPENAI_KEY=sk-..."
    assert memvault._reason("secret", text) == kind
    assert memvault._reason("bank_details", "") == "bank_details"
    assert memvault._reason("weird", "") == "other"


# --- fix round 1 ------------------------------------------------------------------------------------------------

LEAKS = [  # the reviewer's three cases (C1): the title alone passes the filters, the whole text is refused
    ("abcd efgh ijkl mnop", "that is the gmail app password", "abcd efgh ijkl mnop", "password"),
    ("0012 3456 7890 12", "BDO savings account", "0012 3456 7890", "bank_details"),
    ("0900 000 0001", "my gcash", "0900 000 0001", "bank_details"),
]


@pytest.mark.parametrize("first,second,secret,reason", LEAKS)
async def test_refused_memory_never_shows_its_text(app, client, on, first, second, secret, reason):
    r = await client.post("/api/v2/orchestrator/memory", headers=H, json={"content": f"{first}\n{second}"})
    assert r.status_code == 200, r.text
    st = await _status(client)
    (ref,) = st["refused"]
    assert ref["kind"] == "memory" and ref["title"] == f"A memory from {_today()}" and ref["reason"] == reason
    text = json.dumps(st)
    assert secret not in text and secret.replace(" ", "") not in text and second not in text


@pytest.mark.parametrize("first,second,secret,reason", LEAKS)
async def test_refused_document_titled_with_the_secret_shows_a_generic_name(app, client, on, first, second, secret,
                                                                            reason):
    await _doc(client, first, second)
    st = await _status(client)
    (ref,) = st["refused"]
    assert ref["title"] == f"A document from {_today()}" and ref["reason"] == reason
    text = json.dumps(st)
    assert secret not in text and secret.replace(" ", "") not in text


R1_CASES = [  # re-review R1: a title that passes alone yet holds the very password the body names
    ("Office wifi Kape2026!", "password Kape2026!", "Kape2026"),
    ("NAS admin Kape2026", "login admin\npassword: Kape2026", "Kape2026"),
    ("Router: Tr0ub4dor&3x", "password: Tr0ub4dor&3x", "Tr0ub4dor"),
    ("Portal login for Halcyon Supply", "user owner\npassword: hunter22x", "hunter22x"),
    ("Supplier payout", "BDO savings account 0012 3456 7890 12", "0012 3456"),
]


@pytest.mark.parametrize("title,body,secret", R1_CASES)
async def test_refused_document_never_shows_any_title_text(app, client, on, title, body, secret):
    await _doc(client, title, body)
    st = await _status(client)
    (ref,) = st["refused"]
    assert ref["title"] == f"A document from {_today()}" and ref["kind"] == "document" and ref["db_id"]
    text = json.dumps(st)
    assert secret not in text
    for word in title.replace(":", " ").split():  # no word of the title appears anywhere in the status
        if len(word) > 3:
            assert word not in text, word


async def test_hidden_amounts_use_the_write_time_flag(app, client, on):
    await _doc(client, "Laptop quote", "Quoted PHP 45,000 for two units.")
    await _doc(client, "Template", "Fill in [amount] here.")  # a literal [amount] is not a redaction
    (n,) = await _rows(app, "select redacted from vault_notes where title = 'Laptop quote'")
    assert n["redacted"] is True
    assert [h["title"] for h in (await _status(client))["hidden"]] == ["Laptop quote"]


async def test_two_quick_rebuilds_start_one_and_audit_once(app, client, on, monkeypatch):
    uid = on["user_id"]
    await _doc(client, "Tender notes", "The Metro tender closes Friday.")
    gate = asyncio.Event()
    real_store = memvault._store

    async def slow_store(*a):
        await gate.wait()
        return await real_store(*a)

    monkeypatch.setattr(memvault, "_store", slow_store)
    r1, r2 = await asyncio.gather(client.post(f"{VAULT}/rebuild", headers=H), client.post(f"{VAULT}/rebuild", headers=H))
    assert sorted([r1.status_code, r2.status_code]) == [202, 409]
    gate.set()
    await _wait_rebuild(uid)
    assert len(await _rows(app, "select 1 from audit_log where action = 'vault.rebuild' and target = %s",
                           str(uid))) == 1


async def test_rebuild_refused_when_off_releases_the_claim(app, client, signed_in):
    assert (await client.post(f"{VAULT}/rebuild", headers=H)).status_code == 409
    assert memvault.rebuild_state(signed_in["user_id"]) is None
    assert not await _rows(app, "select 1 from audit_log where action = 'vault.rebuild' and target = %s",
                           str(signed_in["user_id"]))


async def test_failed_banner_clears_after_a_good_reconcile(app, client, on):
    uid = on["user_id"]
    memvault.REBUILD_FAILED[uid] = datetime.now(UTC)
    async with app.state.pool.connection() as conn:
        await memvault.reconcile(conn, uid)
    assert (await _status(client))["rebuild_failed_at"] is None


async def test_not_found_needs_two_shared_words_and_keeps_the_notes(app, client, on):
    uid = on["user_id"]
    await _doc(client, "Office lease", "The lease for the Riverside office renews in March.")
    t1 = await _turn(app, uid, "I couldn't find that.", "Acme lease")  # one shared word: not counted
    assert (await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t1)})).json()["counted"] \
        is False
    t2 = await _turn(app, uid, "I couldn't find that.", "Riverside office lease")
    assert (await client.post("/api/v2/memory/not-found", headers=H, json={"turn_id": str(t2)})).json()["counted"]
    (st,) = await _rows(app, "select not_found_matches from vault_state where user_id = %s", uid)
    (note,) = await _rows(app, "select id from vault_notes where title = 'Office lease'")
    assert st["not_found_matches"] == [{"turn": str(t2), "notes": [str(note["id"])]}]


async def test_not_found_count_never_holds_the_reply_during_a_rebuild(app, client, on, monkeypatch):
    """I2: a rebuild holds the vault_state row; the count runs off the request path and gives up after the lock
    timeout instead of waiting for the rebuild."""
    uid = on["user_id"]
    await _doc(client, "Government tender", "Quote for the Metro procurement, due Friday.")
    t = await _turn(app, uid, "I couldn't find anything on the Metro tender quote.", "Metro tender quote")
    gate, entered = asyncio.Event(), asyncio.Event()
    real_store = memvault._store

    async def slow_store(*a):
        entered.set()
        await gate.wait()
        return await real_store(*a)

    monkeypatch.setattr(memvault, "_store", slow_store)
    monkeypatch.setattr(memvault, "NOT_FOUND_LOCK_TIMEOUT", "200ms")
    assert (await client.post(f"{VAULT}/rebuild", headers=H)).status_code == 202
    await asyncio.wait_for(entered.wait(), 5)
    steps = [{"tool": "search_memory", "args": {"query": "Metro tender quote"}, "ok": True, "summary": "0 memory hits"}]
    task = memory_routes.schedule_post_check(app.state.pool, uid, t, "I couldn't find anything on it.", steps)
    assert task is not None and not task.done()  # returned at once: the reply is not held
    assert await asyncio.wait_for(task, 5) is False  # the row lock outlived the timeout: skipped, logged
    gate.set()
    await _wait_rebuild(uid)
    assert memory_routes.schedule_post_check(app.state.pool, uid, t, "The quote is due Friday.", steps) is None
