import hashlib
import uuid

import pytest
import respx

from .softkey import SoftKey

H = {"x-uacc-request": "1"}
SESSIONS = {"data": [{"id": "sess_s", "source": "telegram", "title": "T", "message_count": 1, "started_at": 1.0,
                      "last_active": 2.0, "ended_at": None, "parent_session_id": None}], "has_more": False}


@pytest.fixture
async def unverified(app, signed_in):
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where token_hash = %s",
                           (hashlib.sha256(signed_in["token"].encode()).digest(),))
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
        await conn.execute("update profiles set connectivity = 'online' where integration_id = 'hermes-test' and profile_key = 'wren'")
    return signed_in


@pytest.fixture
async def key(app, unverified):
    k = SoftKey("localhost", "http://localhost:9140")
    async with app.state.pool.connection() as conn:
        await conn.execute("update devices set credential_id = %s, public_key = %s, sign_count = 0, approve_after = null "
                           "where id = %s", (k.credential_id, k.cose_public_key, unverified["device_id"]))
    return k


async def test_send_needs_recent_passkey_then_works(client, key):
    with respx.mock:
        respx.get("http://hermes.test/p/wren/api/sessions").respond(json=SESSIONS)
        sid = (await client.get("/api/v2/sessions?integration_id=hermes-test&profile_key=wren")).json()["data"][0]["id"]
    body = {"client_command_id": str(uuid.uuid4()), "text": "hello"}
    r = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H, json=body)
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True

    opts = (await client.post("/api/v2/auth/stepup/options", headers=H)).json()
    bad = await client.post("/api/v2/auth/stepup/verify", headers=H,
                            json={"challenge_id": opts["challenge_id"], "credential": key.assert_(opts["options"], user_verified=False)})
    assert bad.status_code == 401  # passkey without biometric/PIN does not count
    opts = (await client.post("/api/v2/auth/stepup/options", headers=H)).json()
    ok = await client.post("/api/v2/auth/stepup/verify", headers=H,
                           json={"challenge_id": opts["challenge_id"], "credential": key.assert_(opts["options"])})
    assert ok.status_code == 200
    assert (await client.get("/api/v2/auth/status")).json()["verified"] is True
    r = await client.post(f"/api/v2/sessions/{sid}/messages", headers=H, json=body)
    assert r.status_code == 202
    async with client._transport.app.state.pool.connection() as conn:  # type: ignore[attr-defined]
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")


async def test_adding_a_passkey_needs_recent_verification(client, unverified):
    r = await client.post("/api/v2/auth/register/options", headers=H, json={})
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
