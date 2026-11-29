"""The "What's happening" board (Release 3.1, spec 15.2-15.4): per main agent, the three indicators (agent_tools.
agent_indicators: Online / Can send / Authorized), what it is working on, today's plan, what is stuck, its last update
and what got done this week. Built in SQL from tasks (origin orchestrator), message_commands and integrations; no model
call.

Four stages, kept apart everywhere (spec 15.3): planned (OWNER-CONFIRMED: the owner approved it) -> delivered (VERIFIED: the
app's own message_commands record) -> reported (AGENT-REPORTED: what the agent replied, always) -> confirmed
(OWNER-CONFIRMED: the owner tapped Confirm done; no tool can do this). The wording helpers here ("Atlas reports done")
are shared by the board, catch me up, the evening report's post-check and push texts.

Also: the owner's Confirm done / Not done (confirm) and Ask for status (ask_status), behind the board routes.
"""
import json
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from . import agent_tools, audit, policy, scope, worker
from .agent_tools import delivery, status_by
from .timeutil import local_date
from .registry import POND, lock_key

WEEK = timedelta(days=7)
FAILED_SHOWN = timedelta(days=2)  # a never-delivered instruction stays on Working on this long
EXCERPT_CHARS = 200
WORKING_ROWS = 20
LABELS = ("VERIFIED", "OWNER-CONFIRMED", "AGENT-REPORTED", "UNKNOWN")
# Each stage carries its own label (Task 6 fix round 2): delivered is the app's record, reported is the agent's word,
# confirmed is the owner's tap. Planned is the owner's word (OWNER-CONFIRMED) only for a card, a plan or a Chat tag they made;
# the orchestrator's own card-less fixed request is the app's record of it (VERIFIED).
STAGE_LABELS = {"delivered": "VERIFIED", "reported": "AGENT-REPORTED", "confirmed": "OWNER-CONFIRMED"}


def planned_label(origin: str, card: bool) -> str:
    return "VERIFIED" if origin == "loki" and not card else "OWNER-CONFIRMED"
BY_LABEL = {"owner": "OWNER-CONFIRMED", "app": "VERIFIED", "agent": "AGENT-REPORTED"}
STATUS_WORDS = {"done": "done", "blocked": "blocked", "stuck": "stuck", "in_progress": "in progress",
                "open": "not done", "replied": "replied"}
NOT_DONE_REASON = "You marked it not done"


# --- wording ------------------------------------------------------------------------------------------------------

def label_for(by: str | None) -> str:
    return BY_LABEL.get(by or "", "UNKNOWN")


def status_line(agent: str, status: str | None, by: str | None) -> str | None:
    """How a status is said everywhere: an agent's word is "<Agent> reports done" (never plain "done") until the owner
    confirms; the owner's own tap is "You confirmed done" / "You marked not done"."""
    if by == "owner":
        return "You confirmed done" if status == "done" else "You marked not done"
    if by == "agent" and status in STATUS_WORDS:
        return f"{agent} replied" if status == "replied" else f"{agent} reports {STATUS_WORDS[status]}"
    return None


# A section header: the name, then only a count in any punctuation ("Reported done — 2 items", "Stuck (1)", ": 2").
_HEADER = re.compile(r"^[\s#*_>-]*(confirmed|reported done|stuck|needs your decision|not delivered|"
                     r"reported, not cited)(?![\w,])[^A-Za-z]*(?:items?)?[^A-Za-z]*$", re.I)
_DONE = re.compile(r"\b(done|completed?|finished)\b", re.I)
_NEGATED = re.compile(r"\b(not|n't|never)\b[^.]{0,20}\b(done|completed?|finished)\b", re.I)
_T_CITE = re.compile(r"\[T:[0-9a-fA-F-]{8,}\]")
UNCITED = "Reported, not cited"
CLAIM_SECTIONS = (None, "confirmed", "reported done")  # where a done line is a claim that needs its T: record


