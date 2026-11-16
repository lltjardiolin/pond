"""A second person joins with an invite code and their own passkey; owners manage who can sign in."""
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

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
    assert me["authenticated"] and me["display_name"] == "Owner" and me["role"] == "member"  # the default role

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

    # The inviter does not see Owner's devices; Owner sees only their own.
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
    assert (await fresh.get("/api/v2/devices")).status_code == 401  # their open session died at once
    assert (await _sign_in(fresh, key)).status_code == 401           # and they cannot sign in again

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


async def _role_of(app, user_id) -> str:
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute("select role from users where id = %s", (user_id,))).fetchone())["role"]


async def test_invite_role(app, client, signed_in, fresh):
    """Release 3.4: an invite carries the role the new person gets; without one it is `member`."""
    async def join(role):
        body = {"display_name": f"Join {role}"} | ({"role": role} if role else {})
        r = await client.post("/api/v2/people/invites", headers=H, json=body)
        assert r.status_code == 200, r.text
        async with app.state.pool.connection() as conn:
            stored = (await (await conn.execute("select role from invites where id = %s",
                                                (r.json()["id"],))).fetchone())["role"]
        joined = await _join(fresh, r.json()["code"], SoftKey("localhost", ORIGIN))
        assert joined.status_code == 200, joined.text
        async with app.state.pool.connection() as conn:
            user = (await (await conn.execute("select u.id, u.role from users u join devices d on d.user_id = u.id "
                                              "where d.id = %s", (joined.json()["device_id"],))).fetchone())
        return stored, user["role"]

    assert await join(None) == ("member", "member")
    assert await join("member") == ("member", "member")
    assert await join("owner") == ("owner", "owner")
    bad = await client.post("/api/v2/people/invites", headers=H, json={"display_name": "X", "role": "read_only"})
    assert bad.status_code == 422
    listed = (await client.get("/api/v2/people")).json()
    assert all(i.get("role") in ("owner", "member") for i in listed["invites"])


async def test_role_change_rules(app, client, signed_in):
    """PATCH /people/{id} {role}: an owner, in the verified window, changes another person's role (audited with the
    old and new role); never their own, and never the last enabled owner's."""
    async with app.state.pool.connection() as conn:
        other = (await (await conn.execute(
            "insert into users (display_name, role) values ('Other Owner', 'owner') returning id")).fetchone())["id"]
    me = signed_in["user_id"]

    r = await client.patch(f"/api/v2/people/{me}", headers=H, json={"role": "member"})
    assert r.status_code == 409 and r.json()["detail"] == "you cannot change your own role"
    assert await _role_of(app, me) == "owner"

    assert (await client.patch(f"/api/v2/people/{other}", headers=H, json={"role": "admin"})).status_code == 422
    assert (await client.patch(f"/api/v2/people/{uuid4()}", headers=H, json={"role": "member"})).status_code == 404

    r = await client.patch(f"/api/v2/people/{other}", headers=H, json={"role": "member"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "role": "member"}
    assert await _role_of(app, other) == "member"
    async with app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "select actor_user_id, target, outcome, detail from audit_log where action = 'person.role' "
            "and target = %s order by id desc limit 1", (str(other),))).fetchone()
    assert row["actor_user_id"] == me and row["outcome"] == "ok"
    assert row["detail"] == {"old_role": "owner", "new_role": "member"}
    # the same role again changes nothing and is not audited again
    assert (await client.patch(f"/api/v2/people/{other}", headers=H, json={"role": "member"})).status_code == 200
    async with app.state.pool.connection() as conn:
        n = (await (await conn.execute("select count(*) as n from audit_log where action = 'person.role' "
                                       "and target = %s", (str(other),))).fetchone())["n"]
    assert n == 1
    assert (await client.patch(f"/api/v2/people/{other}", headers=H, json={"role": "owner"})).status_code == 200
    assert await _role_of(app, other) == "owner"

    # outside the verified window: step up first
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where token_hash = %s",
                           (hashlib.sha256(signed_in["token"].encode()).digest(),))
    r = await client.patch(f"/api/v2/people/{other}", headers=H, json={"role": "member"})
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert await _role_of(app, other) == "owner"


async def test_last_enabled_owner_keeps_owner(app, signed_in):
    """The guard behind the route: with every other owner disabled (as when the caller is disabled while the request
    is in flight), the only enabled owner cannot be made a member."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from uacc.api import people_routes
    from uacc.auth import Principal

    async with app.state.pool.connection() as conn:
        target = (await (await conn.execute(
            "insert into users (display_name, role) values ('Last Owner', 'owner') returning id")).fetchone())["id"]
        others = [r["id"] for r in await (await conn.execute(
            "update users set disabled_at = now() where role = 'owner' and disabled_at is null and id <> %s "
            "returning id", (target,))).fetchall()]
    try:
        caller = Principal(signed_in["user_id"], signed_in["device_id"], "owner", True)
        with pytest.raises(HTTPException) as exc:
            await people_routes.change_person(target, people_routes.PersonIn(role="member"),
                                              SimpleNamespace(app=app), caller)
        assert exc.value.status_code == 409 and "last" in exc.value.detail
        assert await _role_of(app, target) == "owner"
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set disabled_at = null where id = any(%s)", (others,))


async def test_demoted_owner_does_not_read_owner_notices(app, client, signed_in):
    """Final review M-4: made a member, a former owner's agent-reply, card and failure notices are marked read and no
    longer listed or counted; their member kinds (board_change, security) still are. An owner still sees all."""
    from .test_scope import _as, _person
    other = await _person(app, "owner", "Old Owner")
    uid = other["user_id"]
    async with app.state.pool.connection() as conn:
        for kind, title in [("completion_reported", "Wren replied: the Stark pricing plan"),
                            ("failure", "Send failed: offer to Metro"), ("board_change", "Wren has an update"),
                            ("security", "New passkey added")]:
            await conn.execute("insert into notifications (user_id, kind, title, body, link, dedupe_key) values "
                               "(%s, %s, %s, '', '{}', %s)", (uid, kind, title, f"t-{uuid4()}"))
    _as(client, other)
    r = (await client.get("/api/v2/notifications")).json()
    assert r["unread"] == 4 and len(r["data"]) == 4  # as an owner: everything
    _as(client, signed_in)
    assert (await client.patch(f"/api/v2/people/{uid}", headers=H, json={"role": "member"})).status_code == 200
    async with app.state.pool.connection() as conn:
        n = (await (await conn.execute("select count(*) as n from notifications where user_id = %s "
                                       "and read_at is null", (uid,))).fetchone())["n"]
        await conn.execute("insert into notifications (user_id, kind, title, body, link, dedupe_key) values "
                           "(%s, 'board_change', 'Wren has an update', '', '{}', %s)", (uid, f"t-{uuid4()}"))
    assert n == 0
    _as(client, other)
    r = (await client.get("/api/v2/notifications")).json()
    assert sorted(x["kind"] for x in r["data"]) == ["board_change", "board_change", "security"]
    assert "Stark" not in str(r) and "Metro" not in str(r)
    assert r["unread"] == 1  # only the new member notice
    _as(client, signed_in)
