"""Release 3.6 Task 5: Owner rates Orchestrator's answers (thumbs up/down with an optional note) for review in Settings. The
rating is never fed back to Orchestrator, and the Apollo purge clears a purged turn's note."""
import hashlib
import json
import pathlib
import secrets as pysecrets
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from uacc import orch_runs, vault
from uacc.connectors import apollo

from .test_orchestrator_backup import _add, _answers, engines  # noqa: F401

H = {"x-uacc-request": "1"}
API = "/api/v2/orchestrator"
ONLY_ANSWERS = "Only answers can be rated."


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


async def _turn(app, user_id, *, question="Is ORBIT up?", answer="ORBIT is up.", error=None, stopped=False,
                created=None, tainted=(), thread=True):
    async with app.state.pool.connection() as conn:
        thread_id = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 't') returning id",
            (user_id,))).fetchone())["id"] if thread else None
        return (await (await conn.execute(
            """insert into orchestrator_turns (user_id, model, question, answer, error, stopped_at, thread_id,
                   tainted_by, created_at)
               values (%s, 'm', %s, %s, %s, case when %s then now() end, %s, %s, coalesce(%s, now()))
               returning id, thread_id""",
            (user_id, question, answer, error, stopped, thread_id, list(tainted), created))).fetchone())


async def _feedback_row(app, turn_id):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute("select * from orchestrator_feedback where turn_id = %s",
                                         (turn_id,))).fetchone()


async def _rate(client, turn_id, rating, note=None):
    body = {"rating": rating} if note is None else {"rating": rating, "note": note}
    return await client.put(f"{API}/turns/{turn_id}/feedback", headers=H, json=body)


async def _other_client(app):
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        other = (await (await conn.execute(
            "insert into users (display_name, role) values ('Other', 'owner') returning id")).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'X', %s, %s) returning id",
            (other, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), other, device, datetime.now(UTC) + timedelta(hours=1)))
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:9140",
                          headers={"origin": "http://localhost:9140"}, cookies={"uacc_session": token})
    return other, c


async def test_rate_change_and_clear(app, client, signed_in):
    t = await _turn(app, signed_in["user_id"])
    r = await _rate(client, t["id"], 1)
    assert r.status_code == 200, r.text
    assert r.json() == {"feedback": {"rating": 1, "note": None}}
    # a note is trimmed; the rating can change
    r = await _rate(client, t["id"], -1, "  Wrong agent named.  ")
    assert r.json() == {"feedback": {"rating": -1, "note": "Wrong agent named."}}
    row = await _feedback_row(app, t["id"])
    assert row["rating"] == -1 and row["note"] == "Wrong agent named." and row["user_id"] == signed_in["user_id"]
    assert row["updated_at"] >= row["created_at"]
    # the thread shows it on the turn
    thread = (await client.get(f"{API}/threads/{t['thread_id']}")).json()
    assert [x["feedback"] for x in thread["turns"]] == [{"rating": -1, "note": "Wrong agent named."}]
    # an empty note is no note; a long one is refused
    assert (await _rate(client, t["id"], -1, "   ")).json() == {"feedback": {"rating": -1, "note": None}}
    assert (await _rate(client, t["id"], 1, "x" * 501)).status_code == 422
    assert (await _rate(client, t["id"], 1, "x" * 500)).json()["feedback"]["note"] == "x" * 500
    assert (await _rate(client, t["id"], 1, " " + "x" * 500 + " ")).json()["feedback"]["note"] == "x" * 500
    assert (await _rate(client, t["id"], 2)).status_code == 422
    # 0 clears the rating and its note
    assert (await _rate(client, t["id"], 0, "ignored")).json() == {"feedback": None}
    assert await _feedback_row(app, t["id"]) is None
    thread = (await client.get(f"{API}/threads/{t['thread_id']}")).json()
    assert [x["feedback"] for x in thread["turns"]] == [None]
    assert (await _rate(client, t["id"], 0)).json() == {"feedback": None}  # clearing twice is fine


async def test_cannot_rate_someone_elses_turn(app, client, signed_in):
    other, theirs = await _other_client(app)
    async with theirs:
        t = await _turn(app, other)
        mine = await _turn(app, signed_in["user_id"])
        r = await _rate(client, t["id"], 1, "sneaky")
        assert r.status_code == 404 and r.json()["detail"] == "turn not found"
        assert await _feedback_row(app, t["id"]) is None
        # nor a turn that does not exist; the same answer
        r = await _rate(client, "00000000-0000-0000-0000-000000000000", 1)
        assert r.status_code == 404 and r.json()["detail"] == "turn not found"
        # and the other person cannot rate or clear mine
        assert (await _rate(client, mine["id"], 1)).status_code == 200
        assert (await _rate(theirs, mine["id"], 0)).status_code == 404
        assert (await _feedback_row(app, mine["id"]))["rating"] == 1


async def test_cannot_rate_an_unanswered_or_stopped_turn(app, client, signed_in):
    uid = signed_in["user_id"]
    running = await _turn(app, uid, answer=None)
    stopped = await _turn(app, uid, answer=None, error=orch_runs.STOPPED_TEXT, stopped=True)
    failed = await _turn(app, uid, answer=None, error="Anthropic is overloaded")
    interrupted = await _turn(app, uid, answer=None, error=orch_runs.INTERRUPTED_TEXT)
    empty = await _turn(app, uid, answer="")
    for t in (running, stopped, failed, interrupted, empty):
        r = await _rate(client, t["id"], -1, "no")
        assert r.status_code == 404 and r.json()["detail"] == ONLY_ANSWERS, (t, r.text)
        # clearing is refused the same way (there is never a row to clear)
        assert (await _rate(client, t["id"], 0)).status_code == 404
        assert await _feedback_row(app, t["id"]) is None