def post_check(answer: str) -> str:
    """The evening report's deterministic post-check (spec 15.3): inside Confirmed and Reported done (and text before
    any section), a line claiming something is done without a T: citation (the tracker record it rests on) is moved
    into a closing "Reported, not cited" section. Stuck, Needs your decision ("Confirm 2 \"reports done\" items"),
    Not delivered, section headers and negated done ("not done") are left alone."""
    if not answer:
        return answer
    kept, moved, section = [], [], None
    for line in answer.splitlines():
        if m := _HEADER.match(line):
            section = m.group(1).lower()
            kept.append(line)
        elif section in CLAIM_SECTIONS and _DONE.search(line) and not _T_CITE.search(line) \
                and not _NEGATED.search(line):
            moved.append(line)
        else:
            kept.append(line)
    if not moved:
        return answer
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept + ["", f"{UNCITED}:"] + moved)


# --- rows -> board items ------------------------------------------------------------------------------------------

def _at(v) -> str | None:
    return v.isoformat() if isinstance(v, datetime) else None


def _origin(t: dict) -> str:
    """loki | plan | app | chat (an instruction the owner tagged in Chat: tasks.chat_conversation_id, or from_chat once
    that conversation was deleted)."""
    if t.get("items") is not None:
        return "plan"
    if t.get("nudge_of"):
        return "app"
    return "chat" if t.get("chat_conversation_id") or t.get("from_chat") else "loki"


def _stages(*, planned_at, planned_label, delivered, delivered_at, delivered_reason, reported_at, report_status,
            confirmed_at):
    return {"planned": {"done": True, "at": _at(planned_at), "label": planned_label},
            "delivered": {"done": delivered, "at": _at(delivered_at), "reason": delivered_reason,
                          "label": STAGE_LABELS["delivered"]},
            "reported": {"done": report_status is not None, "at": _at(reported_at), "status": report_status,
                         "label": STAGE_LABELS["reported"]},
            "confirmed": {"done": confirmed_at is not None, "at": _at(confirmed_at),
                          "label": STAGE_LABELS["confirmed"]}}


def _replied_at(t: dict):
    return t["command_updated_at"] if t["command_state"] == "acknowledged" else None


def _line(agent: str, state: str, by: str | None) -> str | None:
    if state == "done":
        return status_line(agent, "done", by)
    if state == "replied":
        return status_line(agent, "replied", "agent")
    if state == "stuck" and by in ("agent", "owner"):
        return status_line(agent, "stuck", by)
    return None


def _when(v) -> datetime | None:
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(v) if v else None
    except (TypeError, ValueError):
        return None


def _instruction(t: dict, agent: str, can_send: dict) -> dict:
    delivered, why = delivery(t["command_state"], t["delivered_at"], t["command_run_id"], t["reconciliation"])
    # The cap is counted when a message is made, so a queued one only waits on busy or a closed gate.
    if delivered is None and t["command_state"] == "prepared" and not can_send["ok"] and can_send["code"] != "cap":
        why = f"{can_send['reason']}. It goes when {agent} can be sent to."  # the card/queue says why it waits
    state = t["tracker_state"] or "queued"
    by = status_by(t)
    owner = t["done_by"] == "owner"
    reported = "done" if state == "done" and not owner else "replied" if state == "replied" \
        else "stuck" if state == "stuck" and t["done_by"] == "agent" else None
    reported_at = _replied_at(t) if reported else None
    if owner and t.get("reported_state"):  # The owner's tap keeps what the agent had reported (fix round 1, I-2)
        reported, reported_at = t["reported_state"], t.get("reported_at")
    confirmed_at = t["confirmed_at"]
    # The owner's own tap (Confirm done or Not done) is the owner's word: OWNER-CONFIRMED, as in catch me up.
    label = "OWNER-CONFIRMED" if owner else "AGENT-REPORTED" if reported else "VERIFIED"
    reply = (t["result_excerpt"] or "")[:EXCERPT_CHARS]
    return {"task_id": str(t["id"]), "title": t["title"] or "", "from": _origin(t),
            "card": t["proposal_id"] is not None,
            "created_at": _at(t["created_at"]), "sent_at": _at(t["delivered_at"]),
            "delivered": delivered, "delivered_reason": why if delivered is not True else None,
            "replied_at": _at(_replied_at(t)), "state": state, "by": by, "label": label,
            "line": _line(agent, state, by),
            "reply_excerpt_untrusted": reply or None, "confirmed_at": _at(confirmed_at),
            "nudges": t["nudge_count"], "thread_id": str(t["thread_id"]) if t["thread_id"] else None,
            "session_id": str(t["session_id"]) if t["session_id"] else None,
            "snoozed_until": _at(t["snoozed_until"]),
            "stages": _stages(planned_at=t["created_at"],
                              planned_label=planned_label(_origin(t), t["proposal_id"] is not None), delivered=delivered, delivered_at=t["delivered_at"],
                              delivered_reason=why if delivered is not True else None,
                              reported_at=reported_at, report_status=reported,
                              confirmed_at=confirmed_at)}


