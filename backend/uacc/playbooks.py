"""Playbooks (Release 3 Task 5, spec 14.6 and 14.8): each main agent's standing plan, its normal daily work.

Their own versioned store (`playbooks`), not Documents: no document tool, connector tool or Chat engine reads or
writes it. The orchestrator proposes a version with `propose_playbook` (in-app turns only) which becomes a `playbook` card; only
The owner's approval of that card (approve()) makes it the active version, numbered 1, 2, 3 in approval order, and
supersedes the one before. The 07:00 run reads only the active version (read_playbook, active_all).
"""
import json
import secrets as pysecrets
import unicodedata
import uuid

from fastapi import HTTPException

from . import audit, memvault, policy, vault
from .agent_tools import (ToolError, TurnContext, _agent, _hard_rule_block, calendar_refusal, calendar_taint,
                          hosted_origins, lead_terms_for, load_personal_terms, outside_origins, outside_taint,
                          outside_taint_error, refuse_outside_taint, taint_derived, turn_labels, turn_origins)
from .api import proposal_routes
from .registry import POND
from .worker import card_notice
from . import instance

TEXT_MAX = 4000
NO_POND_PLAYBOOK = "Pond agents have no playbook: change how it works on its page."


def agent_key(integration_id: str, profile_key: str) -> str:
    return f"{integration_id}:{profile_key}"


def clean_text(raw) -> str:
    """Control and format characters removed (newline and tab kept), trailing spaces trimmed; 1..TEXT_MAX."""
    if not isinstance(raw, str):
        raise ToolError("text must be a string")
    text = "".join(c for c in raw if c in "\n\t" or unicodedata.category(c)[0] != "C")
    text = "\n".join(line.rstrip() for line in text.strip().splitlines())
    if not text.strip():
        raise ToolError("the playbook text is empty")
    if len(text) > TEXT_MAX:
        raise ToolError(f"a playbook is at most {TEXT_MAX} characters (this one has {len(text)})")
    return text


async def active(conn, user_id, key: str) -> dict | None:
    return await (await conn.execute(
        "select * from playbooks where user_id = %s and agent_key = %s and status = 'active'",
        (user_id, key))).fetchone()


async def active_all(conn, user_id) -> dict[str, dict]:
    """agent_key -> the active (approved) row, for every agent that has one."""
    rows = await (await conn.execute("select * from playbooks where user_id = %s and status = 'active'",
                                     (user_id,))).fetchall()
    return {r["agent_key"]: r for r in rows}


def _out(row: dict | None) -> dict | None:
    if not row:
        return None
    return {"id": str(row["id"]), "version": row["version"], "text": row["text"],
            "approved_at": row["approved_at"].isoformat() if row["approved_at"] else None}


async def read(ctx: TurnContext, args: dict) -> dict:
    """Tool read_playbook: the active version only (never a proposal waiting for the owner)."""
    iid, pkey, name = _agent(ctx, args["agent"])
    key = agent_key(iid, pkey)
    async with ctx.pool.connection() as conn:
        row = await active(conn, ctx.user_id, key)
    if row:  # Task 6 fix round 1 (I-2): a playbook written after reading email or Apollo keeps that mark
        taint_derived(ctx, f"{name}'s playbook", row.get("outside_sources"))
    return {"agent": name, "agent_key": key, "playbook": _out(row)}


