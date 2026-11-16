"""Owner sign-in with WebAuthn passkeys (Face ID / Touch ID), device registry and revocable sessions.

- The first passkey can only be registered with a one-time bootstrap token from `uacc-admin bootstrap`.
- Another person joins with a one-time invite code an owner made for them; it creates their own account.
- Later devices are added from an already signed-in device.
- User verification (biometric or device PIN) is required on every ceremony.
- Session cookies are random; only their SHA-256 is stored, so a database leak yields no usable cookie.
"""
import hashlib
import secrets as pysecrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException, Request
from psycopg_pool import AsyncConnectionPool
from webauthn import (generate_authentication_options, generate_registration_options, options_to_json,
                      verify_authentication_response, verify_registration_response)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      ResidentKeyRequirement, UserVerificationRequirement)

from . import audit, push
from .connector_auth import revoke_connection
from .config import Settings

COOKIE = "uacc_session"
VERIFIED_WINDOW = timedelta(minutes=10)
NEW_DEVICE_COOLDOWN = timedelta(hours=24)


def _sha(value: str | bytes) -> bytes:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).digest()


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    device_id: UUID
    role: str
    verified: bool = False
    token_hash: bytes = b""


async def create_bootstrap_token(pool: AsyncConnectionPool, ttl_minutes: int = 30) -> str:
    token = pysecrets.token_urlsafe(32)
    async with pool.connection() as conn:
        await conn.execute("insert into bootstrap_tokens (token_hash, expires_at) values (%s, now() + %s)",
                           (_sha(token), timedelta(minutes=ttl_minutes)))
    return token


async def _new_challenge(conn, purpose: str, challenge: bytes, ttl: int, user_id=None) -> UUID:
    row = await (await conn.execute(
        "insert into webauthn_challenges (purpose, challenge, user_id, expires_at) values (%s, %s, %s, now() + %s) "
        "returning id", (purpose, challenge, user_id, timedelta(seconds=ttl)))).fetchone()
    return row["id"]


async def _take_challenge(conn, challenge_id: str, purpose: str) -> dict:
    """Single use: the row is marked used in the same statement that reads it."""
    row = await (await conn.execute(
        "update webauthn_challenges set used_at = now() where id = %s and purpose = %s and used_at is null "
        "and expires_at > now() returning challenge, user_id", (challenge_id, purpose))).fetchone()
    if not row:
        raise HTTPException(400, "challenge expired or already used")
    return row


async def _active_invite(conn, invite_token: str) -> dict | None:
    return await (await conn.execute(
        """select id, display_name, role, created_by from invites where token_hash = %s and used_at is null
           and revoked_at is null and expires_at > now()""", (_sha(invite_token),))).fetchone()


async def registration_options(pool: AsyncConnectionPool, settings: Settings, *, principal: Principal | None,
                               bootstrap_token: str | None, invite_token: str | None = None) -> dict:
    async with pool.connection() as conn, conn.transaction():
        has_users = (await (await conn.execute("select count(*) as n from users")).fetchone())["n"] > 0
        name = "Owner"
        if principal:
            if not principal.verified:
                raise HTTPException(401, {"step_up_required": True, "message": "confirm with an existing passkey first"})
            user_id = principal.user_id
            name = (await (await conn.execute("select display_name from users where id = %s",
                                              (user_id,))).fetchone())["display_name"]
        elif invite_token:
            invite = await _active_invite(conn, invite_token)
            if not invite:
                raise HTTPException(403, "this invite is not valid: it was used, cancelled or has expired")
            user_id, name = None, invite["display_name"]
        elif not has_users and bootstrap_token:
            ok = await (await conn.execute(
                "select 1 from bootstrap_tokens where token_hash = %s and used_at is null and expires_at > now()",
                (_sha(bootstrap_token),))).fetchone()
            if not ok:
                raise HTTPException(403, "invalid bootstrap token")
            user_id = None
        else:
            raise HTTPException(401, "sign in on an existing device to add a passkey")

        existing = []
        if user_id:
            rows = await (await conn.execute(
                "select credential_id from devices where user_id = %s and revoked_at is null", (user_id,))).fetchall()
            existing = [PublicKeyCredentialDescriptor(id=r["credential_id"]) for r in rows]
        handle = (user_id.bytes if user_id else pysecrets.token_bytes(16))
        options = generate_registration_options(
            rp_id=settings.rp_id, rp_name=settings.rp_name, user_name=name, user_display_name=name,
            user_id=handle, exclude_credentials=existing,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED),
        )
        challenge_id = await _new_challenge(conn, "register", options.challenge, settings.challenge_ttl_seconds,
                                            user_id)
    return {"challenge_id": str(challenge_id), "options": options_to_json(options)}