def _plan_item(i: dict, agent: str, plan: dict) -> dict:
    status, by = i.get("status") or "open", i.get("by")
    confirmed = i.get("confirmed_at") if by == "owner" and status == "done" else None
    reported = status if by == "agent" else i.get("reported_status") if by == "owner" else None
    reported_at = i.get("at") if by == "agent" else i.get("reported_at") if by == "owner" else None
    label = "OWNER-CONFIRMED" if by == "owner" else "AGENT-REPORTED" if reported else "VERIFIED"
    return {"n": i.get("n"), "text": i.get("text") or "", "status": status, "by": by, "at": i.get("at"),
            "confirmed_at": confirmed, "label": label, "line": status_line(agent, status, by),
            "stages": {"planned": {"done": True, "at": plan["created_at"], "label": "OWNER-CONFIRMED"},
                       "delivered": {"done": plan["delivered"], "at": plan["sent_at"],
                                     "reason": plan["delivered_reason"], "label": STAGE_LABELS["delivered"]},
                       "reported": {"done": reported is not None, "at": reported_at if reported else None,
                                    "status": reported, "label": STAGE_LABELS["reported"]},
                       "confirmed": {"done": confirmed is not None, "at": confirmed,
                                     "label": STAGE_LABELS["confirmed"]}}}


def _plan(t: dict, agent: str, can_send: dict) -> dict:
    base = _instruction(t, agent, can_send)
    plan = {"task_id": base["task_id"], "date": t["plan_date"].isoformat() if t["plan_date"] else None,
            "title": base["title"], "created_at": base["created_at"], "sent_at": base["sent_at"],
            "delivered": base["delivered"], "delivered_reason": base["delivered_reason"],
            "replied_at": base["replied_at"], "thread_id": base["thread_id"], "session_id": base["session_id"],
            "snoozed_until": base["snoozed_until"]}
    items = [_plan_item(i, agent, plan) for i in t["items"] or []]
    plan["items"] = items
    plan["total"] = len(items)
    plan["done"] = sum(1 for i in items if i["status"] == "done")
    plan["confirmed"] = sum(1 for i in items if i["confirmed_at"])
    plan["reported_done"] = plan["done"] - plan["confirmed"]
    plan["blocked"] = sum(1 for i in items if i["status"] == "blocked")
    plan["not_delivered"] = len(items) if plan["delivered"] is not True else 0
    return plan


# A member's board (Release 3.4, spec 18.4): read only. Every owner's instructions to the member's agents, each with
# who asked; none of the fields the owner's taps or the orchestrator links use.
ACTION_FIELDS = ("thread_id", "session_id", "snoozed_until")
# The tasks a member's card is built from (the parameter is the owner's user id, null for a member): never the
# planner's weekly_scorecard request or a status check of it (its reply assesses every venture), and only instructions
# of someone who is an owner now.
_MEMBER_TASKS = """%s::uuid is not null or (
        t.request_kind is distinct from 'weekly_scorecard'
        and not exists (select 1 from tasks o where o.id = t.nudge_of and o.request_kind = 'weekly_scorecard')
        and exists (select 1 from users ow where ow.id = t.owner_user_id and ow.role = 'owner'))"""
# What a member reads instead of the worker's own reconciliation note (it can name an internal host or URL).
MEMBER_NOT_SENT = "not sent"
MEMBER_LINES = {"You confirmed done": "Confirmed done", "You marked not done": "Marked not done"}
MEMBER_AUTHORIZED = {"free_requests": [], "acts_by_card": False, "plan_today": "none", "plan_at": None,
                     "paused": False, "text": "Read only"}
TEXT_HIDDEN = "Item (text hidden)"


