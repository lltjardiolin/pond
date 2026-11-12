"""Cards: one-tap approve and approve-all (no Face ID per card), the 24 h new-device hold, and read-only users."""
import asyncio
import hashlib
import json
import secrets as pysecrets
import uuid

import pytest
import respx

from uacc import agent_tools, dispatch_sig, vault, worker
from uacc.orchestrator import Evidence

H = {"x-uacc-request": "1"}


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
async def online(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
    yield
    async with app.state.pool.connection() as conn:  # leave no queued work or busy-looking agent for later tests
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
        await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                           "and authority in ('orchestrator', 'card')")
        await conn.execute("update tasks set execution_state = 'failed' where execution_state in ('queued', 'running')")


@pytest.fixture
async def thread(app, signed_in):
    async with app.state.pool.connection() as conn:
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Cards test') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'cards test', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
    return {"thread_id": thread, "turn_id": turn, **signed_in}


async def _card(app, t, *, batch_id=None, title="Send quote", text="Email the quote to the client"):
    nonce = pysecrets.token_urlsafe(24)
    async with app.state.pool.connection() as conn:
        row = await (await conn.execute(
            """insert into proposals (user_id, turn_id, integration_id, profile_key, title, instructions, nonce_hash,
                   nonce_ciphertext, status, expires_at, effect, reason, batch_id, thread_id)
               values (%s, %s, 'hermes-test', 'wren', %s, %s, %s, %s, 'proposed', now() + interval '24 hours',
                       'external', 'asks agent to act outside', %s, %s) returning id""",
            (t["user_id"], t["turn_id"], title, text, hashlib.sha256(nonce.encode()).digest(), vault.encrypt(nonce),
             batch_id, t["thread_id"]))).fetchone()
    return {"id": str(row["id"]), "nonce": nonce}


