"""Release 3.9 Task 2: the agents that live in Pond (/api/v2/pond/agents).

An owner lists, creates and changes them (every saved change is a new version; Undo and Restore copy one). Turning
Read email or Calendar on (a save, Create included, Undo or Restore: R7, R8) needs the passkey, and the Calendar group
sets the owner's own calendar grant for the agent in the same transaction (on: read, off: off). A member reads only
the agents of their ventures (scope.agent_visible), and only their name, description, status, model, skill names and
version; another agent is a 404 with a scope.denied audit row. After every committed change the registry is
refreshed (pond_agents.refresh), so the agent is a main agent everywhere at once.

Release 3.9 Task 3: the skills library (/api/v2/pond/skills, owner only): list, read, create, import (parsed, nothing
saved), change, versions, restore, archive; and each owner's orchestrator skills (/api/v2/pond/orchestrator/skills).
Pond's own build-an-agent skill is listed first and read-only. An agent's save, create and restore refuse a newly
attached skill that is archived or gone (R9).
Release 3.10 Task 1: the skills shipped with Pond (shipped_skills) are listed first and read-only (a change is a 409);
an owner switches each orchestrator one on or off for their own orchestrator
(/api/v2/pond/orchestrator/skills/shipped/{name}).

Release 3.9 Task 5: the sandbox (/api/v2/pond/sandbox) and each agent's Files tab (/api/v2/pond/agents/{id}/files,
owner only): list, download, upload (25 MB per file; a text file holding a key is refused), delete, and wipe
(passkey). Every Files route makes the agent's sandbox first (R5). Each write, download, delete and wipe is audited by
path and size, never content. A sandbox refusal is a 409 in the helper's words; no sandbox at all is a 503.

Release 3.9 Task 6: the Talk box (/api/v2/pond/agents/{id}/runs and /threads, owner only). A message starts the
agent's turn (pond_turns.run_turn, via "pond") that runs on its own; its events stream from app.state.pond_runs, any
owner may follow or stop it. Refused before any row: 404 (no such agent or conversation), 409 paused or archived, 429
while the agent still answers."""
import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import (agent_tools, audit, calendar, deliveries, drive_save, memvault, orch_runs, pond_agents, pond_turns,
                sandbox, scope, shipped_skills, skills, studio)
from ..auth import Principal
from ..pond_agents import AgentConflict, AgentInvalid, AgentNotFound
from ..registry import POND
from ..skills import SkillConflict, SkillInvalid, SkillNotFound
from .attachment_routes import _uploads, read_upload
from .deps import owner, signed_in
from .people_routes import _require_verified

log = logging.getLogger("uacc.api.pond")
router = APIRouter(prefix="/api/v2/pond")
NOT_FOUND = "No such agent."
NO_SKILL = "No such skill."
IMPORT_BYTES = skills.ZIP_BYTES + 64 * 1024  # one zip plus the multipart framing
_FAILURES = (AgentInvalid, AgentConflict, AgentNotFound, SkillInvalid, SkillConflict, SkillNotFound)
MEMBER_FIELDS = ("id", "name", "description", "status", "model", "version")


class AgentIn(BaseModel):
    name: str | None = None
    description: str | None = None
    instructions: str | None = None
    model: str | None = None
    tools: list[str] | None = None
    skills: list[dict] | None = None


class AgentNew(AgentIn):
    """Create only. `from_card`: the pond_agent card whose draft the owner edited themselves (Edit myself, Task 10 fix
    round 1): the new agent keeps that card's outside marks, and the card is closed in the same transaction."""
    from_card: UUID | None = None


class AgentChange(AgentIn):
    base_version: int


class VersionIn(BaseModel):
    version: int


class StatusIn(BaseModel):
    status: Literal["active", "paused", "archived"]


def _fail(exc: Exception) -> HTTPException:
    if isinstance(exc, AgentNotFound):
        return HTTPException(404, NOT_FOUND)
    if isinstance(exc, SkillNotFound):
        return HTTPException(404, NO_SKILL)
    if isinstance(exc, (AgentConflict, SkillConflict)):
        return HTTPException(409, exc.words)
    return HTTPException(422, str(exc))


async def _skill_names(conn, agents: list[dict]) -> dict[str, str]:
    """{skill_id: name} of the agents' attached skills: a shipped one by its name, never cast to a uuid (3.10)."""
    return await pond_agents.skill_names(conn, [s for a in agents for s in a["skills"]])


def _member_out(a: dict, names: dict[str, str]) -> dict:
    return {**{k: a[k] for k in MEMBER_FIELDS},
            "skills": [names[s["skill_id"]] for s in a["skills"] if s["skill_id"] in names]}


def _owner_out(a: dict, names: dict[str, str], grants: dict[str, str]) -> dict:
    return {**{k: a[k] for k in MEMBER_FIELDS}, "instructions": a["instructions"], "tools": a["tools"],
            "skills": [{"skill_id": s["skill_id"], "name": names.get(s["skill_id"]), "pin": s["pin"]}
                       for s in a["skills"]],
            "calendar": grants.get(f"{POND}:{a['id']}") == "read", "outside_sources": a["outside_sources"],
            "change_note": a["change_note"], "changed_at": a["changed_at"], "created_at": a["created_at"],
            "archived_at": a["archived_at"]}


async def _out(conn, principal: Principal, a: dict) -> dict:
    names = await _skill_names(conn, [a])
    out = _owner_out(a, names, await calendar.grants(conn, principal.user_id))
    # Release 3.10 Task 12 (owners only): outside text reached the agent's files (pond_workspace_marks), so its
    # deliveries wait for the owner's tap until the files are wiped. A flag only, never the labels.
    out["files_marked"] = bool(await sandbox.workspace_marks(conn, a["id"]))
    # follow-up 2 (R1): its instructions, or a skill it runs, came partly from another agent (flags and names only)
    out["instructions_from_agents"] = bool(sandbox.from_agents(a["outside_sources"]))
    run = [s for s in await skills.resolve(conn, list(a["skills"])) if not s.get("missing")]  # the versions it runs
    out["skills_from_agents"] = sorted({s["name"] for s in run if sandbox.from_agents(s.get("outside_sources"))})
    # follow-up 3 (N4): what else keeps a sandbox agent's files waiting, whatever its files hold: the mark origins
    # (email, Apollo, the calendar...) of its instructions and of each skill version it runs (a sandbox turn carries
    # them: pond_turns._turn). Origins and skill names only.
    in_sandbox = "sandbox" in (a["tools"] or [])
    out["instructions_marked"] = _origin_names(a["outside_sources"]) if in_sandbox else []
    out["skills_marked"] = [{"name": s["name"], "origins": o} for s in sorted(run, key=lambda s: s["name"])
                            if in_sandbox and (o := _origin_names(s.get("outside_sources")))]
    return out