async def agent_card(conn, registry, user_id, iid: str, pkey: str, integ: dict | None, profile_conn: str | None,
                     now: datetime, *, viewer: scope.Viewer | None = None) -> dict:
    """One agent's card. `user_id` is the owner whose instructions it shows; for a member `viewer` (and user_id None)
    it shows every owner's, read only, with `asked_by`, and an outside-hosted member gets no text an agent or an
    owner wrote (shown_title)."""
    name = registry.display_name(iid, pkey)
    member = viewer is not None and not viewer.is_owner
    ind = await agent_tools.agent_indicators(conn, registry, user_id, iid, pkey, integ, profile_conn, now)
    if member:
        ind["authorized"] = dict(MEMBER_AUTHORIZED)
    can = ind["can_send"]
    rows = await (await conn.execute(
        f"""select t.*, c.state as command_state, c.delivered_at, c.native_run_id as command_run_id, c.reconciliation,
                  c.updated_at as command_updated_at, u.display_name as asked_by
           from tasks t left join message_commands c on c.id = t.message_command_id
               left join users u on u.id = t.owner_user_id
           where (%s::uuid is null or t.owner_user_id = %s) and t.origin = 'orchestrator' and t.integration_id = %s
             and t.profile_key = %s
             and coalesce(t.request_kind, '') not in ('connection_test', 'session_round', 'session_summary')
             and (coalesce(t.tracker_state, 'queued') in ('queued', 'sent', 'replied', 'stuck')
                  or t.updated_at > %s or t.plan_date >= %s)
             and ({_MEMBER_TASKS})
           order by t.created_at desc limit 300""",
        (user_id, user_id, iid, pkey, now - WEEK, local_date(now) - timedelta(days=6), user_id))).fetchall()
    today = local_date(now)
    working, stuck, done_week, plan, plans_open = [], [], [], None, []
    for t in rows:
        if t["items"] is not None and t["nudge_of"] is None:
            p = _plan(t, name, can)
            if t["plan_date"] == today and plan is None:
                plan = p
            elif t["updated_at"] > now - WEEK and any(i["status"] == "done" and i["by"] == "agent" for i in p["items"]):
                # An earlier plan (yesterday's, or one replaced today) with items an agent reports done that the owner has
                # not confirmed: kept for the week, as catch me up lists it, so its links open Confirm (final review).
                plans_open.append(p)
            for i in p["items"]:
                if i["status"] == "done" and (_when(i["at"]) or now - WEEK) > now - WEEK:
                    done_week.append({"task_id": p["task_id"], "n": i["n"], "title": i["text"], "by": i["by"],
                                      "at": i["confirmed_at"] or i["at"], "label": i["label"], "line": i["line"]})
            continue
        if t["nudge_of"] is not None:
            continue  # status checks answer their instruction; they are not items of their own
        item = _instruction(t, name, can)
        state = item["state"]
        if state == "stuck":
            stuck.append({"task_id": item["task_id"], "title": item["title"], "from": item["from"], "card": item["card"],
                          "since": _at(t["updated_at"]), "nudges": t["nudge_count"],
                          "reason": t["stuck_reason"] or "no reply", "by": item["by"], "label": item["label"],
                          "delivered": item["delivered"], "sent_at": item["sent_at"],
                          "snoozed_until": item["snoozed_until"], "thread_id": item["thread_id"],
                          "session_id": item["session_id"], "stages": item["stages"]})
        elif state == "done":
            if t["updated_at"] > now - WEEK:
                done_week.append({"task_id": item["task_id"], "n": None, "title": item["title"], "by": item["by"],
                                  "at": item["confirmed_at"] or _at(t["updated_at"]), "label": item["label"],
                                  "line": item["line"]})
            if t["done_by"] != "owner" and t["updated_at"] > now - WEEK:
                working.append(item)  # an agent's "done" waits on Working on for the owner's Confirm done
        elif state in ("queued", "sent", "replied") or (state == "failed" and t["updated_at"] > now - FAILED_SHOWN):
            working.append(item)
    last = await (await conn.execute(
        f"""select t.id, t.result_excerpt, t.nudge_of, coalesce(c.updated_at, t.updated_at) as at from tasks t
               left join message_commands c on c.id = t.message_command_id
           where (%s::uuid is null or t.owner_user_id = %s) and t.origin = 'orchestrator' and t.integration_id = %s
             and t.profile_key = %s and coalesce(t.result_excerpt, '') <> '' and ({_MEMBER_TASKS})
           order by 4 desc limit 1""",
        (user_id, user_id, iid, pkey, user_id))).fetchone()
    waiting = (await (await conn.execute(
        f"""select max(c.delivered_at) as at from tasks t join message_commands c on c.id = t.message_command_id
           where (%s::uuid is null or t.owner_user_id = %s) and t.origin = 'orchestrator' and t.integration_id = %s
             and t.profile_key = %s
             and coalesce(t.request_kind, '') not in ('connection_test', 'session_round', 'session_summary')
             and ({_MEMBER_TASKS})""", (user_id, user_id, iid, pkey, user_id))).fetchone())["at"]
    last_update = {"at": _at(last["at"]), "excerpt_untrusted": last["result_excerpt"][:EXCERPT_CHARS],
                   "task_id": str(last["id"]), "label": "AGENT-REPORTED",
                   "status_check": last["nudge_of"] is not None} if last else \
        {"at": None, "excerpt_untrusted": None, "task_id": None, "label": "AGENT-REPORTED", "status_check": False}
    if not last or (waiting and last["at"] < waiting):
        last_update["waiting_since"] = _at(waiting)  # "No reply yet since 07:03"
    done_week.sort(key=lambda d: _when(d["at"]) or now - WEEK, reverse=True)
    if member:
        _for_member(viewer, rows, working, stuck, done_week, plan, plans_open, last_update)
    config = registry.integration(iid)
    return {"integration_id": iid, "profile_key": pkey, "name": name,
            "company": integ["display_name"] if integ else config["display_name"],
            "runtime_kind": config["runtime_kind"], "role": config.get("role"),
            "webhook": await _webhook_block(conn, registry, iid, integ) if config["runtime_kind"] == "webhook" else None,
            # Release 3.9: a Pond agent's card links to its page and shows whether it is paused
            "pond": {"agent_id": pkey, "status": registry.pond_status(pkey)} if iid == POND else None,
            **ind, "working_on": working[:WORKING_ROWS], "plan_today": plan, "plans_open": plans_open,
            "stuck": stuck, "last_update": last_update, "done_week": done_week}


