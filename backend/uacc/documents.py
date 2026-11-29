"""Documents (release 2): a person's titled markdown documents, with append-only version history and full-text search.

Every function takes a connection and the person's user id first and only ever sees that person's documents; a
document of someone else, a deleted one or an unknown id is DocumentNotFound. Release 3.4: an owner tags a document
with a venture (set_venture); a member also reads, never changes, the owners' trusted documents of their ventures
(`shared_ventures` in search, shared_get). Documents written through the
connector (source claude, chatgpt or other) or saved from a Chat attachment (source chat) are untrusted; an edit never clears the flag, only mark_mine ("written by me")
does.
"""
import re
import unicodedata
from uuid import UUID

MAX_BODY_BYTES = 200 * 1024  # UTF-8 bytes; the table enforces the same limit
MAX_TITLE_CHARS = 200
# 'other': a connector app that is neither (migration 021); 'chat': saved from a Chat attachment (migration 032);
# 'pond': saved by a Pond agent (migration 054, always untrusted)
SOURCES = ("app", "loki", "claude", "chatgpt", "other", "chat", "pond")
SIMILAR_LIMIT = 3
SEARCH_MAX = 50
SNIPPET_CHARS = 200
OUTLINE_MAX = 60  # headings a reader (the orchestrator's read_document, the connector's fetch) is shown at most

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


class DocumentNotFound(LookupError):
    """No such document for this person (someone else's, deleted, or unknown)."""


class DocumentTooLarge(ValueError):
    """The body is over MAX_BODY_BYTES in UTF-8."""


class VersionConflict(Exception):
    """The document changed since expected_version; `current` holds current_version, title and body."""

    def __init__(self, current: dict):
        super().__init__(f"document is at version {current['current_version']}")
        self.current = current


def _doc_id(raw) -> UUID:
    try:
        return raw if isinstance(raw, UUID) else UUID(str(raw))
    except ValueError:
        raise DocumentNotFound("document not found") from None


def strip_ref(raw) -> str:
    """A document id as the orchestrator and the connector cite it ("D:<uuid>") or bare, without the prefix."""
    return str(raw or "").strip().removeprefix("D:").strip()


def outline_head(outline_rows: list[dict]) -> list[dict]:
    return outline_rows[:OUTLINE_MAX]


