"""/api/v2/weeks (the Review screen, "Week", Release 3.3 Task 7): the Friday scorecard, what the planner reports (or the orchestrator in
its place), next week's plan, the Weekly plan card's state and the owner's notes, per owner and week.

- The current week's scorecard is counted live to now (weekly.scorecard, no model) until the Friday run stores its
  snapshot; from then on (Task 7 ruling b), and for every past week, the screen shows that stored snapshot. A past
  week with no review row is a 404, so is a week that has not begun.
- Item text is shown the way the scorecard document shows it: an item holding an address, a link, a phone number or
  an amount is "text left out". The stored scorecard JSON never leaves this module as it is.
- The assessment is untrusted text: the planner's words come out of their <agent_content> wrapper unescaped once (the screen
  renders them as plain text, never HTML) and carry AGENT-REPORTED; the orchestrator's stand-in carries the orchestrator label. Amounts,
  email addresses and phone numbers in it are "(left out)" (weekly.mask_untrusted).
- A planned item carries no trust label here: OWNER-CONFIRMED on the screen means confirmed done.
- Owners read their own weeks (mine=1: only the ventures of their saved filter); only owners write notes. Nothing
  here is a Chat or connector tool.
- A member (Release 3.4, spec 18.4) reads the weeks any owner has a review for, one owner's week at a time: the
  scorecard rows of their own ventures and next week's plan for their ventures; never the planner's assessment (it covers
  every venture), the card, the notes, the orchestrator's links or another venture's row. An outside-hosted member gets no item
  text.
"""
import html
import json
import re
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import documents, instance, memvault, policy, scope, weekly
from ..auth import Principal
from ..timeutil import to_local
from .deps import owner, signed_in

router = APIRouter(prefix="/api/v2/weeks")

LEFT_OUT = "(text left out: it holds contact details or an amount)"
TEXT_HIDDEN = "Item (text hidden)"  # an outside-hosted member's view of any item text
PLANNER_LABEL, ORCH_LABEL = "AGENT-REPORTED", "ORCHESTRATOR"  # the trust label of the orchestrator's own text
_WRAPPED = re.compile(r"<agent_content>(.*)</agent_content>", re.S)
_CITE = re.compile(r"\s?\[[A-Z]:[0-9a-f-]{8,}\]")
_REASON = re.compile(r"is not available \((.+?)\), so you draft")


def _now() -> datetime:
    return datetime.now(UTC)


def notes_title(week: date) -> str:
    return f"Notes, week of {policy.day_label(week)}"


def _shown(text) -> str:
    text = str(text or "")
    return LEFT_OUT if weekly.withheld(text) else text