def _others_calendar(viewer: scope.Viewer, task: dict) -> bool:
    """Final fix M-5: the task was written after reading the calendar of someone other than this viewer."""
    owners = agent_tools.calendar_owners(task.get("outside_sources"), task.get("owner_user_id"))
    return any(o != str(viewer.user_id).lower() for o in owners)


def shown_title(viewer: scope.Viewer, task: dict) -> str:
    """An item's title as this viewer may see it: an outside-hosted member sees it only when it is the app's own title
    of a fixed request that names no lead (tasks.request_kind); every other title (the orchestrator's or the owner's words, a lead's
    name) is scope.HIDDEN. Final fix M-5: a member sees worker.MARKED_TITLE for a task written after reading someone
    else's calendar (the spec's member anti-goal); its own calendar's task keeps its title."""
    if not viewer.outside_hosted:
        if not viewer.is_owner and _others_calendar(viewer, task):
            return worker.MARKED_TITLE
        return task["title"] or ""
    kind = task.get("request_kind")
    return task["title"] or "" if kind in policy.REQUEST_KINDS and kind not in policy.LEAD_KINDS else scope.HIDDEN


def _member_wording(entry: dict) -> None:
    """A member reads a neutral line for an owner's tap ("Confirmed done", never "You ...") and "not sent" instead of
    the worker's own reconciliation note for a message that was never sent."""
    if entry.get("line") in MEMBER_LINES:
        entry["line"] = MEMBER_LINES[entry["line"]]
    if entry.get("delivered") is False:
        if "delivered_reason" in entry:
            entry["delivered_reason"] = MEMBER_NOT_SENT
    stage = (entry.get("stages") or {}).get("delivered")
    if stage and stage.get("done") is False and stage.get("reason"):
        stage["reason"] = MEMBER_NOT_SENT