def outline_first(body: str, outline_rows: list[dict], limit: int, *, section: bool = False) -> tuple[str, bool]:
    """The text a reader gets within `limit` characters, and whether it was cut. A whole document that is too long
    starts with its outline (so the reader can ask for one part by index); a section is just cut."""
    if len(body) <= limit:
        return body, False
    if section:
        return body[:limit], True
    lines = [f"[{h['index']}] {'#' * h['level']} {h['title']}" for h in outline_head(outline_rows)]
    head = ("Outline (read again with section=<number> for one part):\n" + "\n".join(lines))[:limit // 2]
    return f"{head}\n\n---\n\n{body[:limit - len(head)]}", True


def clean_title(raw) -> str:
    """Trimmed title with control and format characters removed and whitespace collapsed. Raises ValueError unless
    the result is 1-MAX_TITLE_CHARS characters."""
    if not isinstance(raw, str):
        raise ValueError("title must be text")
    text = "".join(" " if ch in "\r\n\t" else ch for ch in raw)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp"))
    text = " ".join(text.split())
    if not 1 <= len(text) <= MAX_TITLE_CHARS:
        raise ValueError(f"title must be 1-{MAX_TITLE_CHARS} characters")
    return text


def _check_body(body) -> str:
    if not isinstance(body, str):
        raise ValueError("body must be text")
    if "\x00" in body:
        raise ValueError("body must not contain NUL characters")
    if len(body.encode("utf-8")) > MAX_BODY_BYTES:
        raise DocumentTooLarge(f"body is over {MAX_BODY_BYTES // 1024} KB")
    return body


def _check_source(source) -> str:
    if source not in SOURCES:
        raise ValueError(f"source must be one of: {', '.join(SOURCES)}")
    return source


def _out(row: dict, *, body: bool = True) -> dict:
    out = {"id": str(row["id"]), "title": row["title"], "source": row["source"], "untrusted": row["untrusted"],
           "channel_id": str(row["channel_id"]) if row["channel_id"] else None, "version": row["version"],
           "venture_id": str(row["venture_id"]) if row.get("venture_id") else None,
           "created_at": row["created_at"], "updated_at": row["updated_at"]}
    if body:
        out["body"] = row["body"]
    return out


def outline(body: str) -> list[dict]:
    """The markdown (ATX) headings of a body, in order: index, level, title. Lines inside fenced code are skipped."""
    return [h for h, _ in _headings(body.splitlines())]


def _headings(lines: list[str]) -> list[tuple[dict, int]]:
    found, fence = [], None
    for n, line in enumerate(lines):
        if m := _FENCE.match(line):
            marker = m.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if fence is None and (m := _HEADING.match(line)) and m.group(2).strip():
            found.append(({"index": len(found), "level": len(m.group(1)), "title": m.group(2).strip()}, n))
    return found


def section_of(body: str, index: int) -> tuple[dict, str]:
    """Heading `index` (from outline) and its text: from the heading line up to the next heading of the same or a
    higher level. Raises ValueError for an index that is not in the outline."""
    lines = body.splitlines(keepends=True)
    heads = _headings([ln.rstrip("\r\n") for ln in lines])
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(heads):
        raise ValueError(f"section must be 0-{len(heads) - 1}" if heads else "this document has no sections")
    head, start = heads[index]
    end = next((n for h, n in heads[index + 1:] if h["level"] <= head["level"]), len(lines))
    return head, "".join(lines[start:end])


async def _check_channel(conn, user_id, channel_id) -> UUID | None:
    if channel_id is None:
        return None
    try:
        channel_id = channel_id if isinstance(channel_id, UUID) else UUID(str(channel_id))
    except ValueError:
        raise ValueError("unknown channel") from None
    row = await (await conn.execute(
        "select 1 from channels where id = %s and user_id = %s and archived_at is null",
        (channel_id, user_id))).fetchone()
    if not row:
        raise ValueError("unknown channel")
    return channel_id


async def similar(conn, user_id, title: str, *, exclude=None) -> list[dict]:
    """Up to SIMILAR_LIMIT of the person's documents whose title equals this one (ignoring case) or matches its
    words by full text; an exact match comes first."""
    rows = await (await conn.execute(
        """select id, title, version from documents
           where user_id = %(u)s and deleted_at is null and (%(x)s::uuid is null or id <> %(x)s)
             and (lower(title) = lower(%(t)s)
                  or to_tsvector('english', title) @@ plainto_tsquery('english', %(t)s))
           order by lower(title) = lower(%(t)s) desc, updated_at desc limit %(n)s""",
        {"u": user_id, "t": title, "x": exclude, "n": SIMILAR_LIMIT})).fetchall()
    return [{"id": str(r["id"]), "title": r["title"], "version": r["version"]} for r in rows]


async def create(conn, user_id, *, title, body, source, untrusted: bool, channel_id=None,
                 outside_sources=()) -> dict:
    """A new document at version 1, plus `similar`: existing documents with a near-duplicate title.
    `outside_sources`: the email/Apollo origins of the turn that wrote it (Release 3.4 Task 6 fix round 1)."""
    title, body, source = clean_title(title), _check_body(body), _check_source(source)
    async with conn.transaction():
        channel_id = await _check_channel(conn, user_id, channel_id)
        near = await similar(conn, user_id, title)
        row = await (await conn.execute(
            """insert into documents (user_id, title, body, source, untrusted, channel_id, outside_sources)
               values (%s, %s, %s, %s, %s, %s, %s) returning *""",
            (user_id, title, body, source, bool(untrusted), channel_id, list(outside_sources)))).fetchone()
        await conn.execute(
            "insert into document_versions (document_id, version, title, body, source) values (%s, 1, %s, %s, %s)",
            (row["id"], title, body, source))
    return {**_out(row), "similar": near}


async def _locked(conn, user_id, doc_id) -> dict:
    row = await (await conn.execute(
        "select * from documents where id = %s and user_id = %s and deleted_at is null for update",
        (_doc_id(doc_id), user_id))).fetchone()
    if not row:
        raise DocumentNotFound("document not found")
    return row


async def update(conn, user_id, doc_id, *, title=None, body=None, expected_version: int, source,
                 untrusted: bool) -> dict:
    """Save a new version when the document is still at expected_version; otherwise raise VersionConflict and write
    nothing. An untrusted document stays untrusted whoever edits it. The document keeps its origin `source`; the
    new version row records this writer's source."""
    if title is None and body is None:
        raise ValueError("nothing to change: give a title or a body")
    title = clean_title(title) if title is not None else None
    body = _check_body(body) if body is not None else None
    source = _check_source(source)
    async with conn.transaction():
        current = await _locked(conn, user_id, doc_id)
        if current["version"] != expected_version:
            raise VersionConflict({"current_version": current["version"], "title": current["title"],
                                   "body": current["body"]})
        row = await (await conn.execute(
            """update documents set title = %s, body = %s, untrusted = untrusted or %s,
                   version = version + 1, updated_at = now()
               where id = %s returning *""",
            (title if title is not None else current["title"], body if body is not None else current["body"],
             bool(untrusted), current["id"]))).fetchone()
        await conn.execute(
            "insert into document_versions (document_id, version, title, body, source) values (%s, %s, %s, %s, %s)",
            (row["id"], row["version"], row["title"], row["body"], source))
    return _out(row)


async def _row(conn, user_id, doc_id) -> dict:
    row = await (await conn.execute(
        "select * from documents where id = %s and user_id = %s and deleted_at is null",
        (_doc_id(doc_id), user_id))).fetchone()
    if not row:
        raise DocumentNotFound("document not found")
    return row


def _view(row: dict, section: int | None) -> dict:
    out = {**_out(row), "outline": outline(row["body"])}
    if section is not None:
        head, text = section_of(row["body"], section)
        out["section"], out["body"] = head, text
    return out


async def get(conn, user_id, doc_id, *, section: int | None = None) -> dict:
    """The document with its outline; with `section`, `body` is only that section's text (and `section` names it)."""
    return _view(await _row(conn, user_id, doc_id), section)


# An owner's document a member of its venture may read (never change): trusted, tagged with one of their ventures.
_SHARED = """d.user_id <> %(u)s and not d.untrusted and d.venture_id = any(%(sv)s::uuid[])
             and exists (select 1 from users o where o.id = d.user_id and o.role = 'owner')"""


async def shared_get(conn, user_id, doc_id, venture_ids, *, section: int | None = None) -> dict:
    """An owner's trusted document tagged with one of `venture_ids` (a member's ventures), read only; `shared` True.
    DocumentNotFound for anything else."""
    row = await (await conn.execute(
        f"select d.* from documents d where d.id = %(id)s and d.deleted_at is null and {_SHARED}",
        {"id": _doc_id(doc_id), "u": user_id, "sv": list(venture_ids)})).fetchone()
    if not row:
        raise DocumentNotFound("document not found")
    return {**_view(row, section), "shared": True}


async def exists(conn, doc_id) -> bool:
    """Whether a document with this id exists (anyone's, not deleted): a refused read of one is audited."""
    try:
        doc_id = _doc_id(doc_id)
    except DocumentNotFound:
        return False
    return bool(await (await conn.execute("select 1 from documents where id = %s and deleted_at is null",
                                          (doc_id,))).fetchone())


async def set_venture(conn, user_id, doc_id, venture_id, *, expected_version: int) -> dict:
    """Tag the person's document with an active venture (None clears the tag). No new version: the text is the same.
    VersionConflict when the document moved on since expected_version; ValueError for an unknown or archived
    venture."""
    async with conn.transaction():
        current = await _locked(conn, user_id, doc_id)
        if current["version"] != expected_version:
            raise VersionConflict({"current_version": current["version"], "title": current["title"],
                                   "body": current["body"]})
        if venture_id is not None and not await (await conn.execute(
                "select 1 from ventures where id = %s and archived_at is null", (venture_id,))).fetchone():
            raise ValueError("unknown venture")
        row = await (await conn.execute("update documents set venture_id = %s where id = %s returning *",
                                        (venture_id, current["id"]))).fetchone()
    return _out(row)


def _like(query: str) -> str:
    return "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def search(conn, user_id, query: str, *, limit: int = 20, channel_id=None, shared_ventures=None,
                 ventures=None) -> list[dict]:
    """The person's documents matching `query` (full text over title and body, or a title substring), title matches
    first; an empty query lists the most recently updated. Results carry a snippet, never the body, and `shared`.
    `shared_ventures` (a member's ventures): owners' trusted documents of those ventures come too, shared True.
    `ventures` (an owner's saved filter): only the person's documents tagged with one of them."""
    limit = max(1, min(int(limit), SEARCH_MAX))
    query = (query or "").strip()
    params = {"u": user_id, "c": channel_id, "n": limit, "q": query, "like": _like(query),
              "sv": list(shared_ventures or []), "vf": list(ventures) if ventures is not None else None}
    own = "d.user_id = %(u)s and (%(vf)s::uuid[] is null or d.venture_id = any(%(vf)s))"
    scope = (f"(({own}) or ({_SHARED})) and d.deleted_at is null "
             "and (%(c)s::uuid is null or d.channel_id = %(c)s)")
    if not query:
        rows = await (await conn.execute(
            f"""select d.*, left(d.body, {SNIPPET_CHARS}) as snippet from documents d where {scope}
                order by d.updated_at desc limit %(n)s""", params)).fetchall()
    else:
        rows = await (await conn.execute(
            f"""with q as (select websearch_to_tsquery('english', %(q)s) as tsq)
                select d.*, left(ts_headline('english', d.body, q.tsq,
                                             'StartSel="",StopSel="",MaxWords=35,MinWords=10,MaxFragments=1'),
                                 {SNIPPET_CHARS}) as snippet,
                       d.title ilike %(like)s as title_hit, ts_rank_cd(d.search, q.tsq) as rank
                from documents d, q
                where {scope} and (d.search @@ q.tsq or d.title ilike %(like)s)
                order by title_hit desc, rank desc, d.updated_at desc limit %(n)s""", params)).fetchall()
    return [{**_out(r, body=False), "snippet": r["snippet"] or "", "shared": r["user_id"] != user_id} for r in rows]


