"""Catch me up (spec 14.2): what changed since the owner last looked and what waits for them, from stored data only (no
model call, so it is instant and free).

Each section is a list of providers: `async provider(w: Window) -> list[dict]`. A "changed" item has kind, id, title
and `at` (when it happened, aware datetime); a "waiting" item has kind, id, title and `age_s` (or `at`, from which
the age is computed). Any other keys (agent, thread_id, expires_in_s, ...) are passed through. Task 3 adds mail by
appending a provider to CHANGED_PROVIDERS / WAITING_PROVIDERS; nothing here needs editing for that.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Awaitable, Callable
from uuid import UUID

FIRST_LOOK = timedelta(hours=24)  # never looked before: what changed in the last day
PER_PROVIDER = 20


@dataclass
class Window:
    conn: object
    user_id: UUID
    since: datetime
    now: datetime
    registry: object

    def agent(self, integration_id, profile_key) -> str | None:
        if not integration_id:
            return None
        return self.registry.display_name(integration_id, profile_key)


Provider = Callable[[Window], Awaitable[list[dict]]]

TRACKER_CHANGES = {"replied": "agent_reply", "done": "tracker_done", "stuck": "tracker_stuck"}


def board_link(task_id, n: int | None = None) -> str:
    """The deep link into the board (Agents tab) for one instruction, or one item of a morning plan."""
    return f"#agents?item={task_id}" + (f"&n={n}" if n is not None else "")


def _tracker_line(r: dict, agent: str | None) -> tuple[str | None, str]:
    """(by, the line as said everywhere): an agent's "done" is "<Agent> reports done" until the owner confirms."""
    from .agent_tools import status_by  # agent_tools imports mail, which imports this module: keep it lazy
    from .board import status_line

    by = status_by(r)
    title = r["title"] or "an instruction"
    who = agent or "The agent"
    state = r["tracker_state"]
    if state == "replied":
        return by, f"{who} replied: {title}"
    if state == "done":
        return by, f"{status_line(who, 'done', by) or who + ' reports done'}: {title}"
    if by == "owner":
        return by, f"You marked not done: {title}"
    return by, f"{who} stuck: {title}"


async def tracker_changes(w: Window) -> list[dict]:
    """Agent replies and tracker items marked done or stuck since the last look (one item per task: its current
    state). Titles only, never the agent's reply text. Release 3.1: each carries who said so (`by`, `label`), the
    line in the board's wording ("Atlas reports done: ...") and a deep link to the board."""
    from .board import label_for

    rows = await (await w.conn.execute(
        """select id, title, integration_id, profile_key, tracker_state, done_by, updated_at, thread_id from tasks
           where owner_user_id = %s and origin = 'orchestrator' and tracker_state in ('replied', 'done', 'stuck')
             and coalesce(request_kind, '') not in ('session_round', 'session_summary')
             and updated_at > %s and updated_at <= %s
           order by updated_at desc limit %s""", (w.user_id, w.since, w.now, PER_PROVIDER))).fetchall()
    out = []
    for r in rows:
        agent = w.agent(r["integration_id"], r["profile_key"])
        by, line = _tracker_line(r, agent)
        out.append({"kind": TRACKER_CHANGES[r["tracker_state"]], "id": str(r["id"]), "title": r["title"] or "",
                    "at": r["updated_at"], "agent": agent, "by": by, "label": label_for(by), "line": line,
                    "link": board_link(r["id"]), "thread_id": str(r["thread_id"]) if r["thread_id"] else None})
    return out


async def plan_reports(w: Window) -> list[dict]:
    """Morning plan items whose status changed since the last look: an agent's word ("Atlas reports done: <item>")
    or the owner's own tap. Item text is owner-approved; never the agent's reply."""
    from datetime import datetime as _dt

    from .board import label_for, status_line

    rows = await (await w.conn.execute(
        """select id, integration_id, profile_key, items, thread_id from tasks
           where owner_user_id = %s and items is not null and nudge_of is null and updated_at > %s
           order by updated_at desc limit %s""", (w.user_id, w.since, PER_PROVIDER))).fetchall()
    out = []
    for r in rows:
        agent = w.agent(r["integration_id"], r["profile_key"]) or "The agent"
        for i in r["items"]:
            try:
                at = _dt.fromisoformat(i["at"]) if i.get("at") else None
            except (TypeError, ValueError):
                at = None
            if not at or not (w.since < at <= w.now) or i.get("status") not in ("done", "blocked", "in_progress"):
                continue
            by = i.get("by")
            line = status_line(agent, i["status"], by) or f"{agent} reports {i['status']}"
            out.append({"kind": "plan_item", "id": str(r["id"]), "n": i.get("n"), "title": i.get("text") or "",
                        "status": i["status"], "at": at, "agent": agent, "by": by, "label": label_for(by),
                        "line": f"{line}: {i.get('text') or ''}", "link": board_link(r["id"], i.get("n")),
                        "thread_id": str(r["thread_id"]) if r["thread_id"] else None})
    return out[:PER_PROVIDER]