async def test_feedback_never_reaches_a_prompt(app, client, signed_in, engines):  # noqa: F811
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    engines["script"]["claude-opus-5-5"] = _answers("ORBIT is up.")
    r = await client.post(f"{API}/ask", headers=H, json={"question": "Is ORBIT up?"})
    assert r.status_code == 200, r.text
    first = r.json()["turn"]
    assert first["feedback"] is None  # the run result carries the same field as the thread GET
    assert (await _rate(client, first["id"], -1, "SECRET-NOTE")).status_code == 200
    r = await client.post(f"{API}/ask", headers=H, json={"question": "And WREN?", "thread_id": first["thread_id"]})
    assert r.status_code == 200, r.text
    call = engines["calls"][-1]
    seen = json.dumps({"prompt": call["prompt"], "history": call["history"]})
    assert "SECRET-NOTE" not in seen
    assert "rating" not in seen.lower() and "feedback" not in seen.lower()
    assert "ORBIT is up." in seen  # the rated turn is in the history, without its rating
    # and no code path that builds a prompt, history, memory or evidence reads the table: only the feedback routes
    # (orchestrator_routes) and the Apollo purge touch it
    root = pathlib.Path(__file__).resolve().parents[1] / "uacc"
    readers = sorted(str(p.relative_to(root)) for p in root.rglob("*.py") if "orchestrator_feedback" in p.read_text())
    assert readers == ["api/orchestrator_routes.py", "connectors/apollo.py"]
    src = (root / "api" / "orchestrator_routes.py").read_text()
    run_ask = src[src.index("async def _run_ask("):src.index("def question_room(")]
    assert "orchestrator_feedback" not in run_ask and "feedback" not in run_ask.replace('"feedback": None', "")


async def test_apollo_purge_clears_the_note(app, client, signed_in):
    created = datetime.now(UTC) - timedelta(hours=25)
    t = await _turn(app, signed_in["user_id"], answer="Ana Cruz, CTO at Acme", tainted=("apollo",), created=created)
    keep = await _turn(app, signed_in["user_id"], answer="ORBIT is up.", created=created)
    assert (await _rate(client, t["id"], -1, "Ana Cruz is the wrong person")).status_code == 200
    assert (await _rate(client, keep["id"], 1, "Spot on")).status_code == 200
    async with app.state.pool.connection() as conn, conn.transaction():
        assert await apollo.purge_turns(conn, datetime.now(UTC)) >= 1
    row = await _feedback_row(app, t["id"])
    assert row["rating"] == -1 and row["note"] is None
    assert (await _feedback_row(app, keep["id"]))["note"] == "Spot on"  # a turn not purged keeps its note
    # the list shows the rating without the note; a note written after the purge is not kept either (the purge runs
    # once per turn, so nothing would clear it later)
    assert (await _rate(client, t["id"], -1, "Ana Cruz again")).json() == {"feedback": {"rating": -1, "note": None}}
    listed = (await client.get(f"{API}/feedback")).json()["data"]
    mine = {x["turn_id"]: x for x in listed}
    assert mine[str(t["id"])]["note"] is None and mine[str(t["id"])]["rating"] == -1


async def test_listing_is_owner_only(app, client, signed_in):
    uid = signed_in["user_id"]
    other, theirs = await _other_client(app)
    async with theirs:
        long_q = "Why " + "q" * 300
        up = await _turn(app, uid, question=long_q)
        down = await _turn(app, uid, question="Who is on call?")
        not_rated = await _turn(app, uid)
        their = await _turn(app, other, question="Their question")
        assert (await _rate(client, up["id"], 1)).status_code == 200
        assert (await _rate(client, down["id"], -1, "Wrong name")).status_code == 200
        assert (await _rate(theirs, their["id"], -1, "theirs")).status_code == 200
        r = await client.get(f"{API}/feedback")
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert [x["turn_id"] for x in data] == [str(down["id"]), str(up["id"])]  # newest first, mine only
        assert data[0] == {"turn_id": str(down["id"]), "thread_id": str(down["thread_id"]), "rating": -1,
                           "note": "Wrong name", "question": "Who is on call?",
                           "created_at": data[0]["created_at"]}
        assert data[1]["question"] == long_q[:200] and data[1]["note"] is None
        assert str(not_rated["id"]) not in {x["turn_id"] for x in data}
        bad = (await client.get(f"{API}/feedback", params={"rating": -1})).json()["data"]
        assert [x["turn_id"] for x in bad] == [str(down["id"])]
        good = (await client.get(f"{API}/feedback", params={"rating": 1})).json()["data"]
        assert [x["turn_id"] for x in good] == [str(up["id"])]
        assert (await client.get(f"{API}/feedback", params={"rating": 0})).status_code == 422
        assert [x["turn_id"] for x in (await theirs.get(f"{API}/feedback")).json()["data"]] == [str(their["id"])]
