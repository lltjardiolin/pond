"""Release 3.9: agents that live in Pond (the store; routes come in Task 2, the orchestrator's cards in Task 8).

A Pond agent is a name, a one-line description, instructions ("How it works"), a model, tool groups and attached
skills. Every saved change is a new version (a whole copy in pond_agent_versions); Restore and Undo also make a new
version, copying an older one. Archive hides an agent and keeps its history; it can be brought back. At most
MAX_ACTIVE agents are active or paused. No key, token or password is ever stored in an agent (KEY_REFUSED).

Writes run inside `conn.transaction()` (a savepoint when the caller already opened one), so a caller that also sets
the calendar grant wraps both in its own transaction. Audit rows name the fields that changed, never
their text.
"""
import re
import unicodedata
from datetime import datetime
from uuid import UUID

from psycopg import errors
from psycopg.types.json import Jsonb

from . import agent_tools, audit, claude_code, instance, memvault, policy, shipped_skills
from .registry import POND, POND_VERSION

REGISTRY = None  # main sets it to app.state.registry: refresh() puts the live agents into it (Task 2)
POOL = None  # main sets it: callers outside a request (a card's after-approve hook) refresh with it

MAX_ACTIVE = 20
MAX_SKILLS_ATTACHED = 20
DESCRIPTION_MAX = 200
INSTRUCTIONS_MAX = 8000
DEFAULT_MODEL = "claude-sonnet-5-5"
UNDO_S = 15  # seconds an Undo is allowed after a save (the screen shows 10)
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{1,39}$")  # the table's check: one word, people tag it as @name
# the orchestrator's name and Chat tag (instance settings), the chat engines, Pond itself and "studio" (studio.add
# alone uses it)
RESERVED = {instance.orchestrator().lower(), instance.orchestrator_tag(), "orchestrator", "claude", "chatgpt", "pond",
            "studio"}
# taint labels are matched by prefix (agent_tools.py), so an agent named "Sandbox-bot" would mark its own text
# (Release 3.10: "brand", a venture agent's brand answer)
TAINT_PREFIXES = ("email", "apollo", "calendar", "sandbox", "brand")
KEY_REFUSED = "Remove the key first — use Settings → Connections"
BUILTIN_SKILL = shipped_skills.BUILTIN  # skills.BUILTIN: the orchestrator's own skill, never attached to a Pond agent (R9)
SHIPPED_NO_PIN = "A skill shipped with Pond has no versions to pin."

TOOL_GROUPS = agent_tools.POND_GROUP_TOOLS
GROUP_LABELS = {"read_pond": "Read Pond", "save": "Save notes and documents", "reminders": "Reminders",
                "leads_ideas": "Leads and ideas", "read_email": "Read email", "draft_email": "Draft emails",
                "calendar": "Calendar", "apollo": "Apollo lookups", "sandbox": "Sandbox", "studio": "Studio"}
DEFAULT_GROUPS = ("read_pond", "save", "sandbox")
# Release 3.10 Task 6: the Studio group implies the sandbox, needs no passkey (it widens what an agent makes, not what
# it sees) and at most STUDIO_MAX live agents have it (its hint text lives on the screen)
STUDIO_MAX = 3
STUDIO_FULL = "Three agents have the Studio already. Turn it off on one first."
# groups that let outside content in: turning one on needs the passkey (Task 2), including by Restore or Undo
WIDENING_GROUPS = frozenset({"read_email", "calendar"})
STATUSES = ("active", "paused", "archived")
FIELDS = ("name", "description", "instructions", "model", "tools", "skills")
FIELD_LABELS = {"name": "Name", "description": "What it does", "instructions": "How it works", "model": "Model",
                "tools": "Tools", "skills": "Skills"}

_NAME_RULE = "The name is one word of 2 to 40 letters, numbers and dashes, starting with a letter."
_COMPANY = {n.lower() for n in policy.COMPANY_NAMES}
_COLUMNS = """a.id, a.name, a.status, a.version, a.created_by, a.created_at, a.updated_at, a.archived_at,
              v.description, v.instructions, v.model, v.tools, v.skills, v.outside_sources, v.via, v.change_note,
              v.proposal_id, v.changed_by, v.changed_at"""


class AgentInvalid(ValueError):
    """A field breaks a rule; the message says which, in plain words (a 422)."""


class AgentConflict(Exception):
    """The change cannot be made as things stand (a limit, a taken name, a newer version); `.words` says why (a 409)."""

    def __init__(self, words: str):
        super().__init__(words)
        self.words = words


class AgentNotFound(LookupError):
    """No Pond agent with that id (a 404)."""


# --- fields --------------------------------------------------------------------------------------------------------