async def new_documents(w: Window) -> list[dict]:
    rows = await (await w.conn.execute(
        """select id, title, source, created_at from documents
           where user_id = %s and deleted_at is null and created_at > %s and created_at <= %s
           order by created_at desc limit %s""", (w.user_id, w.since, w.now, PER_PROVIDER))).fetchall()
    return [{"kind": "document", "id": str(r["id"]), "title": r["title"], "at": r["created_at"],
             "source": r["source"]} for r in rows]


DELIVERY_LINES = {"file_ready": "Ready: {title}", "file_saved": "Saved to your Drive: {title}",
                  "file_wait": "Waiting for your tap: {title}"}


async def deliveries(w: Window) -> list[dict]:
    """Release 3.10 Task 9: the viewer's own handed-over files made or saved since the last look: saved ("Saved to
    your Drive: <title>"), waiting for the tap (marked, or a failed save: "Waiting for your tap: <title>"), or else
    ready ("Ready: <title>"). The title only, never the file; the Drive link only on a saved one."""
    rows = await (await w.conn.execute(
        """select id, agent_id, title, kind, status, marked, drive_link, created_at, saved_at from pond_deliveries
           where owner_user_id = %s and ((created_at > %s and created_at <= %s) or (saved_at > %s and saved_at <= %s))
           order by greatest(created_at, coalesce(saved_at, created_at)) desc limit %s""",
        (w.user_id, w.since, w.now, w.since, w.now, PER_PROVIDER))).fetchall()
    out = []
    for r in rows:
        if r["status"] == "saved":
            kind, at = "file_saved", r["saved_at"]
        elif r["status"] == "failed" or (r["status"] == "ready" and r["marked"]):
            kind, at = "file_wait", r["created_at"]
        else:
            kind, at = "file_ready", r["created_at"]
        item = {"kind": kind, "id": str(r["id"]), "title": r["title"], "at": at, "file_kind": r["kind"],
                "line": DELIVERY_LINES[kind].format(title=r["title"]),
                "link": {"screen": "agents", "pond": str(r["agent_id"]), "tab": "files", "delivery": str(r["id"])}}
        if kind == "file_saved" and r["drive_link"]:
            item["drive_link"] = r["drive_link"]
        out.append(item)
    return out


async def open_cards(w: Window) -> list[dict]:
    """Open cards that are not snoozed (the Decisions list)."""
    rows = await decision_rows(w.conn, w.user_id, w.now, PER_PROVIDER)
    return [{"kind": "card", "card_kind": r["kind"], "id": str(r["id"]), "title": r["title"], "at": r["created_at"],
             "expires_in_s": max(0, int((r["expires_at"] - w.now).total_seconds())),
             "agent": w.agent(r["integration_id"], r["profile_key"]),
             "thread_id": str(r["thread_id"]) if r["thread_id"] else None} for r in rows]


async def stuck_items(w: Window) -> list[dict]:
    """Stuck tracker items that are not snoozed; age = since it last changed (when it got stuck)."""
    rows = await (await w.conn.execute(
        """select id, title, integration_id, profile_key, updated_at, thread_id, stuck_reason, nudge_count from tasks
           where owner_user_id = %s and origin = 'orchestrator' and tracker_state = 'stuck' and nudge_of is null
             and (snoozed_until is null or snoozed_until <= %s)
           order by updated_at limit %s""", (w.user_id, w.now, PER_PROVIDER))).fetchall()
    return [{"kind": "tracker_stuck", "id": str(r["id"]), "title": r["title"] or "", "at": r["updated_at"],
             "agent": w.agent(r["integration_id"], r["profile_key"]), "reason": r["stuck_reason"],
             "nudges": r["nudge_count"], "link": board_link(r["id"]),
             "line": f"{w.agent(r['integration_id'], r['profile_key']) or 'The agent'} stuck: {r['title'] or ''}",
             "thread_id": str(r["thread_id"]) if r["thread_id"] else None} for r in rows]