def _origin_names(marks) -> list[str]:
    """A record's mark origins as plain origin names (email, apollo, calendar, brand), never whose; only those whose
    label a turn carries is not clean (last round I-1: "sandbox" is the agent's own files, clean for its own turns,
    so it never keeps the files waiting)."""
    return sorted({o.split(":", 1)[0] for o in agent_tools.outside_origins(marks or [])
                   if sandbox.outside_labels([f"skill:{o}"], "")})


async def _deny_as_missing(pool, viewer: scope.Viewer, agent_id: UUID) -> None:
    """An agent outside a member's ventures reads as missing (404), audited as the other agent reads are."""
    async with pool.connection() as own:
        await audit.record(own, action="scope.denied", outcome="denied", actor_user_id=viewer.user_id,
                           target=str(agent_id), detail={"what": "pond_agent"})
    raise HTTPException(404, NOT_FOUND)




async def _set_calendar(conn, principal: Principal, agent_id, before, after) -> None:
    """The Calendar group turned on sets the owner's grant to read, turned off to off."""
    if "calendar" in after and "calendar" not in before:
        await calendar.set_access(conn, principal.user_id, POND, str(agent_id), "read", principal.user_id,
                                  principal.device_id)
    elif "calendar" in before and "calendar" not in after:
        await calendar.set_access(conn, principal.user_id, POND, str(agent_id), "off", principal.user_id,
                                  principal.device_id)


def _widening_needs_passkey(principal: Principal, before, after) -> None:
    if pond_agents.widening(before, after):
        _require_verified(principal)


async def _locked_current(conn, agent_id) -> dict:
    """The agent with its row locked for this transaction (the store's writes lock it again). The writers' lock
    first, as every store write takes them (final review I3: the other order deadlocks with set_status)."""
    await pond_agents._limit_lock(conn)
    await conn.execute("select 1 from pond_agents where id = %s for update", (agent_id,))
    cur = await pond_agents.current(conn, agent_id)
    if cur is None:
        raise AgentNotFound("no such agent")
    return cur


@router.get("/agents")
async def list_agents(request: Request, principal: Principal = Depends(signed_in)):
    async with request.app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        rows = await pond_agents.listing(conn)
        used = sum(1 for a in rows if a["status"] != "archived")
        if viewer.is_owner:
            names, grants = await _skill_names(conn, rows), await calendar.grants(conn, principal.user_id)
            agents = [_owner_out(a, names, grants) for a in rows]
        else:
            rows = [a for a in rows if a["status"] != "archived" and scope.agent_visible(viewer, POND, str(a["id"]))]
            names = await _skill_names(conn, rows)
            agents = [_member_out(a, names) for a in rows]
        # Release 3.10 Task 10: Add Studio, for owners only (a member never sees the Studio's state); the helper is
        # asked once per request (fix round 1)
        st = await sandbox.status() if viewer.is_owner else None
        add = await studio.can_add(conn, st) if st is not None else None
    out = {"agents": agents, "limit": {"used": used, "max": pond_agents.MAX_ACTIVE},
           "sandbox": {"ready": bool(st["ready"]) if st is not None else await sandbox.ready()}}
    if st is not None:
        out["studio"] = {"ready": bool(st.get("ready") and st.get("studio")), "can_add": add["show"],
                         "words": add["words"]}
    return out


@router.post("/studio", status_code=201)
async def add_studio(request: Request, principal: Principal = Depends(owner)):
    """Release 3.10 Task 10: Add Studio (one tap, no card): the Studio agent made by studio.add; 409 in can_add's
    words when it may not be added."""
    state = request.app.state
    try:
        async with state.pool.connection() as conn:
            a = await studio.add(conn, principal.user_id, state.registry)
            out = await _out(conn, principal, a)
    except _FAILURES as exc:
        raise _fail(exc) from None
    return {"agent": out}


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: UUID, request: Request, principal: Principal = Depends(signed_in)):
    pool = request.app.state.pool
    async with pool.connection() as conn:  # decide, then leave: the denial audit takes a connection of its own
        viewer = await scope.viewer_for(conn, principal)
        a = await pond_agents.current(conn, agent_id)
        if a is not None and viewer.is_owner:
            return {"agent": await _out(conn, principal, a)}
        visible = a is not None and scope.agent_visible(viewer, POND, str(agent_id))
        if visible and a["status"] != "archived":
            return {"agent": _member_out(a, await _skill_names(conn, [a]))}
    if a is not None and not visible:
        await _deny_as_missing(pool, viewer, agent_id)
    raise HTTPException(404, NOT_FOUND)


DRAFT_USED = "That draft was already used."


@router.post("/agents", status_code=201)
async def create_agent(body: AgentNew, request: Request, principal: Principal = Depends(owner)):
    state = request.app.state
    try:
        async with state.pool.connection() as conn, conn.transaction():
            card, marks = None, ()
            if body.from_card is not None:
                card = await (await conn.execute(
                    """select id, status, taint_source from proposals
                       where id = %s and user_id = %s and kind = 'pond_agent' for update""",
                    (body.from_card, principal.user_id))).fetchone()
                if card is None:
                    raise HTTPException(404, "That card is not yours, or it is gone.")
                if card["status"] != "proposed":  # approved (or closed) already: no second agent from it
                    raise HTTPException(409, DRAFT_USED)
                marks = agent_tools.outside_origins((card["taint_source"] or "").split(", "))
            fields = pond_agents.check_fields(body.model_dump(exclude={"from_card"}),
                                              taken_names=await pond_agents.taken_names(conn, state.registry))
            await skills.check_attachable(conn, fields["skills"])  # R9
            _widening_needs_passkey(principal, [], fields["tools"])  # R8: Create too
            a = await pond_agents.create(conn, principal.user_id, fields, via="screen",
                                         proposal_id=card["id"] if card else None, outside_sources=marks)
            await _set_calendar(conn, principal, a["id"], [], a["tools"])
            if card is not None:  # the owner made it themselves: the orchestrator's card is done with
                closed = await conn.execute("update proposals set status = 'dismissed', decided_at = now() "
                                            "where id = %s and status = 'proposed'", (card["id"],))
                if closed.rowcount != 1:  # the row is locked above, so only a card changed since can get here
                    raise HTTPException(409, DRAFT_USED)
                await audit.record(conn, action="proposal.dismiss", outcome="ok", actor_user_id=principal.user_id,
                                   device_id=principal.device_id, target=str(card["id"]),
                                   detail={"via": "edit_myself", "agent_id": str(a["id"])})
            out = await _out(conn, principal, a)
    except _FAILURES as exc:
        raise _fail(exc) from None
    await pond_agents.refresh(state.pool)
    return {"agent": out}