async def propose(ctx: TurnContext, args: dict) -> dict:
    """Tool propose_playbook: a new version as a card. Nothing changes until the owner approves it in the app."""
    iid, pkey, name = _agent(ctx, args["agent"])
    if iid == POND:  # Release 3.9: not in the morning plan or the playbooks (no schedules)
        raise ToolError(NO_POND_PLAYBOOK)
    text = clean_text(args["text"])
    key = agent_key(iid, pkey)
    playbook_id = uuid.uuid4()
    # Release 3.4 (spec 18.0 (3), fix round 1 I-2): a webhook agent's playbook is its standing work, so one written in
    # a turn that read email or Apollo is refused, as a card would be
    await refuse_outside_taint(ctx, iid, pkey, name, {"kind": "playbook", "text_chars": len(text)})
    async with ctx.pool.connection() as conn, conn.transaction():
        if blocked := await _hard_rule_block(conn, ctx, iid, pkey, text, {"kind": "playbook", "text_chars": len(text)}):
            return {**blocked, "note": "This playbook carries details that must never go to an agent. No card was "
                                       "made; tell the owner which kind of detail was refused."}
        current = await active(conn, ctx.user_id, key)
        nonce = pysecrets.token_urlsafe(24)
        payload = {"agent_key": key, "agent": name, "integration_id": iid, "profile_key": pkey,
                   "playbook_id": str(playbook_id), "text": text,
                   "base_version": current["version"] if current else None,
                   "previous_text": current["text"] if current else None}
        title = f"{'Change' if current else 'New'} playbook for {name}"
        card = await (await conn.execute(
            """insert into proposals (user_id, turn_id, kind, payload, title, instructions, rationale, nonce_hash,
                   nonce_ciphertext, status, expires_at, effect, reason, taint_source, batch_id, thread_id)
               values (%s, %s, 'playbook', %s, %s, %s, '', %s, %s, 'proposed', now() + interval '24 hours',
                       'internal', %s, %s, null, %s) returning id""",
            (ctx.user_id, ctx.turn_id, _json(payload), title[:120], text, proposal_routes.nonce_hash(nonce),
             vault.encrypt(nonce), f"{name}'s standing daily work: it changes only when you approve",
             ", ".join(turn_labels(ctx)) or None, ctx.thread_id))).fetchone()
        await conn.execute(
            """insert into playbooks (id, user_id, agent_key, text, status, proposal_id, outside_sources)
               values (%s, %s, %s, %s, 'proposed', %s, %s)""",
            (playbook_id, ctx.user_id, key, text, card["id"], turn_origins(ctx)))
        await card_notice(conn, ctx.user_id, card["id"], ctx.thread_id, "playbook")
        await audit.record(conn, action="playbook.propose", outcome="card", actor_user_id=ctx.user_id,
                           device_id=ctx.device_id, integration_id=iid, profile_key=pkey, target=str(card["id"]),
                           detail={"playbook_id": str(playbook_id), "chars": len(text),
                                   "base_version": payload["base_version"], "turn_id": str(ctx.turn_id)})
    ctx.cards.append(card["id"])
    return {"card": True, "card_id": str(card["id"]), "reason": "a playbook changes only with the owner's approval",
            "note": "Nothing changed yet: the owner approves the playbook card in the app."}


def _json(v) -> str:
    return json.dumps(v, ensure_ascii=False)