async def reported_done(w: Window) -> list[dict]:
    """Waiting for the owner: what an agent reports done that only they can confirm (Confirm done on the board)."""
    from datetime import datetime as _dt

    rows = await (await w.conn.execute(
        """select id, title, integration_id, profile_key, items, tracker_state, done_by, updated_at, thread_id
           from tasks where owner_user_id = %s and origin = 'orchestrator' and nudge_of is null
             and (snoozed_until is null or snoozed_until <= %s) and updated_at > %s - interval '7 days'
             and ((tracker_state = 'done' and coalesce(done_by, 'agent') <> 'owner') or items is not null)
             and coalesce(request_kind, '') not in ('connection_test', 'session_round', 'session_summary')
           order by updated_at limit 50""", (w.user_id, w.now, w.now))).fetchall()
    out = []
    for r in rows:
        agent = w.agent(r["integration_id"], r["profile_key"]) or "The agent"
        if r["items"] is None:
            out.append({"kind": "reported_done", "id": str(r["id"]), "n": None, "title": r["title"] or "",
                        "at": r["updated_at"], "agent": agent, "by": "agent", "label": "AGENT-REPORTED",
                        "line": f"{agent} reports done: {r['title'] or ''}", "link": board_link(r["id"]),
                        "thread_id": str(r["thread_id"]) if r["thread_id"] else None})
            continue
        for i in r["items"]:
            if i.get("status") != "done" or i.get("by") == "owner":
                continue
            try:
                at = _dt.fromisoformat(i["at"]) if i.get("at") else r["updated_at"]
            except (TypeError, ValueError):
                at = r["updated_at"]
            out.append({"kind": "reported_done", "id": str(r["id"]), "n": i.get("n"), "title": i.get("text") or "",
                        "at": at, "agent": agent, "by": i.get("by") or "agent", "label": "AGENT-REPORTED",
                        "line": f"{agent} reports done: {i.get('text') or ''}", "link": board_link(r["id"], i.get("n")),
                        "thread_id": str(r["thread_id"]) if r["thread_id"] else None})
    return out[:PER_PROVIDER]


async def due_reminders(w: Window) -> list[dict]:
    rows = await (await w.conn.execute(
        """select id, text, due_at, snoozed_until, coalesce(snoozed_until, due_at) as at, thread_id from reminders
           where user_id = %s and status = 'open' and coalesce(snoozed_until, due_at) <= %s
           order by coalesce(snoozed_until, due_at) limit %s""", (w.user_id, w.now, PER_PROVIDER))).fetchall()
    return [{"kind": "reminder", "id": str(r["id"]), "title": r["text"], "at": r["at"], "due_at": r["at"],
             "thread_id": str(r["thread_id"]) if r["thread_id"] else None} for r in rows]


async def stale_leads(w: Window) -> list[dict]:
    """Release 3.4 (spec 18.1), owners only: one line when active leads have had no contact (mail or an agent's
    reply; else since they were saved) for 5+ days. A count, never a name."""
    from . import leads  # leads imports scope; keep the catch-me-up import graph flat

    role = await (await w.conn.execute("select role from users where id = %s", (w.user_id,))).fetchone()
    if not role or role["role"] != "owner":
        return []
    n = await leads.stale_count(w.conn, w.now, leads.STALE_DAYS)
    if n < 1:
        return []
    line = f"{n} lead{'' if n == 1 else 's'}, no contact in {leads.STALE_DAYS}+ days"
    return [{"kind": "stale_leads", "id": "stale_leads", "title": line, "line": line, "count": n, "age_s": 0,
             "link": {"tab": "leads", "stale": leads.STALE_DAYS}}]


CHANGED_PROVIDERS: list[Provider] = [tracker_changes, plan_reports, new_documents, deliveries]
WAITING_PROVIDERS: list[Provider] = [open_cards, stuck_items, reported_done, due_reminders, stale_leads]


async def decision_rows(conn, user_id: UUID, now: datetime, limit: int = 100) -> list[dict]:
    """Open, unexpired, unsnoozed cards of every kind, oldest first."""
    return await (await conn.execute(
        """select * from proposals where user_id = %s and status = 'proposed' and expires_at > %s
               and (snoozed_until is null or snoozed_until <= %s)
           order by created_at, id limit %s""", (user_id, now, now, limit))).fetchall()


async def decision_count(conn, user_id: UUID, now: datetime) -> int:
    """The badge, and the Decisions header (release 3.1, spec 14.2 + 15.3): open unsnoozed cards (decision_rows
    without its limit) plus what the screen lists from the board: unsnoozed stuck instructions and unsnoozed items an
    agent reports done that the owner has not confirmed. board_waiting_count mirrors the board's own windows."""
    cards = (await (await conn.execute(
        """select count(*) as n from proposals where user_id = %s and status = 'proposed' and expires_at > %s
               and (snoozed_until is null or snoozed_until <= %s)""", (user_id, now, now))).fetchone())["n"]
    return cards + await board_waiting_count(conn, user_id, now)


