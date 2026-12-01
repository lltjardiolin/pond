"""The Studio agent (Release 3.10 Task 10).

The Studio is an ordinary Pond agent that Pond knows how to make: when the sandbox helper has the Studio set up and no
live agent has the Studio group, the Agents tab offers Add Studio. One tap (an owner's) creates it with the fields
below (no card: the owner's tap is the act); afterwards it is edited, versioned and archived like any other agent. The
name "Studio" is RESERVED (pond_agents): only add() may give it.

A Studio turn (a Pond turn whose tools hold deliver_file) gets MAX_STEPS tool calls and SANDBOX_S seconds of sandbox
time instead of 8 and 240 (pond_turns). The Studio takes briefs only from a conversation the owner started: the
orchestrator's message card to it, a fixed request and a brand request are refused in the unattended turns (agent_tools.
refuse_unattended_studio).
"""
from pathlib import Path

from . import audit, instance, pond_agents, sandbox
from .registry import POND

NAME = "Studio"
DESCRIPTION = f"Makes decks, documents and videos from {instance.orchestrator()}'s briefs or yours"
GROUPS = ("read_pond", "save", "sandbox", "studio")
SKILLS = ("make-a-deck", "make-a-document", "pptx", "docx", "venture-brand", "pitch-deck", "notes-to-slides",
          "speaker-notes")
MAX_STEPS = 12  # tool calls in a Studio turn (a Pond turn has claude_code.MAX_STEPS, 8)
SANDBOX_S = 300  # sandbox seconds per answer in a Studio turn (sandbox.TURN_SECONDS, 240, otherwise)
INSTRUCTIONS_FILE = Path(__file__).parent / "studio_instructions.md"
NAMED = "An agent is already called Studio: rename it first."
NOT_NOW = "The Studio cannot be added now: it is not set up yet, or an agent has it already."


def instructions() -> str:
    return INSTRUCTIONS_FILE.read_text(encoding="utf-8").strip()


async def can_add(conn, status: dict | None = None) -> dict:
    """{"show", "words"}: show Add Studio only while the helper is ready with the Studio set up and no live
    (non-archived) agent has the Studio group. A live agent (a Pond agent or another main agent) already called
    Studio hides it with NAMED. `status`: sandbox.status() as the caller already read it (asked here when None)."""
    st = status if status is not None else await sandbox.status()
    if not (st.get("ready") and st.get("studio")):
        return {"show": False, "words": None}
    rows = await (await conn.execute(
        """select lower(a.name) as n, 'studio' = any(v.tools) as studio from pond_agents a
           join pond_agent_versions v on v.agent_id = a.id and v.version = a.version
           where a.status <> 'archived'""")).fetchall()
    if any(r["studio"] for r in rows):
        return {"show": False, "words": None}
    low = NAME.lower()
    others = pond_agents.REGISTRY.main_agents() if pond_agents.REGISTRY is not None else {}
    if any(r["n"] == low for r in rows) or any(n == low and iid != POND for n, (iid, _) in others.items()):
        return {"show": False, "words": NAMED}
    return {"show": True, "words": None}


async def add(conn, actor, registry) -> dict:
    """Create the Studio agent for owner `actor` (via "screen", the reserved name allowed), audited
    pond.studio_added, then refresh the registry. AgentConflict with can_add's words (or NOT_NOW) when it may not be
    added. The caller holds no open transaction on `conn`: this one commits before the refresh. The helper is asked
    once, before the lock and the transaction (no transaction waits on it)."""
    status = await sandbox.status()
    async with conn.transaction():
        await pond_agents._limit_lock(conn)  # two taps at once: the second one sees the first agent
        check = await can_add(conn, status)
        if not check["show"]:
            raise pond_agents.AgentConflict(check["words"] or NOT_NOW)
        fields = pond_agents.check_fields(
            {"name": NAME, "description": DESCRIPTION, "instructions": instructions(),
             "model": pond_agents.DEFAULT_MODEL, "tools": list(GROUPS),
             "skills": [{"skill_id": s, "pin": None} for s in SKILLS]},
            taken_names=await pond_agents.taken_names(conn, registry, allow_name=NAME.lower()),
            allow_name=NAME.lower())
        agent = await pond_agents.create(conn, actor, fields, via="screen", allow_name=NAME.lower())
        await audit.record(conn, action="pond.studio_added", outcome="ok", actor_user_id=actor, integration_id=POND,
                           profile_key=str(agent["id"]), target=str(agent["id"]),
                           detail={"agent_id": str(agent["id"]), "version": agent["version"]})
    if pond_agents.POOL is not None:
        await pond_agents.refresh(pond_agents.POOL)
    return agent