async def registration_verify(pool: AsyncConnectionPool, settings: Settings, *, principal: Principal | None,
                              challenge_id: str, credential: dict, label: str, bootstrap_token: str | None,
                              invite_token: str | None = None) -> UUID:
    # Failures commit (challenge consumed, audit row kept) and are raised after the transaction.
    async with pool.connection() as conn:
        async with conn.transaction():
            ch = await _take_challenge(conn, challenge_id, "register")
            try:
                verified = verify_registration_response(
                    credential=credential, expected_challenge=ch["challenge"], expected_rp_id=settings.rp_id,
                    expected_origin=settings.origin, require_user_verification=True)
            except Exception:
                await audit.record(conn, action="passkey.register", outcome="rejected", detail={"label": label[:80]})
                verified = None
        if verified is None:
            raise HTTPException(400, "passkey verification failed")
        return await _store_device(conn, ch, verified, principal=principal, label=label,
                                   bootstrap_token=bootstrap_token, invite_token=invite_token)


async def _store_device(conn, ch: dict, verified, *, principal: Principal | None, label: str,
                        bootstrap_token: str | None, invite_token: str | None = None) -> UUID:
    invite = None
    async with conn.transaction():
        if principal:
            if ch["user_id"] != principal.user_id:
                raise HTTPException(403, "challenge belongs to another user")
            user_id = principal.user_id
        elif invite_token:
            # Single use: the invite is consumed in the same statement that checks it.
            invite = await (await conn.execute(
                """update invites set used_at = now() where token_hash = %s and used_at is null and revoked_at is null
                   and expires_at > now() returning id, display_name, role, created_by, venture_ids, outside_hosted""",
                (_sha(invite_token),))).fetchone()
            if not invite:
                raise HTTPException(403, "this invite is not valid: it was used, cancelled or has expired")
            user_id = (await (await conn.execute(
                "insert into users (display_name, role, outside_hosted) values (%s, %s, %s) returning id",
                (invite["display_name"], invite["role"],
                 invite["outside_hosted"] and invite["role"] == "member"))).fetchone())["id"]
            # Release 3.4: the ventures the invite named, those still active now
            await conn.execute(
                """insert into user_ventures (user_id, venture_id)
                   select %s, v.id from ventures v where v.id = any(%s::uuid[]) and v.archived_at is null""",
                (user_id, list(invite["venture_ids"] or [])))
            await conn.execute("update invites set used_by = %s where id = %s", (user_id, invite["id"]))
        else:
            used = await (await conn.execute(
                "update bootstrap_tokens set used_at = now() where token_hash = %s and used_at is null "
                "and expires_at > now() returning 1", (_sha(bootstrap_token or ""),))).fetchone()
            if not used or (await (await conn.execute("select count(*) as n from users")).fetchone())["n"] > 0:
                raise HTTPException(403, "bootstrap no longer valid")
            user_id = (await (await conn.execute(
                "insert into users (display_name, role) values ('Owner', 'owner') returning id")).fetchone())["id"]

        device_id = (await (await conn.execute(
            """insert into devices (user_id, label, credential_id, public_key, sign_count, approve_after)
               values (%s, %s, %s, %s, %s, %s) returning id""",
            (user_id, label[:80] or "Device", verified.credential_id, verified.credential_public_key,
             verified.sign_count,
             datetime.now(UTC) + NEW_DEVICE_COOLDOWN if principal or invite else None))).fetchone())["id"]
        if principal:
            added = await (await conn.execute(
                """insert into notifications (user_id, kind, title, body, link, dedupe_key)
                   values (%s, 'security', 'New passkey added', %s, '{}', %s)
                   on conflict (dedupe_key) do nothing returning id""",
                (user_id, f"“{label[:80]}” was added. If this wasn't you, revoke it in Settings now. "
                          "It can sign in, but cannot approve tasks for 24 hours.",
                 f"device:{device_id}:added"))).fetchone()
            if added:
                await push.enqueue(conn, user_id, "security")
        if invite:
            added = await (await conn.execute(
                """insert into notifications (user_id, kind, title, body, link, dedupe_key)
                   values (%s, 'security', %s, %s, '{}', %s)
                   on conflict (dedupe_key) do nothing returning id""",
                (invite["created_by"], f"{invite['display_name']} joined",
                 f"{invite['display_name']} created an account with the passkey “{label[:80]}”. "
                 "If you didn't expect this, disable them in Settings → People now.",
                 f"invite:{invite['id']}:used"))).fetchone()
            if added:
                await push.enqueue(conn, invite["created_by"], "security")
            await audit.record(conn, action="person.join", outcome="ok", actor_user_id=user_id, device_id=device_id,
                               target=str(invite["id"]), detail={"display_name": invite["display_name"]})
        await audit.record(conn, action="passkey.register", outcome="ok", actor_user_id=user_id,
                           device_id=device_id, detail={"label": label[:80]})
    return device_id