async def board_waiting_count(conn, user_id: UUID, now: datetime) -> int:
    """Stuck instructions, instructions an agent reports done (the board's Working on: last 7 days, not the owner's), and
    plan items an agent reports done (the board's plan for today and its plans_open: other plans of the last 7
    days), all unsnoozed."""
    from .timeutil import local_date

    rows = (await (await conn.execute(
        """select count(*) filter (where tracker_state = 'stuck') as stuck,
                  count(*) filter (where tracker_state = 'done' and coalesce(done_by, 'agent') <> 'owner'
                                   and updated_at > %s - interval '7 days') as done
           from tasks where owner_user_id = %s and origin = 'orchestrator' and nudge_of is null and items is null
             and coalesce(request_kind, '') not in ('connection_test', 'session_round', 'session_summary')
             and (snoozed_until is null or snoozed_until <= %s)""", (now, user_id, now))).fetchone())
    # Every plan the board shows: each agent's plan for today, and any other plan touched in the last 7 days (the
    # board's plans_open, as reported_done lists them); only items an agent reports done count.
    plans = await (await conn.execute(
        """select items, snoozed_until from tasks
           where owner_user_id = %s and origin = 'orchestrator' and nudge_of is null and items is not null
             and (updated_at > %s - interval '7 days' or plan_date = %s)""",
        (user_id, now, local_date(now)))).fetchall()
    items = sum(1 for p in plans if not p["snoozed_until"] or p["snoozed_until"] <= now
                for i in p["items"] if i.get("status") == "done" and i.get("by") == "agent")
    return rows["stuck"] + rows["done"] + items


async def snoozed_rows(conn, user_id: UUID, now: datetime, limit: int = 50) -> list[dict]:
    """Open, unexpired cards still inside their snooze (Decisions' "Show snoozed"), soonest back first."""
    return await (await conn.execute(
        """select * from proposals where user_id = %s and status = 'proposed' and expires_at > %s
               and snoozed_until > %s
           order by snoozed_until, id limit %s""", (user_id, now, now, limit))).fetchall()


async def ask_again_rows(conn, user_id: UUID, now: datetime, limit: int = 50) -> list[dict]:
    """Cards snoozed past their expiry whose snooze has ended: shown as "Expired: ask again" until cleared."""
    return await (await conn.execute(
        """select * from proposals where user_id = %s and status = 'expired' and snoozed_until is not null
               and snoozed_until >= expires_at and snoozed_until <= %s
           order by snoozed_until, id limit %s""", (user_id, now, limit))).fetchall()


async def last_seen(conn, user_id: UUID, now: datetime) -> datetime:
    row = await (await conn.execute("select last_seen_at from catchup_seen where user_id = %s",
                                    (user_id,))).fetchone()
    return row["last_seen_at"] if row else now - FIRST_LOOK


async def mark_seen(conn, user_id: UUID, now: datetime) -> datetime:
    """Move the person's last look to now (never backwards)."""
    row = await (await conn.execute(
        """insert into catchup_seen (user_id, last_seen_at) values (%s, %s)
           on conflict (user_id) do update set last_seen_at = greatest(catchup_seen.last_seen_at, excluded.last_seen_at)
           returning last_seen_at""", (user_id, now))).fetchone()
    return row["last_seen_at"]


def _aged(item: dict, now: datetime) -> dict:
    out = dict(item)
    at = out.get("at")
    if isinstance(at, datetime):
        out.setdefault("age_s", max(0, int((now - at).total_seconds())))
        out["at"] = at.isoformat()
    for k, v in list(out.items()):
        if isinstance(v, datetime):
            out[k] = v.isoformat()
    out.setdefault("age_s", 0)
    return out


async def build(conn, user_id: UUID, now: datetime, registry) -> dict:
    """{since, now, changed: newest first, waiting: oldest first}."""
    since = await last_seen(conn, user_id, now)
    w = Window(conn, user_id, since, now, registry)
    changed = [_aged(i, now) for p in CHANGED_PROVIDERS for i in await p(w)]
    waiting = [_aged(i, now) for p in WAITING_PROVIDERS for i in await p(w)]
    changed.sort(key=lambda i: i["age_s"])
    waiting.sort(key=lambda i: -i["age_s"])
    return {"since": since.isoformat(), "now": now.isoformat(), "changed": changed, "waiting": waiting}