async def approve(conn, principal, p: dict, opts: dict) -> dict:
    """Approver for `playbook` cards: the store's proposed row (exactly the card's text) becomes the active version;
    the previous active one is superseded. Runs inside the card's transaction (proposal_routes._approve_one)."""
    payload = p.get("payload") or {}
    key = payload.get("agent_key")
    try:
        pid = uuid.UUID(str(payload.get("playbook_id")))
    except ValueError:
        raise HTTPException(409, f"this playbook card is malformed; ask {instance.orchestrator()} for a new one") from None
    await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"playbook:{p['user_id']}:{key}",))
    row = await (await conn.execute(
        """select * from playbooks where id = %s and user_id = %s and proposal_id = %s and agent_key = %s
           and status = 'proposed' for update""", (pid, p["user_id"], p["id"], key))).fetchone()
    if not row or row["text"] != payload.get("text") or row["text"] != p["instructions"]:
        raise HTTPException(409, f"this playbook card no longer matches the stored playbook; ask {instance.orchestrator()} for a new one")
    current = await active(conn, p["user_id"], key)
    if (current["version"] if current else None) != payload.get("base_version"):  # drafted against another version
        raise HTTPException(409, "the playbook changed since this card was made (another version was approved); "
                                 f"ask {instance.orchestrator()} for a new one")
    # the rules again with the terms as they are now (a playbook's items are later sent to the agent)
    terms = await load_personal_terms(conn, p["user_id"])
    # a webhook agent's playbook also gets the outside_hosted rule, with every lead's name and company (spec 18.0)
    kind = (await (await conn.execute("select runtime_kind from integrations where id = %s",
                                      (payload.get("integration_id"),))).fetchone() or {}).get("runtime_kind")
    if kind == "webhook" and (outside_taint((p.get("taint_source") or "").split(", "))
                              or hosted_origins(row.get("outside_sources"))):
        raise HTTPException(409, f"{outside_taint_error(payload.get('agent') or 'this agent')}; it was not "
                                 "approved")
    # Release 3.8: a playbook written after reading the calendar becomes the agent's standing work only while its owner
    # lets that agent see the calendar (any runtime)
    marks = [*calendar_taint((p.get("taint_source") or "").split(", ")),
             *calendar_taint(row.get("outside_sources"))]
    if marks and (refused := await calendar_refusal(conn, marks, p["user_id"], principal.user_id,
                                                    payload.get("integration_id"), payload.get("profile_key"),
                                                    payload.get("agent") or "This agent")):
        raise HTTPException(409, f"{refused['text']} It was not approved.")
    try:
        lead = await lead_terms_for(conn, kind)
    except ToolError:
        raise HTTPException(409, "the Leads list could not be read, so this playbook cannot be checked; it was not "
                                 "approved") from None
    if codes := policy.agent_rule_violations(kind, row["text"], terms, lead):
        raise HTTPException(409, f"this playbook contains {', '.join(codes)}; it was not approved")
    await conn.execute("update playbooks set status = 'superseded' where user_id = %s and agent_key = %s "
                       "and status = 'active'", (p["user_id"], key))
    version = (await (await conn.execute(
        "select coalesce(max(version), 0) + 1 as v from playbooks where user_id = %s and agent_key = %s",
        (p["user_id"], key))).fetchone())["v"]
    await conn.execute("update playbooks set status = 'active', version = %s, approved_at = now() where id = %s",
                       (version, row["id"]))
    await proposal_routes.consume_card(conn, principal, p)
    await audit.record(conn, action="proposal.approve", outcome="playbook_active", actor_user_id=principal.user_id,
                       device_id=principal.device_id, target=str(p["id"]),
                       detail={"kind": "playbook", "agent_key": key, "version": version, "playbook_id": str(pid)})
    return {"playbook_id": str(pid), "agent_key": key, "version": version}


proposal_routes.register_approver("playbook", approve)


async def _after_approve(conn, principal, p: dict, result: dict) -> None:
    """Release 3.2a: after the card's commit, the new active version's note is written and the superseded one's
    removed, in the same request (memvault never raises)."""
    key = (p.get("payload") or {}).get("agent_key")
    if key:
        await memvault.hook_playbooks(conn, p["user_id"], key)


proposal_routes.register_after_approve("playbook", _after_approve)


async def listing(conn, user_id, registry) -> list[dict]:
    """GET /api/v2/playbooks: every main agent (from the registry) with its active version and open proposals."""
    from .daily_runs import plan_agents

    rows = await (await conn.execute(
        """select b.*, (p.status = 'proposed' and p.expires_at > now()) as open_card from playbooks b
           left join proposals p on p.id = b.proposal_id
           where b.user_id = %s order by b.created_at""", (user_id,))).fetchall()
    out = []
    for a in plan_agents(registry):
        mine = [r for r in rows if r["agent_key"] == a["agent_key"]]
        act = next((r for r in mine if r["status"] == "active"), None)
        pending = [{"id": str(r["id"]), "card_id": str(r["proposal_id"]), "created_at": r["created_at"].isoformat()}
                   for r in mine if r["status"] == "proposed" and r["open_card"]]
        out.append({**a, "active": _out(act), "pending": pending,
                    "versions": sorted((r["version"] for r in mine if r["version"]), reverse=True)})
    return out