async def login_options(pool: AsyncConnectionPool, settings: Settings) -> dict:
    # Discoverable credentials: the authenticator offers the owner's passkey; no username is sent.
    options = generate_authentication_options(rp_id=settings.rp_id,
                                              user_verification=UserVerificationRequirement.REQUIRED)
    async with pool.connection() as conn:
        challenge_id = await _new_challenge(conn, "login", options.challenge, settings.challenge_ttl_seconds)
    return {"challenge_id": str(challenge_id), "options": options_to_json(options)}


async def login_verify(pool: AsyncConnectionPool, settings: Settings, *, challenge_id: str, credential: dict,
                       user_agent: str | None) -> tuple[str, datetime]:
    try:
        credential_id = base64url_to_bytes(credential["rawId"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "malformed credential") from None
    failure = None
    async with pool.connection() as conn, conn.transaction():
        ch = await _take_challenge(conn, challenge_id, "login")
        dev = await (await conn.execute(
            """select d.id, d.user_id, d.public_key, d.sign_count from devices d join users u on u.id = d.user_id
               where d.credential_id = %s and d.revoked_at is null and u.disabled_at is null""",
            (credential_id,))).fetchone()
        verified = None
        if not dev:
            await audit.record(conn, action="login", outcome="unknown_or_revoked_device")
            failure = "passkey not recognised"
        else:
            try:
                verified = verify_authentication_response(
                    credential=credential, expected_challenge=ch["challenge"], expected_rp_id=settings.rp_id,
                    expected_origin=settings.origin, credential_public_key=dev["public_key"],
                    credential_current_sign_count=dev["sign_count"], require_user_verification=True)
            except Exception:
                await audit.record(conn, action="login", outcome="rejected", actor_user_id=dev["user_id"],
                                   device_id=dev["id"])
                failure = "passkey verification failed"
        if failure is None:
            token, expires = await _open_session(conn, settings, dev, verified, user_agent)
    if failure:
        raise HTTPException(401, failure)
    return token, expires


async def _open_session(conn, settings: Settings, dev: dict, verified, user_agent: str | None) -> tuple[str, datetime]:
    token = pysecrets.token_urlsafe(32)
    expires = datetime.now(UTC) + timedelta(hours=settings.session_ttl_hours)
    await conn.execute("update devices set sign_count = %s, last_used_at = now() where id = %s",
                       (verified.new_sign_count, dev["id"]))
    await conn.execute(
        """insert into web_sessions (token_hash, user_id, device_id, expires_at, user_agent, verified_until)
           values (%s, %s, %s, %s, %s, now() + %s)""",
        (_sha(token), dev["user_id"], dev["id"], expires, (user_agent or "")[:200], VERIFIED_WINDOW))
    await audit.record(conn, action="login", outcome="ok", actor_user_id=dev["user_id"], device_id=dev["id"])
    return token, expires


async def principal_from_request(pool: AsyncConnectionPool, request: Request) -> Principal | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    async with pool.connection() as conn:
        row = await (await conn.execute(
            """select s.user_id, s.device_id, u.role, s.token_hash,
                      coalesce(s.verified_until > now(), false) as verified from web_sessions s
               join devices d on d.id = s.device_id join users u on u.id = s.user_id
               where s.token_hash = %s and s.revoked_at is null and s.expires_at > now()
                 and d.revoked_at is null and u.disabled_at is null""", (_sha(token),))).fetchone()
    return Principal(row["user_id"], row["device_id"], row["role"], row["verified"], bytes(row["token_hash"])) if row else None


async def logout(pool: AsyncConnectionPool, token: str | None) -> None:
    if token:
        async with pool.connection() as conn:
            await conn.execute("update web_sessions set revoked_at = now() where token_hash = %s", (_sha(token),))


async def revoke_device(pool: AsyncConnectionPool, principal: Principal, device_id: UUID) -> None:
    """Revocation is immediate: the device's sessions die in the same transaction (AT-20)."""
    async with pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "update devices set revoked_at = now() where id = %s and user_id = %s and revoked_at is null returning id",
            (device_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "device not found")
        await conn.execute("update web_sessions set revoked_at = now() where device_id = %s and revoked_at is null",
                           (device_id,))
        # Its phone push subscriptions go too (Release 3): a removed phone gets no more pushes.
        pushes = await conn.execute("delete from push_subscriptions where device_id = %s", (device_id,))
        # Connector grants approved from this device go with it, tokens included (each revocation audited as the
        # person removing the device).
        grants = await (await conn.execute(
            "select id from connections where device_id = %s and revoked_at is null for update", (device_id,))).fetchall()
        for g in grants:
            await revoke_connection(conn, g["id"], "device", actor_user_id=principal.user_id,
                                    device_id=principal.device_id)
        await audit.record(conn, action="device.revoke", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(device_id),
                           detail={"connections_revoked": len(grants),
                                   "push_subscriptions_removed": pushes.rowcount})


async def stepup_options(pool: AsyncConnectionPool, settings: Settings, principal: Principal) -> dict:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "select credential_id from devices where user_id = %s and revoked_at is null", (principal.user_id,))).fetchall()
        options = generate_authentication_options(
            rp_id=settings.rp_id, user_verification=UserVerificationRequirement.REQUIRED,
            allow_credentials=[PublicKeyCredentialDescriptor(id=r["credential_id"]) for r in rows])
        challenge_id = await _new_challenge(conn, "stepup", options.challenge, settings.challenge_ttl_seconds,
                                            principal.user_id)
    return {"challenge_id": str(challenge_id), "options": options_to_json(options)}


