"""Who sees what (Release 3.4, spec 18.4): the Viewer built once per request from the signed-in person.

For a member, the ventures an owner assigned them are a data boundary enforced here, on the server: the board, the
integrations, sessions, the Week screen, the ventures list and documents return only what those ventures map, an
untagged record is never theirs, and a direct read of another venture's record is a 403 audited as `scope.denied`
(ids only). For an owner the same assignment is only a saved "My ventures" filter (`mine=1`): it hides, it never
refuses. An outside-hosted member (the webhook agent's sign-in, spec 18.0) also gets no session, no shared document and no
agent-written text."""
from dataclasses import dataclass
from typing import NoReturn
from uuid import UUID

from fastapi import HTTPException

from . import audit

DENIED = "not in your ventures"
HIDDEN = "Instruction (text hidden)"


@dataclass(frozen=True)
class Viewer:
    user_id: UUID
    role: str
    venture_ids: frozenset[UUID]
    agent_keys: frozenset[str]  # "<integration>:<profile>" of the active ventures assigned
    outside_hosted: bool

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"


async def assigned(conn, user_id) -> tuple[frozenset[UUID], frozenset[str]]:
    """The person's active assigned ventures and the agent keys they map (an archived venture counts for nothing)."""
    rows = await (await conn.execute(
        """select v.id, v.agent_keys from user_ventures uv join ventures v on v.id = uv.venture_id
           where uv.user_id = %s and v.archived_at is null""", (user_id,))).fetchall()
    return frozenset(r["id"] for r in rows), frozenset(k for r in rows for k in r["agent_keys"])


async def viewer_for(conn, principal) -> Viewer:
    """The Viewer for this request. The role is the one read with the session (auth re-reads it every request); the
    outside-hosted flag counts for a member only (the table also refuses it on an owner)."""
    row = await (await conn.execute("select outside_hosted from users where id = %s",
                                    (principal.user_id,))).fetchone()
    venture_ids, agent_keys = await assigned(conn, principal.user_id)
    return Viewer(user_id=principal.user_id, role=principal.role, venture_ids=venture_ids, agent_keys=agent_keys,
                  outside_hosted=bool(row and row["outside_hosted"]) and principal.role != "owner")


def owner_viewer(user_id) -> Viewer:
    """An owner with no saved filter (for callers outside a request, and tests)."""
    return Viewer(user_id=user_id, role="owner", venture_ids=frozenset(), agent_keys=frozenset(), outside_hosted=False)


def filtering(v: Viewer, mine: bool = False) -> bool:
    """Whether the venture assignment narrows what `v` gets: always for a member; for an owner with mine=1 (an owner
    who saved no ventures then sees nothing, and the response carries mine_hint)."""
    return not v.is_owner or mine


MINE_HINT = "You have not chosen your ventures yet: pick them in Settings → People to use My ventures."


def mine_hint(v: Viewer, mine: bool) -> str | None:
    """The hint an owner sees when mine=1 hides everything because no ventures are saved."""
    return MINE_HINT if v.is_owner and mine and not v.venture_ids else None


def agent_visible(v: Viewer, iid: str, pkey: str) -> bool:
    """The boundary: an owner sees every agent, a member only the agents of their ventures."""
    return v.is_owner or f"{iid}:{pkey}" in v.agent_keys


def agent_shown(v: Viewer, iid: str, pkey: str, *, mine: bool = False) -> bool:
    """agent_visible, plus an owner's own filter when mine=1."""
    return not filtering(v, mine) or f"{iid}:{pkey}" in v.agent_keys


def venture_visible(v: Viewer, venture_id: UUID | None) -> bool:
    """An owner sees every venture; a member only an assigned one, never an untagged (None) record."""
    if v.is_owner:
        return True
    return venture_id is not None and _uuid(venture_id) in v.venture_ids


def venture_shown(v: Viewer, venture_id: UUID | None, *, mine: bool = False) -> bool:
    """venture_visible, plus an owner's own filter when mine=1 (an untagged record is hidden by it too)."""
    return not filtering(v, mine) or (venture_id is not None and _uuid(venture_id) in v.venture_ids)


def _uuid(value) -> UUID | None:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except ValueError:
        return None


async def deny(pool, v: Viewer, *, what: str, target: str) -> NoReturn:
    """Refuse a read outside the viewer's ventures: one `scope.denied` audit row (who, what kind, the id asked for;
    never any of the record's text), then 403. The row is written and committed on its own pool connection, so it
    stays whatever the caller's connection does next (a transaction rolled back by the 403 included), and nothing
    the caller wrote is committed by it."""
    async with pool.connection() as own:
        await audit.record(own, action="scope.denied", outcome="denied", actor_user_id=v.user_id,
                           target=str(target)[:200], detail={"what": what})
    raise HTTPException(403, DENIED)
