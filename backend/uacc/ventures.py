"""Ventures (Release 3.3, spec 17.0): the businesses the weekly plan and the Friday scorecard are grouped by.

One instance-wide list (both owners see the same one), seeded with the default channel slugs. Each venture maps main
agents (registry keys "<integration>:<profile>") and mail addresses; an address belongs to at most one active venture,
an agent may be in several (Release 3.7: a shared agent), and a title (any case) names at most one active venture. An address need not be one of the owners'
mail accounts: a mapping with no account simply counts nothing. The slug is made from the title on create and never
changes. Ventures are archived (and can be restored), never deleted.

Release 3.7 (spec Part 1): each new task carries the venture it is for (tasks.venture_id; null = Shared). task_venture_id
is the one rule every insert site uses; when an agent in one venture joins a second, its untagged tasks get the first
venture (call 6: old work never moves).
"""
import re
from uuid import UUID

from . import audit, channels, playbooks, policy
from .auth import Principal

MAX_AGENTS = 20
MAX_ADDRESSES = 20
_ADDRESS_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_COLS = "id, slug, title, position, agent_keys, mail_addresses, archived_at, created_at, updated_at"


class VentureInvalid(ValueError):
    """A title, agent key or address that is not allowed; the message says why."""


class VentureConflict(VentureInvalid):
    """An address already belongs to another active venture, or the title or slug is taken."""


def _out(row: dict) -> dict:
    return {**row, "id": str(row["id"])}


async def listing(conn, *, include_archived: bool = False) -> list[dict]:
    rows = await (await conn.execute(
        f"select {_COLS} from ventures where %s or archived_at is null order by position, created_at",
        (include_archived,))).fetchall()
    return [_out(r) for r in rows]


async def ventures_for_agent(conn, agent_key: str) -> list[dict]:
    """The active ventures that map this main agent ("<integration>:<profile>"), in position order (Release 3.7: an
    agent may be in several)."""
    rows = await (await conn.execute(
        f"""select {_COLS} from ventures where archived_at is null and %s = any(agent_keys)
            order by position, created_at""", (agent_key,))).fetchall()
    return [_out(r) for r in rows]


async def for_agent(conn, agent_key: str) -> dict | None:
    """The single active venture of this main agent: the one venture, or None when it is in none or in several."""
    rows = await ventures_for_agent(conn, agent_key)
    return rows[0] if len(rows) == 1 else None


def titles(rows) -> str:
    return ", ".join(v["title"] for v in rows) or "none"


async def task_venture_id(conn, agent_key: str, *, chosen: UUID | str | None = None,
                          conversation_id: UUID | None = None) -> UUID | None:
    """The venture a new task (or card) of this agent is for, the one rule of every insert site (spec Part 1, call
    5): `chosen` (a card's venture, the owner's or the orchestrator's pick) when the agent is still in it, else VentureInvalid naming its
    ventures; else the Chat conversation's venture when the agent is in it; else the agent's single venture; else None
    (Shared)."""
    mine = await ventures_for_agent(conn, agent_key)
    if chosen is not None:
        if (v := next((v for v in mine if v["id"] == str(chosen)), None)) is None:
            raise VentureInvalid(f"not in that venture; ventures: {titles(mine)}")
        return UUID(v["id"])
    if conversation_id is not None:
        conv = await (await conn.execute("select venture_id from chat_conversations where id = %s",
                                         (conversation_id,))).fetchone()
        if conv and conv["venture_id"] and (v := next((v for v in mine if v["id"] == str(conv["venture_id"])), None)):
            return UUID(v["id"])
    return UUID(mine[0]["id"]) if len(mine) == 1 else None


async def _stamp_first_venture(conn, current_id, keys) -> None:
    """Call 6: for each agent key now joining this venture while in exactly one other active venture W, its tasks with
    no venture get W, so work done while it was W's alone stays W's. Under the ventures lock, before the row changes."""
    for k in keys:
        others = await (await conn.execute(
            "select id from ventures where archived_at is null and %s = any(agent_keys) and id <> %s",
            (k, str(current_id) if current_id else "00000000-0000-0000-0000-000000000000"))).fetchall()
        if len(others) == 1:
            await conn.execute("""update tasks set venture_id = %s
                                  where integration_id || ':' || profile_key = %s and venture_id is null""",
                               (others[0]["id"], k))


