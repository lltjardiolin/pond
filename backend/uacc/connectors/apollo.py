"""Apollo (Release 3.4 Task 8, spec 18.3 and 18.0): search people, search companies, enrich. Read only.

The client reaches Apollo only through the catalog client (`outbound.client(settings, public_hosts=...)`: the host
`api.apollo.io` exactly, port 443, public addresses only) at the catalog's `base_url`; never a URL from a model or a
record. The key is passed per call (read from its `.vault` file at that moment, uacc.connect.load_key) and goes only
into the `x-api-key` header. Each response is read up to RESPONSE_BYTES and then dropped; redirects are never
followed. Only whitelisted fields come back, every string cut to FIELD_CHARS: no phone, no personal email, nothing
else Apollo sends. Errors carry a kind (and a status code) only, never Apollo's body.

Results are shown in the orchestrator's answer and are not kept: `purge_turns` (hourly) replaces the answer of a turn that read
Apollo (and of a later turn of its thread made while that answer was still there) with a notice 24 hours after the
turn, and empties its citations and every step's arguments and summary. The turn's taint (`tainted_by`) is left as it
is, so the marks it passed on stay.
"""
import asyncio
import json
import logging
import re
from datetime import datetime, timedelta

import httpx

from .. import outbound
from ..timeutil import local_date

log = logging.getLogger("uacc.apollo")

TIMEOUT_S = 15.0
RESPONSE_BYTES = 1_000_000
FIELD_CHARS = 120
USAGE_CHARS = 40
MAX_ROWS = 25
PURGE_AFTER = timedelta(hours=24)
PURGE_EVERY_S = 3600
# Apollo's own usage figure, when a response carries one (the first header present wins)
USAGE_HEADERS = ("x-24-hour-requests-left", "x-24-hour-usage", "x-rate-limit-24-hour")
ID = re.compile(r"[A-Za-z0-9]{1,64}")
# mail providers anyone can sign up to: an address there is personal, never a work email
FREE_MAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com",
                               "live.com", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
                               "protonmail.com", "gmx.com", "mail.com", "yandex.com", "zoho.com"})
# regional variants (yahoo.com.ph, hotmail.co.uk, outlook.ph...): any domain whose first label is one of these
FREE_MAIL_LABELS = frozenset({"gmail", "googlemail", "yahoo", "ymail", "hotmail", "outlook", "live", "msn", "aol",
                              "icloud", "proton", "protonmail", "gmx", "yandex"})
_EMAIL = re.compile(r"[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")

# Settings and the catalog client, set by main.lifespan (like mail.SETTINGS): the tools read them at call time.
SETTINGS = None
HTTP: httpx.AsyncClient | None = None


class ApolloError(Exception):
    """kind: key_refused (401/403), rate_limited (429) or failed (anything else). Never carries Apollo's body."""

    def __init__(self, kind: str, status: int | None = None, *, refused: bool = False):
        super().__init__(kind if status is None else f"{kind} (status {status})")
        self.kind, self.status, self.refused = kind, status, refused


def clean_id(raw) -> str | None:
    """An Apollo id ("A:" prefix allowed), or None when it is not one: it goes into a URL path and an evidence id."""
    value = str(raw or "").strip().removeprefix("A:")
    return value if ID.fullmatch(value) else None


def _text(value) -> str:
    return value.strip()[:FIELD_CHARS] if isinstance(value, str) else ""


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _domain(org: dict) -> str:
    raw = _text(org.get("primary_domain")) or _text(org.get("website_url"))
    raw = re.sub(r"^https?://", "", raw, flags=re.I).removeprefix("www.").split("/")[0]
    return raw[:FIELD_CHARS]


def personal_domain(domain: str) -> bool:
    d = domain.strip().lower()
    return d in FREE_MAIL_DOMAINS or d.split(".")[0] in FREE_MAIL_LABELS


def person_row(p, *, with_email: bool = False) -> dict | None:
    """The whitelisted fields of one Apollo person: id, name, title, company, city, country (+ a verified work email
    on enrich). Phones, personal emails and everything else are dropped."""
    if not isinstance(p, dict) or not (pid := clean_id(p.get("id"))):
        return None
    org = p.get("organization") if isinstance(p.get("organization"), dict) else {}
    name = _text(p.get("name")) or _text(" ".join(x for x in (_text(p.get("first_name")),
                                                              _text(p.get("last_name"))) if x))
    row = {"id": pid, "name": name, "title": _text(p.get("title")),
           "company": _text(org.get("name")) or _text(p.get("organization_name")),
           "city": _text(p.get("city")), "country": _text(p.get("country"))}
    if with_email:
        email = _text(p.get("email"))
        verified = str(p.get("email_status") or "").lower() == "verified"
        if verified and _EMAIL.fullmatch(email) and not personal_domain(email.rsplit("@", 1)[1]):
            row["email"] = email
    return row


