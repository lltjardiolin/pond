"""Channels (release 1.1): a venture or subject that groups conversations, one topic per conversation.

Each person gets the default set lazily on first use; the orchestrator and the owner may add more, up to MAX_ACTIVE active ones.
"""
import re
from uuid import UUID

from . import instance
from .registry import Registry

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,28}[a-z0-9]$")
MAX_ACTIVE = 30


class ChannelLimit(Exception):
    """The person already has MAX_ACTIVE active channels."""


def normalise_slug(raw: str) -> str:
    """'#Brand Watch ' -> 'brand-watch'. Raises ValueError for a non-string, or when the result is not 2-30
    characters of lowercase letters, digits and dashes."""
    if not isinstance(raw, str):
        raise ValueError(f"invalid channel name: {raw!r}")
    s = raw.strip().lower().lstrip("#")
    s = re.sub(r"[\s_]+", "-", s)
    s = re.sub(r"[^a-z0-9-]", "", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    if not SLUG_RE.match(s):
        raise ValueError(f"invalid channel name: {raw!r}")
    return s


def _defaults() -> tuple[dict[str, str], dict[str, str]]:
    """(slug -> title, slug -> integration id) of the default channels, in display order: instance.channels when
    the instance settings list them, otherwise one channel per agent environment with a main agent, then #general."""
    titles, agents = {}, {}
    configured = instance.get().channels
    if configured is not None:
        for c in configured:
            try:
                slug = normalise_slug(c["slug"])
            except ValueError:
                continue
            titles[slug] = str(c["title"])[:60]
            if c.get("integration"):
                agents[slug] = c["integration"]
        titles.setdefault("general", "General")  # The orchestrator files here when nothing else fits
        return titles, agents
    for i in instance.integrations():
        if not i.get("main_profile") or not i.get("display_name"):
            continue
        try:
            slug = normalise_slug(i["display_name"])
        except ValueError:
            continue
        titles.setdefault(slug, i["display_name"])
        agents.setdefault(slug, i["id"])
    titles.setdefault("general", "General")
    return titles, agents


# Default channel slug -> title, and slug -> integration whose main agent it names (left null when the integration
# is not registered).
DEFAULTS, MAIN_AGENT_INTEGRATIONS = _defaults()


async def ensure_defaults(conn, user_id: UUID, registry: Registry) -> None:
    """Create any missing default channel for this person (never touches existing ones)."""
    targets = registry.main_targets()
    for slug, title in DEFAULTS.items():
        integration_id = MAIN_AGENT_INTEGRATIONS.get(slug)
        profile_key = targets.get(integration_id) if integration_id else None
        if profile_key is None:
            integration_id = None
        await conn.execute(
            """insert into channels (user_id, slug, title, integration_id, profile_key, created_by)
               values (%s, %s, %s, %s, %s, 'seed') on conflict (user_id, slug) do nothing""",
            (user_id, slug, title, integration_id, profile_key))


async def get_or_create(conn, user_id: UUID, slug: str, *, title: str | None = None, created_by: str) -> dict:
    """The person's channel with this (normalised) slug: an active one is returned as is, an archived one is restored,
    a missing one is created. Raises ChannelLimit when restoring or creating would exceed MAX_ACTIVE active ones."""
    slug = normalise_slug(slug)
    async with conn.transaction():
        # Serialise creates per person so the count check and the insert cannot race.
        await conn.execute("select pg_advisory_xact_lock(hashtextextended('channels:' || %s::text, 0))", (user_id,))
        row = await (await conn.execute(
            "select * from channels where user_id = %s and slug = %s", (user_id, slug))).fetchone()
        if row and row["archived_at"] is None:
            return row
        active = (await (await conn.execute(
            "select count(*) as n from channels where user_id = %s and archived_at is null", (user_id,))).fetchone())["n"]
        if active >= MAX_ACTIVE:
            raise ChannelLimit(f"at most {MAX_ACTIVE} active channels")
        if row:
            return await (await conn.execute(
                "update channels set archived_at = null where id = %s returning *", (row["id"],))).fetchone()
        return await (await conn.execute(
            """insert into channels (user_id, slug, title, created_by) values (%s, %s, %s, %s) returning *""",
            (user_id, slug, ((title or "").strip() or slug)[:80], created_by))).fetchone()


async def general_id(conn, user_id: UUID) -> UUID:
    """The id of the person's #general (where threads with no channel belong), creating or restoring it as needed."""
    await conn.execute(
        """insert into channels (user_id, slug, title, created_by) values (%s, 'general', 'General', 'seed')
           on conflict (user_id, slug) do nothing""", (user_id,))
    return (await (await conn.execute(
        """update channels set archived_at = null where user_id = %s and slug = 'general'
           returning id""", (user_id,))).fetchone())["id"]