def _saved(before: dict, after: dict) -> dict:
    changed = after["version"] != before["version"]
    return {"version": after["version"],
            "undo_until": after["changed_at"] + timedelta(seconds=pond_agents.UNDO_S) if changed else None}


@router.put("/agents/{agent_id}")
async def change_agent(agent_id: UUID, body: AgentChange, request: Request, principal: Principal = Depends(owner)):
    """A new version against base_version; a field left out keeps its current value."""
    state = request.app.state
    try:
        async with state.pool.connection() as conn, conn.transaction():
            cur = await _locked_current(conn, agent_id)
            raw = {**{f: cur[f] for f in pond_agents.FIELDS}, **body.model_dump(exclude_unset=True)}
            raw.pop("base_version", None)
            fields = pond_agents.check_fields(
                raw, taken_names=await pond_agents.taken_names(conn, state.registry, except_id=agent_id,
                                                               allow_name=pond_agents.kept_name(cur)),
                allow_name=pond_agents.kept_name(cur))
            await skills.check_attachable(conn, fields["skills"], already=cur["skills"])  # R9: new ones only
            _widening_needs_passkey(principal, cur["tools"], fields["tools"])
            # follow-up 2 (R1): a save of the instructions themselves makes them the owner's own
            a = await pond_agents.save_version(conn, agent_id, principal.user_id, fields,
                                               base_version=body.base_version, via="screen",
                                               own="instructions" in body.model_fields_set)
            await _set_calendar(conn, principal, agent_id, cur["tools"], a["tools"])
            out = await _out(conn, principal, a)
    except _FAILURES as exc:
        raise _fail(exc) from None
    await pond_agents.refresh(state.pool)
    return {"agent": out, "saved": _saved(cur, a)}


async def _copy_route(request: Request, principal: Principal, agent_id: UUID, version: int, *, undo: bool) -> dict:
    """Undo and Restore: the copied version's tool groups decide the passkey and the calendar grant (R7)."""
    state = request.app.state
    try:
        async with state.pool.connection() as conn, conn.transaction():
            cur = await _locked_current(conn, agent_id)
            source = await pond_agents.version_fields(conn, agent_id, version - 1 if undo else version)
            if source is not None:
                await skills.check_attachable(conn, source["skills"], already=cur["skills"])  # R9
                _widening_needs_passkey(principal, cur["tools"], source["tools"])
            if undo:
                a = await pond_agents.undo(conn, agent_id, principal.user_id, version, datetime.now(UTC),
                                           registry=state.registry)
            else:
                a = await pond_agents.restore(conn, agent_id, principal.user_id, version, registry=state.registry)
            await _set_calendar(conn, principal, agent_id, cur["tools"], a["tools"])
            out = await _out(conn, principal, a)
    except _FAILURES as exc:
        raise _fail(exc) from None
    await pond_agents.refresh(state.pool)
    return {"agent": out, "saved": _saved(cur, a)}


@router.post("/agents/{agent_id}/undo")
async def undo_agent(agent_id: UUID, body: VersionIn, request: Request, principal: Principal = Depends(owner)):
    return await _copy_route(request, principal, agent_id, body.version, undo=True)


@router.post("/agents/{agent_id}/restore")
async def restore_agent(agent_id: UUID, body: VersionIn, request: Request, principal: Principal = Depends(owner)):
    return await _copy_route(request, principal, agent_id, body.version, undo=False)