def _for_member(viewer: scope.Viewer, rows, working, stuck, done_week, plan, plans_open, last_update) -> None:
    """Make a card's lists read only for a member, in place: who asked, no action fields, neutral wording
    (_member_wording), and for an outside-hosted member no owner- or agent-written text (titles by shown_title, no
    excerpts, plan item text hidden)."""
    by_id = {str(t["id"]): t for t in rows}
    outside = viewer.outside_hosted
    for entry in working + stuck + done_week:
        t = by_id.get(entry["task_id"], {})
        entry["asked_by"] = t.get("asked_by")
        for k in ACTION_FIELDS:
            entry.pop(k, None)
        _member_wording(entry)
        if outside:
            entry["title"] = shown_title(viewer, t) if entry.get("n") is None else TEXT_HIDDEN
            if "reply_excerpt_untrusted" in entry:
                entry["reply_excerpt_untrusted"] = None
        elif t and entry.get("n") is None and _others_calendar(viewer, t):
            entry["title"] = worker.MARKED_TITLE
    for p in ([plan] if plan else []) + plans_open:
        t = by_id.get(p["task_id"], {})
        p["asked_by"] = t.get("asked_by")
        for k in ACTION_FIELDS:
            p.pop(k, None)
        _member_wording(p)
        for i in p["items"]:
            _member_wording(i)
        if outside:
            p["title"] = shown_title(viewer, t)
            for i in p["items"]:
                i["text"] = TEXT_HIDDEN
        elif t and _others_calendar(viewer, t):
            p["title"] = worker.MARKED_TITLE
    if outside:
        last_update["excerpt_untrusted"] = None


# Task 11: why a webhook agent's address check was refused (the probe's or a send's address rule), in the server's
# words. Never the URL, host or secret: the operator fixes the address in config.
ADDRESS_REFUSED = {"title": "Check refused: address not allowed",
                   "text": "The webhook address is not on this tailnet and its host is not in the allowed public "
                           "hosts list. Fix it in the integrations config."}


async def _webhook_block(conn, registry, iid: str, integ: dict | None) -> dict:
    """A webhook agent's extra board fields (spec 17.0a, Task 11): its latest Test connection, whether replies come
    in on the public host, and why its address was refused, if it was. Never the URL, a header or a secret."""
    from .api import hook_routes  # the continuity test lives with the reply route (Task 10)
    return {"continuity": await hook_routes.continuity(conn, registry, iid),
            "reply_public": bool((registry.integration(iid).get("webhook") or {}).get("reply_public")),
            "refused": ADDRESS_REFUSED if integ and integ.get("last_error_class") == "base_url_refused" else None}


async def build(conn, registry, viewer: scope.Viewer, now: datetime, *, mine: bool = False) -> dict:
    """GET /api/v2/board: one card per main agent (Registry.main_agents(); the planner agent joins as one more) and the Overview
    counts ("3 online · 2 can send · 3 plans approved"). An owner sees their own instructions (with mine=1 only the
    agents of their saved ventures); a member only the agents of their ventures, read only, with every owner's
    instructions to them (agent_card)."""
    mains = sorted((m for m in registry.main_agents().values() if scope.agent_shown(viewer, *m, mine=mine)),
                   key=lambda m: registry.display_name(*m).lower())
    user_id = viewer.user_id if viewer.is_owner else None
    ids = [iid for iid, _ in mains]
    integs = {r["id"]: r for r in await (await conn.execute(
        "select * from integrations where id = any(%s)", (ids,))).fetchall()}
    profiles = {(r["integration_id"], r["profile_key"]): r["connectivity"] for r in await (await conn.execute(
        "select integration_id, profile_key, connectivity from profiles where integration_id = any(%s)",
        (ids,))).fetchall()}
    agents = [await agent_card(conn, registry, user_id, iid, pkey, integs.get(iid), profiles.get((iid, pkey)), now,
                               viewer=viewer) for iid, pkey in mains]
    return {"now": now.isoformat(), "labels": list(LABELS), "mine_hint": scope.mine_hint(viewer, mine),
            "counts": {"agents": len(agents),
                       "online": sum(1 for a in agents if a["online"]["state"] == "online"),
                       "can_send": sum(1 for a in agents if a["can_send"]["ok"]),
                       "plans_approved": sum(1 for a in agents if a["authorized"]["plan_today"] == "approved")},
            "agents": agents}