async def stepup_verify(pool: AsyncConnectionPool, settings: Settings, principal: Principal, challenge_id: str,
                        credential: dict) -> None:
    """A fresh user-verified assertion from any of the owner's passkeys opens the 10-minute verified window
    on THIS session. Failures commit (challenge burnt, audited) before raising."""
    failure = None
    async with pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            """update webauthn_challenges set used_at = now() where id = %s and purpose = 'stepup' and user_id = %s
               and used_at is null and expires_at > now() returning challenge""",
            (challenge_id, principal.user_id))).fetchone()
        try:
            if not row:
                raise HTTPException(400, "challenge expired or already used")
            credential_id = base64url_to_bytes(credential["rawId"])
            dev = await (await conn.execute(
                """select id, public_key, sign_count from devices
                   where credential_id = %s and user_id = %s and revoked_at is null""",
                (credential_id, principal.user_id))).fetchone()
            if not dev:
                raise HTTPException(401, "passkey not recognised for this owner")
            verified = verify_authentication_response(
                credential=credential, expected_challenge=row["challenge"], expected_rp_id=settings.rp_id,
                expected_origin=settings.origin, credential_public_key=dev["public_key"],
                credential_current_sign_count=dev["sign_count"], require_user_verification=True)
        except HTTPException as exc:
            failure = exc
        except Exception:
            failure = HTTPException(401, "passkey check failed")
        if failure:
            await audit.record(conn, action="stepup", outcome="rejected", actor_user_id=principal.user_id,
                               device_id=principal.device_id, detail={"reason": str(failure.detail)})
        else:
            await conn.execute("update devices set sign_count = %s, last_used_at = now() where id = %s",
                               (verified.new_sign_count, dev["id"]))
            await conn.execute("update web_sessions set verified_until = now() + %s where token_hash = %s",
                               (VERIFIED_WINDOW, principal.token_hash))
            await audit.record(conn, action="stepup", outcome="ok", actor_user_id=principal.user_id,
                               device_id=dev["id"])
    if failure:
        raise failure
