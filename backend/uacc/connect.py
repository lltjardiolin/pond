"""Outside connectors: the per-person key file, the daily call count and the Connect card (Release 3.4 Task 7).

The key the owner enters on a Connect card is written by the app into `<secrets_dir>/connectors/<id>-<user_id>.vault`:
the directory 0700, the file 0600, its content `vault.encrypt(key)` (Fernet under the app's master key, as
`uacc-admin store-secret` writes), via a temp file and a rename. It is read back only through
`secrets.resolve("vault:<path>")`, at the moment of a call. The database keeps who connected what and when, and the
key's last 4 characters (what Settings shows); never the key. Nothing here logs, audits or returns a key.

A key is stored only after the service accepted it in one free check (`validate`, not counted toward the daily cap):
a key the service refuses, or a check that cannot be completed, stores nothing.
"""
import json
import logging
import os
import re
import secrets as pysecrets
from pathlib import Path
from typing import Awaitable, Callable
from uuid import UUID

import httpx

from . import audit, outbound, secrets, timeutil, vault

log = logging.getLogger("uacc.connect")

KEY = re.compile(r"[\x21-\x7e]{10,200}")  # printable ASCII, no spaces
ID = re.compile(r"[a-z0-9-]{2,30}")
CARD_HOURS = 24


class NotConnected(Exception):
    """No active key for this person and connector, or its file cannot be read. Never carries the key."""


class CapReached(Exception):
    """The person's daily calls to this connector are used up."""


class KeyRefused(Exception):
    """The service refused the key (401 or 403)."""


class CheckFailed(Exception):
    """The key check could not be completed (network, address rule, another status): nothing was stored."""


def _id(connector_id: str) -> str:
    if not isinstance(connector_id, str) or not ID.fullmatch(connector_id):
        raise ValueError("unknown connector")
    return connector_id


def key_problem(key) -> str | None:
    """Why `key` cannot be a key (never quoting it), or None."""
    if not isinstance(key, str) or not KEY.fullmatch(key):
        return "the key must be 10 to 200 printable characters with no spaces"
    return None


def key_path(settings, connector_id: str, user_id) -> Path:
    return Path(settings.secrets_dir) / "connectors" / f"{_id(connector_id)}-{UUID(str(user_id))}.vault"


def _write_private(path: Path, data: bytes) -> None:
    """Write `data` to `path` as a 0600 file in a 0700 directory, through a temp file and a rename."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.parent / f".{path.name}.{pysecrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _shred(path: Path) -> None:
    """Overwrite the file's bytes, then delete it. A missing file is fine."""
    try:
        if path.is_symlink():
            path.unlink()
            return
        size = path.stat().st_size
        with open(path, "r+b") as f:
            f.write(b"\0" * size)
            f.flush()
            os.fsync(f.fileno())
        path.unlink()
    except FileNotFoundError:
        pass


async def save_key(conn, settings, user_id, connector_id: str, key: str) -> str:
    """Store a checked key for this person and connector (replacing any earlier one); returns its last 4."""
    if key_problem(key):
        raise ValueError(key_problem(key))
    path = key_path(settings, connector_id, user_id)
    last4 = key[-4:]
    async with conn.transaction():
        await conn.execute(
            """insert into connector_keys (user_id, connector, last4, connected_at, disconnected_at)
               values (%s, %s, %s, now(), null)
               on conflict (user_id, connector) do update
               set last4 = excluded.last4, connected_at = now(), disconnected_at = null""",
            (user_id, connector_id, last4))
        _write_private(path, vault.encrypt(key))  # a failure here rolls the row back
    return last4


async def active(conn, user_id, connector_id: str) -> dict | None:
    return await (await conn.execute(
        """select last4, connected_at from connector_keys
           where user_id = %s and connector = %s and disconnected_at is null""",
        (user_id, connector_id))).fetchone()


async def load_key(conn, settings, user_id, connector_id: str) -> str:
    """The person's key for this connector, read now. NotConnected when there is no active row or the file cannot be
    read (missing, not 0600, a link, or not decryptable with the master key): fail closed."""
    if not await active(conn, user_id, connector_id):
        raise NotConnected(connector_id)
    path = key_path(settings, connector_id, user_id)
    if path.is_symlink():
        log.warning("connector key file for %s of user %s is a link; treated as not connected", connector_id, user_id)
        raise NotConnected(connector_id)
    try:
        key = secrets.resolve("vault:" + str(path))
    except secrets.SecretUnavailable:
        log.warning("connector key file for %s of user %s cannot be read; treated as not connected",
                    connector_id, user_id)
        raise NotConnected(connector_id) from None
    if key_problem(key):
        raise NotConnected(connector_id)
    return key


async def disconnect(conn, settings, user_id, connector_id: str) -> bool:
    """Overwrite and delete the key file and mark the row disconnected. Whether a key was connected."""
    async with conn.transaction():
        row = await (await conn.execute(
            """update connector_keys set disconnected_at = now()
               where user_id = %s and connector = %s and disconnected_at is null returning user_id""",
            (user_id, connector_id))).fetchone()
        _shred(key_path(settings, connector_id, user_id))
    return row is not None


