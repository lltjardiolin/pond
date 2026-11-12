"""A second person joins with an invite code and their own passkey; owners manage who can sign in."""
import hashlib
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from .softkey import SoftKey

H = {"x-uacc-request": "1"}
ORIGIN = "http://localhost:9140"


@pytest.fixture
async def fresh(app):
    """A second browser with no cookies (the invited person's phone)."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                 headers={"origin": ORIGIN}) as c:
        yield c


async def _invite(client, name="Owner"):
    r = await client.post("/api/v2/people/invites", headers=H, json={"display_name": name})
    assert r.status_code == 200, r.text
    return r.json()


async def _join(client, code, key, label="Owner's iPhone"):
    opts = await client.post("/api/v2/auth/register/options", headers=H, json={"invite_token": code})
    if opts.status_code != 200:
        return opts
    body = opts.json()
    return await client.post("/api/v2/auth/register/verify", headers=H, json={
        "challenge_id": body["challenge_id"], "credential": key.register(body["options"]), "label": label,
        "invite_token": code})


async def _sign_in(client, key):
    opts = (await client.post("/api/v2/auth/login/options", headers=H)).json()
    r = await client.post("/api/v2/auth/login/verify", headers=H,
                          json={"challenge_id": opts["challenge_id"], "credential": key.assert_(opts["options"])})
    if r.status_code == 200:  # httpx keeps no cookies for bare "localhost"; the browser does
        client.cookies.set("uacc_session", r.cookies["uacc_session"])
    return r


async def test_invited_person_gets_their_own_account(app, client, signed_in, fresh):
    inv = await _invite(client)
    assert inv["link"] == f"{ORIGIN}/?invite={inv['code']}"
    key = SoftKey("localhost", ORIGIN)
    opts = (await fresh.post("/api/v2/auth/register/options", headers=H, json={"invite_token": inv["code"]})).json()
    assert '"name": "Owner"' in opts["options"] or '"name":"Owner"' in opts["options"]  # the passkey is labelled Owner
    r = await _join(fresh, inv["code"], key)
    assert r.status_code == 200, r.text

    assert (await _sign_in(fresh, key)).status_code == 200
    me = (await fresh.get("/api/v2/auth/status")).json()
    assert me["authenticated"] and me["display_name"] == "Owner" and me["role"] == "owner"

    async with app.state.pool.connection() as conn:
        owner = await (await conn.execute(
            "select u.id, d.approve_after from users u join devices d on d.user_id = u.id where d.id = %s",
            (r.json()["device_id"],))).fetchone()
        note = await (await conn.execute(
            "select title from notifications where user_id = %s and kind = 'security' order by id desc limit 1",
            (signed_in["user_id"],))).fetchone()
        audit = await (await conn.execute("select 1 from audit_log where action = 'person.join' and actor_user_id = %s",
                                          (owner["id"],))).fetchone()
    assert owner["id"] != signed_in["user_id"]  # a separate person, not another passkey on the inviter's account
    assert owner["approve_after"] > datetime.now(UTC) + timedelta(hours=23)  # same 24 h approval wait as a new device
    assert note["title"] == "Owner joined" and audit

    # The inviter does not see Owner's devices; Owner sees only his own.
    mine = (await fresh.get("/api/v2/devices")).json()["data"]
    assert [d["label"] for d in mine] == ["Owner's iPhone"]


async def test_invite_code_is_single_use(client, signed_in, fresh):
    inv = await _invite(client)
    assert (await _join(fresh, inv["code"], SoftKey("localhost", ORIGIN))).status_code == 200
    again = await _join(fresh, inv["code"], SoftKey("localhost", ORIGIN), label="Someone else")
    assert again.status_code == 403


async def test_wrong_cancelled_and_expired_invites_are_refused(app, client, signed_in, fresh):
    assert (await _join(fresh, "guess", SoftKey("localhost", ORIGIN))).status_code == 403
    inv = await _invite(client, "Cancelled")
    assert (await client.delete(f"/api/v2/people/invites/{inv['id']}", headers=H)).status_code == 200
    assert (await _join(fresh, inv["code"], SoftKey("localhost", ORIGIN))).status_code == 403
    inv = await _invite(client, "Late")
    async with app.state.pool.connection() as conn:
        await conn.execute("update invites set expires_at = now() - interval '1 minute' where id = %s", (inv["id"],))
    assert (await _join(fresh, inv["code"], SoftKey("localhost", ORIGIN))).status_code == 403


async def test_invite_cannot_be_redeemed_while_signed_in(client, signed_in):
    inv = await _invite(client)
    r = await client.post("/api/v2/auth/register/options", headers=H, json={"invite_token": inv["code"]})
    assert r.status_code == 409


async def test_inviting_needs_recent_passkey(app, client, signed_in):
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where token_hash = %s",
                           (hashlib.sha256(signed_in["token"].encode()).digest(),))
    r = await client.post("/api/v2/people/invites", headers=H, json={"display_name": "Owner"})
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert (await client.post("/api/v2/people/invites", headers=H, json={"display_name": "   "})).status_code == 422


async def test_disable_ends_access_and_enable_restores_it(client, signed_in, fresh):
    inv = await _invite(client, "Owner D")
    key = SoftKey("localhost", ORIGIN)
    owner_device = (await _join(fresh, inv["code"], key)).json()["device_id"]
    assert (await _sign_in(fresh, key)).status_code == 200
    people = (await client.get("/api/v2/people")).json()
    owner = next(p for p in people["data"] if not p["me"] and p["display_name"] == "Owner D")
    assert owner["devices"] == 1 and owner["disabled_at"] is None and owner["last_sign_in"]
    assert "code" not in str(people["invites"]) and "token" not in str(people)

    assert (await client.post(f"/api/v2/people/{owner['id']}/disable", headers=H)).status_code == 200
    assert (await fresh.get("/api/v2/devices")).status_code == 401  # his open session died at once
    assert (await _sign_in(fresh, key)).status_code == 401           # and he cannot sign in again

    assert (await client.post(f"/api/v2/people/{owner['id']}/enable", headers=H)).status_code == 200
    assert (await _sign_in(fresh, key)).status_code == 200
    assert owner_device in [d["id"] for d in (await fresh.get("/api/v2/devices")).json()["data"]]


async def test_nobody_can_disable_themselves(client, signed_in):
    r = await client.post(f"/api/v2/people/{signed_in['user_id']}/disable", headers=H)
    assert r.status_code == 409


async def test_rename_myself(client, signed_in):
    assert (await client.post("/api/v2/people/me/name", headers=H, json={"display_name": " the owner "})).status_code == 200
    assert (await client.get("/api/v2/auth/status")).json()["display_name"] == "the owner"
    assert (await client.get("/api/v2/auth/status")).json()["user_id"]
