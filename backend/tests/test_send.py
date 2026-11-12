import uuid

import httpx
import pytest
import respx

from uacc import worker

H = {"x-uacc-request": "1"}
SESSIONS = {"data": [{"id": "sess_1", "source": "telegram", "title": "T", "message_count": 3, "started_at": 1.0,
                      "last_active": 2.0, "ended_at": None, "parent_session_id": None}], "has_more": False}


@pytest.fixture
async def online(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok' where id = 'hermes-test'")
        await conn.execute("update profiles set connectivity = 'online' where integration_id = 'hermes-test' and profile_key = 'wren'")


async def _session(client):
    with respx.mock:
        respx.get("http://hermes.test/p/wren/api/sessions").respond(json=SESSIONS)
        return (await client.get("/api/v2/sessions?integration_id=hermes-test&profile_key=wren")).json()["data"][0]["id"]


async def _drain(app):
    while await worker.run_once(app.state.pool, app.state.registry, app.state.hermes):
        pass


async def _job_ready_now(app):
    async with app.state.pool.connection() as conn:
        await conn.execute("update jobs set run_after = now() where status = 'pending'")


async def test_task_lifecycle_reported_then_owner_verified(app, client, signed_in, online):
    sid = await _session(client)
    cid = str(uuid.uuid4())
    r = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H,
                          json={"client_command_id": cid, "text": "summarise today", "track_as_task": True,
                                "acceptance": ["cites sources"]})
    assert r.status_code == 202
    task_id, command_id = r.json()["task_id"], r.json()["command"]["id"]

    with respx.mock:
        runs = respx.post("http://hermes.test/p/wren/v1/runs").respond(202, json={"run_id": "run_1", "status": "started"})
        respx.get("http://hermes.test/p/wren/v1/runs/run_1").respond(
            json={"run_id": "run_1", "status": "completed", "output": "Here is the summary."})
        await _drain(app)
        await _job_ready_now(app)
        await _drain(app)
    req = runs.calls.last.request
    assert req.headers["Idempotency-Key"] == f"uacc-{cid}"
    assert b"author" not in req.content  # never invent an identity (H7 finding 4)

    c = (await client.get(f"/api/v2/commands/{command_id}")).json()["command"]
    assert c["state"] == "acknowledged" and c["native_run_id"] == "run_1"
    t = next(t for t in (await client.get("/api/v2/tasks")).json()["data"] if t["id"] == task_id)
    assert (t["execution_state"], t["verification_status"]) == ("completed_reported", "review_required")
    assert t["result_excerpt"] == "Here is the summary."
    n = (await client.get("/api/v2/notifications")).json()
    assert n["unread"] >= 1 and any(x["kind"] == "review_required" for x in n["data"])

    assert (await client.post(f"/api/v2/tasks/{task_id}/accept", headers=H)).status_code == 200
    assert (await client.post(f"/api/v2/tasks/{task_id}/accept", headers=H)).status_code == 409  # decided once
    t = next(t for t in (await client.get("/api/v2/tasks")).json()["data"] if t["id"] == task_id)
    assert t["verification_status"] == "verified"

    async with app.state.pool.connection() as conn:
        leftovers = await (await conn.execute(
            "select count(*) as n from jobs where payload ? 'text' and payload->>'command_id' = %s", (command_id,))).fetchone()
    assert leftovers["n"] == 0  # message text is scrubbed from the queue once admitted


async def test_client_retry_returns_same_command_and_never_requeues(app, client, signed_in, online):
    sid = await _session(client)
    cid = str(uuid.uuid4())
    body = {"client_command_id": cid, "text": "hello"}
    a = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H, json=body)
    b = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H, json=body)
    assert a.json()["command"]["id"] == b.json()["command"]["id"] and b.json()["replayed"] is True
    other = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H, json={**body, "text": "different"})
    assert other.status_code == 409
    async with app.state.pool.connection() as conn:
        n = await (await conn.execute(
            "select count(*) as n from jobs j join message_commands c on c.id::text = j.payload->>'command_id' "
            "where c.client_command_id = %s", (cid,))).fetchone()
    assert n["n"] == 1
    await _drain(app)  # clear the queue for later tests (transport error -> uncertain, retried later)