def company_row(o) -> dict | None:
    """The whitelisted fields of one Apollo organization: id, name, domain, industry, employees, city, country."""
    if not isinstance(o, dict) or not (oid := clean_id(o.get("id"))):
        return None
    return {"id": oid, "name": _text(o.get("name")), "domain": _domain(o), "industry": _text(o.get("industry")),
            "employees": _count(o.get("estimated_num_employees")), "city": _text(o.get("city")),
            "country": _text(o.get("country"))}


class ApolloClient:
    """Apollo's REST API over `http` (the catalog client) at `base_url` (the catalog's). Methods take the key per
    call. `usage` holds Apollo's own usage figure from the last response, when it sent one."""

    def __init__(self, http: httpx.AsyncClient, base_url: str):
        self.http, self.base_url, self.usage = http, base_url.rstrip("/"), None

    async def _call(self, method: str, path: str, key: str, body: dict | None = None) -> dict:
        headers = {"x-api-key": key, "Content-Type": "application/json", "Cache-Control": "no-cache"}
        try:
            async with asyncio.timeout(TIMEOUT_S), self.http.stream(method, self.base_url + path, headers=headers,
                                        content=json.dumps(body).encode() if body is not None else None,
                                        timeout=TIMEOUT_S, follow_redirects=False) as resp:
                for name in USAGE_HEADERS:
                    if (value := resp.headers.get(name)) is not None:
                        self.usage = value.strip()[:USAGE_CHARS] or None
                        break
                status = resp.status_code
                if status in (401, 403):
                    raise ApolloError("key_refused", status)
                if status == 429:
                    raise ApolloError("rate_limited", status)
                if not 200 <= status < 300:
                    raise ApolloError("failed", status)
                data = bytearray()
                async for chunk in resp.aiter_bytes():
                    data += chunk
                    if len(data) > RESPONSE_BYTES:
                        raise ApolloError("failed", status)  # too large: dropped, never parsed
        except ApolloError as exc:
            log.warning("apollo %s %s: %s", method, path, exc)
            raise
        except TimeoutError:  # the whole call, not only each phase (fix round 1, M-5)
            log.warning("apollo %s %s: timed out", method, path)
            raise ApolloError("failed") from None
        except httpx.HTTPError as exc:
            refused = outbound.refused(exc)
            log.warning("apollo %s: %s", method, "address refused" if refused else type(exc).__name__)
            raise ApolloError("failed", refused=refused) from None
        try:
            parsed = json.loads(bytes(data))
        except ValueError:
            raise ApolloError("failed", status) from None
        if not isinstance(parsed, dict):
            raise ApolloError("failed", status)
        return parsed

    async def validate(self, key: str) -> None:
        """One People API Search for a single row (0 credits): ApolloError unless Apollo accepts the key."""
        await self._call("POST", "/api/v1/mixed_people/api_search", key, {"per_page": 1, "page": 1})

    async def search_people(self, key: str, *, query: str, company: str | None = None, title: str | None = None,
                            limit: int) -> list[dict]:
        body: dict = {"q_keywords": query}
        if company:
            body["q_organization_name"] = company
        if title:
            body["person_titles"] = [title]
        body |= {"per_page": limit, "page": 1}
        data = await self._call("POST", "/api/v1/mixed_people/api_search", key, body)
        people = data.get("people") if isinstance(data.get("people"), list) else []
        return [r for p in people[:limit] if (r := person_row(p))]

    async def search_companies(self, key: str, *, query: str, limit: int) -> list[dict]:
        data = await self._call("POST", "/api/v1/mixed_companies/search", key,
                                {"q_organization_name": query, "per_page": limit, "page": 1})
        orgs = next((data[k] for k in ("organizations", "accounts") if isinstance(data.get(k), list) and data[k]), [])
        return [r for o in orgs[:limit] if (r := company_row(o))]

    async def enrich(self, key: str, *, person_id: str | None = None, company_id: str | None = None) -> dict:
        """One person ({"person": row}) or one company ({"company": row}); row None when Apollo had no match."""
        if (person_id is None) == (company_id is None):
            raise ValueError("give exactly one of person_id and company_id")
        if person_id is not None:
            if not (pid := clean_id(person_id)):
                raise ValueError("not an Apollo id")
            data = await self._call("POST", "/api/v1/people/match", key,
                                    {"id": pid, "reveal_personal_emails": False, "reveal_phone_number": False})
            return {"person": person_row(data.get("person"), with_email=True)}
        if not (oid := clean_id(company_id)):
            raise ValueError("not an Apollo id")
        data = await self._call("GET", f"/api/v1/organizations/{oid}", key)
        return {"company": company_row(data.get("organization"))}