def _iso(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _monday(raw: str) -> date:
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        raise HTTPException(422, "week_start is a date (YYYY-MM-DD)") from None
    if weekly.week_start(day) != day:
        raise HTTPException(422, "week_start is a Monday")
    return day


async def _review(conn, user_id, week: date) -> dict | None:
    return await (await conn.execute(
        "select * from weekly_reviews where user_id = %s and week_start = %s", (user_id, week))).fetchone()


def _card_state(row: dict | None) -> dict | None:
    if not row:
        return None
    status = row["status"]
    if status == "proposed" and row["expires_at"] <= _now():  # read before the lazy sweep ran
        status = "expired"
    return {"id": str(row["id"]), "status": status, "expires_at": _iso(row["expires_at"]),
            "decided_at": _iso(row["decided_at"])}


async def _card(conn, user_id, card_id) -> dict | None:
    if not card_id:
        return None
    return _card_state(await (await conn.execute(
        "select id, status, expires_at, decided_at from proposals where id = %s and user_id = %s",
        (card_id, user_id))).fetchone())


def _planner_text(answer: str) -> str:
    """The planner's words from the stored app turn: the <agent_content> wrapper's inner text, unescaped once."""
    m = _WRAPPED.search(answer or "")
    return html.unescape(m.group(1)).strip() if m else ""


async def _assessment(conn, user_id, review: dict | None) -> dict | None:
    if not review or not review["assessment_turn_id"]:
        return None
    turn = await (await conn.execute(
        """select id, model, question, answer, created_at, thread_id from orchestrator_turns
           where id = %s and user_id = %s""", (review["assessment_turn_id"], user_id))).fetchone()
    if not turn:
        return None
    by_planner = turn["model"] == "app"  # the app's own turn holds the planner's reply; the orchestrator's turn is a model's
    reason = None if by_planner else (m.group(1) if (m := _REASON.search(turn["question"] or "")) else None)
    text = _planner_text(turn["answer"]) if by_planner else _CITE.sub("", turn["answer"] or "").strip()
    return {"drafted_by": "planner" if by_planner else "loki", "text_untrusted": weekly.mask_untrusted(text),
            "label": PLANNER_LABEL if by_planner else ORCH_LABEL, "turn_id": str(turn["id"]), "at": _iso(turn["created_at"]),
            "thread_id": str(turn["thread_id"]) if turn["thread_id"] else None, "reason": reason}


async def _mapping(conn, registry, venture_ids: list[str], with_addresses: bool) -> dict[str, dict]:
    """Who each venture maps now: agent names, and (owners only) mail addresses."""
    rows = await (await conn.execute(
        "select id, agent_keys, mail_addresses from ventures where id = any(%s)",
        ([UUID(v) for v in venture_ids],))).fetchall()
    out = {}
    for r in rows:
        agents = [registry.display_name(*k.split(":", 1)) for k in r["agent_keys"] if ":" in k]
        out[str(r["id"])] = {"agents": agents, "addresses": list(r["mail_addresses"]) if with_addresses else [],
                             "mail_accounts": len(r["mail_addresses"])}
    return out


async def _scorecard_view(conn, registry, card: dict, *, with_addresses: bool, viewer: scope.Viewer | None = None,
                          mine: bool = False) -> dict:
    """What the screen needs from a scorecard (live or stored): counts, labels, item numbers, stages, lines, and item
    text redacted like the scorecard document. With `viewer`, only the ventures it is shown (a member's own; an
    owner's saved filter with mine=1); a member gets no unmapped agents or addresses, an outside-hosted one no item
    text."""
    ventures_list = [v for v in card.get("ventures") or []
                     if viewer is None or scope.venture_shown(viewer, v.get("venture_id"), mine=mine)]
    hide = viewer is not None and viewer.outside_hosted
    mapping = await _mapping(conn, registry, [str(v["venture_id"]) for v in ventures_list], with_addresses)
    out = []
    for v in ventures_list:
        vid = str(v["venture_id"])
        m = mapping.get(vid, {"agents": [], "addresses": [], "mail_accounts": 0})
        out.append({"venture_id": vid, "title": str(v["title"]), **m,
                    "metrics": {k: v["metrics"].get(k) for k in weekly.METRICS},
                    "labels": {k: v["labels"].get(k) for k in weekly.METRICS},
                    "items": [{"n": i["n"], "text": TEXT_HIDDEN if hide else _shown(i["text"]), "stage": i["stage"],
                               "label": None if i["stage"] == "planned" else i["label"],
                               "line": str(i["line"])} for i in v.get("items") or []]})
    owner = viewer is None or viewer.is_owner
    unmapped = (card.get("unmapped") or {}) if owner else {}
    # Release 3.7: a shared agent's no-venture tasks are in no venture, so (like unmapped) owners only; a card stored
    # before 3.7 has none
    shared = [{"agent": str(s["agent"]), "agent_key": str(s.get("agent_key") or s["agent"]),
               **{k: int(s.get(k) or 0) for k in weekly.AGENT_METRICS}}
              for s in (card.get("shared") or [])] if owner else []
    return {"until": _iso(card.get("until")), "ventures": out,
            "unmapped": {"agents": list(unmapped.get("agents") or []),
                         "addresses": int(unmapped.get("addresses") or 0)}, "shared": shared}


async def _next_plan(conn, user_id, week: date, viewer: scope.Viewer | None = None, mine: bool = False) -> list[dict]:
    rows = await (await conn.execute(
        """select p.venture_id, v.title, p.version, p.items, p.source, p.approved_at
           from weekly_plans p join ventures v on v.id = p.venture_id
           where p.user_id = %s and p.week_start = %s and p.status = 'active' order by v.position, v.created_at""",
        (user_id, week + timedelta(days=7)))).fetchall()
    hide = viewer is not None and viewer.outside_hosted
    return [{"venture_id": str(r["venture_id"]), "venture": r["title"], "version": r["version"],
             "source": r["source"], "approved_at": _iso(r["approved_at"]),
             "items": [{"n": i["n"], "text": TEXT_HIDDEN if hide else _shown(i["text"])} for i in r["items"]]}
            for r in rows if viewer is None or scope.venture_shown(viewer, r["venture_id"], mine=mine)]


async def _notes(conn, user_id, doc_id) -> dict | None:
    if not doc_id:
        return None
    try:
        doc = await documents.get(conn, user_id, doc_id)
    except documents.DocumentNotFound:
        return None
    return {"id": str(doc["id"]), "title": doc["title"], "updated_at": _iso(doc.get("updated_at")),
            "excerpt": (doc.get("body") or "").strip()[:400]}


@router.get("")
async def list_weeks(request: Request, principal: Principal = Depends(signed_in)):
    if principal.role != "owner":
        return await _member_weeks(request)
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select r.week_start, r.drafted_by, r.card_id, r.scorecard_doc_id, r.scorecard is not null as stored,
                      p.id, p.status, p.expires_at, p.decided_at
               from weekly_reviews r left join proposals p on p.id = r.card_id and p.user_id = r.user_id
               where r.user_id = %s order by r.week_start desc limit 104""", (principal.user_id,))).fetchall()
    return {"current": weekly.week_start(to_local(_now())).isoformat(),
            "weeks": [{"week_start": r["week_start"].isoformat(), "drafted_by": r["drafted_by"],
                       "has_card": r["card_id"] is not None, "stored": r["stored"],
                       "scorecard_doc_id": str(r["scorecard_doc_id"]) if r["scorecard_doc_id"] else None,
                       "card": _card_state(r if r["id"] else None)} for r in rows]}


async def _member_weeks(request: Request) -> dict:
    """A member's week list: every week an owner has a review for, with whose it is."""
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select r.week_start, u.id, u.display_name from weekly_reviews r join users u on u.id = r.user_id
               where u.role = 'owner' order by r.week_start desc, u.display_name, u.id limit 208""")).fetchall()
    return {"current": weekly.week_start(to_local(_now())).isoformat(),
            "weeks": [{"week_start": r["week_start"].isoformat(), "owner": {"id": str(r["id"]), "name": r["display_name"]}}
                      for r in rows]}


async def _card_of(conn, registry, user_id, week: date, current: date, now: datetime, review: dict | None):
    """The week's scorecard and whether it is counted live: ruling b, the Friday run's snapshot, once stored, is the
    week's. None when the run made the row but stored no scorecard (it stopped early); 404 with no review row."""
    stored = bool(review and review["scorecard"])
    live = week == current and not stored
    if live:
        return await weekly.scorecard(conn, registry, user_id, week, now), True
    if stored:
        return (review["scorecard"] if isinstance(review["scorecard"], dict) else json.loads(review["scorecard"])), \
            False
    if review:
        return None, False
    raise HTTPException(404, "no review for that week")


async def _member_week(conn, registry, viewer: scope.Viewer, week: date, current: date, now: datetime,
                       owner_id: UUID | None) -> dict:
    """One owner's week as a member sees it (`owner` is needed when more than one owner has a review that week)."""
    owners = [r["user_id"] for r in await (await conn.execute(
        """select r.user_id from weekly_reviews r join users u on u.id = r.user_id
           where r.week_start = %s and u.role = 'owner' order by r.user_id""", (week,))).fetchall()]
    if owner_id is None:
        if len(owners) > 1:
            raise HTTPException(422, "more than one owner has a review that week: pass owner")
        if not owners:
            raise HTTPException(404, "no review for that week")
        owner_id = owners[0]
    elif owner_id not in owners:
        raise HTTPException(404, "no review for that week")
    review = await _review(conn, owner_id, week)
    card, live = await _card_of(conn, registry, owner_id, week, current, now, review)
    # Ruling (2026-11-12): the planner's free-text assessment covers every venture and cannot be split reliably, so no member
    # sees it; a member gets their ventures' scorecard rows and plan items only.
    return {"week_start": week.isoformat(), "live": live, "owner": str(owner_id),
            "scorecard": await _scorecard_view(conn, registry, card, with_addresses=False, viewer=viewer)
            if card else None,
            "assessment": None, "drafted_by": review["drafted_by"],
            "next_plan": await _next_plan(conn, owner_id, week, viewer)}


@router.get("/{week_start}")
async def get_week(week_start: str, request: Request, owner: UUID | None = None, mine: bool = False,
                   principal: Principal = Depends(signed_in)):
    week = _monday(week_start)
    now = _now()
    current = weekly.week_start(to_local(now))
    if week > current:
        raise HTTPException(404, "that week has not begun")
    registry = request.app.state.registry
    async with request.app.state.pool.connection() as conn:
        viewer = await scope.viewer_for(conn, principal)
        if not viewer.is_owner:
            return await _member_week(conn, registry, viewer, week, current, now, owner)
        review = await _review(conn, principal.user_id, week)
        card, live = await _card_of(conn, registry, principal.user_id, week, current, now, review)
        return {
            "week_start": week.isoformat(), "live": live,
            "scorecard": await _scorecard_view(conn, registry, card, with_addresses=True, viewer=viewer, mine=mine)
            if card else None,
            "assessment": await _assessment(conn, principal.user_id, review),
            "drafted_by": review["drafted_by"] if review else None,
            "next_plan": await _next_plan(conn, principal.user_id, week, viewer, mine),
            "mine_hint": scope.mine_hint(viewer, mine),
            "card": await _card(conn, principal.user_id, review["card_id"] if review else None),
            "thread_id": str(review["thread_id"]) if review and review["thread_id"] else None,
            "scorecard_doc_id": str(review["scorecard_doc_id"]) if review and review["scorecard_doc_id"] else None,
            "notes_doc_id": str(review["notes_doc_id"]) if review and review["notes_doc_id"] else None,
            "notes": await _notes(conn, principal.user_id, review["notes_doc_id"] if review else None),
        }


@router.post("/{week_start}/notes")
async def week_notes(week_start: str, request: Request, principal: Principal = Depends(owner)):
    """The week's notes document ("Notes, week of <Monday>", source app), made once; a deleted one is made again."""
    week = _monday(week_start)
    current = weekly.week_start(to_local(_now()))
    if week > current:
        raise HTTPException(404, "that week has not begun")
    made = False
    async with request.app.state.pool.connection() as conn, conn.transaction():
        if week == current:
            await conn.execute("insert into weekly_reviews (user_id, week_start) values (%s, %s) on conflict do nothing",
                               (principal.user_id, week))
        review = await (await conn.execute(
            "select notes_doc_id from weekly_reviews where user_id = %s and week_start = %s for update",
            (principal.user_id, week))).fetchone()
        if not review:
            raise HTTPException(404, "no review for that week")
        doc_id = review["notes_doc_id"]
        if doc_id is not None:
            try:
                await documents.get(conn, principal.user_id, doc_id)
            except documents.DocumentNotFound:
                doc_id = None
        if doc_id is None:
            doc_id = UUID((await documents.create(conn, principal.user_id, title=notes_title(week), body="",
                                                  source="app", untrusted=False))["id"])
            await conn.execute("update weekly_reviews set notes_doc_id = %s where user_id = %s and week_start = %s",
                               (doc_id, principal.user_id, week))
            made = True
    if made:
        await memvault.hook(request.app.state.pool, principal.user_id, "document", doc_id)  # after the commit
    return {"notes_doc_id": str(doc_id), "created": made}