def _clean(raw, what: str) -> str:
    """Trimmed text with control and format characters removed, except newline and tab."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise AgentInvalid(f"{what} must be text.")
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text
                   if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp"))
    return text.strip()


def _check_name(name: str, taken: set[str], allow_name: str | None = None) -> None:
    low = name.lower()
    if not NAME_RE.match(name):
        raise AgentInvalid(_NAME_RULE)
    if low.startswith(TAINT_PREFIXES):
        raise AgentInvalid("The name cannot start with email, apollo, calendar, sandbox or brand.")
    if allow_name is not None and low == allow_name.lower() and low in RESERVED:
        # Release 3.10: a reserved name Pond itself gives (studio.add), or this agent's own (kept_name, or an earlier
        # version's on Restore and Undo). Only RESERVED is skipped: `taken` (from taken_names with the same
        # allow_name, so the reserved word is left out of it) still holds the other live Pond agents, the other main
        # agents and the integrations, and a clash with any of them is refused
        if low in _COMPANY or low in taken:
            raise AgentInvalid(f"The name {name} is taken. Pick another.")
        return
    if low in RESERVED or low in _COMPANY or low in taken:
        raise AgentInvalid(f"The name {name} is taken. Pick another.")


def _check_tools(raw) -> list[str]:
    if raw is None:
        return sorted(DEFAULT_GROUPS)
    if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
        raise AgentInvalid("Tools must be a list of tool groups.")
    unknown = [t for t in raw if t not in TOOL_GROUPS]
    if unknown:
        raise AgentInvalid(f"Unknown tool group: {unknown[0][:40]}.")
    groups = set(raw)
    if "studio" in groups:  # the Studio works in the agent's sandbox
        groups.add("sandbox")
    return sorted(groups)


def _loki_only(name: str) -> AgentInvalid:
    return AgentInvalid(f"{name} is {ORCH_NAME}'s own skill; it cannot be attached to an agent.")


def check_skill_refs(raw) -> list[dict]:
    """Skill attachments in their stored shape [{skill_id, pin (int or None)}]: a list of at most
    MAX_SKILLS_ATTACHED, no skill twice. skill_id is a database skill's uuid, or (Release 3.10) the name of a skill
    shipped with Pond for agents, never pinned; an orchestrator-only shipped skill (the built-in among them) is refused.
    Whether each database skill exists and is live is skills.check_attachable (it needs the database)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AgentInvalid("Skills must be a list.")
    if len(raw) > MAX_SKILLS_ATTACHED:
        raise AgentInvalid(f"An agent can have at most {MAX_SKILLS_ATTACHED} skills.")
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            raise AgentInvalid("Each skill needs a skill id.")
        raw_id, pin = item.get("skill_id"), item.get("pin")
        if isinstance(raw_id, str) and raw_id in shipped_skills.all_shipped():
            if shipped_skills.for_agents(raw_id) is None:
                raise _loki_only(raw_id)
            if pin is not None:
                raise AgentInvalid(SHIPPED_NO_PIN)
            sid = raw_id
        elif raw_id == BUILTIN_SKILL:
            raise _loki_only(BUILTIN_SKILL)
        else:
            try:
                sid = str(UUID(str(raw_id)))
            except ValueError:
                raise AgentInvalid("Each skill needs a skill id.") from None
        if pin is not None and (isinstance(pin, bool) or not isinstance(pin, int) or pin < 1):
            raise AgentInvalid("A skill's pinned version must be a version number, or latest.")
        if sid in seen:
            raise AgentInvalid("A skill is attached twice.")
        seen.add(sid)
        out.append({"skill_id": sid, "pin": pin})
    return out


def check_fields(raw: dict, *, taken_names: set[str], allow_name: str | None = None) -> dict:
    """The agent's fields, cleaned and checked: {name, description, instructions, model, tools (sorted group ids),
    skills ([{skill_id, pin}])}. `taken_names` (lower case, from taken_names()) are names the agent cannot have.
    `allow_name` (Release 3.10): a RESERVED name this agent may have anyway: "studio" from studio.add, or the name an
    existing agent already has (kept_name), so the Studio agent stays editable. Raises AgentInvalid, with
    KEY_REFUSED when a key is in the name, description or instructions."""
    name = _clean(raw.get("name"), "The name")
    description = " ".join(_clean(raw.get("description"), "What it does").split())  # one line
    instructions = _clean(raw.get("instructions"), "How it works")
    if any(memvault.looks_secret(t) for t in (name, description, instructions)):
        raise AgentInvalid(KEY_REFUSED)
    _check_name(name, {t.lower() for t in taken_names}, allow_name)
    if not 1 <= len(description) <= DESCRIPTION_MAX:
        raise AgentInvalid(f"Say what it does in one line of 1 to {DESCRIPTION_MAX} characters.")
    if len(instructions) > INSTRUCTIONS_MAX:
        raise AgentInvalid(f"How it works can be at most {INSTRUCTIONS_MAX:,} characters.")
    model = raw.get("model") or DEFAULT_MODEL
    if model not in claude_code.MODELS:
        raise AgentInvalid(f"Pick one of these models: {', '.join(claude_code.MODELS)}.")
    return {"name": name, "description": description, "instructions": instructions, "model": model,
            "tools": _check_tools(raw.get("tools")), "skills": check_skill_refs(raw.get("skills"))}


def kept_name(cur: dict | None) -> str | None:
    """The allow_name for a change to an existing agent: its own current name (lower case) when that name is
    RESERVED (the Studio agent keeps "Studio" across saves, cards, Restore, Undo and coming back), else None."""
    low = str((cur or {}).get("name") or "").lower()
    return low if low in RESERVED else None


def widening(before, after) -> set[str]:
    """The WIDENING_GROUPS `after` turns on that `before` did not have: a save, Restore or Undo that turns any on needs
    the passkey, and Calendar also sets the person's calendar grant in the same transaction."""
    return (set(after) - set(before)) & WIDENING_GROUPS


async def taken_names(conn, registry, *, except_id: UUID | None = None, allow_name: str | None = None) -> set[str]:
    """Lower-case names a Pond agent cannot take: the other live (not archived) Pond agents, every other main agent and
    integration name, the company's names and RESERVED. `allow_name` (Release 3.10): that one reserved word is left
    out of RESERVED here (pass the same allow_name to check_fields); any live agent or integration of that name is
    still in."""
    rows = await (await conn.execute(
        "select lower(name) as n from pond_agents where status <> 'archived' and id is distinct from %s",
        (except_id,))).fetchall()
    names = {r["n"] for r in rows} | _COMPANY | (RESERVED - {(allow_name or "").lower()})
    names |= {n for n, (iid, _) in registry.main_agents().items() if iid != POND}
    names |= {registry.integration(i)["display_name"].lower() for i in registry.integration_ids() if i != POND}
    return names


# --- the registry --------------------------------------------------------------------------------------------------

