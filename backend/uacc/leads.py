"""Leads (Release 3.4, spec 18.1 and 18.0): one instance-wide list of the people a venture is talking to. Not a CRM:
a name, a company, a venture, where it came from, one next step, when we last heard, and a status.

- A lead's name follows the draft requests' `{lead}` slot rule (policy.lead_problem), so any saved name is also a
  valid lead for draft_followup / draft_lead_email; it also carries no amount or phone number.
- No money (18.0): there is no amount column, and an amount in the name, company or next step is refused.
- A lead saved from a tainted turn (mail, Apollo) is `pending` until the owner confirms it; a pending lead is the only one
  ever deleted (discarded, or older than PENDING_DAYS). Every other lead is set to lost or parked instead.
- Last contact: `last_mail_at` is the latest mail to or from the lead's address in any account (VERIFIED: the app read
  the dates itself); `last_agent_at` is the latest agent reply to a draft request linked to the lead (AGENT-REPORTED).
- Members read only the leads of their ventures: never an untagged or a pending one, and never the address. The
  outside-hosted account gets none (the routes refuse it).
- From mail (Task 4): a thread with an outside person that the owner wrote to from a venture's account is a candidate
  (`mail_candidate`); the address and the venture always come from the thread, never from a request.
The audit trail records ids and changed field names, never a lead's text."""
import logging
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from . import audit, mail, policy
from .scope import Viewer, filtering

log = logging.getLogger("uacc.leads")

SOURCES = ("mail", "apollo", "owner")
STATUSES = ("active", "won", "lost", "parked")
EDITABLE = ("name", "company", "venture_id", "next_step", "status")
PENDING_DAYS = 7
STALE_DAYS = 5
REFRESH_EVERY_S = 3600
APOLLO_ID_MAX = 64
_ADDRESS_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
# mail providers anyone can sign up to: their domain names no company
FREE_MAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com",
                               "icloud.com", "proton.me", "protonmail.com"})
_COLS = """l.id, l.name, l.company, l.venture_id, v.title as venture_title, l.source, l.next_step, l.email,
           l.apollo_id, l.status, l.pending, l.turn_id, l.last_mail_at, l.last_agent_at, l.created_by,
           l.confirmed_by, l.created_at, l.updated_at, coalesce(cu.display_name, su.display_name) as saved_by"""
# saved_by: who confirmed the lead, else who saved it (owners only, Task 9 fix 1)
_FROM = """from leads l left join ventures v on v.id = l.venture_id
           left join users cu on cu.id = l.confirmed_by left join users su on su.id = l.created_by"""
# when we last heard from or about the lead; its creation when we never did
_LAST = "coalesce(greatest(l.last_mail_at, l.last_agent_at), l.created_at)"


class LeadInvalid(ValueError):
    """A field that is not allowed; the message says why (422)."""


class LeadDuplicate(Exception):
    """The name and company (any case) already name a lead (409)."""

    def __init__(self, existing: dict):
        self.existing = existing
        who = existing["name"] + (f", {existing['company']}" if existing["company"] else "")
        super().__init__(f"already a lead: {who}")


class LeadConflict(Exception):
    """The lead's state does not allow this (409): a pending lead is only confirmed or discarded, and only a pending
    one is ever deleted."""


def _squash(value):
    return " ".join(value.split()) if isinstance(value, str) and not policy._CONTROL.search(value) else value


def _name(value) -> str:
    name = _squash(value)
    if problem := policy.lead_problem(name):
        raise LeadInvalid(problem)
    if policy._MONEY.search(name):
        raise LeadInvalid("a lead name must not contain an amount")
    if policy._PHONE.search(name):
        raise LeadInvalid("a lead name must not contain a phone number")
    return name


def _company(value) -> str:
    company = _squash(value if value is not None else "")
    if problem := policy.company_problem(company):
        raise LeadInvalid(problem)
    return company


def _next_step(value) -> str:
    step = value.strip() if isinstance(value, str) else ("" if value is None else value)
    if problem := policy.next_step_problem(step):
        raise LeadInvalid(problem)
    return step