@router.get("/agents/{agent_id}/versions")
async def agent_versions(agent_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        if await pond_agents.current(conn, agent_id) is None:
            raise HTTPException(404, NOT_FOUND)
        rows = await pond_agents.versions(conn, agent_id)
    return {"versions": [{k: r[k] for k in ("version", "name", "description", "instructions", "model", "tools",
                                            "skills", "outside_sources", "via", "change_note", "changed_at",
                                            "changed_by_name")} for r in rows]}


@router.post("/agents/{agent_id}/status")
async def set_agent_status(agent_id: UUID, body: StatusIn, request: Request, principal: Principal = Depends(owner)):
    """Pause, resume, archive or bring back (no passkey)."""
    state = request.app.state
    try:
        async with state.pool.connection() as conn, conn.transaction():
            a = await pond_agents.set_status(conn, agent_id, principal.user_id, body.status, via="screen",
                                             registry=state.registry)
            out = await _out(conn, principal, a)
    except _FAILURES as exc:
        raise _fail(exc) from None
    await pond_agents.refresh(state.pool)
    return {"agent": out}


# --- the skills library (Task 3) -----------------------------------------------------------------------------------

class SkillIn(BaseModel):
    name: str | None = None
    description: str | None = None
    body: str | None = None
    files: list[dict] | None = None


class SkillNew(SkillIn):
    via: Literal["screen", "import"] = "screen"  # "import": the fields came from POST /skills/import


class SkillChange(SkillIn):
    base_version: int


class ArchiveIn(BaseModel):
    archived: bool


class LokiSkillsIn(BaseModel):
    skills: list[dict]


class OnIn(BaseModel):
    on: bool


def _skill_id(ref: str) -> UUID:
    """A skill's uuid from the path; a skill shipped with Pond is read-only (409), anything else unknown (404)."""
    if ref == skills.BUILTIN or skills.is_shipped(ref):
        raise HTTPException(409, skills.SHIPPED_READ_ONLY)
    try:
        return UUID(ref)
    except ValueError:
        raise HTTPException(404, NO_SKILL) from None


def _skill_out(s: dict) -> dict:
    out = {k: s.get(k) for k in ("id", "name", "version", "description", "body", "files", "outside_sources",
                                 "archived_at", "change_note", "changed_at", "builtin")}
    out["shipped"] = bool(s.get("shipped"))
    if out["shipped"]:
        out.update({k: s[k] for k in ("badge", "attribution", "license", "for")})
    return out


@router.get("/skills")
async def list_skills(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        rows = await skills.listing(conn, viewer_id=principal.user_id)
        used = await skills.live_count(conn)
    return {"skills": rows, "limit": {"used": used, "max": skills.MAX_SKILLS}}


@router.get("/skills/{skill_ref}")
async def get_skill(skill_ref: str, request: Request, principal: Principal = Depends(owner)):
    """One skill with its steps and files: a uuid, or the name of a skill shipped with Pond (read-only)."""
    if skill_ref == skills.BUILTIN:
        return {"skill": _skill_out(skills.builtin())}
    if skills.is_shipped(skill_ref):
        return {"skill": _skill_out(skills.shipped_row(shipped_skills.all_shipped()[skill_ref]))}
    try:
        skill_id = UUID(skill_ref)
    except ValueError:
        raise HTTPException(404, NO_SKILL) from None
    async with request.app.state.pool.connection() as conn:
        s = await skills.current(conn, skill_id)
    if s is None:
        raise HTTPException(404, NO_SKILL)
    return {"skill": _skill_out(s)}


@router.post("/skills", status_code=201)
async def create_skill(body: SkillNew, request: Request, principal: Principal = Depends(owner)):
    try:
        fields = skills.check_fields(body.model_dump())
        async with request.app.state.pool.connection() as conn, conn.transaction():
            s = await skills.create(conn, principal.user_id, fields, via=body.via)
    except _FAILURES as exc:
        raise _fail(exc) from None
    return {"skill": _skill_out(s)}


@router.post("/skills/import")
async def import_skill(request: Request, principal: Principal = Depends(owner)):
    """A SKILL.md or a skill's .zip (multipart field `file`), or a pasted SKILL.md (JSON {text}), parsed: {skill:
    {name, description, body, files}, problem: what check_fields would refuse, or null}. Nothing is saved; the
    screen shows the fields and Save creates the skill (POST /skills, via "import")."""
    try:
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            upload = await read_upload(request, IMPORT_BYTES, "too big (1 MB per skill)")
            name = upload.name.lower()
            if name.endswith(".zip"):
                parsed = skills.read_zip(upload.data)
            elif name.endswith(".md"):
                if len(upload.data) > skills.SKILL_MD_BYTES:
                    raise SkillInvalid("The SKILL.md can be at most 24 KB.")
                parsed = {**skills.parse_skill_md(skills.decode_text(upload.data)), "files": []}
            else:
                raise SkillInvalid("Pick a SKILL.md or a .zip of the skill's folder.")
        else:
            try:
                raw = await request.json()
            except ValueError:
                raw = None
            text = raw.get("text") if isinstance(raw, dict) else None
            if not isinstance(text, str):
                raise HTTPException(422, "Send a SKILL.md's text as {text}, or a file in the field 'file'.")
            if len(text.encode()) > skills.SKILL_MD_BYTES:
                raise SkillInvalid("The SKILL.md can be at most 24 KB.")
            parsed = {**skills.parse_skill_md(text), "files": []}
    except SkillInvalid as exc:
        raise _fail(exc) from None
    try:
        skills.check_fields(parsed)
        problem = None
    except SkillInvalid as exc:
        problem = str(exc)
    return {"skill": parsed, "problem": problem}


@router.put("/skills/{skill_id}")
async def change_skill(skill_id: str, body: SkillChange, request: Request, principal: Principal = Depends(owner)):
    """A new version against base_version; a field left out keeps its current value."""
    sid = _skill_id(skill_id)
    try:
        async with request.app.state.pool.connection() as conn, conn.transaction():
            cur = await skills.current(conn, sid)
            if cur is None:
                raise SkillNotFound("no such skill")
            raw = {**{f: cur[f] for f in skills.FIELDS}, **body.model_dump(exclude_unset=True)}
            raw.pop("base_version", None)
            # follow-up 2 (R1): a save of the skill's steps makes it the owner's own; follow-up 3 (N6): with its files
            # too when it has any (a card may have written them)
            sent = body.model_fields_set
            s = await skills.save_version(conn, sid, principal.user_id, skills.check_fields(raw),
                                          base_version=body.base_version, via="screen",
                                          own="body" in sent and (not cur["files"] or "files" in sent))
    except _FAILURES as exc:
        raise _fail(exc) from None
    return {"skill": _skill_out(s)}


@router.get("/skills/{skill_id}/versions")
async def skill_versions(skill_id: str, request: Request, principal: Principal = Depends(owner)):
    sid = _skill_id(skill_id)
    async with request.app.state.pool.connection() as conn:
        if await skills.current(conn, sid) is None:
            raise HTTPException(404, NO_SKILL)
        rows = await skills.versions(conn, sid)
    return {"versions": [{k: r[k] for k in ("version", "description", "body", "files", "outside_sources", "via",
                                            "change_note", "changed_at", "changed_by_name")} for r in rows]}


@router.post("/skills/{skill_id}/restore")
async def restore_skill(skill_id: str, body: VersionIn, request: Request, principal: Principal = Depends(owner)):
    sid = _skill_id(skill_id)
    try:
        async with request.app.state.pool.connection() as conn, conn.transaction():
            s = await skills.restore(conn, sid, principal.user_id, body.version)
    except _FAILURES as exc:
        raise _fail(exc) from None
    return {"skill": _skill_out(s)}


@router.post("/skills/{skill_id}/archive")
async def archive_skill(skill_id: str, body: ArchiveIn, request: Request, principal: Principal = Depends(owner)):
    """Archive (hidden, history kept; agents read it as missing) or bring back."""
    sid = _skill_id(skill_id)
    try:
        async with request.app.state.pool.connection() as conn, conn.transaction():
            s = await skills.set_archived(conn, sid, principal.user_id, body.archived)
    except _FAILURES as exc:
        raise _fail(exc) from None
    return {"skill": _skill_out(s)}


def _attached_out(s: dict) -> dict:
    return {"skill_id": s["skill_id"], "name": s["name"], "version": s["version"], "pin": s["pin"],
            "description": s["description"], "missing": s["missing"], "builtin": s.get("builtin", False),
            "shipped": bool(s.get("shipped"))}


@router.get("/orchestrator/skills")
async def get_loki_skills(request: Request, principal: Principal = Depends(owner)):
    """The owner's own orchestrator skills: build-an-agent first (always on), the shipped ones switched on, then the
    ones attached."""
    async with request.app.state.pool.connection() as conn:
        rows = await skills.loki_skills(conn, principal.user_id)
    return {"skills": [_attached_out(s) for s in rows]}


@router.put("/orchestrator/skills")
async def put_loki_skills(body: LokiSkillsIn, request: Request, principal: Principal = Depends(owner)):
    try:
        async with request.app.state.pool.connection() as conn, conn.transaction():
            await skills.set_loki_skills(conn, principal.user_id, body.skills, principal.user_id)
            rows = await skills.loki_skills(conn, principal.user_id)
    except _FAILURES as exc:
        raise _fail(exc) from None
    return {"skills": [_attached_out(s) for s in rows]}


@router.put("/orchestrator/skills/shipped/{name}")
async def put_loki_shipped(name: str, body: OnIn, request: Request, principal: Principal = Depends(owner)):
    """Release 3.10: switch a skill shipped with Pond on or off for the owner's own orchestrator (build-an-agent is
    always on)."""
    try:
        async with request.app.state.pool.connection() as conn, conn.transaction():
            await skills.set_loki_shipped(conn, principal.user_id, name, body.on, principal.user_id)
    except _FAILURES as exc:
        raise _fail(exc) from None
    return {"ok": True}


# --- the sandbox and the Files tab (Task 5) ------------------------------------------------------------------------

UPLOAD_BODY_BYTES = sandbox.UPLOAD_BYTES + 64 * 1024  # one file plus the multipart framing
UPLOAD_TOO_BIG = "too big (25 MB per file)"


ARCHIVED_FILES = "Bring this agent back first."


def _sandbox_fail(exc: sandbox.SandboxError) -> HTTPException:
    return HTTPException(503 if exc.code == "not_set_up" else 409, {"message": exc.words})


def _no_key_in(*texts: str) -> None:
    """A path or file name holding a key never reaches the sandbox, an audit row or a log (422 KEY_REFUSED)."""
    if any(t and memvault.looks_secret(t) for t in texts):
        raise HTTPException(422, pond_agents.KEY_REFUSED)


async def _files_agent(request: Request, agent_id: UUID, *, changes: bool = False) -> dict:
    """The agent (404 when there is none) with its sandbox made (R5). `changes` (upload, delete): an archived agent
    is refused 409 ARCHIVED_FILES; listing, download and wipe stay open (wipe frees space)."""
    async with request.app.state.pool.connection() as conn:
        a = await pond_agents.current(conn, agent_id)
    if a is None:
        raise HTTPException(404, NOT_FOUND)
    if changes and a["status"] == "archived":
        raise HTTPException(409, {"message": ARCHIVED_FILES})
    await sandbox.ensure(agent_id)  # SandboxError: the caller answers it (_sandbox_fail) and may audit it
    return a


async def _audit_files(request: Request, principal: Principal, action: str, agent_id: UUID, detail: dict,
                       outcome: str = "ok") -> None:
    """On a connection of its own, committed at once."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await audit.record(conn, action=action, outcome=outcome, actor_user_id=principal.user_id,
                           device_id=principal.device_id, integration_id=POND, profile_key=str(agent_id),
                           target=str(agent_id), detail={"agent_id": str(agent_id), **detail})


async def _audit_refusal(request: Request, principal: Principal, action: str, agent_id: UUID, detail: dict,
                         outcome: str = "refused") -> None:
    """The audit row of a refusal or failure. A failed write is logged and swallowed, so it never masks the answer
    the person gets (their 401/409/413/422), as sandbox._audit does for the tools."""
    try:
        await _audit_files(request, principal, action, agent_id, detail, outcome)
    except Exception:
        log.exception("pond files: the %s %s audit row could not be written", action, outcome)


async def _audit_done(request: Request, principal: Principal, action: str, agent_id: UUID, detail: dict) -> None:
    """The audit row of a change already made (upload, delete, wipe). A failed write is logged and swallowed: the
    change happened, so the answer says so rather than a failure that would invite a second try."""
    try:
        await _audit_files(request, principal, action, agent_id, detail)
    except Exception:
        log.exception("pond files: the %s audit row could not be written", action)


async def _refuse_key_path(request: Request, principal: Principal, action: str, agent_id: UUID, *texts) -> None:
    """A path holding a key: audited without it (path None, reason key, as run_command's key refusal), then 422."""
    if any(t and memvault.looks_secret(t) for t in texts):
        await _audit_refusal(request, principal, action, agent_id, {"path": None, "reason": "key"})
        raise HTTPException(422, pond_agents.KEY_REFUSED)


async def _audited(request: Request, principal: Principal, action: str, agent_id: UUID, detail: dict, work):
    """Run `work()`; a refusal or failure is audited too (outcome refused or failed, with its code), then raised."""
    try:
        return await work()
    except sandbox.SandboxError as exc:
        await _audit_refusal(request, principal, action, agent_id, {**detail, "error": exc.code})
        raise _sandbox_fail(exc) from None
    except HTTPException as exc:
        await _audit_refusal(request, principal, action, agent_id, {**detail, "error": str(exc.status_code)})
        raise
    except Exception as exc:
        await _audit_refusal(request, principal, action, agent_id, {**detail, "error": type(exc).__name__},
                             "failed")
        raise


def _join(folder: str, name: str) -> str:
    folder = (folder or "").strip().rstrip("/")
    return f"{folder}/{name}" if folder else name


def _file_name(raw: str) -> str:
    """An uploaded file's own name: its last part, which must be a plain name."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in (".", "..") or "\x00" in name or len(name) > 255:
        raise HTTPException(422, "The file needs a plain name.")
    return name


@router.get("/sandbox")
async def sandbox_status(principal: Principal = Depends(owner)):
    """{ready, set_up, words, total_bytes, free_bytes, caps}: whether the sandbox is set up and answering, and how
    full it is."""
    return await sandbox.status()


@router.get("/agents/{agent_id}/files")
async def list_files(agent_id: UUID, request: Request, path: str = "", principal: Principal = Depends(owner)):
    """One folder of the agent's files: {path, entries [{name, type, size, modified}], cut, usage {used_bytes,
    cap_bytes}}."""
    _no_key_in(path)
    try:
        await _files_agent(request, agent_id)
        listing = await sandbox.listdir(agent_id, path)
        used = await sandbox.usage(agent_id)
    except sandbox.SandboxError as exc:
        raise _sandbox_fail(exc) from None
    return {"path": path, "entries": listing.get("entries", []), "cut": bool(listing.get("cut")),
            "usage": {"used_bytes": used.get("workspace_bytes", (used.get("agents") or {}).get(str(agent_id), 0)),
                      "cap_bytes": (used.get("caps") or {}).get("workspace_bytes")}}


@router.get("/agents/{agent_id}/files/download")
async def download_file(agent_id: UUID, path: str, request: Request, principal: Principal = Depends(owner)):
    _no_key_in(path)
    try:
        await _files_agent(request, agent_id)
        data = await sandbox.read_bytes(agent_id, path)
    except sandbox.SandboxError as exc:
        raise _sandbox_fail(exc) from None
    await _audit_files(request, principal, "sandbox.download", agent_id, {"path": path[:300], "bytes": len(data)})
    name = path.rstrip("/").rsplit("/", 1)[-1] or "file"
    ascii_name = "".join(c if c.isascii() and (c.isalnum() or c in "._-") else "_" for c in name)
    return Response(data, media_type="application/octet-stream",
                    headers={"content-disposition": f"attachment; filename=\"{ascii_name}\"; "
                                                    f"filename*=UTF-8''{quote(name, safe='')}",
                             "x-content-type-options": "nosniff"})


@router.post("/agents/{agent_id}/files", status_code=201)
async def upload_file(agent_id: UUID, request: Request, path: str = "", principal: Principal = Depends(owner)):
    """One file (multipart field `file`, 25 MB at most) into folder `path` of the agent's files: {path, size}. A
    refused upload is audited too (never by a name or folder that holds a key)."""
    await _refuse_key_path(request, principal, "sandbox.write", agent_id, path)
    detail = {"path": path[:300], "via": "upload"}

    async def work():
        await _files_agent(request, agent_id, changes=True)
        async with _uploads():  # bounds the memory of uploads in flight (the body is read inside)
            upload = await read_upload(request, UPLOAD_BODY_BYTES, UPLOAD_TOO_BIG)
            if len(upload.data) > sandbox.UPLOAD_BYTES:
                raise HTTPException(413, UPLOAD_TOO_BIG)
            name = _file_name(upload.name)
            if memvault.looks_secret(name):
                raise HTTPException(422, pond_agents.KEY_REFUSED)
            target = _join(path, name)
            detail["path"] = target[:300]
            try:
                text = upload.data.decode("utf-8")
            except UnicodeDecodeError:
                text = None  # a binary file cannot be checked for a key
            if text is not None and memvault.looks_secret(text):
                raise HTTPException(422, pond_agents.KEY_REFUSED)
            r = await sandbox.write_bytes(agent_id, target, upload.data)
        return target, r.get("size", len(upload.data))
    target, size = await _audited(request, principal, "sandbox.write", agent_id, detail, work)
    await _audit_done(request, principal, "sandbox.write", agent_id, {"path": target[:300], "bytes": size,
                                                                      "via": "upload"})
    return {"path": target, "size": size}


@router.delete("/agents/{agent_id}/files")
async def delete_file(agent_id: UUID, path: str, request: Request, principal: Principal = Depends(owner)):
    await _refuse_key_path(request, principal, "sandbox.delete", agent_id, path)

    async def work():
        await _files_agent(request, agent_id, changes=True)
        await sandbox.delete(agent_id, path)
    await _audited(request, principal, "sandbox.delete", agent_id, {"path": path[:300]}, work)
    await _audit_done(request, principal, "sandbox.delete", agent_id, {"path": path[:300]})
    return {"deleted": path}


@router.post("/agents/{agent_id}/files/wipe")
async def wipe_files(agent_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Everything in the agent's sandbox is removed (passkey); the next use starts an empty one. A try without the
    passkey is audited (refused, reason passkey): it is a security event."""
    try:
        _require_verified(principal)
    except HTTPException:
        await _audit_refusal(request, principal, "sandbox.wipe", agent_id, {"reason": "passkey"})
        raise

    async def work():
        await _files_agent(request, agent_id)
        # Task 7: no outside text is left in its files. Task 9: under the workspace lock, so a delivery being
        # recorded either finishes first (with the marks it read) or opens its file after the wipe
        async with request.app.state.pool.connection() as conn, conn.transaction():
            await sandbox.lock_workspace(conn, agent_id)
            await sandbox.wipe(agent_id)
            await sandbox.clear_workspace_marks(conn, agent_id)
    await _audited(request, principal, "sandbox.wipe", agent_id, {}, work)
    await _audit_done(request, principal, "sandbox.wipe", agent_id, {})
    return {"wiped": True}


# --- Release 3.10 Task 7: the files an agent handed over, and the inline preview ---------------------------------

NO_DELIVERY = "No such file."


async def _first(gen) -> bytes:
    """The stream's first chunk, so a refusal (the file changed, or the sandbox refused) is an HTTP answer before
    any byte is sent: 409 in plain words, 503 without a sandbox."""
    try:
        return await gen.__anext__()
    except StopAsyncIteration:
        return b""
    except deliveries.FileChanged as exc:
        raise HTTPException(409, {"message": exc.words}) from None
    except sandbox.SandboxError as exc:
        raise _sandbox_fail(exc) from None


async def _chain(first: bytes, gen):
    if first:
        yield first
    async for chunk in gen:
        yield chunk


@router.get("/agents/{agent_id}/deliveries")
async def list_deliveries(agent_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """{deliveries: [...], drive}: the agent's newest 50 handed-over files; the Drive link and Save only on the
    viewer's own (deliveries.listing). `drive` (Task 12): the viewer's Drive, "ok", "connect" or "reconnect", so a
    waiting row says what Drive needs."""
    async with request.app.state.pool.connection() as conn:
        if await pond_agents.current(conn, agent_id) is None:
            raise HTTPException(404, NOT_FOUND)
        return {"deliveries": await deliveries.listing(conn, agent_id, principal.user_id),
                "drive": await deliveries.drive_state(conn, principal.user_id)}


@router.get("/deliveries/{delivery_id}/download")
async def download_delivery(delivery_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The delivered file, read again from the agent's sandbox; refused (409) when it changed since it was handed
    over. Named from its sanitised title, never the agent's path."""
    async with request.app.state.pool.connection() as conn:
        row = await deliveries.get_owned(conn, delivery_id, principal.user_id)
    if row is None:
        raise HTTPException(404, NO_DELIVERY)
    agent_id = UUID(row["agent_id"])
    gen = deliveries.stream(agent_id, row["path"], row["sha256"])
    first = await _first(gen)
    detail = {"path": row["path"][:300], "bytes": row["size"], "delivery_id": row["id"]}
    try:
        await _audit_files(request, principal, "sandbox.download", agent_id, detail)
    except BaseException:
        await gen.aclose()
        raise
    name = deliveries.file_name(row["title"], row["kind"])
    ascii_name = "".join(c if c.isascii() else "_" for c in name)

    async def body():
        try:
            async for chunk in _chain(first, gen):
                yield chunk
        except deliveries.FileChanged as exc:  # the last bytes were held back: the download ends cut, never whole
            log.warning("delivery %s: the file changed while it was downloaded", row["id"])
            await _audit_refusal(request, principal, "sandbox.download", agent_id,
                                 {**detail, "error": f"changed_{exc.when}"}, "failed")
            raise
    # no Content-Length: a download cut short by a changed file can never look complete
    return StreamingResponse(body(), media_type="application/octet-stream",
                             headers={"content-disposition": f"attachment; filename=\"{ascii_name}\"; "
                                                             f"filename*=UTF-8''{quote(name, safe='')}",
                                      "x-content-type-options": "nosniff"})


@router.post("/deliveries/{delivery_id}/save", status_code=202)
async def save_delivery(delivery_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Task 9: the owner's tap, Save to Google Drive (a marked delivery, or one whose save failed): 202 {status:
    "saving"}, saved in the background. Only the delivery's own owner (another's is a 404); 409 when it is saved
    already or Drive is not connected."""
    async with request.app.state.pool.connection() as conn:
        row = await deliveries.get_owned(conn, delivery_id, principal.user_id)
        if row is None or not row["mine"]:
            raise HTTPException(404, NO_DELIVERY)
        if row["status"] == "saved":
            raise HTTPException(409, {"message": drive_save.ALREADY})
        if row["status"] == "saving":
            return {"status": "saving"}
        if row["status"] == "failed" and not row["can_save"]:  # fix round 1: a retry cannot fix it
            raise HTTPException(409, {"message": row["error"] or drive_save.GONE})
        state = await deliveries.drive_state(conn, principal.user_id)
    if state != "ok":
        raise HTTPException(409, {"message": drive_save.RECONNECT if state == "reconnect" else drive_save.CONNECT})
    out = await drive_save.start(delivery_id, actor=principal.user_id)
    if out.get("waits"):  # Drive went away between the check and the claim
        raise HTTPException(409, {"message": out["waits"]})
    if out["status"] == "saved":
        raise HTTPException(409, {"message": drive_save.ALREADY})
    return {"status": "saving"}


@router.get("/agents/{agent_id}/files/preview")
async def preview_file(agent_id: UUID, path: str, request: Request, delivery: UUID | None = None,
                       principal: Principal = Depends(owner)):
    """A PDF or a video of the agent's files, inline with its own media type: only a .pdf that starts with %PDF- or
    an .mp4 with ftyp at byte 4; anything else is 415 (download it instead). With `delivery` (Task 12 fix round 1):
    that delivery of this agent and path, checked against its SHA-256 as Download is (409 when the file changed), so
    a changed file is never shown as the one delivered."""
    _no_key_in(path)
    sha256 = None
    if delivery is not None:
        async with request.app.state.pool.connection() as conn:
            row = await deliveries.get_owned(conn, delivery, principal.user_id)
        if row is None or row["agent_id"] != str(agent_id) or row["path"] != path:
            raise HTTPException(404, NO_DELIVERY)
        sha256 = row["sha256"]
    ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
    if ext not in deliveries.PREVIEW_TYPES:
        raise HTTPException(415, {"message": deliveries.PREVIEW_ONLY})
    media_type, kind = deliveries.PREVIEW_TYPES[ext]
    try:
        await _files_agent(request, agent_id)
    except sandbox.SandboxError as exc:
        raise _sandbox_fail(exc) from None
    magic, at = deliveries.KINDS[kind][1], deliveries.MAGIC_AT.get(kind, 0)
    ranged = request.headers.get("range")
    if ranged is not None:
        out = await _preview_range(request, principal, agent_id, path, sha256, ranged, media_type, magic, at)
        if out is not None:
            return out
    gen = deliveries.stream(agent_id, path, sha256)
    first = await _first(gen)
    if first[at:at + len(magic)] != magic:
        await gen.aclose()
        raise HTTPException(415, {"message": deliveries.PREVIEW_ONLY})
    await _audit_files(request, principal, "sandbox.download", agent_id, {"path": path[:300], "via": "preview"})
    return StreamingResponse(_chain(first, gen), media_type=media_type,
                             headers={"content-disposition": "inline", "x-content-type-options": "nosniff",
                                      "accept-ranges": "bytes"})


NO_SUCH_PART = "That part of the file is not there."


async def _preview_range(request: Request, principal: Principal, agent_id: UUID, path: str, sha256: str | None,
                         header: str, media_type: str, magic: bytes, at: int) -> StreamingResponse | None:
    """Final review I1: one byte range of a preview (iOS Safari plays a video only from 206 answers): 206 with
    Content-Range, Content-Length and Accept-Ranges, read with os.pread on the helper's descriptor. The helper hashes
    the file as it opens it, so the delivery's SHA-256 is checked before any byte, once per request (409 when it
    changed). Several ranges, a malformed one or one past the end: 416. None when the header is not a bytes range
    (the whole file is served)."""
    try:
        opened = await deliveries.open_checked(agent_id, path, sha256)
    except deliveries.FileChanged as exc:
        raise HTTPException(409, {"message": exc.words}) from None
    except sandbox.SandboxError as exc:
        raise _sandbox_fail(exc) from None
    try:
        first_bytes = await deliveries.head(opened, at + len(magic))
        if first_bytes[at:at + len(magic)] != magic:
            raise HTTPException(415, {"message": deliveries.PREVIEW_ONLY})
        try:
            span = deliveries.parse_range(header, opened.size)
        except deliveries.BadRange:
            raise HTTPException(416, {"message": NO_SUCH_PART},
                                headers={"content-range": f"bytes */{opened.size}"}) from None
        if span is not None:
            await _audit_files(request, principal, "sandbox.download", agent_id,
                               {"path": path[:300], "via": "preview", "range": f"{span[0]}-{span[1]}"})
    except BaseException:
        os.close(opened.fd)
        raise
    if span is None:
        os.close(opened.fd)
        return None
    first, last = span
    gen = deliveries.read_range(opened, first, last)
    head = await _first(gen)  # started, so the generator's own finally closes the descriptor from here on
    return StreamingResponse(
        _chain(head, gen), status_code=206, media_type=media_type,
        headers={"content-range": f"bytes {first}-{last}/{opened.size}", "content-length": str(last - first + 1),
                 "accept-ranges": "bytes", "content-disposition": "inline", "x-content-type-options": "nosniff"})


# --- Release 3.9 Task 6: the Talk box ---------------------------------------------------------------------------

TALK_START_S = 60  # how long POST /runs waits for the turn row (RUN_STARTED) before it gives up
NOT_LIVE = "This answer is no longer live."


class TalkIn(BaseModel):
    message: str = Field(min_length=1, max_length=pond_turns.TALK_CHARS)
    thread_id: UUID | None = None


def _refused(exc: BaseException) -> HTTPException:
    if isinstance(exc, pond_turns.PondRefused):
        return HTTPException(exc.status, exc.words)
    if isinstance(exc, AgentNotFound):
        return HTTPException(404, NOT_FOUND)
    return HTTPException(500, "The agent could not start.")


@router.post("/agents/{agent_id}/runs", status_code=202)
async def start_talk(agent_id: UUID, body: TalkIn, request: Request, principal: Principal = Depends(owner)):
    """The owner's message to the agent: 202 {turn_id, thread_id} as soon as the turn row exists; follow it with GET
    /runs/{turn_id}/events. A viewer leaving never stops it."""
    state = request.app.state
    async with state.pool.connection() as conn:
        a = await pond_agents.current(conn, agent_id)
    if a is None:
        raise HTTPException(404, NOT_FOUND)
    if a["status"] != "active":
        raise HTTPException(409, pond_turns.paused_words(a["name"]))
    if pond_turns.busy(agent_id):
        raise HTTPException(429, pond_turns.busy_words(a["name"]))
    run = orch_runs.Run(agent_id)
    run.task = asyncio.create_task(pond_turns.run_turn(
        state, agent_id, user_id=principal.user_id, device_id=principal.device_id, prompt=body.message,
        via=pond_turns.TALK_VIA, thread_id=body.thread_id, sink=run))
    state.pond_runs.register(run)
    started = asyncio.create_task(run.started.wait())
    try:
        await asyncio.wait({started, run.task}, timeout=TALK_START_S, return_when=asyncio.FIRST_COMPLETED)
    finally:
        started.cancel()
    if run.turn_id is None:
        if run.task.done() and not run.task.cancelled() and run.task.exception() is not None:
            raise _refused(run.task.exception())  # a refusal that raced in (a second message, a pause)
        raise HTTPException(500, "The agent could not start.")
    return {"turn_id": str(run.turn_id), "thread_id": str(run.thread_id)}


def _talk_run(request: Request, agent_id: UUID, turn_id: UUID) -> orch_runs.Run | None:
    return request.app.state.pond_runs.get(agent_id, turn_id)


@router.get("/agents/{agent_id}/runs/{turn_id}/events")
async def talk_events(agent_id: UUID, turn_id: UUID, request: Request, after: int | None = None,
                      principal: Principal = Depends(owner)):
    """The run's events as text/event-stream, from `after` (or Last-Event-ID); it ends after RUN_FINISHED or
    RUN_ERROR. 404 once the run is no longer kept (the saved turn remains in its thread)."""
    run = _talk_run(request, agent_id, turn_id)
    if run is None:
        raise HTTPException(404, {"message": NOT_LIVE})
    if after is None:
        try:
            after = int(request.headers.get("last-event-id", "0"))
        except ValueError:
            after = 0
    return StreamingResponse(orch_runs.sse(run, after), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no"})


@router.post("/agents/{agent_id}/runs/{turn_id}/stop")
async def stop_talk(agent_id: UUID, turn_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Stop the agent's running answer: what it already did stays, nothing new starts. {"stopped": false} when it
    already finished or is not live."""
    run = _talk_run(request, agent_id, turn_id)
    return {"stopped": bool(run is not None and await run.stop())}


@router.get("/agents/{agent_id}/threads")
async def talk_threads(agent_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The owner's newest conversations with the agent: {data: [{id, title, updated_at, turns}]}."""
    async with request.app.state.pool.connection() as conn:
        if await pond_agents.current(conn, agent_id) is None:
            raise HTTPException(404, NOT_FOUND)
        return {"data": await pond_turns.threads(conn, agent_id, principal.user_id)}


@router.get("/agents/{agent_id}/threads/{thread_id}")
async def talk_thread(agent_id: UUID, thread_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """One conversation with the agent: its turns (question, answer, error, steps' summaries, created_at,
    marked)."""
    async with request.app.state.pool.connection() as conn:
        t = await pond_turns.thread(conn, agent_id, principal.user_id, thread_id)
    if t is None:
        raise HTTPException(404, pond_turns.NO_THREAD)
    return t