async def _rows(app, sql: str, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def test_tap_approves_and_dispatches_once(app, client, thread, online):
    c = await _card(app, thread)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    again = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert again.status_code == 409

    (t,) = await _rows(app, "select * from tasks where proposal_id = %s", c["id"])
    assert str(t["id"]) == task_id
    assert t["origin"] == "orchestrator" and t["thread_id"] == thread["thread_id"]
    (cmd,) = await _rows(app, "select * from message_commands where id = %s", t["message_command_id"])
    assert cmd["authority"] == "card" and cmd["effect"] == "external" and cmd["device_id"] == thread["device_id"]
    jobs = await _rows(app, "select * from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                       str(cmd["id"]))
    assert len(jobs) == 1
    p = jobs[0]["payload"]
    dispatch_sig.verify(p["sig"], command_id=cmd["id"], integration_id="hermes-test", profile_key="wren",
                        mode="new_session", session_id=None, session_key=None, text=p["text"],
                        authorised_by=thread["device_id"], authority="card", effect="external")
    (prop,) = await _rows(app, "select * from proposals where id = %s", c["id"])
    assert prop["status"] == "approved" and prop["decided_device_id"] == thread["device_id"]

    with respx.mock(assert_all_called=False) as router:
        runs = router.post("http://hermes.test/p/wren/v1/runs").respond(202, json={"run_id": "run_c", "status": "started"})
        router.get("http://hermes.test/p/wren/v1/runs/run_c").respond(
            json={"run_id": "run_c", "status": "completed", "session_id": "api-card", "output": "Sent."})
        while await worker.run_once(app.state.pool, app.state.registry, app.state.hermes):
            async with app.state.pool.connection() as conn:
                await conn.execute("update jobs set run_after = now() where status = 'pending'")
    assert runs.call_count == 1
    sent = json.loads(runs.calls.last.request.content)
    assert "session_id" not in sent and sent["input"].startswith("Email the quote to the client")
    assert runs.calls.last.request.headers["Idempotency-Key"] == f"uacc-task-{task_id}"
    (t,) = await _rows(app, "select execution_state, tracker_state from tasks where id = %s", task_id)
    assert t["execution_state"] == "completed_reported" and t["tracker_state"] == "replied"


async def test_approve_all_twice_dispatches_once(app, client, thread, online):
    batch = uuid.uuid4()
    a = await _card(app, thread, batch_id=batch, title="A")
    b = await _card(app, thread, batch_id=batch, title="B", text="Post the notice on the website")
    body = {"nonces": {a["id"]: a["nonce"], b["id"]: b["nonce"]}}
    r1, r2 = await asyncio.gather(
        client.post(f"/api/v2/proposals/batch/{batch}/approve", headers=H, json=body),
        client.post(f"/api/v2/proposals/batch/{batch}/approve", headers=H, json=body))
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    approved = r1.json()["approved"] + r2.json()["approved"]
    assert sorted(approved) == sorted([a["id"], b["id"]])
    skipped = r1.json()["skipped"] + r2.json()["skipped"]
    assert all(s["id"] in (a["id"], b["id"]) and s["reason"] for s in skipped)
    tasks = await _rows(app, "select id from tasks where proposal_id in (%s, %s)", a["id"], b["id"])
    assert len(tasks) == 2
    jobs = await _rows(app, """select j.id from jobs j join tasks t on j.payload->>'command_id' = t.message_command_id::text
                               where t.proposal_id in (%s, %s)""", a["id"], b["id"])
    assert len(jobs) == 2


async def test_batch_skips_wrong_nonce(app, client, thread, online):
    batch = uuid.uuid4()
    a = await _card(app, thread, batch_id=batch)
    b = await _card(app, thread, batch_id=batch)
    r = await client.post(f"/api/v2/proposals/batch/{batch}/approve", headers=H,
                          json={"nonces": {a["id"]: a["nonce"], b["id"]: "x" * 32}})
    assert r.status_code == 200, r.text
    assert r.json()["approved"] == [a["id"]]
    assert [s["id"] for s in r.json()["skipped"]] == [b["id"]]


async def test_new_device_cannot_approve(app, client, thread, online):
    c = await _card(app, thread)
    async with app.state.pool.connection() as conn:
        await conn.execute("update devices set approve_after = now() + interval '24 hours' where id = %s",
                           (thread["device_id"],))
    try:
        r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
        assert r.status_code == 403 and "added recently" in r.json()["detail"]
        r = await client.post(f"/api/v2/proposals/batch/{uuid.uuid4()}/approve", headers=H,
                              json={"nonces": {c["id"]: c["nonce"]}})
        assert r.status_code == 403
        assert not await _rows(app, "select 1 from tasks where proposal_id = %s", c["id"])
        (p,) = await _rows(app, "select status from proposals where id = %s", c["id"])
        assert p["status"] == "proposed"
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update devices set approve_after = null where id = %s", (thread["device_id"],))


async def test_read_only_cannot_approve(app, client, thread, online):
    c = await _card(app, thread)
    async with app.state.pool.connection() as conn:
        await conn.execute("update users set role = 'read_only' where id = %s", (thread["user_id"],))
    try:
        r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
        assert r.status_code == 403
        assert not await _rows(app, "select 1 from tasks where proposal_id = %s", c["id"])
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set role = 'owner' where id = %s", (thread["user_id"],))


async def test_daily_card_cap(app, client, thread, online):
    c = await _card(app, thread)
    async with app.state.pool.connection() as conn:
        # 30 cards already approved today by this person
        await conn.execute(
            """insert into proposals (user_id, turn_id, integration_id, profile_key, title, instructions, nonce_hash,
                   nonce_ciphertext, status, expires_at, decided_at)
               select %s, %s, 'hermes-test', 'wren', 'old', 'old', sha256(gen_random_uuid()::text::bytea), '\\x00', 'approved',
                      now() + interval '1 day', now() from generate_series(1, 30)""",
            (thread["user_id"], thread["turn_id"]))
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 429 and "30" in r.json()["detail"]


async def test_approved_card_counts_once_toward_agent_cap(app, client, thread, online, monkeypatch):
    async def agent_count():  # an oracle written out by hand (not agent_tools.sent_today): the cap's definition
        async with app.state.pool.connection() as conn:
            return (await (await conn.execute(
                """select (select count(*) from tasks where integration_id = 'hermes-test' and profile_key = 'wren'
                               and origin = 'orchestrator' and proposal_id is null
                               and (nudge_of is null or owner_ask) and created_at >= %(s)s)
                        + (select count(*) from tasks where integration_id = 'hermes-test' and profile_key = 'wren'
                               and items is not null and created_at >= %(s)s)
                        + (select count(*) from proposals where integration_id = 'hermes-test' and profile_key = 'wren'
                               and effect is not null and created_at >= %(s)s) as n""",
                {"s": agent_tools._local_midnight()})).fetchone())["n"]

    before = await agent_count()
    c = await _card(app, thread)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 200, r.text
    assert await agent_count() == before + 1
    # Cap at the boundary: the approved card used one slot, so one more message still fits.
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", before + 2)
    ctx = agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=thread["user_id"],
        device_id=thread["device_id"], thread_id=thread["thread_id"], turn_id=thread["turn_id"], evidence=Evidence(),
        tainted_by=[], steps=[], cards=[], instructions=[], batch_id=uuid.uuid4())
    out = await agent_tools.call_tool(ctx, "request_from_agent", {"agent": "wren", "kind": "status"})  # task 14
    assert out.get("sent") is True, out


# --- final fix wave (release 1) ----------------------------------------------------------------------

async def test_b5_single_approve_during_batch_does_not_deadlock(app, client, thread, online, monkeypatch):
    from uacc.api import proposal_routes
    batch = uuid.uuid4()
    a = await _card(app, thread, batch_id=batch, title="A")
    b = await _card(app, thread, batch_id=batch, title="B", text="Post the notice on the website")
    original, single = proposal_routes._approve_one, {}

    async def approve_one(conn, principal, proposal_id, nonce, opts=None):
        task_id = await original(conn, principal, proposal_id, nonce, opts)
        if str(proposal_id) == a["id"] and not single:  # card A is done: tap card B on its own right now
            single["task"] = asyncio.create_task(
                client.post(f"/api/v2/proposals/{b['id']}/approve", headers=H, json={"nonce": b["nonce"]}))
            await asyncio.wait({single["task"]}, timeout=1.5)  # it finishes only if A's locks were released
        return task_id

    monkeypatch.setattr(proposal_routes, "_approve_one", approve_one)
    r = await client.post(f"/api/v2/proposals/batch/{batch}/approve", headers=H,
                          json={"nonces": {a["id"]: a["nonce"], b["id"]: b["nonce"]}})
    one = await single["task"]
    assert r.status_code == 200 and one.status_code == 200, (r.text, one.text)
    assert r.json()["approved"] == [a["id"]] and [s["id"] for s in r.json()["skipped"]] == [b["id"]]
    statuses = await _rows(app, "select status from proposals where id in (%s, %s)", a["id"], b["id"])
    assert [p["status"] for p in statuses] == ["approved", "approved"]


async def test_b5_batch_commits_each_card(app, client, thread, online, monkeypatch):
    """A card approved earlier in the batch stays approved even if a later card's approval crashes."""
    from uacc.api import proposal_routes
    batch = uuid.uuid4()
    a = await _card(app, thread, batch_id=batch, title="A")
    b = await _card(app, thread, batch_id=batch, title="B")
    original = proposal_routes._approve_one

    async def approve_one(conn, principal, proposal_id, nonce, opts=None):
        if str(proposal_id) == b["id"]:
            raise RuntimeError("crash")
        return await original(conn, principal, proposal_id, nonce, opts)

    monkeypatch.setattr(proposal_routes, "_approve_one", approve_one)
    with pytest.raises(RuntimeError):
        await client.post(f"/api/v2/proposals/batch/{batch}/approve", headers=H,
                          json={"nonces": {a["id"]: a["nonce"], b["id"]: b["nonce"]}})
    (p,) = await _rows(app, "select status from proposals where id = %s", a["id"])
    assert p["status"] == "approved"


async def test_b6_legacy_card_without_effect_is_signed_external(app, client, thread, online):
    c = await _card(app, thread)
    async with app.state.pool.connection() as conn:
        await conn.execute("update proposals set effect = null where id = %s", (c["id"],))
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 200, r.text
    (cmd,) = await _rows(app, "select c.* from message_commands c join tasks t on t.message_command_id = c.id "
                              "where t.proposal_id = %s", c["id"])
    assert cmd["effect"] == "external"
    (job,) = await _rows(app, "select payload from jobs where payload->>'command_id' = %s", str(cmd["id"]))
    dispatch_sig.verify(job["payload"]["sig"], command_id=cmd["id"], integration_id="hermes-test", profile_key="wren",
                        mode="new_session", session_id=None, session_key=None, text=job["payload"]["text"],
                        authorised_by=thread["device_id"], authority="card", effect="external")


async def test_b7_status_only_agent_must_be_online_to_approve(app, client, thread, online):
    c = await _card(app, thread)
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set status_only = true, connectivity = 'offline', "
                           "contract_state = 'unknown' where id = 'hermes-test'")
    try:
        r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
        assert r.status_code == 409 and "not reachable" in r.json()["detail"]
        async with app.state.pool.connection() as conn:  # online is enough for a status-only agent
            await conn.execute("update integrations set connectivity = 'online' where id = 'hermes-test'")
        r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
        assert r.status_code == 200, r.text
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update integrations set status_only = false, connectivity = 'online', "
                               "contract_state = 'ok' where id = 'hermes-test'")


