"""Ideas (Release 3.4, spec 18.2 and 18.0): one instance-wide list of money ideas (ways to earn, never a figure) and
web-app ideas. Each has a title, one next step, an optional venture and an optional write-up in the saving owner's
Documents, and a status `active | parked | done`.

- No money (18.0): there is no amount column, and an amount in the title or the next step is refused.
- Untouched for PARK_AFTER (30 days), an active idea is parked by the hourly job (parked_by 'app'; no model, no
  notification). Any change touches it; setting a parked idea active again clears who parked it.
- An idea saved by the orchestrator from a tainted turn is `pending` until the owner confirms it; a pending idea is the only one ever
  deleted (discarded, or older than PENDING_DAYS). It is never parked and never listed for the orchestrator or a member.
- Members read only the confirmed ideas of their ventures (an idea with no venture is owner-only). The outside-hosted
  account (the webhook agent, spec 18.0) reads only those that pass the outside-hosted rule, with no document link.
The audit trail records ids and changed field names, never an idea's text."""
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from . import audit, policy
from .scope import Viewer, filtering, owner_viewer

log = logging.getLogger("uacc.ideas")

KINDS = ("money", "webapp")
KIND_LABELS = {"money": "Money idea", "webapp": "Web-app idea"}
STATUSES = ("active", "parked", "done")
EDITABLE = ("title", "kind", "next_step", "venture_id", "document_id", "status")
TITLE_MIN, TITLE_MAX = 2, 120
PARK_AFTER = timedelta(days=30)
PARKED_NOTE = "Parked by the app after 30 days untouched"
PENDING_DAYS = 7
PARK_EVERY_S = 3600
# a link to a document deleted since (documents are soft-deleted) reads as none
_COLS = """i.id, i.title, i.kind, i.next_step, i.venture_id, v.title as venture_title,
           case when d.deleted_at is null then i.document_id end as document_id, i.status,
           i.parked_by, i.pending, i.turn_id, i.created_by, i.touched_at, i.created_at, i.updated_at"""
_FROM = "from ideas i left join ventures v on v.id = i.venture_id left join documents d on d.id = i.document_id"


class IdeaInvalid(ValueError):
    """A field that is not allowed; the message says why (422)."""


class IdeaConflict(Exception):
    """The idea's state does not allow this (409): a pending idea is only confirmed or discarded, and only a pending
    one is ever deleted."""


def title_problem(title) -> str | None:
    """Why `title` is not an idea's title (2-120 characters on one line; no amount, card number or bank details), or
    None when it is."""
    if not isinstance(title, str) or not TITLE_MIN <= len(title) <= TITLE_MAX or policy._CONTROL.search(title):
        return f"a title is {TITLE_MIN}-{TITLE_MAX} characters on one line"
    if policy._MONEY.search(title):  # 18.0: no amount anywhere
        return "a title must not contain an amount"
    if policy.next_step_problem(title):  # the next step's rule: a card number or bank details
        return "a title must not contain a card number or bank details"
    return None


def _title(value) -> str:
    title = " ".join(value.split()) if isinstance(value, str) and not policy._CONTROL.search(value) else value
    if problem := title_problem(title):
        raise IdeaInvalid(problem)
    return title


def _kind(value) -> str:
    if value not in KINDS:
        raise IdeaInvalid(f"kind must be one of {', '.join(KINDS)}")
    return value


def _next_step(value) -> str:
    step = value.strip() if isinstance(value, str) else ("" if value is None else value)
    if problem := policy.next_step_problem(step):
        raise IdeaInvalid(problem)
    return step


def _status(value) -> str:
    if value not in STATUSES:
        raise IdeaInvalid(f"status must be one of {', '.join(STATUSES)}")
    return value


def _uuid(value, what: str) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except ValueError:
        raise IdeaInvalid(f"unknown {what}") from None


async def _venture(conn, value) -> UUID | None:
    if value is None:
        return None
    vid = _uuid(value, "venture")
    if await (await conn.execute("select 1 from ventures where id = %s and archived_at is null",
                                 (vid,))).fetchone() is None:
        raise IdeaInvalid("unknown or archived venture")
    return vid


async def _document(conn, actor_id: UUID, value) -> UUID | None:
    """A write-up must be one of the saving owner's own (not deleted) documents."""
    if value is None:
        return None
    did = _uuid(value, "document")
    if await (await conn.execute("select 1 from documents where id = %s and user_id = %s and deleted_at is null",
                                 (did, actor_id))).fetchone() is None:
        raise IdeaInvalid("the linked document must be one of your own documents")
    return did