async def refresh(pool) -> None:
    """Pond's agents into the database's integration rows and the registry, in one transaction: the `pond`
    integrations row (online, contract ok, sending on), one profiles row per agent (archived ones kept: tasks and
    sessions reference them), then REGISTRY.set_pond with the live ones. Called at start, after sync_config, and after
    every committed change. One refresh at a time, so the registry never goes back to an older listing."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext('pond:refresh'))")
        await conn.execute(
            """insert into integrations (id, runtime_kind, display_name, host, operator, base_url, pinned_version,
                                         connector_version, status_only, send_verified, main_profile, connectivity,
                                         contract_state)
               values (%(id)s, %(id)s, 'Pond', %(id)s, %(id)s, 'internal://pond', %(v)s, %(v)s, false, true, null,
                       'online', 'ok')
               on conflict (id) do update set runtime_kind = excluded.runtime_kind,
                   display_name = excluded.display_name, host = excluded.host, operator = excluded.operator,
                   base_url = excluded.base_url, pinned_version = excluded.pinned_version,
                   connector_version = excluded.connector_version, status_only = false, send_verified = true,
                   main_profile = null, connectivity = 'online', contract_state = 'ok'""",
            {"id": POND, "v": POND_VERSION})
        rows = await listing(conn)
        for r in rows:
            await conn.execute(
                """insert into profiles (integration_id, profile_key, display_name, role_summary, connectivity)
                   values (%s, %s, %s, %s, 'online')
                   on conflict (integration_id, profile_key) do update set display_name = excluded.display_name,
                       role_summary = excluded.role_summary, connectivity = 'online'""",
                (POND, str(r["id"]), r["name"], r["description"]))
        if REGISTRY is not None:
            REGISTRY.set_pond(rows)


# --- reads ---------------------------------------------------------------------------------------------------------

def _out(row: dict) -> dict:
    return {**row, "tools": list(row["tools"]), "skills": list(row["skills"]),
            "outside_sources": list(row["outside_sources"])}


async def current(conn, agent_id) -> dict | None:
    """The agent with its current version's fields, or None."""
    row = await (await conn.execute(
        f"""select {_COLUMNS} from pond_agents a
            join pond_agent_versions v on v.agent_id = a.id and v.version = a.version where a.id = %s""",
        (agent_id,))).fetchone()
    return _out(row) if row else None


async def listing(conn) -> list[dict]:
    """Every Pond agent with its current fields: live ones first, then archived, each by name."""
    rows = await (await conn.execute(
        f"""select {_COLUMNS} from pond_agents a
            join pond_agent_versions v on v.agent_id = a.id and v.version = a.version
            order by a.status = 'archived', lower(a.name)""")).fetchall()
    return [_out(r) for r in rows]


async def versions(conn, agent_id) -> list[dict]:
    """The agent's versions, newest first, each with the changer's display name (changed_by_name)."""
    rows = await (await conn.execute(
        """select v.*, u.display_name as changed_by_name from pond_agent_versions v
           left join users u on u.id = v.changed_by where v.agent_id = %s order by v.version desc""",
        (agent_id,))).fetchall()
    return [_out(r) for r in rows]


# --- writes --------------------------------------------------------------------------------------------------------

async def _audit(conn, action: str, actor_id, agent_id, version: int, fields, via: str, **extra) -> None:
    await audit.record(conn, action=action, outcome="ok", actor_user_id=actor_id, integration_id="pond",
                       profile_key=str(agent_id), target=str(agent_id),
                       detail={"agent_id": str(agent_id), "version": version, "fields": list(fields), "via": via,
                               **extra})


async def _live_count(conn) -> int:
    row = await (await conn.execute("select count(*) as n from pond_agents where status <> 'archived'")).fetchone()
    return row["n"]


async def _studio_room(conn, agent_id, tools, before=()) -> None:
    """AgentConflict(STUDIO_FULL) when `tools` turns the Studio on (`before` had it off) and STUDIO_MAX other live
    agents have it already. Takes the writers' lock (_limit_lock), so two saves cannot both take the last slot."""
    if "studio" not in tools or "studio" in before:
        return
    await _limit_lock(conn)
    row = await (await conn.execute(
        """select count(*) as n from pond_agents a
           join pond_agent_versions v on v.agent_id = a.id and v.version = a.version
           where a.status <> 'archived' and 'studio' = any(v.tools) and a.id is distinct from %s""",
        (agent_id,))).fetchone()
    if row["n"] >= STUDIO_MAX:
        raise AgentConflict(STUDIO_FULL)


async def _limit_lock(conn) -> None:
    """One writer at a time counts the live agents and checks names (released when the transaction ends)."""
    await conn.execute("select pg_advisory_xact_lock(hashtext('pond:agents'))")


async def _name_clash(conn, name: str, agent_id) -> None:
    """AgentConflict when another live Pond agent already has this name (in any case)."""
    row = await (await conn.execute(
        """select name from pond_agents where lower(name) = lower(%s) and status <> 'archived'
           and id is distinct from %s""", (name, agent_id))).fetchone()
    if row:
        raise AgentConflict(f"Another agent is already called {row['name']}. Rename one first.")