async def for_address(conn, address: str) -> dict | None:
    """The active venture that maps this mail address (any case), or None."""
    if not isinstance(address, str):
        return None
    row = await (await conn.execute(
        f"select {_COLS} from ventures where archived_at is null and %s = any(mail_addresses)",
        (address.strip().lower(),))).fetchone()
    return _out(row) if row else None


def main_agent_keys(registry) -> dict[str, str]:
    """Registry main agents: agent key -> display name."""
    return {playbooks.agent_key(iid, pkey): registry.display_name(iid, pkey)
            for iid, pkey in registry.main_agents().values()}


def unmapped_agent_keys(rows, registry) -> list[str]:
    """Main agents (keys, sorted by display name) that no venture in `rows` maps. Every main agent counts, the planner included:
    they are a normal agent of one venture (owner decision), not a planner across all of them."""
    mapped = {k for r in rows for k in r["agent_keys"]}
    mains = main_agent_keys(registry)
    return sorted((k for k in mains if k not in mapped), key=lambda k: mains[k].lower())


def _dedupe(values) -> list[str]:
    out = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def _clean_addresses(raw) -> list[str]:
    if not isinstance(raw, (list, tuple)) or len(raw) > MAX_ADDRESSES:
        raise VentureInvalid(f"a venture has at most {MAX_ADDRESSES} mail addresses")
    out = []
    for a in raw:
        a = a.strip().lower() if isinstance(a, str) else ""
        if not 3 <= len(a) <= 320 or not _ADDRESS_RE.fullmatch(a):
            raise VentureInvalid("each mail address must look like name@example.com")
        out.append(a)
    return _dedupe(out)


async def save(conn, principal: Principal, venture_id: UUID | str | None, data: dict, *, registry) -> dict:
    """Create (venture_id None) or update a venture from {title, agent_keys, mail_addresses, position}; on update an
    absent field keeps its value. Raises VentureInvalid (bad title, unknown agent, bad address), VentureConflict
    (address mapped to another active venture, title or slug taken) and LookupError (no such active venture)."""
    async with conn.transaction():
        # one save at a time, so two saves cannot both map the same address
        await conn.execute("select pg_advisory_xact_lock(hashtext('uacc.ventures'))")
        current = None
        if venture_id is not None:
            current = await (await conn.execute(
                f"select {_COLS} from ventures where id = %s and archived_at is null for update",
                (str(venture_id),))).fetchone()
            if current is None:
                raise LookupError("venture not found")
        title = data.get("title", current["title"] if current else None)
        title = " ".join(title.split()) if isinstance(title, str) else title
        if problem := policy.venture_title_problem(title):
            raise VentureInvalid(problem)
        keys = data.get("agent_keys")
        if keys is None:
            keys = list(current["agent_keys"]) if current else []
        elif not isinstance(keys, (list, tuple)) or len(keys) > MAX_AGENTS or not all(isinstance(k, str) for k in keys):
            raise VentureInvalid(f"agents must be a list of at most {MAX_AGENTS} agent keys")
        keys = _dedupe(keys)
        mains = main_agent_keys(registry)
        kept = set(current["agent_keys"]) if current else set()
        # a key already on this venture may stay while its integration is missing from config; a new one must be a
        # main agent in the registry
        if unknown := [k for k in keys if k not in mains and k not in kept]:
            raise VentureInvalid(f"{unknown[0]} is not a main agent")
        addresses = data.get("mail_addresses")
        addresses = list(current["mail_addresses"]) if addresses is None and current else _clean_addresses(addresses or [])
        position = data.get("position")
        if position is None:
            position = current["position"] if current else (await (await conn.execute(
                "select coalesce(max(position), 0) + 1 as p from ventures")).fetchone())["p"]
        await _check_free(conn, current["id"] if current else None, title, addresses)
        await _stamp_first_venture(conn, current["id"] if current else None, [k for k in keys if k not in kept])
        if current is None:
            try:
                slug = channels.normalise_slug(title)
            except ValueError:
                raise VentureInvalid("this title does not make a valid short name") from None
            if await (await conn.execute("select 1 from ventures where slug = %s", (slug,))).fetchone():
                raise VentureConflict(f"a venture named {slug} already exists")
            row = await (await conn.execute(
                f"""insert into ventures (slug, title, position, agent_keys, mail_addresses)
                    values (%s, %s, %s, %s, %s) returning {_COLS}""",
                (slug, title, position, keys, addresses))).fetchone()
        else:
            row = await (await conn.execute(
                f"""update ventures set title = %s, position = %s, agent_keys = %s, mail_addresses = %s,
                        updated_at = now() where id = %s returning {_COLS}""",
                (title, position, keys, addresses, current["id"]))).fetchone()
        await audit.record(conn, action="venture.save", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"agents": len(keys), "addresses": len(addresses), "created": current is None})
    return _out(row)