# --- The owner's taps --------------------------------------------------------------------------------------------------

class BoardError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


async def _own_instruction(conn, user_id, task_id) -> dict:
    t = await (await conn.execute(
        """select t.*, c.device_id as command_device_id, c.session_key, c.state as command_state,
                  c.updated_at as command_updated_at, c.reconciliation as command_reconciliation
           from tasks t left join message_commands c on c.id = t.message_command_id
           where t.id = %s and t.owner_user_id = %s and t.origin = 'orchestrator' and t.nudge_of is null
           for update of t""", (task_id, user_id))).fetchone()
    if not t:
        raise BoardError(404, "task not found")  # someone else's, a proposal-era task or a status check: not found
    return t


async def confirm(conn, principal, task_id: UUID, done: bool, item: int | None) -> dict:
    """The owner's Confirm done / Not done (spec 15.3): the only path to "confirmed" and the only writer of by 'owner'. An
    app route behind the owner's session; there is no tool for it."""
    t = await _own_instruction(conn, principal.user_id, task_id)
    now = datetime.now(UTC)
    if item is not None:
        items = t["items"]
        if items is None or not any(i.get("n") == item for i in items):
            raise BoardError(404, "no such item on this task")
        stamp = now.isoformat()
        def mark(i: dict) -> dict:
            # What the agent reported stays its own stage (spec 15.3): copied before by becomes owner.
            kept = {"reported_status": i.get("status"), "reported_at": i.get("at")} if i.get("by") == "agent" else {}
            return {**i, **kept, "status": "done" if done else "blocked", "by": "owner", "at": stamp,
                    "confirmed_at": stamp if done else None}
        items = [mark(i) if i.get("n") == item else i for i in items]
        await conn.execute("update tasks set items = %s, updated_at = now() where id = %s",
                           (json.dumps(items), task_id))
    else:
        if t["items"] is not None:
            raise BoardError(422, "a morning plan is confirmed item by item: pass item")
        # What the agent reported (its reply, or its done/stuck) is kept before done_by becomes owner.
        state, by = t["tracker_state"], status_by(t)
        if state == "replied" or (state in ("done", "stuck") and by == "agent"):
            at = t["command_updated_at"] if t["command_state"] == "acknowledged" else t["updated_at"]
            await conn.execute("update tasks set reported_state = %s, reported_at = %s where id = %s",
                               (state, at, task_id))
        if done:
            await conn.execute(
                """update tasks set tracker_state = 'done', done_by = 'owner', confirmed_at = now(),
                       stuck_reason = null, verification_status = 'verified', decided_at = now(), updated_at = now() where id = %s""",
                (task_id,))
        else:
            await conn.execute(
                """update tasks set tracker_state = 'stuck', done_by = 'owner', confirmed_at = null, stuck_reason = %s,
                       updated_at = now() where id = %s""", (NOT_DONE_REASON, task_id))
    if item is None:  # a member of the agent's venture hears that its board changed (never what)
        await worker.notify_members(conn, None, t["integration_id"], t["profile_key"], task_id,
                                    "done" if done else "stuck")
    await audit.record(conn, action="tracker.confirm", outcome="done" if done else "not_done",
                       actor_user_id=principal.user_id, device_id=principal.device_id,
                       integration_id=t["integration_id"], profile_key=t["profile_key"], target=str(task_id),
                       detail={"item": item} if item is not None else None)
    return {"ok": True, "task_id": str(task_id), "item": item, "done": done, "by": "owner"}


ASK_TITLE = "Status check (you asked): "
NO_CONVERSATION = "no conversation to send a status check into yet"
RUN_OPEN = "its run is still open, so no status check was sent"