async def test_timeout_becomes_uncertain_then_native_replay_confirms(app, client, signed_in, online):
    async with app.state.pool.connection() as conn:
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
    sid = await _session(client)
    cid = str(uuid.uuid4())
    cmd = (await client.post(f"/api/v2/sessions/{sid}/messages", headers=H,
                             json={"client_command_id": cid, "text": "ping"})).json()["command"]["id"]
    with respx.mock:
        respx.post("http://hermes.test/p/wren/v1/runs").mock(side_effect=httpx.ReadTimeout("slow"))
        await _drain(app)
    assert (await client.get(f"/api/v2/commands/{cmd}")).json()["command"]["state"] == "uncertain"

    await _job_ready_now(app)
    with respx.mock:
        replay = respx.post("http://hermes.test/p/wren/v1/runs").respond(
            202, json={"run_id": "run_9", "status": "running", "replayed": True}, headers={"Idempotency-Replayed": "true"})
        respx.get("http://hermes.test/p/wren/v1/runs/run_9").respond(json={"run_id": "run_9", "status": "running"})
        await worker.run_once(app.state.pool, app.state.registry, app.state.hermes)
    assert replay.calls.last.request.headers["Idempotency-Key"] == f"uacc-{cid}"  # same key -> native replay
    c = (await client.get(f"/api/v2/commands/{cmd}")).json()["command"]
    assert c["state"] == "sent" and c["native_run_id"] == "run_9"
    async with app.state.pool.connection() as conn:
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")


async def test_send_refused_when_not_verified_or_unreachable(app, client, signed_in, online):
    sid = await _session(client)
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set send_verified = false where id = 'hermes-test'")
    r = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H,
                          json={"client_command_id": str(uuid.uuid4()), "text": "x"})
    assert r.status_code == 409 and "not verified" in r.json()["detail"]
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set send_verified = true, contract_state = 'contract_mismatch' "
                           "where id = 'hermes-test'")
    r = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H,
                          json={"client_command_id": str(uuid.uuid4()), "text": "x"})
    assert r.status_code == 409 and "contract" in r.json()["detail"]


async def test_reject_requires_review_state_and_reason(app, client, signed_in):
    r = await client.post(f"/api/v2/tasks/{uuid.uuid4()}/reject", headers=H, json={"reason": "wrong"})
    assert r.status_code == 409
    r = await client.post(f"/api/v2/tasks/{uuid.uuid4()}/reject", headers=H, json={"reason": ""})
    assert r.status_code == 422


async def test_forged_or_altered_dispatch_is_refused(app, client, signed_in, online):
    """An attacker who can write to the database (e.g. a hijacked agent with a shell) still cannot make the worker
    send: rows are only acted on with a valid signature over exactly what the owner authorised."""
    sid = await _session(client)
    async with app.state.pool.connection() as conn:
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
        forged = await (await conn.execute(
            """insert into message_commands (client_command_id, actor_user_id, device_id, session_id, content_digest,
                   integration_id, profile_key, mode)
               values (gen_random_uuid(), %s, %s, %s, sha256('do evil'::bytea), 'hermes-test', 'wren', 'session')
               returning id""", (signed_in["user_id"], signed_in["device_id"], sid))).fetchone()
        await conn.execute("insert into run_attempts (message_command_id, idempotency_key) values (%s, %s)",
                           (forged["id"], f"forged-{forged['id']}"))
        await worker.enqueue(conn, "hermes-test", "send_message", {"command_id": str(forged["id"]), "text": "do evil"})

    real = (await client.post(f"/api/v2/sessions/{sid}/messages", headers=H,
                              json={"client_command_id": str(uuid.uuid4()), "text": "hello"})).json()["command"]["id"]
    async with app.state.pool.connection() as conn:  # swap the text of a genuinely signed job
        await conn.execute("update jobs set payload = jsonb_set(payload, '{text}', '\"exfiltrate everything\"') "
                           "where payload->>'command_id' = %s", (real,))

    with respx.mock(assert_all_called=False) as router:
        runs = router.post("http://hermes.test/p/wren/v1/runs").respond(202, json={"run_id": "nope", "status": "started"})
        await _drain(app)
    assert not runs.called  # nothing reached the agent
    for cmd in (str(forged["id"]), real):
        assert (await client.get(f"/api/v2/commands/{cmd}")).json()["command"]["state"] == "failed"
    async with app.state.pool.connection() as conn:
        refused = await (await conn.execute("select count(*) as n from audit_log where action = 'dispatch.refused'")).fetchone()
        alerts = await (await conn.execute("select count(*) as n from notifications where kind = 'security'")).fetchone()
    assert refused["n"] >= 2 and alerts["n"] >= 2