async def _check_free(conn, current_id, title: str, addresses) -> None:
    """Raise VentureConflict when another active venture has this title (any case) or one of these addresses (an agent
    may be in several ventures since Release 3.7). Call it under the ventures advisory lock."""
    others = await (await conn.execute(
        "select title, agent_keys, mail_addresses from ventures where archived_at is null and id <> %s",
        (str(current_id) if current_id else "00000000-0000-0000-0000-000000000000",))).fetchall()
    for other in others:
        # titles are unique among active ventures (any case): the planner's weekly reply is parsed by title
        if other["title"].lower() == title.lower():
            raise VentureConflict(f"a venture named {other['title']} already exists")
        for a in addresses:
            if a in other["mail_addresses"]:
                raise VentureConflict(f"{a} is already mapped to {other['title']}")


async def archive(conn, principal: Principal, venture_id: UUID | str) -> dict:
    """Archive an active venture (its agents and addresses are free again). Raises LookupError when there is none."""
    async with conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext('uacc.ventures'))")
        row = await (await conn.execute(
            f"""update ventures set archived_at = now(), updated_at = now()
                where id = %s and archived_at is null returning {_COLS}""", (str(venture_id),))).fetchone()
        if row is None:
            raise LookupError("venture not found")
        await audit.record(conn, action="venture.archive", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"agents": len(row["agent_keys"]), "addresses": len(row["mail_addresses"])})
    return _out(row)


async def restore(conn, principal: Principal, venture_id: UUID | str, *, registry) -> dict:
    """Un-archive a venture with the title, agents and addresses it had. Refused (VentureConflict) when an active venture
    now has the same title (any case) or one of its addresses, checked under the same lock as save; its agents rejoin
    (stamped as a save adds them). Raises
    LookupError when there is no such archived venture."""
    async with conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext('uacc.ventures'))")
        current = await (await conn.execute(
            f"select {_COLS} from ventures where id = %s and archived_at is not null for update",
            (str(venture_id),))).fetchone()
        if current is None:
            raise LookupError("venture not found")
        if problem := policy.venture_title_problem(current["title"]):  # parked T8 M1: today's rule, not the old one
            raise VentureInvalid(f"{problem}: this archived venture's title no longer passes the naming rule, so it "
                                 "cannot be restored; add a new venture with an allowed title instead")
        await _check_free(conn, current["id"], current["title"], current["mail_addresses"])
        await _stamp_first_venture(conn, current["id"], current["agent_keys"])
        row = await (await conn.execute(
            f"""update ventures set archived_at = null, updated_at = now() where id = %s returning {_COLS}""",
            (current["id"],))).fetchone()
        await audit.record(conn, action="venture.restore", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"agents": len(row["agent_keys"]), "addresses": len(row["mail_addresses"])})
    return _out(row)