async def ask_status(conn, registry, principal, task_id: UUID) -> dict:
    """The owner's Ask for status (spec 15.2): the fixed task_status request (plan_status with the open numbers for a
    morning plan), into the instruction's own conversation when it has one. The same gates as request_from_agent
    (send_state's gate, the hard rules, DAILY_AGENT_CAP: it counts toward the cap); a busy agent gets it when free."""
    t = await _own_instruction(conn, principal.user_id, task_id)
    iid, pkey = t["integration_id"], t["profile_key"]
    if iid not in registry.integration_ids() or not registry.is_main(iid, pkey):
        raise BoardError(404, "task not found")
    name = registry.display_name(iid, pkey)
    if t["items"] is not None:
        numbers = [i["n"] for i in t["items"] if i.get("status") != "done"]
        if not numbers:
            raise BoardError(409, "every item of this plan is done; nothing to ask about")
        message = policy.render_request("plan_status", {"items": numbers})
    else:
        message = policy.render_request("task_status")
    keyed = registry.keyed(iid)  # OpenClaw and Pond: the task's own key agent:main:uacc-<task id>
    session_key = f"agent:main:uacc-{t['id']}" if keyed and t["session_key"] == f"agent:main:uacc-{t['id']}" \
        else None
    # The sweep's own guards (worker.tracker_sweep, the evening run): a status check goes only into the
    # instruction's own conversation, and never while its run is still open.
    if not (bool(session_key) if keyed else t["session_id"] is not None):
        raise BoardError(409, NO_CONVERSATION)
    if worker.run_open(t["command_state"], t["command_updated_at"], t["command_reconciliation"]):
        raise BoardError(409, RUN_OPEN)
    title = f"{ASK_TITLE}{t['title'] or 'instruction'}"[:120]
    await conn.execute("select pg_advisory_xact_lock(hashtext(%s))",  # shared with _open_gates and cards
                       (lock_key(iid, pkey),))
    state = await agent_tools.send_state(conn, registry, iid, pkey)
    if err := agent_tools.gate_error(state, name):
        raise BoardError(409, err)
    terms = await agent_tools.load_personal_terms(conn, principal.user_id)  # TermsUnreadable: nothing sent
    kind = registry.runtime_kind(iid)  # a webhook agent also gets the outside_hosted rule (spec 17.0a)
    lead = await agent_tools.outside_terms(conn, registry, iid)  # Release 3.4: lead names (spec 18.0)
    if codes := (policy.agent_rule_violations(kind, f"{title}\n{message}", [], lead) or
                 policy.agent_rule_violations(kind, f"{title}\n{message}", terms, lead)):
        await audit.record(conn, action="orchestrator.blocked", outcome="blocked", actor_user_id=principal.user_id,
                           device_id=principal.device_id, integration_id=iid, profile_key=pkey, target=str(task_id),
                           detail={"codes": codes, "via": "board"})
        raise BoardError(409, f"this request carries {', '.join(codes)}; nothing was sent")
    try:
        await agent_tools._check_cap(conn, iid, pkey, name)
    except agent_tools.ToolError as exc:
        raise BoardError(429, f"{exc}; nothing was sent") from None
    new_id = await agent_tools.send_internal_instruction(
        conn, registry, user_id=principal.user_id, device_id=principal.device_id, thread_id=t["thread_id"],
        integration_id=iid, profile_key=pkey, title=title, message=message, nudge_count=1, nudge_of=t["id"],
        session_id=None if keyed else t["session_id"], session_key=session_key)
    await conn.execute("update tasks set owner_ask = true where id = %s", (new_id,))
    # The owner's ask is a nudge of the original too: the board's "nudged n" counts it and the sweep sends no second check.
    # A 'sent' one restarts the sweep's 2 h wait (then it goes stuck, "no reply after a status check"); a stuck one
    # keeps its "stuck since".
    await conn.execute("update tasks set nudge_count = nudge_count + 1, updated_at = case when tracker_state = 'sent' "
                       "then now() else updated_at end where id = %s", (t["id"],))
    await audit.record(conn, action="orchestrator.request", outcome="sent", actor_user_id=principal.user_id,
                       device_id=principal.device_id, integration_id=iid, profile_key=pkey, target=str(new_id),
                       detail={"kind": "plan_status" if t["items"] is not None else "task_status", "via": "board",
                               "task": str(task_id)})
    after = await agent_tools.send_state(conn, registry, iid, pkey)
    return {"sent": True, "task_id": str(new_id), "of": str(task_id),
            "can_send": {k: after[k] for k in ("ok", "code", "reason", "sent_today", "cap", "busy_since")}}