# --- the 24-hour purge -----------------------------------------------------------------------------------------------

# A direct Apollo turn: one whose own tools read Apollo (agent_tools.taint_apollo sets exactly "apollo").
DIRECT = "'apollo' = any({t}.tainted_by)"
# Last round (M-2): "apollo" is a whole ':'-part of a label (agent:apollonia is not Apollo), as in agent_tools.
# Fix round 1 (I-2, ruling a): a later turn that only inherited the mark (history:apollo...; every later turn of a thread
# with an Apollo turn has it) is purged only when, at the
# moment it was made, an Apollo answer of its thread was still unpurged (so it could replay and repeat it). Turns made
# after every Apollo turn of the thread was purged keep their answers; their marks stay all the same.
_PURGEABLE = f"""({DIRECT.format(t="t")}
    or (exists (select 1 from unnest(t.tainted_by) l where lower(l) ~ '(^|:)\\s*apollo\\s*(:|$)')
        and exists (select 1 from orchestrator_turns d
               where d.thread_id = t.thread_id and d.id <> t.id and {DIRECT.format(t="d")}
                 and d.created_at <= t.created_at
                 and t.created_at < coalesce(d.apollo_purged_at, d.created_at + interval '24 hours'))))"""
PURGED_SUMMARY = "removed with the Apollo results"
# the only step fields kept: none of them holds text from the turn
_STEP_KEEP = ("tool", "ok", "untrusted")


def purge_notice(created_at: datetime) -> str:
    d = local_date(created_at)
    return f"Apollo results were shown here on {d.day} {d:%b %Y}; only saved leads are kept."


def _purged_steps(steps) -> list:
    """Every step of the turn with its arguments and summary removed (fix round 1, I-1: any tool's arguments, a
    search_email query or a refused remember note, may repeat an Apollo name): only the tool, ok and untrusted."""
    return [{**{k: s[k] for k in _STEP_KEEP if k in s}, "args": {}, "summary": PURGED_SUMMARY}
            for s in (steps if isinstance(steps, list) else []) if isinstance(s, dict)]


async def replayable(conn, thread_id) -> bool:
    """Whether the thread holds an Apollo answer not purged yet (a later turn can still replay it)."""
    if thread_id is None:
        return False
    return await (await conn.execute(
        f"""select 1 from orchestrator_turns t where t.thread_id = %s and t.apollo_purged_at is null
            and {DIRECT.format(t="t")} limit 1""", (thread_id,))).fetchone() is not None


async def purge_turns(conn, now: datetime) -> int:
    """24 hours after the turn: the answer of a direct Apollo turn, and of a later turn of its thread made while that
    answer was unpurged, becomes a notice; its citations and every step's arguments and summary are emptied, and the note
    of the owner's rating of it is cleared (the rating stays). A thread
    topic filed after reading Apollo is cleared (M-1). The taint stays. Returns how many turns were purged."""
    rows = await (await conn.execute(
        f"""select t.id, t.created_at, t.steps, t.thread_id from orchestrator_turns t
            where t.apollo_purged_at is null and t.created_at <= %s and {_PURGEABLE}
            order by t.created_at for update of t skip locked""", (now - PURGE_AFTER,))).fetchall()
    for r in rows:
        await conn.execute(
            """update orchestrator_turns set answer = %s, citations = '[]', invalid_citations = '[]', steps = %s,
                   apollo_purged_at = %s where id = %s""",
            (purge_notice(r["created_at"]), json.dumps(_purged_steps(r["steps"])), now, r["id"]))
    if rows:
        # Release 3.6 Task 5: the owner's note on a purged answer may repeat an Apollo name; the rating stays
        await conn.execute("update orchestrator_feedback set note = null, updated_at = now() "
                           "where turn_id = any(%s::uuid[]) and note is not null", ([r["id"] for r in rows],))
    threads = list({r["thread_id"] for r in rows if r["thread_id"]})
    if threads:
        await conn.execute(
            """update orchestrator_threads set topic = null
               where id = any(%s::uuid[]) and 'apollo' = any(topic_outside) and topic is not null""", (threads,))
    return len(rows)


async def purge(pool, now: datetime) -> None:
    """The hourly job."""
    async with pool.connection() as conn, conn.transaction():
        n = await purge_turns(conn, now)
    if n:
        log.info("apollo: %d turn(s) purged", n)