async def _insert_version(conn, agent_id, version: int, fields: dict, *, actor_id, via: str, note: str,
                          proposal_id, outside_sources) -> None:
    await conn.execute(
        """insert into pond_agent_versions (agent_id, version, name, description, instructions, model, tools,
                                            skills, outside_sources, via, change_note, proposal_id, changed_by)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (agent_id, version, fields["name"], fields["description"], fields["instructions"], fields["model"],
         list(fields["tools"]), Jsonb(list(fields["skills"])), sorted(set(outside_sources)), via, note, proposal_id,
         actor_id))


async def create(conn, actor_id, fields: dict, *, via: str, proposal_id=None, outside_sources=(),
                 allow_name: str | None = None) -> dict:
    """A new agent at version 1 ("Created") from check_fields' output. AgentConflict at MAX_ACTIVE live agents or when
    a live agent has the name. A RESERVED name is AgentInvalid unless it is `allow_name` (Release 3.10: only
    studio.add passes "studio")."""
    low = fields["name"].lower()
    if low in RESERVED and low != (allow_name or "").lower():
        raise AgentInvalid(f"The name {fields['name']} is taken. Pick another.")
    try:
        async with conn.transaction():
            await _limit_lock(conn)
            if await _live_count(conn) >= MAX_ACTIVE:
                raise AgentConflict(f"Pond has {MAX_ACTIVE} agents already. Archive one first.")
            await _name_clash(conn, fields["name"], None)
            await _studio_room(conn, None, fields["tools"])
            agent_id = (await (await conn.execute(
                "insert into pond_agents (name, created_by) values (%s, %s) returning id",
                (fields["name"], actor_id))).fetchone())["id"]
            await _insert_version(conn, agent_id, 1, fields, actor_id=actor_id, via=via, note="Created",
                                  proposal_id=proposal_id, outside_sources=outside_sources)
            await _audit(conn, "pond.agent_created", actor_id, agent_id, 1, FIELDS, via)
    except errors.UniqueViolation:
        raise AgentConflict(f"Another agent is already called {fields['name']}. Rename one first.") from None
    return await current(conn, agent_id)


async def _locked(conn, agent_id) -> dict:
    """The agent's current row and fields, its pond_agents row locked for update; AgentNotFound if none; an archived
    agent cannot be changed."""
    await conn.execute("select 1 from pond_agents where id = %s for update", (agent_id,))
    cur = await current(conn, agent_id)
    if cur is None:
        raise AgentNotFound("no such agent")
    if cur["status"] == "archived":
        raise AgentConflict(f"{cur['name']} is archived. Bring it back first.")
    return cur


async def _write_version(conn, cur: dict, actor_id, fields: dict, *, via: str, note: str, proposal_id,
                         outside_sources, changed: list[str]) -> dict:
    version = cur["version"] + 1
    if fields["name"] != cur["name"]:
        await _name_clash(conn, fields["name"], cur["id"])
    await _studio_room(conn, cur["id"], fields["tools"], cur["tools"])  # a save, a card, Restore or Undo
    await _insert_version(conn, cur["id"], version, fields, actor_id=actor_id, via=via, note=note,
                          proposal_id=proposal_id, outside_sources=outside_sources)
    await conn.execute("update pond_agents set version = %s, name = %s, updated_at = now() where id = %s",
                       (version, fields["name"], cur["id"]))
    await _audit(conn, "pond.agent_changed", actor_id, cur["id"], version, changed, via)
    return await current(conn, cur["id"])


def _changed(cur: dict, fields: dict) -> list[str]:
    return [f for f in FIELDS if fields[f] != cur[f]]


SAVED_AS_YOURS = "Saved as yours"


async def save_version(conn, agent_id, actor_id, fields: dict, *, base_version: int, via: str, proposal_id=None,
                       outside_sources=(), note: str | None = None, own: bool = False) -> dict:
    """A new version with check_fields' output, made against `base_version` (AgentConflict when the agent moved on).
    The change note is the changed fields' labels ("How it works, Tools") or `note`. The version keeps the earlier
    version's outside marks plus `outside_sources`. Nothing changed and no note: no new version, the agent as it is.
    `own` (follow-up 2, R1: the owner saved the instructions themselves on the agent's page): the labels of another
    agent's words clear (sandbox.own_marks); with nothing changed, a version "Saved as yours" is made when there were
    any."""
    from . import sandbox
    try:
        async with conn.transaction():
            # final review I3: the writers' lock before the row lock, as set_status and create take them (the save
            # may turn the Studio on, and _studio_room takes the writers' lock: the other order deadlocked)
            await _limit_lock(conn)
            cur = await _locked(conn, agent_id)
            if base_version != cur["version"]:
                raise AgentConflict(f"The agent changed since you opened it (now version {cur['version']}). "
                                    "Reload and try again.")
            changed = _changed(cur, fields)
            kept = sandbox.own_marks(cur["outside_sources"]) if own else list(cur["outside_sources"])
            if not changed and note is None:
                if not (own and sandbox.from_agents(cur["outside_sources"])):
                    return cur
                note = SAVED_AS_YOURS
            return await _write_version(
                conn, cur, actor_id, fields, via=via, proposal_id=proposal_id,
                note=note if note is not None else ", ".join(FIELD_LABELS[f] for f in changed),
                outside_sources=[*kept, *outside_sources], changed=changed)
    except errors.UniqueViolation:
        raise AgentConflict(f"Another agent is already called {fields['name']}. Rename one first.") from None


async def _recheck(conn, registry, agent_id, fields: dict, cur: dict | None = None,
                   allow_name: str | None = None) -> dict:
    """check_fields again on fields copied from the store (Restore, Undo, bringing an agent back): the names of the
    other main agents and integrations and the model list may have changed since they were saved. `cur`: the agent
    as it is (a reserved name it has stays allowed, kept_name); `allow_name` another reserved name it may have."""
    reg = registry if registry is not None else REGISTRY
    allow = allow_name or kept_name(cur)
    return check_fields(fields, taken_names=await taken_names(conn, reg, except_id=agent_id, allow_name=allow),
                        allow_name=allow)


async def _copy(conn, agent_id, actor_id, version: int, *, via: str, note: str, check=None, registry=None) -> dict:
    """A new version copying `version` (with that version's outside marks), its fields checked again (_recheck).
    `check(cur)` runs on the locked row."""
    try:
        async with conn.transaction():
            await _limit_lock(conn)  # final review I3: the writers' lock before the row lock, as in save_version
            cur = await _locked(conn, agent_id)
            if check:
                check(cur)
            old = await (await conn.execute(
                "select * from pond_agent_versions where agent_id = %s and version = %s",
                (agent_id, version))).fetchone()
            if old is None:
                raise AgentInvalid(f"There is no version {version}.")
            if old["name"] != cur["name"]:  # a live Pond agent took the name meanwhile: a conflict, not a typo
                await _name_clash(conn, old["name"], agent_id)
            # fix round 1: a reserved name an earlier version of this same agent had comes back with it (the Studio
            # renamed, then restored); _name_clash above and taken_names keep it from any other live agent
            fields = await _recheck(conn, registry, agent_id, {f: old[f] for f in FIELDS}, cur,
                                    allow_name=kept_name(old))
            return await _write_version(conn, cur, actor_id, fields, via=via, note=note, proposal_id=None,
                                        outside_sources=old["outside_sources"], changed=_changed(cur, fields))
    except errors.UniqueViolation:
        raise AgentConflict("Another agent already has that version's name. Rename one first.") from None


async def version_fields(conn, agent_id, version: int) -> dict | None:
    """One stored version's fields (FIELDS), or None: what Restore or Undo would copy (the route checks widening())."""
    row = await (await conn.execute(
        "select * from pond_agent_versions where agent_id = %s and version = %s", (agent_id, version))).fetchone()
    return {f: (list(row[f]) if f in ("tools", "skills") else row[f]) for f in FIELDS} if row else None


async def restore(conn, agent_id, actor_id, version: int, *, registry=None) -> dict:
    """A new version copying `version` ("Restored version N"). The caller asks for the passkey when the copy turns a
    WIDENING_GROUPS group on (widening()) and sets the calendar grant in the same transaction (R7)."""
    return await _copy(conn, agent_id, actor_id, version, via="restore", note=f"Restored version {version}",
                       registry=registry)


async def undo(conn, agent_id, actor_id, version: int, now: datetime, *, registry=None) -> dict:
    """A new version copying the one before `version` ("Undid version N"): only while `version` is still current and
    was saved by `actor_id` less than UNDO_S seconds before `now`; else AgentConflict. Undo follows Restore's rule for
    the passkey and the calendar grant (R7)."""
    too_late = "Too late to undo; restore an older version instead."

    def check(cur: dict) -> None:
        if (version < 2 or cur["version"] != version or str(cur["changed_by"]) != str(actor_id)
                or not 0 <= (now - cur["changed_at"]).total_seconds() <= UNDO_S):
            raise AgentConflict(too_late)
    return await _copy(conn, agent_id, actor_id, version - 1, via="undo", note=f"Undid version {version}",
                       check=check, registry=registry)


async def set_status(conn, agent_id, actor_id, status: str, *, via: str = "screen", registry=None) -> dict:
    """Pause, resume, archive or bring back an agent (`via`, "screen" or "card", is in the audit row). Archive sets
    archived_at; bringing one back re-checks its name against the live agents and MAX_ACTIVE (AgentConflict) and its
    fields again (_recheck: another main agent may have taken the name)."""
    if status not in STATUSES:
        raise AgentInvalid("The status must be active, paused or archived.")
    try:
        async with conn.transaction():
            await _limit_lock(conn)
            await conn.execute("select 1 from pond_agents where id = %s for update", (agent_id,))
            cur = await current(conn, agent_id)
            if cur is None:
                raise AgentNotFound("no such agent")
            if cur["status"] == status:
                return cur
            if cur["status"] == "archived":
                await _name_clash(conn, cur["name"], agent_id)
                if await _live_count(conn) >= MAX_ACTIVE:
                    raise AgentConflict(f"Pond has {MAX_ACTIVE} agents already. Archive one first.")
                await _studio_room(conn, agent_id, cur["tools"])  # coming back takes a Studio slot again
                await _recheck(conn, registry, agent_id, {f: cur[f] for f in FIELDS}, cur)
            await conn.execute(
                """update pond_agents set status = %s, updated_at = now(),
                   archived_at = case when %s::text = 'archived' then now() end where id = %s""",
                (status, status, agent_id))
            await _audit(conn, "pond.agent_status", actor_id, agent_id, cur["version"], ["status"], via,
                         status=status)
    except errors.UniqueViolation:
        raise AgentConflict(f"Another agent is already called {cur['name']}. Rename one first.") from None
    return await current(conn, agent_id)


# --- the orchestrator's builder tools and the pond_agent card (Task 8) ------------------------------------------------
# the orchestrator drafts an agent, a change or a skill
# attachment as a card; nothing is written to the store until the owner approves it (approve_card, inside the card's
# transaction, checks everything again against the world as it is then).

CARD_KIND = "pond_agent"
CARD_HOURS = 24
CARD_REASON = "Nothing is created or changed until you tap Approve"
CARD_NOTE = "Nothing exists or changed yet: the owner taps Create or Approve on the card."
CHANGED_SINCE = f"The agent changed since this card was made; ask {instance.orchestrator()} again."
GONE_SINCE = f"That agent no longer exists; ask {instance.orchestrator()} again."
MALFORMED = f"This card cannot be read; ask {instance.orchestrator()} for a new one."
ORCH_NAME = instance.orchestrator()  # the agent name attach_skill takes for the orchestrator itself
POND_AGENT_TAINT = "pond-agent"  # R16: the carrier label of text read from a Pond agent ("pond-agent:email")


def _tool_error(exc: Exception):
    """A store or field refusal as the ToolError the orchestrator reads (its plain words)."""
    return agent_tools.ToolError(getattr(exc, "words", None) or str(exc))


def no_keys(args) -> None:
    """KEY_REFUSED (a ToolError) when any text in a builder tool's arguments looks like a key: checked before
    anything else, so no refusal repeats it (an unknown name is echoed in the error) and nothing keeps it."""
    def texts(v):
        if isinstance(v, str):
            yield v
        elif isinstance(v, dict):
            for x in v.values():
                yield from texts(x)
        elif isinstance(v, list):
            for x in v:
                yield from texts(x)
    if any(memvault.looks_secret(t) for t in texts(args)):
        raise agent_tools.ToolError(KEY_REFUSED)


def split_refs(refs) -> tuple[list[str], list[str]]:
    """(database skill uuids, shipped names) of attachments `refs`: a skill_id that is not a uuid is a name (Release
    3.10), so it never reaches a `::uuid[]` cast."""
    ids, names = set(), set()
    for r in refs:
        sid = str(r["skill_id"])
        try:
            ids.add(str(UUID(sid)))
        except ValueError:
            names.add(sid)
    return sorted(ids), sorted(names)


async def skill_names(conn, refs) -> dict[str, str]:
    """{skill_id: name} of the attached skills `refs` (archived ones too; a shipped one by its own name while Pond
    ships it)."""
    ids, names = split_refs(refs)
    shipped = shipped_skills.all_shipped()
    out = {n: n for n in names if n in shipped}
    if ids:
        rows = await (await conn.execute("select id, name from skills where id = any(%s::uuid[])", (ids,))).fetchall()
        out.update({str(r["id"]): r["name"] for r in rows})
    return out


def _named(refs, names: dict[str, str]) -> list[dict]:
    """Attachments as a card shows them: [{skill_id, name, pin}]."""
    return [{"skill_id": r["skill_id"], "name": names.get(str(r["skill_id"])), "pin": r.get("pin")} for r in refs]


async def _find(conn, ref) -> dict:
    """The Pond agent the orchestrator names (its name in any case, or its id): a live one before an archived one of that name."""
    text = str(ref or "").strip()
    try:
        row = await current(conn, UUID(text))
    except ValueError:
        found = await (await conn.execute(
            """select id from pond_agents where lower(name) = lower(%s)
               order by status = 'archived', updated_at desc limit 1""", (text,))).fetchone()
        row = await current(conn, found["id"]) if found else None
    if row is None:
        raise agent_tools.ToolError(f"There is no Pond agent called {text[:40]}. list_pond_agents shows them.")
    return row


def _live(a: dict) -> None:
    if a["status"] == "archived":
        raise agent_tools.ToolError(f"{a['name']} is archived. The owner brings it back on its page first.")


async def _skill_refs(conn, names, *, keep=()) -> list[dict]:
    """Skill names -> attachments [{skill_id, pin}], a pin kept from `keep` (the agent's attachments now) for a skill
    already attached. A shipped skill passes through as its name (it wins over a database skill of that name), so
    check_skill_refs takes an agents one and refuses an orchestrator one in its own words."""
    from . import skills
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise agent_tools.ToolError("skills must be a list of skill names (list_skills shows them).")
    pins = {str(r["skill_id"]): r.get("pin") for r in keep}
    out = []
    for name in names:
        name = name.strip()
        if name in shipped_skills.all_shipped():
            out.append({"skill_id": name, "pin": None})
            continue
        row = await (await conn.execute("select id from skills where name = %s and archived_at is null",
                                        (name,))).fetchone()
        if row is None:
            raise agent_tools.ToolError(f"There is no skill called {name[:skills.NAME_MAX]}. list_skills shows them.")
        out.append({"skill_id": str(row["id"]), "pin": pins.get(str(row["id"]))})
    return out


async def make_card(conn, ctx, *, kind: str, title: str, payload: dict, op: str, what: str) -> dict:
    """A pond_agent or pond_skill card from the orchestrator's turn (24 h, one-time nonce, the turn's taint as its
    source), its notice and its audit row (pond.card: the op, the agent's or skill's name and the turn, never any
    text)."""
    import secrets as pysecrets
    from datetime import timedelta
    from uuid import uuid4

    from . import vault
    from .api.proposal_routes import nonce_hash  # the route module imports the worker; keep this import lazy
    from .worker import card_notice

    card_id, nonce = uuid4(), pysecrets.token_urlsafe(24)
    await conn.execute(
        """insert into proposals (id, user_id, turn_id, integration_id, profile_key, kind, title, instructions,
               rationale, nonce_hash, nonce_ciphertext, status, expires_at, effect, reason, taint_source, thread_id,
               payload)
           values (%s, %s, %s, null, null, %s, %s, '', '', %s, %s, 'proposed', now() + %s, 'internal', %s, %s, %s,
                   %s)""",
        (card_id, ctx.user_id, ctx.turn_id, kind, title[:120], nonce_hash(nonce), vault.encrypt(nonce),
         timedelta(hours=CARD_HOURS), CARD_REASON, ", ".join(agent_tools.turn_labels(ctx)) or None, ctx.thread_id,
         Jsonb(payload)))
    await card_notice(conn, ctx.user_id, card_id, ctx.thread_id, kind)
    await audit.record(conn, action="pond.card", outcome="card", actor_user_id=ctx.user_id, device_id=ctx.device_id,
                       target=str(card_id),
                       detail={"op": op, "agent_or_skill": what, "turn_id": str(ctx.turn_id) if ctx.turn_id else None})
    ctx.cards.append(card_id)
    return {"card": True, "card_id": str(card_id), "reason": CARD_REASON, "note": CARD_NOTE}


def _listed(a: dict, names: dict[str, str]) -> dict:
    marked = bool(a["outside_sources"])
    return {"name": a["name"],
            "description": agent_tools._untrusted(a["description"]) if marked else a["description"],
            "status": a["status"], "model": a["model"], "tools": [GROUP_LABELS[t] for t in a["tools"]],
            "skills": [names[s["skill_id"]] for s in a["skills"] if s["skill_id"] in names],
            "version": a["version"]}


async def list_tool(ctx, args: dict) -> dict:
    """list_pond_agents: every Pond agent with its fields but not its instructions. A description drafted after
    reading outside text comes as untrusted content and marks the turn (pond-agent:<origin>)."""
    async with ctx.pool.connection() as conn:
        rows = await listing(conn)
        names = await skill_names(conn, [s for a in rows for s in a["skills"]])
    agent_tools.taint_derived(ctx, POND_AGENT_TAINT, {o for a in rows for o in a["outside_sources"]})
    return {"pond_agents": [_listed(a, names) for a in rows]}


async def read_tool(ctx, args: dict) -> dict:
    """read_pond_agent {agent}: one agent with its instructions ("How it works") and its tool group ids. A version
    drafted after reading outside text comes as untrusted content and marks the turn pond-agent:<origin> (R16)."""
    async with ctx.pool.connection() as conn:
        a = await _find(conn, args.get("agent"))
        names = await skill_names(conn, a["skills"])
    marks = a["outside_sources"]
    agent_tools.taint_derived(ctx, POND_AGENT_TAINT, marks)
    instructions = agent_tools._untrusted(a["instructions"]) if marks else a["instructions"]
    return {"pond_agent": {**_listed(a, names), "instructions": instructions, "tool_ids": list(a["tools"])}}


_DRAFT_KEYS = ("name", "description", "instructions", "model", "tools")


async def propose_tool(ctx, args: dict) -> dict:
    """propose_agent: a new agent drafted as a card (op create). The fields are checked now (check_fields, the skill
    names, the limit); the card's approval checks them again."""
    from . import skills
    no_keys(args)
    async with ctx.pool.connection() as conn, conn.transaction():
        try:
            raw = {k: args.get(k) for k in _DRAFT_KEYS}
            raw["skills"] = await _skill_refs(conn, args["skills"]) if args.get("skills") is not None else []
            fields = check_fields(raw, taken_names=await taken_names(conn, ctx.registry))
            await skills.check_attachable(conn, fields["skills"])
        except (AgentInvalid, skills.SkillInvalid, skills.SkillConflict) as exc:
            raise _tool_error(exc) from None
        if await _live_count(conn) >= MAX_ACTIVE:
            raise agent_tools.ToolError(f"Pond has {MAX_ACTIVE} agents already. The owner archives one first.")
        names = await skill_names(conn, fields["skills"])
        payload = {"op": "create", "agent_id": None, "name": fields["name"], "base_version": None,
                   "fields": {**fields, "skills": _named(fields["skills"], names)}, "before": None}
        return await make_card(conn, ctx, kind=CARD_KIND, title=f"New agent · {fields['name']}", payload=payload,
                               op="create", what=fields["name"])


async def propose_change_tool(ctx, args: dict) -> dict:
    """propose_agent_change: a change of one agent drafted as a card (op change) against its version now. The card
    holds the changed fields (fields) and their values before (before)."""
    from . import skills
    no_keys(args)
    async with ctx.pool.connection() as conn, conn.transaction():
        cur = await _find(conn, args.get("agent"))
        _live(cur)
        try:
            raw = {f: cur[f] for f in FIELDS}
            raw.update({k: args[k] for k in _DRAFT_KEYS if args.get(k) is not None})
            if args.get("skills") is not None:
                raw["skills"] = await _skill_refs(conn, args["skills"], keep=cur["skills"])
            fields = check_fields(raw, taken_names=await taken_names(conn, ctx.registry, except_id=cur["id"],
                                                                     allow_name=kept_name(cur)),
                                  allow_name=kept_name(cur))
            await skills.check_attachable(conn, fields["skills"], already=cur["skills"])
        except (AgentInvalid, skills.SkillInvalid, skills.SkillConflict) as exc:
            raise _tool_error(exc) from None
        changed = _changed(cur, fields)
        if not changed:
            raise agent_tools.ToolError(f"That is how {cur['name']} is already: there is nothing to change.")
        names = await skill_names(conn, [*fields["skills"], *cur["skills"]])

        def shown(values: dict) -> dict:
            return {f: (_named(values[f], names) if f == "skills" else values[f]) for f in changed}
        payload = {"op": "change", "agent_id": str(cur["id"]), "name": cur["name"], "base_version": cur["version"],
                   "fields": shown(fields), "before": shown(cur)}
        return await make_card(conn, ctx, kind=CARD_KIND, title=f"Change agent · {cur['name']}", payload=payload,
                               op="change", what=cur["name"])


async def attach_tool(ctx, args: dict) -> dict:
    """attach_skill {agent, skill, pin?}: attach a skill to the orchestrator (op attach_loki: the person's own
    orchestrator skills) or to a Pond agent (op attach: a new version of it), as a card. A skill already attached gets
    the new pin."""
    from . import skills
    no_keys(args)
    skill, pin = str(args.get("skill") or "").strip(), args.get("pin")
    to_loki = str(args.get("agent") or "").strip().lower() == ORCH_NAME.lower()
    if skill == BUILTIN_SKILL:
        raise agent_tools.ToolError(f"{BUILTIN_SKILL} is always {ORCH_NAME}'s own skill; it is never attached." if to_loki
                                    else f"{BUILTIN_SKILL} is {ORCH_NAME}'s own skill; it cannot be attached to an agent.")
    if skill in shipped_skills.all_shipped():  # a shipped skill: by its name, never pinned; the orchestrator's switch
        if to_loki:
            raise agent_tools.ToolError(f"{skill} is shipped with Pond: {instance.owner()} switches it on or off for "
                                        f"{ORCH_NAME} in Settings → Skills.")
        if shipped_skills.for_agents(skill) is None:
            raise agent_tools.ToolError(str(_loki_only(skill)))
        if pin is not None:
            raise agent_tools.ToolError(SHIPPED_NO_PIN)
    async with ctx.pool.connection() as conn, conn.transaction():
        if skill in shipped_skills.all_shipped():
            row = {"id": skill, "name": skill}
        else:
            row = await (await conn.execute(
                "select id, name, version from skills where name = %s and archived_at is null", (skill,))).fetchone()
            if row is None:
                raise agent_tools.ToolError(
                    f"There is no skill called {skill[:skills.NAME_MAX]}. list_skills shows them.")
            if pin is not None and pin > row["version"]:
                raise agent_tools.ToolError(f"The skill {row['name']} has no version {pin}.")
        sid = str(row["id"])
        if to_loki:
            have = await skills._loki_refs(conn, ctx.user_id)
            agent_id, base, who = None, None, ORCH_NAME
        else:
            cur = await _find(conn, args.get("agent"))
            _live(cur)
            have, agent_id, base, who = cur["skills"], str(cur["id"]), cur["version"], cur["name"]
        old = next((r for r in have if str(r["skill_id"]) == sid), None)
        if old is not None and old.get("pin") == pin:
            raise agent_tools.ToolError(f"{row['name']} is already attached to {who}.")
        if old is None and len(have) >= MAX_SKILLS_ATTACHED:
            raise agent_tools.ToolError(f"{who} has {MAX_SKILLS_ATTACHED} skills already. The owner removes one first.")
        op = "attach_loki" if to_loki else "attach"
        payload = {"op": op, "agent_id": agent_id, "name": who, "base_version": base,
                   "fields": {"skill_id": sid, "skill": row["name"], "pin": pin},
                   "before": {"pin": old.get("pin")} if old is not None else None}
        return await make_card(conn, ctx, kind=CARD_KIND, title=f"Attach {row['name']} to {who}", payload=payload,
                               op=op, what=who)


def _attached(refs, sid: str, pin) -> list[dict]:
    """`refs` with the skill `sid` at `pin`: in its place when already attached, else added last."""
    out = [{"skill_id": str(r["skill_id"]), "pin": (pin if str(r["skill_id"]) == sid else r.get("pin"))} for r in refs]
    if not any(r["skill_id"] == sid for r in out):
        out.append({"skill_id": sid, "pin": pin})
    return out


async def _mark_from_card(conn, p: dict, agent_id, new_tools=()) -> None:
    """Final review follow-up: an approved card that writes into a sandbox agent's own record (its instructions, its
    skills) after its turn read another agent's words, the tracker, an agent session, Chat... marks that agent's
    files with `instructions:<label>` (sandbox.passed_on_labels; the orchestrator's baseline labels are not passed on).
    The version keeps the labels too (sandbox.record_marks, follow-up 2), so a wipe alone does not end the wait; this
    marks what the files may already hold. Also when the card turns the sandbox or the Studio on (`new_tools`,
    follow-up 2 R2). In the card's transaction: a refused card marks nothing."""
    from . import sandbox
    try:
        agent_id = UUID(str(agent_id))
    except ValueError:
        return  # the approver refuses a malformed card on its own
    row = await (await conn.execute(
        """select a.name, v.tools from pond_agents a join pond_agent_versions v on v.agent_id = a.id
           and v.version = a.version where a.id = %s""", (agent_id,))).fetchone()
    # follow-up 2 (R2): also when the card itself turns the sandbox (or the Studio) on
    if row is None or not {"sandbox", "studio"} & {*(row["tools"] or []), *(new_tools or [])}:
        return
    labels = sandbox.passed_on_labels(p.get("taint_source") or "", row["name"])
    await sandbox.mark_workspace_in(conn, agent_id, [f"instructions:{label}" for label in labels])


async def approve_card(conn, principal, p: dict, opts: dict) -> dict:
    """Approver for pond_agent cards (proposal_routes, inside the card's transaction): the agent as it is now must
    still be the version the card was drafted on (409 CHANGED_SINCE), its fields, names, skills and the limit are
    checked again (409 in their words), and turning Read email or Calendar on needs the passkey (401 step-up), the
    Calendar group then setting the approver's grant. Applied via "card", marked with the card's taint origins.
    Any refusal rolls the whole card back: nothing half-applies and the card stays open."""
    from fastapi import HTTPException

    from . import skills
    from .api import proposal_routes
    from .api.pond_routes import _set_calendar, _widening_needs_passkey  # the routes import this module

    payload = p.get("payload") or {}
    op, fields = payload.get("op"), payload.get("fields")
    if op not in ("create", "change", "attach", "attach_loki") or not isinstance(fields, dict):
        raise HTTPException(409, MALFORMED)
    from . import sandbox
    taint = (p.get("taint_source") or "").split(", ")
    actor = principal.user_id
    try:
        if op in ("change", "attach"):
            # final review follow-up (durable records): another agent's words written into this agent's own record
            # keep marking its files; the workspace lock first, before the agent's row lock (sandbox.mark_workspace_in)
            await _mark_from_card(conn, p, payload.get("agent_id"),
                                  fields.get("tools") if op == "change" and isinstance(fields.get("tools"), list)
                                  else ())
        if op == "attach_loki":
            have = await skills._loki_refs(conn, p["user_id"])
            await skills.set_loki_skills(conn, p["user_id"], _attached(have, str(fields.get("skill_id")),
                                                                       fields.get("pin")), actor, via="card")
            result = {"agent": ORCH_NAME, "skill": fields.get("skill")}
        elif op == "create":
            checked = check_fields(fields, taken_names=await taken_names(conn, REGISTRY))
            await skills.check_attachable(conn, checked["skills"])
            _widening_needs_passkey(principal, [], checked["tools"])
            # follow-up 2 (R1): the version keeps the labels of another agent's words too, until the owner saves it
            a = await create(conn, actor, checked, via="card", proposal_id=p["id"],
                             outside_sources=sandbox.record_marks(taint, checked["name"]))
            await _mark_from_card(conn, p, a["id"])
            await _set_calendar(conn, principal, a["id"], [], a["tools"])
            result = {"agent_id": str(a["id"]), "version": a["version"]}
        else:
            try:
                agent_id = UUID(str(payload.get("agent_id")))
            except ValueError:
                raise HTTPException(409, MALFORMED) from None
            await _limit_lock(conn)  # final review I3: the writers' lock before the row lock (save_version's order)
            await conn.execute("select 1 from pond_agents where id = %s for update", (agent_id,))
            cur = await current(conn, agent_id)
            if cur is None:
                raise HTTPException(409, GONE_SINCE)
            if cur["status"] == "archived":
                raise AgentConflict(f"{cur['name']} is archived. Bring it back first.")
            if cur["version"] != payload.get("base_version"):
                raise HTTPException(409, CHANGED_SINCE)
            raw = {f: cur[f] for f in FIELDS}
            if op == "attach":
                raw["skills"] = _attached(cur["skills"], str(fields.get("skill_id")), fields.get("pin"))
            else:
                raw.update({k: v for k, v in fields.items() if k in FIELDS})
            checked = check_fields(raw, taken_names=await taken_names(conn, REGISTRY, except_id=agent_id,
                                                                      allow_name=kept_name(cur)),
                                   allow_name=kept_name(cur))
            await skills.check_attachable(conn, checked["skills"], already=cur["skills"])
            _widening_needs_passkey(principal, cur["tools"], checked["tools"])
            a = await save_version(conn, agent_id, actor, checked, base_version=cur["version"], via="card",
                                   proposal_id=p["id"], outside_sources=sandbox.record_marks(taint, cur["name"]))
            await _set_calendar(conn, principal, agent_id, cur["tools"], a["tools"])
            result = {"agent_id": str(agent_id), "version": a["version"]}
    except (AgentInvalid, AgentConflict, skills.SkillInvalid, skills.SkillConflict) as exc:
        raise HTTPException(409, getattr(exc, "words", None) or str(exc)) from None
    except (AgentNotFound, skills.SkillNotFound):
        raise HTTPException(409, GONE_SINCE) from None
    await proposal_routes.consume_card(conn, principal, p)
    await audit.record(conn, action="proposal.approve", outcome="ok", actor_user_id=actor,
                       device_id=principal.device_id, target=str(p["id"]),
                       detail={"kind": CARD_KIND, "op": op, "agent_id": result.get("agent_id"),
                               "version": result.get("version")})
    return result


async def _refresh_after(conn, principal, p: dict, result: dict) -> None:
    """After a pond_agent card's commit: the registry learns the new or changed agent (R19)."""
    if POOL is not None:
        await refresh(POOL)


def _register() -> None:
    from .api import proposal_routes
    proposal_routes.register_approver(CARD_KIND, approve_card)
    proposal_routes.register_after_approve(CARD_KIND, _refresh_after)


_register()