async def versions(conn, user_id, doc_id) -> list[dict]:
    """Every saved version, newest first: metadata only (version, title, the writer's source, when)."""
    row = await _row(conn, user_id, doc_id)
    rows = await (await conn.execute(
        "select version, title, source, created_at from document_versions where document_id = %s "
        "order by version desc", (row["id"],))).fetchall()
    return [dict(r) for r in rows]


async def version_body(conn, user_id, doc_id, version: int) -> dict:
    """One saved version with its body. DocumentNotFound for no such document or version."""
    row = await _row(conn, user_id, doc_id)
    v = await (await conn.execute(
        "select version, title, body, source, created_at from document_versions where document_id = %s "
        "and version = %s", (row["id"], version))).fetchone()
    if not v:
        raise DocumentNotFound("version not found")
    return dict(v)


async def mark_mine(conn, user_id, doc_id, *, expected_version: int) -> dict:
    """The owner wrote this: clear the untrusted flag on the version the owner saw. When the document has moved on
    since expected_version, raise VersionConflict and change nothing. No new version (the text is unchanged)."""
    async with conn.transaction():
        current = await _locked(conn, user_id, doc_id)
        if current["version"] != expected_version:
            raise VersionConflict({"current_version": current["version"], "title": current["title"],
                                   "body": current["body"]})
        row = await (await conn.execute(
            "update documents set untrusted = false where id = %s and version = %s returning *",
            (current["id"], expected_version))).fetchone()
    return _out(row)


async def delete(conn, user_id, doc_id) -> None:
    """Soft delete: the row and its versions stay, but the document is not found anywhere afterwards."""
    row = await (await conn.execute(
        "update documents set deleted_at = now() where id = %s and user_id = %s and deleted_at is null returning id",
        (_doc_id(doc_id), user_id))).fetchone()
    if not row:
        raise DocumentNotFound("document not found")