async def take_call(conn, user_id, connector_id: str, cap: int) -> int:
    """Count one call for today (local) before it is made; returns today's count. CapReached at the cap."""
    row = await (await conn.execute(
        """insert into connector_calls (user_id, connector, day, n) values (%s, %s, %s, 1)
           on conflict (user_id, connector, day) do update set n = connector_calls.n + 1
           where connector_calls.n < %s
           returning n""",
        (user_id, connector_id, timeutil.local_date(), cap))).fetchone()
    if row is None or row["n"] > cap:
        raise CapReached(connector_id)
    return row["n"]


async def status(conn, user_id, entry: dict) -> dict:
    """One catalog entry as Settings shows it: connected, last4, calls today against the cap, usage figure."""
    key = await active(conn, user_id, entry["id"])
    calls = await (await conn.execute(
        "select n, usage from connector_calls where user_id = %s and connector = %s and day = %s",
        (user_id, entry["id"], timeutil.local_date()))).fetchone()
    return {"id": entry["id"], "name": entry["name"], "runs_it": entry["runs_it"], "reads": entry["reads"],
            "actions": entry["actions"], "hosts": entry["hosts"], "connected": key is not None, "last4": key["last4"] if key else None,
            "connected_at": key["connected_at"] if key else None, "calls_today": calls["n"] if calls else 0,
            "cap": entry["daily_cap"], "usage": calls["usage"] if calls else None}


# --- the free key check: connector id -> async check(http, entry, key) -> None -------------------------------------

async def _apollo_check(http: httpx.AsyncClient, entry: dict, key: str) -> None:
    """Task 8: ApolloClient.validate (one People API Search for a single row: 0 credits, docs.apollo.io 2026-11-12)."""
    from .connectors.apollo import ApolloClient, ApolloError

    try:
        await ApolloClient(http, entry["base_url"]).validate(key)
    except ApolloError as exc:
        if exc.kind == "key_refused":
            raise KeyRefused(entry["id"]) from None
        raise CheckFailed("address refused" if exc.refused else str(exc)) from None


CHECKS: dict[str, Callable[[httpx.AsyncClient, dict, str], Awaitable[None]]] = {"apollo": _apollo_check}


async def validate(http: httpx.AsyncClient, entry: dict, key: str) -> None:
    """Raise KeyRefused or CheckFailed unless the service accepts `key`. Nothing here sees a database connection."""
    check = CHECKS.get(entry["id"])
    if check is None:
        raise CheckFailed("no key check for this connector")
    try:
        await check(http, entry, key)
    except (KeyRefused, CheckFailed):
        raise
    except httpx.HTTPError as exc:
        raise CheckFailed("address refused" if outbound.refused(exc) else type(exc).__name__) from None


# --- the Connect card ----------------------------------------------------------------------------------------------

def card_text(entry: dict) -> str:
    offered = ", ".join(f"{a['name']} ({a['effect']})" for a in entry["actions"] if a["offered"])
    not_offered = ", ".join(a["name"] for a in entry["actions"] if not a["offered"])
    lines = [f"Who runs it: {entry['runs_it']}", f"What it reads: {entry['reads']}", f"Offered: {offered}"]
    if not_offered:
        lines.append(f"Not offered: {not_offered}")
    lines += [f"Daily limit: {entry['daily_cap']} calls per person",
              "Approve by entering your API key after a passkey check. The key goes into an encrypted file on the "
              "server, never into chat, and is kept only if the service accepts it."]
    return "\n".join(lines)


async def make_card(conn, entry: dict, user_id, *, device_id=None, turn_id=None, thread_id=None,
                    taint: str | None = None, via: str = "app") -> dict:
    """A `connect` card for this person (24 h): it shows the catalog entry; only the key route approves it."""
    from .api import proposal_routes  # proposal_routes imports the worker; keep this import lazy
    from .worker import card_notice

    nonce = pysecrets.token_urlsafe(24)
    async with conn.transaction():
        card = await (await conn.execute(
            """insert into proposals (user_id, turn_id, kind, payload, title, instructions, rationale, nonce_hash,
                   nonce_ciphertext, status, expires_at, effect, reason, taint_source, batch_id, thread_id)
               values (%s, %s, 'connect', %s, %s, %s, '', %s, %s, 'proposed', now() + %s * interval '1 hour',
                       'connect', %s, %s, null, %s) returning *""",
            (user_id, turn_id, json.dumps({"connector": entry["id"]}), f"Connect {entry['name']}",
             card_text(entry), proposal_routes.nonce_hash(nonce), vault.encrypt(nonce), CARD_HOURS,
             "Connecting a service needs your API key and a passkey check", taint or None,
             thread_id))).fetchone()
        if via == "loki":  # a card the owner made themselves in Settings is already in front of them
            await card_notice(conn, user_id, card["id"], thread_id, "connect")
        await audit.record(conn, action="connect.card", outcome="card", actor_user_id=user_id, device_id=device_id,
                           target=str(card["id"]), detail={"connector": entry["id"], "via": via})
    return card


async def open_card(conn, user_id, card_id, connector_id: str, *, lock: bool = False) -> dict | None:
    """This person's open, unexpired `connect` card for this connector, or None."""
    return await (await conn.execute(
        f"""select * from proposals where id = %s and user_id = %s and kind = 'connect' and status = 'proposed'
            and expires_at > now() and payload->>'connector' = %s{' for update' if lock else ''}""",
        (card_id, user_id, connector_id))).fetchone()