def _status(value) -> str:
    if value not in STATUSES:
        raise LeadInvalid(f"status must be one of {', '.join(STATUSES)}")
    return value


def _email(value) -> str | None:
    if value is None or value == "":
        return None
    email = value.strip().lower() if isinstance(value, str) else ""
    if not 3 <= len(email) <= 320 or not _ADDRESS_RE.fullmatch(email):
        raise LeadInvalid("the mail address must look like name@example.com")
    return email


def _apollo_id(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= APOLLO_ID_MAX or not value.isprintable():
        raise LeadInvalid(f"an Apollo id is 1-{APOLLO_ID_MAX} characters")
    return value


async def _venture(conn, value) -> UUID | None:
    if value is None:
        return None
    try:
        vid = value if isinstance(value, UUID) else UUID(str(value))
    except ValueError:
        raise LeadInvalid("unknown venture") from None
    row = await (await conn.execute("select 1 from ventures where id = %s and archived_at is null",
                                    (vid,))).fetchone()
    if row is None:
        raise LeadInvalid("unknown or archived venture")
    return vid


def last_contact(row: dict) -> dict | None:
    """The later of the mail date (VERIFIED) and the agent reply (AGENT-REPORTED); None when neither exists."""
    mail, agent = row.get("last_mail_at"), row.get("last_agent_at")
    if mail is None and agent is None:
        return None
    if agent is not None and (mail is None or agent > mail):
        return {"at": agent, "by": "agent", "label": "AGENT-REPORTED"}
    return {"at": mail, "by": "mail", "label": "VERIFIED"}


def out(row: dict, *, owner: bool, now: datetime | None = None) -> dict:
    """A lead as the API returns it; the address and who saved it (`saved_by`) for owners only."""
    now = now or datetime.now(UTC)
    contact = last_contact(row)
    since = contact["at"] if contact else row["created_at"]
    lead = {"id": str(row["id"]), "name": row["name"], "company": row["company"],
            "venture": {"id": str(row["venture_id"]), "title": row["venture_title"]} if row["venture_id"] else None,
            "source": row["source"], "next_step": row["next_step"], "status": row["status"],
            "pending": row["pending"], "last_contact": contact,
            "days_since_contact": max(0, int((now - since).total_seconds() // 86400)),
            "created_at": row["created_at"]}
    if owner:
        lead["email"] = row["email"]
        lead["saved_by"] = row.get("saved_by")
    return lead


async def row(conn, lead_id, *, lock: bool = False) -> dict | None:
    """One lead's stored row (with its venture's title), or None."""
    return await (await conn.execute(
        f"select {_COLS} {_FROM} where l.id = %s" + (" for update of l" if lock else ""), (lead_id,))).fetchone()


async def _same(conn, name: str, company: str, *, other_than=None) -> dict | None:
    return await (await conn.execute(
        f"select {_COLS} {_FROM} where lower(l.name) = lower(%s) and lower(l.company) = lower(%s) "
        "and l.id is distinct from %s", (name, company, other_than))).fetchone()


async def _lock(conn) -> None:
    # one save or rename at a time, so two cannot both take the same name and company
    await conn.execute("select pg_advisory_xact_lock(hashtext('uacc.leads'))")


async def save(conn, actor_id: UUID, fields: dict, *, pending: bool, turn_id: UUID | None = None,
               outside_sources=()) -> dict:
    """A new lead from {name, company, venture_id, next_step, email, apollo_id, source (default owner), status}.
    Not pending: the owner's own words, confirmed by them at once. Raises LeadInvalid or LeadDuplicate.
    `outside_sources`: the email/Apollo origins it was saved from (Task 6 fix round 2); confirming keeps them."""
    name = _name(fields.get("name"))
    company = _company(fields.get("company"))
    next_step = _next_step(fields.get("next_step"))
    status = _status(fields.get("status", "active"))
    source = fields.get("source", "owner")
    if source not in SOURCES:
        raise LeadInvalid(f"source must be one of {', '.join(SOURCES)}")
    email, apollo_id = _email(fields.get("email")), _apollo_id(fields.get("apollo_id"))
    async with conn.transaction():
        venture_id = await _venture(conn, fields.get("venture_id"))
        await _lock(conn)
        if existing := await _same(conn, name, company):
            raise LeadDuplicate(existing)
        new = await (await conn.execute(
            """insert into leads (name, company, venture_id, source, next_step, email, apollo_id, status, pending,
                                  turn_id, created_by, confirmed_by, outside_sources)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id""",
            (name, company, venture_id, source, next_step, email, apollo_id, status, pending, turn_id, actor_id,
             None if pending else actor_id, list(outside_sources)))).fetchone()
        await audit.record(conn, action="lead.save", outcome="pending" if pending else "saved",
                           actor_user_id=actor_id, target=str(new["id"]),
                           detail={"source": source, "pending": pending,
                                   "venture_id": str(venture_id) if venture_id else None,
                                   **({"turn_id": str(turn_id)} if turn_id else {})})  # final review T12 M-5
        await refresh_contact(conn, new["id"])
    return out(await row(conn, new["id"]), owner=True)


async def update(conn, actor_id: UUID, lead_id, changes: dict) -> dict:
    """Change name, company, venture_id, next_step or status of a confirmed lead (absent fields keep their value).
    Raises LookupError, LeadInvalid, LeadDuplicate, or LeadConflict for a pending lead (confirm it first)."""
    if unknown := sorted(set(changes) - set(EDITABLE)):
        raise LeadInvalid(f"a lead's {', '.join(unknown)} cannot be changed")
    async with conn.transaction():
        current = await row(conn, lead_id, lock=True)
        if current is None:
            raise LookupError("lead not found")
        if current["pending"]:
            raise LeadConflict("confirm or discard this pending lead first")
        new = {}
        if "name" in changes:
            new["name"] = _name(changes["name"])
        if "company" in changes:
            new["company"] = _company(changes["company"])
        if "next_step" in changes:
            new["next_step"] = _next_step(changes["next_step"])
        if "status" in changes:
            new["status"] = _status(changes["status"])
        if "venture_id" in changes:
            new["venture_id"] = await _venture(conn, changes["venture_id"])
        new = {k: v for k, v in new.items() if v != current[k]}
        if not new:
            return out(current, owner=True)
        if "name" in new or "company" in new:
            await _lock(conn)
            if existing := await _same(conn, new.get("name", current["name"]),
                                       new.get("company", current["company"]), other_than=current["id"]):
                raise LeadDuplicate(existing)
        fields = sorted(new)
        await conn.execute(f"update leads set {', '.join(f'{k} = %s' for k in fields)}, updated_at = now() "
                           "where id = %s", (*(new[k] for k in fields), current["id"]))
        await audit.record(conn, action="lead.update", outcome="ok", actor_user_id=actor_id,
                           target=str(current["id"]), detail={"fields": fields})
    return out(await row(conn, current["id"]), owner=True)


async def confirm(conn, actor_id: UUID, lead_id) -> dict:
    """The owner's tap on a pending lead: it joins the list. Raises LookupError or LeadConflict (already confirmed)."""
    async with conn.transaction():
        current = await row(conn, lead_id, lock=True)
        if current is None:
            raise LookupError("lead not found")
        if not current["pending"]:
            raise LeadConflict("this lead is already confirmed")
        await conn.execute("update leads set pending = false, confirmed_by = %s, updated_at = now() where id = %s",
                           (actor_id, current["id"]))
        await audit.record(conn, action="lead.confirm", outcome="ok", actor_user_id=actor_id,
                           target=str(current["id"]))
    return out(await row(conn, current["id"]), owner=True)


async def discard(conn, actor_id: UUID, lead_id) -> None:
    """Delete a pending lead (the owner did not want it). Raises LookupError, or LeadConflict for a confirmed lead."""
    async with conn.transaction():
        current = await row(conn, lead_id, lock=True)
        if current is None:
            raise LookupError("lead not found")
        if not current["pending"]:
            raise LeadConflict("set it to lost or parked")
        await conn.execute("delete from leads where id = %s", (current["id"],))
        await audit.record(conn, action="lead.discard", outcome="ok", actor_user_id=actor_id,
                           target=str(current["id"]))


async def listing(conn, viewer: Viewer, *, status: str | None = None, venture_id: UUID | None = None,
                  stale_days: int | None = None, include_pending: bool = False, mine: bool = False) -> list[dict]:
    """The leads `viewer` may see, newest first. A member gets their ventures' confirmed leads only (never pending,
    never untagged, never the address); an owner gets every lead, or with mine=1 only those of their saved ventures.
    stale_days: active confirmed leads with no contact for at least that many days."""
    where, args = ["true"], []
    if not viewer.is_owner or not include_pending:
        where.append("not l.pending")
    if filtering(viewer, mine):
        where.append("l.venture_id = any(%s)")
        args.append(list(viewer.venture_ids))
    if status is not None:
        where.append("l.status = %s")
        args.append(_status(status))
    if venture_id is not None:
        where.append("l.venture_id = %s")
        args.append(venture_id)
    if stale_days is not None:
        where.append(f"l.status = 'active' and not l.pending and {_LAST} <= now() - make_interval(days => %s)")
        args.append(int(stale_days))
    rows = await (await conn.execute(
        f"select {_COLS} {_FROM} where {' and '.join(where)} order by l.created_at desc, l.id", args)).fetchall()
    now = datetime.now(UTC)
    return [out(r, owner=viewer.is_owner, now=now) for r in rows]


async def find_name(conn, name) -> tuple[dict | None, bool]:
    """(the one active, confirmed lead with this name (any case, spaces squashed) or None, whether two or more such
    leads share the name)."""
    if not isinstance(name, str) or not name.strip():
        return None, False
    rows = await (await conn.execute(
        f"select {_COLS} {_FROM} where lower(l.name) = lower(%s) and l.status = 'active' and not l.pending limit 2",
        (" ".join(name.split()),))).fetchall()
    return (out(rows[0], owner=True) if len(rows) == 1 else None), len(rows) > 1


async def match_name(conn, name) -> dict | None:
    """The one active, confirmed lead with this name, or None (none, or two that share the name: the draft request
    then keeps today's plain-name rule rather than guess)."""
    return (await find_name(conn, name))[0]


async def lead_terms(conn) -> list[str]:
    """Every lead's name and non-empty company, whatever its status, pending ones included (the outside-hosted
    rule's lead_name terms)."""
    rows = await (await conn.execute("select name, company from leads")).fetchall()
    terms = [r["name"] for r in rows] + [r["company"] for r in rows if r["company"]]
    return list(dict.fromkeys(terms))


async def refresh_contact(conn, lead_id: UUID | None = None) -> int:
    """Move `last_mail_at` forward to the latest mail from or to each lead's address, across all accounts (one lead
    with `lead_id`). A date only moves forward, so mail aged out of the store keeps the last date seen. Returns the
    number of leads changed. One pass over mail_messages for all leads (final review M-9: no per-lead scan): every
    address a message was from (lowercased) or to, hash-joined to the leads' addresses."""
    cur = await conn.execute(
        """with addrs as (
               select lower(m.from_addr) as addr, m.sent_at from mail_messages m
               union all
               select t.addr, m.sent_at from mail_messages m cross join lateral unnest(m.to_addrs) as t(addr)),
           latest as (
               select l.id, max(a.sent_at) as at
               from leads l join addrs a on a.addr = l.email
               where l.email is not null and (%(id)s::uuid is null or l.id = %(id)s::uuid)
               group by l.id)
           update leads l set last_mail_at = latest.at from latest
           where l.id = latest.id and latest.at is not null
             and latest.at > coalesce(l.last_mail_at, '-infinity'::timestamptz)""", {"id": lead_id})
    return cur.rowcount


async def stale_count(conn, now: datetime, days: int = STALE_DAYS) -> int:
    """Active confirmed leads with no contact (mail or agent reply; else since created) for `days` days or more."""
    row_ = await (await conn.execute(
        f"""select count(*) as n from leads l where l.status = 'active' and not l.pending
                and {_LAST} <= %s - make_interval(days => %s)""", (now, days))).fetchone()
    return row_["n"]


async def purge_pending(conn, now: datetime) -> int:
    """Delete pending leads older than PENDING_DAYS (the owner never confirmed them). Returns how many."""
    cur = await conn.execute("delete from leads where pending and created_at < %s",
                             (now - timedelta(days=PENDING_DAYS),))
    return cur.rowcount


async def refresh(pool, now: datetime) -> None:
    """The hourly job: mail dates, then the pending purge."""
    async with pool.connection() as conn:
        changed = await refresh_contact(conn)
        purged = await purge_pending(conn, now)
    if changed or purged:
        log.info("leads: %d contact dates moved, %d pending leads purged", changed, purged)


# --- from mail (Task 4) ---------------------------------------------------------------------------------------------

def company_hint(address: str) -> str | None:
    """The address's domain, first label, title-cased ("mark@metro.example" -> "Metro"); None for free mail or a label
    the company rule refuses."""
    domain = address.rsplit("@", 1)[-1].strip().lower() if isinstance(address, str) and "@" in address else ""
    if not domain or domain in FREE_MAIL_DOMAINS:
        return None
    hint = domain.split(".", 1)[0].title()
    return hint if hint and policy.company_problem(hint) is None else None


def _name_hint(raw) -> str | None:
    try:
        return _name(raw) if isinstance(raw, str) and raw.strip() else None
    except LeadInvalid:
        return None


async def mail_candidate(conn, user_id: UUID, account_id, thread_key: str) -> dict | None:
    """The lead a Mail thread offers ("Save as lead?"), or None. The account is this person's and its address maps
    an active venture; the other party (the newest message not from the account, else the first To address of
    the owner's own newest message) is someone the account has written to (mail_contacts), the message is not bulk, and no lead has that
    address yet. -> {email, name_hint (the display name when it passes the lead-name rule, else None), company_hint,
    venture: {id, title}}. Every field is mail-derived: the owner confirms the name and company before anything is saved."""
    account = await (await conn.execute(
        "select id, address, username, sent_folder_found from mail_accounts where id = %s and user_id = %s",
        (account_id, user_id))).fetchone()
    if account is None:
        return None
    from . import ventures  # ventures -> playbooks -> agent_tools -> leads: keep this one lazy
    venture = await ventures.for_address(conn, account["address"])
    if venture is None:
        return None
    msgs = await (await conn.execute(
        """select folder, message_id, from_addr, from_name, to_addrs, sent_at, is_bulk from mail_messages
           where account_id = %s and thread_key = %s order by coalesce(sent_at, created_at), id""",
        (account["id"], thread_key))).fetchall()
    if not msgs:
        return None
    from_me, me = await mail.from_me_rule(conn, account), mail._me(account)
    others = [m for m in msgs if not from_me(m) and not from_me.forged(m)]
    if others:
        last = others[-1]
        if last["is_bulk"]:
            return None
        address, display = last["from_addr"], last["from_name"]
    else:
        # the owner's own newest message (never a forged From = the account: its To list is the sender's choice)
        mine = [m for m in msgs if from_me(m)]
        if not mine:
            return None
        address = next((a for a in mine[-1]["to_addrs"] or [] if mail.norm_addr(a) not in me), None)
        display = None
    address = (address or "").strip().lower()
    try:
        email = _email(address)
    except LeadInvalid:
        return None
    if email is None or mail.norm_addr(email) in me or mail.is_noreply(email):
        return None
    if not await mail.is_known_contact(conn, account["id"], email):
        return None
    if await (await conn.execute("select 1 from leads where email = %s", (email,))).fetchone():
        return None
    return {"email": email, "name_hint": _name_hint(display), "company_hint": company_hint(email),
            "venture": {"id": venture["id"], "title": venture["title"]}}