# --- final fix round 5 (E3): an approved lead email or follow-up carries the exact-draft approval line -----------

_DRAFT_CARD = ('Email the Metro lead this follow-up: "Hi Ana, thanks for meeting us on Friday. Our quote for the '
               'portal is attached; we can start on the 15th."')


async def _approved_text(app, client, thread, text):
    from uacc import policy
    c = await _card(app, thread, title="Follow-up", text=text)
    r = await client.post(f"/api/v2/proposals/{c['id']}/approve", headers=H, json={"nonce": c["nonce"]})
    assert r.status_code == 200, r.text
    (t,) = await _rows(app, "select * from tasks where proposal_id = %s", c["id"])
    (job,) = await _rows(app, "select * from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                         str(t["message_command_id"]))
    sent = job["payload"]["text"]
    dispatch_sig.verify(job["payload"]["sig"], command_id=t["message_command_id"], integration_id="hermes-test",
                        profile_key="wren", mode="new_session", session_id=None, session_key=None, text=sent,
                        authorised_by=thread["device_id"], authority="card", effect="external")
    assert sent.endswith(policy.CARD_FOOTER)
    return sent


async def test_r5_e3_approved_draft_card_carries_prefix(app, client, thread, online):
    from uacc import policy
    sent = await _approved_text(app, client, thread, _DRAFT_CARD)
    assert sent == ("Owner approved sending exactly the draft below, unchanged, to the recipient named in it. "
                    + _DRAFT_CARD + policy.CARD_FOOTER)


async def test_r5_e3_batch_approve_carries_prefix(app, client, thread, online):
    batch = uuid.uuid4()
    a = await _card(app, thread, batch_id=batch, title="Follow-up", text=_DRAFT_CARD)
    b = await _card(app, thread, batch_id=batch, title="Pay", text="Pay the venue deposit")
    r = await client.post(f"/api/v2/proposals/batch/{batch}/approve", headers=H,
                          json={"nonces": {a["id"]: a["nonce"], b["id"]: b["nonce"]}})
    assert sorted(r.json()["approved"]) == sorted([a["id"], b["id"]])
    texts = {}
    for card in (a, b):
        (t,) = await _rows(app, "select * from tasks where proposal_id = %s", card["id"])
        (job,) = await _rows(app, "select * from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                             str(t["message_command_id"]))
        texts[card["id"]] = job["payload"]["text"]
    assert texts[a["id"]].startswith("Owner approved sending exactly the draft below")
    assert texts[b["id"]].startswith("Pay the venue deposit")  # not a message: no draft line


async def test_r5_e3_card_without_draft_gets_no_prefix(app, client, thread, online):
    sent = await _approved_text(app, client, thread, "Email the quote to the client")  # a card from before round 5
    assert sent.startswith("Email the quote to the client")


@pytest.mark.parametrize("verb,prefixed", [
    ("Email Ana", True), ("Reply to the client", True), ("Text Mark", True), ("Follow up with Ana", True),
    ("Tell Mark", False), ("Forward this to the client", False), ("Ping the vendor", False), ("Remind Ana", False),
    ("Brief the client", False), ("Post this on LinkedIn", False), ("Email me and the client", True),
])
async def test_t14_draft_prefix_only_for_email_like_cards(app, client, thread, online, verb, prefixed):
    # Fix round 1: the "approved sending exactly the draft" prefix is for emails and replies, not brief/post/remind.
    from uacc import policy
    text = f'{verb}: "Hi, thanks for meeting us on Friday. Our quote for the portal is attached."'
    sent = await _approved_text(app, client, thread, text)
    assert sent == (policy.DRAFT_APPROVAL_PREFIX if prefixed else "") + text + policy.CARD_FOOTER