def out(row: dict, *, viewer: Viewer, now: datetime | None = None) -> dict:
    """An idea as the API returns it; no document link for the outside-hosted account (it sees no documents)."""
    now = now or datetime.now(UTC)
    # the app's note holds only while the idea is still untouched since: an edit that leaves it parked drops it
    app_parked = row["status"] == "parked" and row["parked_by"] == "app" and now - row["touched_at"] >= PARK_AFTER
    idea = {"id": str(row["id"]), "title": row["title"], "kind": row["kind"], "kind_label": KIND_LABELS[row["kind"]],
            "next_step": row["next_step"],
            "venture": {"id": str(row["venture_id"]), "title": row["venture_title"]} if row["venture_id"] else None,
            "status": row["status"], "parked_by": row["parked_by"],
            "parked_note": PARKED_NOTE if app_parked else None,
            "pending": row["pending"], "touched_at": row["touched_at"],
            "days_untouched": max(0, int((now - row["touched_at"]).total_seconds() // 86400)),
            "created_at": row["created_at"]}
    if not viewer.outside_hosted:
        idea["document_id"] = str(row["document_id"]) if row["document_id"] else None
    return idea


async def row(conn, idea_id, *, lock: bool = False) -> dict | None:
    """One idea's stored row (with its venture's title), or None."""
    return await (await conn.execute(
        f"select {_COLS} {_FROM} where i.id = %s" + (" for update of i" if lock else ""), (idea_id,))).fetchone()


async def save(conn, actor_id: UUID, fields: dict, *, pending: bool, turn_id: UUID | None = None,
               outside_sources=()) -> dict:
    """A new active idea from {title, kind, next_step, venture_id, document_id}. Not pending: the owner's own words.
    Raises IdeaInvalid. `outside_sources`: the email/Apollo origins it was saved from (Task 6 fix round 2): confirming
    keeps them, and the outside-hosted account never sees a marked idea."""
    title, kind = _title(fields.get("title")), _kind(fields.get("kind"))
    next_step = _next_step(fields.get("next_step"))
    async with conn.transaction():
        venture_id = await _venture(conn, fields.get("venture_id"))
        document_id = await _document(conn, actor_id, fields.get("document_id"))
        new = await (await conn.execute(
            """insert into ideas (title, kind, next_step, venture_id, document_id, pending, turn_id, created_by,
                                  outside_sources)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id""",
            (title, kind, next_step, venture_id, document_id, pending, turn_id, actor_id,
             list(outside_sources)))).fetchone()
        await audit.record(conn, action="idea.save", outcome="pending" if pending else "saved",
                           actor_user_id=actor_id, target=str(new["id"]),
                           detail={"kind": kind, "pending": pending,
                                   "venture_id": str(venture_id) if venture_id else None})
    return out(await row(conn, new["id"]), viewer=owner_viewer(actor_id))


async def update(conn, actor_id: UUID, idea_id, changes: dict) -> dict:
    """Change title, kind, next_step, venture_id, document_id or status of a confirmed idea (absent fields keep their
    value). Any change touches it; parked by the owner is parked_by 'owner', and leaving parked clears parked_by. Raises
    LookupError, IdeaInvalid, or IdeaConflict for a pending idea (confirm it first)."""
    if unknown := sorted(set(changes) - set(EDITABLE)):
        raise IdeaInvalid(f"an idea's {', '.join(unknown)} cannot be changed")
    async with conn.transaction():
        current = await row(conn, idea_id, lock=True)
        if current is None:
            raise LookupError("idea not found")
        if current["pending"]:
            raise IdeaConflict("confirm or discard this pending idea first")
        new = {}
        if "title" in changes:
            new["title"] = _title(changes["title"])
        if "kind" in changes:
            new["kind"] = _kind(changes["kind"])
        if "next_step" in changes:
            new["next_step"] = _next_step(changes["next_step"])
        if "status" in changes:
            new["status"] = _status(changes["status"])
        if "venture_id" in changes:
            new["venture_id"] = await _venture(conn, changes["venture_id"])
        if "document_id" in changes:
            new["document_id"] = await _document(conn, actor_id, changes["document_id"])
        new = {k: v for k, v in new.items() if v != current[k]}
        if not new:
            return out(current, viewer=owner_viewer(actor_id))
        fields = sorted(new)
        if "status" in new:
            new["parked_by"] = "owner" if new["status"] == "parked" else None
        sets = sorted(new)
        await conn.execute(f"update ideas set {', '.join(f'{k} = %s' for k in sets)}, touched_at = now(), "
                           "updated_at = now() where id = %s", (*(new[k] for k in sets), current["id"]))
        await audit.record(conn, action="idea.update", outcome="ok", actor_user_id=actor_id,
                           target=str(current["id"]), detail={"fields": fields})
    return out(await row(conn, current["id"]), viewer=owner_viewer(actor_id))


async def confirm(conn, actor_id: UUID, idea_id) -> dict:
    """The owner's tap on a pending idea: it joins the list (and counts as touched). Raises LookupError or IdeaConflict."""
    async with conn.transaction():
        current = await row(conn, idea_id, lock=True)
        if current is None:
            raise LookupError("idea not found")
        if not current["pending"]:
            raise IdeaConflict("this idea is already confirmed")
        await conn.execute("update ideas set pending = false, touched_at = now(), updated_at = now() where id = %s",
                           (current["id"],))
        await audit.record(conn, action="idea.confirm", outcome="ok", actor_user_id=actor_id,
                           target=str(current["id"]))
    return out(await row(conn, current["id"]), viewer=owner_viewer(actor_id))


async def discard(conn, actor_id: UUID, idea_id) -> None:
    """Delete a pending idea (the owner did not want it). Raises LookupError, or IdeaConflict for a confirmed idea."""
    async with conn.transaction():
        current = await row(conn, idea_id, lock=True)
        if current is None:
            raise LookupError("idea not found")
        if not current["pending"]:
            raise IdeaConflict("set it to done or parked")
        await conn.execute("delete from ideas where id = %s", (current["id"],))
        await audit.record(conn, action="idea.discard", outcome="ok", actor_user_id=actor_id,
                           target=str(current["id"]))


async def outside_terms(conn) -> tuple[list[str], list[str]]:
    """What an idea must not name to reach the outside-hosted account (spec 18.0 (4)): (every person's personal terms,
    as the worker checks before any send to an outside-hosted agent; every lead's name and company, whatever its
    status, the outside-hosted rule's lead_name terms). Raises agent_tools.TermsUnreadable when either cannot be
    read."""
    from .agent_tools import lead_terms_for, load_all_personal_terms  # agent_tools imports this module
    return await load_all_personal_terms(conn), await lead_terms_for(conn, "webhook")


def outside_visible(idea: dict, terms: tuple[list[str], list[str]]) -> bool:
    """Whether the outside-hosted account may read `idea`: its title and next step pass the outside-hosted rule (no
    email address, phone number, amount or personal term, and no lead's name or company: code lead_name)."""
    personal, lead = terms
    return not policy.outside_hosted_violations(f"{idea['title']}\n{idea['next_step']}", personal, lead)


async def listing(conn, viewer: Viewer, *, status: str | None = None, venture_id: UUID | None = None,
                  include_pending: bool = False, mine: bool = False) -> list[dict]:
    """The ideas `viewer` may see, most recently touched first. A member gets their ventures' confirmed ideas only
    (never pending, never one with no venture), the outside-hosted account only those that pass the outside-hosted
    rule; an owner gets every idea (pending ones with include_pending), or with mine=1 only those of their saved
    ventures."""
    where, args = ["true"], []
    if not viewer.is_owner or not include_pending:
        where.append("not i.pending")
    if filtering(viewer, mine):
        where.append("i.venture_id = any(%s)")
        args.append(list(viewer.venture_ids))
    if status is not None:
        where.append("i.status = %s")
        args.append(_status(status))
    if venture_id is not None:
        where.append("i.venture_id = %s")
        args.append(venture_id)
    rows = await (await conn.execute(
        f"select {_COLS} {_FROM} where {' and '.join(where)} order by i.touched_at desc, i.id", args)).fetchall()
    if viewer.outside_hosted:
        from .agent_tools import TermsUnreadable
        try:
            terms = await outside_terms(conn)
        except TermsUnreadable:  # fail closed: the rule cannot be checked, so the outside-hosted account gets none
            log.warning("ideas: personal terms or lead names unreadable; the outside-hosted account gets no ideas")
            return []
        marked = {r["id"] for r in await (await conn.execute(  # Task 6 fix round 2: never a marked idea
            "select id from ideas where id = any(%s) and outside_sources <> '{}'",
            ([r["id"] for r in rows],))).fetchall()}
        rows = [r for r in rows if r["id"] not in marked and outside_visible(r, terms)]
    now = datetime.now(UTC)
    return [out(r, viewer=viewer, now=now) for r in rows]


async def park_stale(conn, now: datetime) -> int:
    """Park every active, confirmed idea untouched for PARK_AFTER or longer (parked_by 'app'; touched_at is kept, so
    the list still shows how long it sat). No model, no notification. Returns how many."""
    async with conn.transaction():  # each park with its audit row, or neither
        parked = await (await conn.execute(
            """update ideas set status = 'parked', parked_by = 'app', updated_at = now()
               where status = 'active' and not pending and touched_at <= %s returning id""",
            (now - PARK_AFTER,))).fetchall()
        for r in parked:
            await audit.record(conn, action="idea.park", outcome="parked", target=str(r["id"]),
                               detail={"by": "app"})
    return len(parked)


async def purge_pending(conn, now: datetime) -> int:
    """Delete pending ideas older than PENDING_DAYS (the owner never confirmed them). Returns how many."""
    cur = await conn.execute("delete from ideas where pending and created_at < %s",
                             (now - timedelta(days=PENDING_DAYS),))
    return cur.rowcount


async def run(pool, now: datetime) -> None:
    """The hourly job `ideas.park`: the 30-day park, then the pending purge."""
    async with pool.connection() as conn:
        parked = await park_stale(conn, now)
        purged = await purge_pending(conn, now)
    if parked or purged:
        log.info("ideas: %d parked after 30 days untouched, %d pending ideas purged", parked, purged)
