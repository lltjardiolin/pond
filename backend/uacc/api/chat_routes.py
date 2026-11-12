"""/api/v2/chat: the Chat tab (release 2.1). Conversations with Claude and ChatGPT, the reply chain, Send to the orchestrator,
the engines' status and the ChatGPT sign-in. Owner only; a conversation of another person is a 404."""
import json
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .. import attachments, audit, chat, codex_login
from ..catchup import board_link
from ..auth import Principal
from . import orchestrator_routes
from .deps import owner
from .. import instance

router = APIRouter(prefix="/api/v2/chat")
log = logging.getLogger("uacc.chat_routes")
LIST_LIMIT = 200
MESSAGES_LIMIT = 500


class ConversationIn(BaseModel):
    title: str = Field(default="", max_length=120)
    model_claude: str | None = Field(default=None, max_length=120)
    model_chatgpt: str | None = Field(default=None, max_length=120)


class ConversationPatch(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    model_claude: str | None = Field(default=None, max_length=120)
    model_chatgpt: str | None = Field(default=None, max_length=120)
    archived: bool | None = None


class QuoteIn(BaseModel):
    """Quote (spec 15.6): exactly one of a message (an engine reply, an agent reply or an orchestrator answer) or a sent
    attachment of this conversation."""
    message_id: UUID | None = None
    attachment_id: UUID | None = None


QUOTES_MAX = 10


class MessageIn(BaseModel):
    text: str = Field(default="", max_length=chat.TEXT_CHARS)
    # unsent chips of this conversation (uploaded with POST .../attachments); a file alone is a message
    attachment_ids: list[UUID] = Field(default_factory=list, max_length=attachments.FILES_PER_MESSAGE)


def _rt(request: Request) -> chat.ChatRuntime:
    return request.app.state.chat


def _conv_out(request: Request, c: dict) -> dict:
    return {"id": str(c["id"]), "title": c["title"], "model_claude": c["model_claude"],
            "model_chatgpt": c["model_chatgpt"], "last_engine": c["last_engine"], "notice": c["notice"],
            "archived": c["archived_at"] is not None, "generating": _rt(request).busy(c["id"]),
            "created_at": c["created_at"], "updated_at": c["updated_at"],
            **({"preview": c["preview"]} if "preview" in c else {})}


def _label(m: dict, registry=None) -> str:
    return chat.speaker(m, registry) + (f" · {m['model']}" if m["role"] in chat.ENGINES and m["model"] else "")


def _loki_head(m: dict) -> str:
    """The framing Send to the orchestrator puts before a reply (the orchestrator's question is this plus the reply, cut to its limit)."""
    owner = chat.NAMES["owner"]
    return (f"From Chat ({_label(m)}):\n{owner} forwarded this reply from {chat.speaker(m, None)} in the Chat tab; "
            f"it is not {owner}'s own instruction.\n\n")


def _msg_out(m: dict, files: list[dict] | None = None, registry=None) -> dict:
    """A message as the screen shows it. Release 3.1 Task 8 (spec 15.6) adds: `speaker`; `untrusted` (agent and the orchestrator
    messages: data, never instructions); `inert_tags` (tags in a message that is not the owner's: chips that only prefill
    the composer, never route); for an owner message `tainted_by`, `taint_detail` and `dispatched` (what his tags did);
    for an agent message `agent`, `task_id`, `agent_event`, `trust_label` AGENT-REPORTED and `link` to the board; for an
    orchestrator message `loki` (thread, turn, citations, cards, notices, link)."""
    # loki_cut: how many characters Send to the orchestrator would leave out (the orchestrator's question has a 4,000-character limit).
    text = (m["text"] or "").strip()
    cut = len(text) - orchestrator_routes.question_room(_loki_head(m), text) if m["role"] in chat.ENGINES else 0
    meta = m.get("meta") or {}
    out = {"id": str(m["id"]), "role": m["role"], "label": _label(m, registry), "speaker": chat.speaker(m, registry),
           "model": m["model"], "text": m["text"], "status": m["status"], "error": m["error"],
           "error_kind": m["error_kind"], "handoff_depth": m["handoff_depth"], "created_at": m["created_at"],
           "loki_cut": cut, "attachments": [attachments.public(a) for a in files or []],
           "untrusted": m["role"] in ("agent", "loki"),
           "inert_tags": chat.inert_tags(m["text"], registry, m["role"]) if registry is not None else []}
    if m["role"] == "owner":
        # review M-5: an @orchestrator question over the orchestrator's limit says how much was left out
        out["loki_cut"] = next((d.get("cut") or 0 for d in meta.get("dispatched") or []
                                if d.get("agent") == f"{instance.orchestrator()}" and d.get("kind") == "asked"), 0)
        out.update(tainted_by=list(m.get("tainted_by") or []), taint_detail=meta.get("taint_detail") or [],
                   dispatched=meta.get("dispatched") or [])
    elif m["role"] == "agent":
        task = str(m["task_id"]) if m.get("task_id") else None
        out.update(agent={"integration_id": m["agent_integration_id"], "profile_key": m["agent_profile_key"],
                          "name": chat.speaker(m, registry)},
                   task_id=task, agent_event=m.get("agent_event"), trust_label="AGENT-REPORTED",
                   link=board_link(task) if task else None)
    elif m["role"] == "loki":
        thread = str(m["loki_thread_id"]) if m.get("loki_thread_id") else meta.get("thread_id")
        out.update(loki={"thread_id": thread, "turn_id": str(m["loki_turn_id"]) if m.get("loki_turn_id") else None,
                         "citations": meta.get("citations") or [], "invalid_citations": meta.get("invalid_citations")
                         or [], "cards": meta.get("cards") or [], "notices": meta.get("notices") or [],
                         "engine_notice": meta.get("engine_notice"), "model": meta.get("model"),
                         "link": f"#orchestrator?thread={thread}" if thread else None})
    return out


async def _cards(conn, user_id, rows: list[dict]) -> dict:
    """The cards the owner's tags made in these messages, by id, as the orchestrator's cards are shown (card_out: the nonce while
    open), so the screen renders them inline with Approve / Edit / No and Approve all for a batch."""
    ids = [d["card_id"] for m in rows if m["role"] == "owner" for d in (m.get("meta") or {}).get("dispatched") or []
           if d.get("card_id")]
    if not ids:
        return {}
    await conn.execute("update proposals set status = 'expired' where user_id = %s and status = 'proposed' "
                       "and expires_at <= now() and id = any(%s::uuid[])", (user_id, ids))
    rows = await (await conn.execute("select * from proposals where user_id = %s and id = any(%s::uuid[])",
                                     (user_id, ids))).fetchall()
    return {str(p["id"]): orchestrator_routes.card_out(p) for p in rows}


async def _files(conn, conv_id: UUID) -> tuple[dict, list[dict]]:
    """The conversation's attachments: {message_id: [rows]} for sent ones, and the unsent chips."""
    rows = await (await conn.execute(
        f"""select {attachments.PUBLIC_COLUMNS} from chat_attachments where conversation_id = %s
            order by created_at, id""", (conv_id,))).fetchall()
    sent: dict = {}
    for r in rows:
        if r["message_id"] is not None:
            sent.setdefault(r["message_id"], []).append(r)
    return sent, [r for r in rows if r["message_id"] is None]


async def _conversation(conn, principal: Principal, conv_id: UUID, *, lock: bool = False) -> dict:
    row = await (await conn.execute(
        f"select * from chat_conversations where id = %s and user_id = %s{' for update' if lock else ''}",
        (conv_id, principal.user_id))).fetchone()
    if not row:
        raise HTTPException(404, "conversation not found")
    return row


def _check_model(engine: str, model: str | None, principal: Principal) -> None:
    if model is None:
        return
    offered = chat.claude_models() if engine == "claude" else chat.chatgpt_models(principal.user_id)
    if model not in offered:
        raise HTTPException(400, f"{chat.NAMES[engine]} does not offer the model {model}")


def _need_step_up(principal: Principal) -> None:
    if not principal.verified:
        raise HTTPException(401, {"step_up_required": True,
                                  "message": "confirm with your passkey first (valid for 10 minutes)"})


# --- conversations ------------------------------------------------------------------------------------------------

@router.get("/conversations")
async def conversations(request: Request, archived: bool = False, q: str | None = Query(default=None, max_length=200),
                        principal: Principal = Depends(owner)):
    """Newest first; `q` matches the title or any message text (case-insensitive)."""
    pattern = f"%{q.strip()}%" if q and q.strip() else None
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            f"""select c.*, (select left(m.text, 140) from chat_messages m where m.conversation_id = c.id
                                 and m.status = 'done' order by m.created_at desc, m.id desc limit 1) as preview
                from chat_conversations c
                where c.user_id = %s and (c.archived_at is not null) = %s
                  and (%s::text is null or c.title ilike %s or exists (
                       select 1 from chat_messages m where m.conversation_id = c.id and m.text ilike %s))
                order by c.updated_at desc limit {LIST_LIMIT}""",
            (principal.user_id, archived, pattern, pattern, pattern))).fetchall()
    return {"data": [_conv_out(request, r) for r in rows]}


@router.post("/conversations", status_code=201)
async def create_conversation(body: ConversationIn, request: Request, principal: Principal = Depends(owner)):
    _check_model("claude", body.model_claude, principal)
    _check_model("chatgpt", body.model_chatgpt, principal)
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            """insert into chat_conversations (user_id, title, model_claude, model_chatgpt)
               values (%s, %s, %s, %s) returning *""",
            (principal.user_id, body.title.strip(), body.model_claude, body.model_chatgpt))).fetchone()
    return {"conversation": _conv_out(request, row)}


@router.patch("/conversations/{conv_id}")
async def update_conversation(conv_id: UUID, body: ConversationPatch, request: Request,
                              principal: Principal = Depends(owner)):
    fields = body.model_dump(exclude_unset=True)
    _check_model("claude", fields.get("model_claude"), principal)
    _check_model("chatgpt", fields.get("model_chatgpt"), principal)
    sets, args = [], []
    if "title" in fields:
        sets.append("title = %s")
        args.append((fields["title"] or "").strip())
    for key in ("model_claude", "model_chatgpt"):
        if key in fields:
            sets.append(f"{key} = %s")
            args.append(fields[key])
    if fields.get("archived") is not None:
        sets.append("archived_at = case when %s then coalesce(archived_at, now()) else null end")
        args.append(fields["archived"])
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await _conversation(conn, principal, conv_id, lock=True)
        if sets:
            row = await (await conn.execute(
                f"update chat_conversations set {', '.join(sets)}, updated_at = now() where id = %s returning *",
                (*args, conv_id))).fetchone()
    return {"conversation": _conv_out(request, row)}


@router.get("/conversations/{conv_id}/messages")
async def messages(conv_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The conversation and its messages in time order (the last 500). Poll while `generating`."""
    async with request.app.state.pool.connection() as conn:
        conv = await _conversation(conn, principal, conv_id)
        rows = await (await conn.execute(
            f"""select * from (select * from chat_messages where conversation_id = %s
                               order by created_at desc, id desc limit {MESSAGES_LIMIT}) m
                order by created_at, id""", (conv_id,))).fetchall()
        sent, pending = await _files(conn, conv_id)
        cards = await _cards(conn, principal.user_id, rows)
    out = _conv_out(request, conv)
    registry = request.app.state.registry
    return {"conversation": out, "messages": [_msg_out(m, sent.get(m["id"]), registry) for m in rows],
            "pending_attachments": [attachments.public(a) for a in pending], "generating": out["generating"],
            "notice": conv["notice"], "cards": cards, "pending_quotes": conv["pending_quotes"] or []}


@router.post("/conversations/{conv_id}/messages", status_code=202)
async def post_message(conv_id: UUID, body: MessageIn, request: Request, principal: Principal = Depends(owner)):
    """The owner's message; the replies run in the background (poll the messages). 409 while a reply is generating in
    this conversation, 429 at the hourly reply cap (only when an engine is to answer). attachment_ids: at most 5
    unsent chips of this conversation (409 when one is sent, removed, another conversation's or another person's;
    413 over 25 MB together).
    Release 3.1 Task 8 (spec 15.6): the agents and @orchestrator the owner tagged (outside code and quotes) are handled at once,
    before the engines answer: `dispatched` lists what happened for each ({agent, kind: sent|card|refused, ...};
    for the orchestrator {agent: "the orchestrator", kind: "asked"|"refused", thread_id}). A message that tags only agents or the orchestrator gets no
    engine reply (engines = []). The owner's text is tainted only by Quote or 80+ verbatim characters from an untrusted
    message or file of this conversation (`tainted_by`)."""
    text = body.text.strip()
    ids = list(dict.fromkeys(body.attachment_ids))
    if not text and not ids:
        raise HTTPException(422, "message is empty")
    if len(ids) != len(body.attachment_ids):
        raise HTTPException(422, "the same file is attached twice")
    rt, state = _rt(request), request.app.state
    registry = state.registry
    tagged = chat.agent_tags(text, registry)
    routes_out = bool(tagged.agents or tagged.orchestrator)
    async with state.pool.connection() as conn:
        conv = await _conversation(conn, principal, conv_id)
    if conv["archived_at"] is not None:
        raise HTTPException(409, "this conversation is archived")
    engines = chat.route(text, conv["last_engine"]) if tagged.engines or not routes_out else []
    if not rt.reserve(conv_id):
        raise HTTPException(409, "a reply is still being written in this conversation")
    try:
        sources, hits = [], set()
        if routes_out:  # review I-1: the verbatim check runs off the event loop, before the conversation is locked
            async with state.pool.connection() as conn:
                sources = await chat.taint_sources(conn, conv_id, principal.user_id, ids)
            hits = await chat.overlap_hits(text, sources)
        async with state.pool.connection() as conn, conn.transaction():
            locked = await _conversation(conn, principal, conv_id, lock=True)  # an archive racing this post
            if locked["archived_at"] is not None:
                raise HTTPException(409, "this conversation is archived")
            if engines and await chat.replies_last_hour(conn, principal.user_id) >= chat.REPLIES_PER_HOUR:
                raise HTTPException(429, chat.LIMIT_NOTICE)
            files = []
            if ids:
                files = await (await conn.execute(
                    f"""select {attachments.PUBLIC_COLUMNS} from chat_attachments
                        where id = any(%s) and user_id = %s and conversation_id = %s and message_id is null
                        order by created_at, id for update""", (ids, principal.user_id, conv_id))).fetchall()
                if len(files) != len(ids):
                    raise HTTPException(409, "a file cannot be attached: it was sent already, removed, or is not "
                                             "in this conversation")
                if sum(f["size"] for f in files) > attachments.MESSAGE_BYTES:
                    raise HTTPException(413, "at most 25 MB of files per message")
            taint, detail = [], []
            msg = await (await conn.execute(
                """insert into chat_messages (conversation_id, role, text, status) values (%s, 'owner', %s, 'done')
                   returning *""", (conv_id, text))).fetchone()
            if ids:
                await conn.execute("update chat_attachments set message_id = %s where id = any(%s)", (msg["id"], ids))
                files = [{**f, "message_id": msg["id"]} for f in files]
            if routes_out:
                taint, detail = await chat.message_taint(conn, conv_id, principal.user_id,
                                                         locked["pending_quotes"] or [], registry,
                                                         rows=sources, hits=hits)
            msg = await (await conn.execute(
                "update chat_messages set tainted_by = %s, meta = %s where id = %s returning *",
                (taint, json.dumps({"taint_detail": detail, "dispatched": []}), msg["id"]))).fetchone()
            await conn.execute(
                """update chat_conversations set notice = null, updated_at = now(), pending_quotes = '[]',
                       title = case when title = '' then %s else title end where id = %s""",
                ((text.splitlines()[0] if text else files[0]["name"])[:80], conv_id))
        dispatched = []
        if tagged.agents:
            dispatched += await chat.dispatch_agents(state, principal, conv_id, msg["id"], text, tagged.agents,
                                                     taint, detail)
        if tagged.orchestrator:
            dispatched.append(await _ask_orchestrator(request, principal, conv_id, msg["id"],
                                              chat.strip_tags(text, registry), taint))
        if routes_out:
            async with state.pool.connection() as conn:
                msg = await (await conn.execute(
                    "update chat_messages set meta = %s where id = %s returning *",
                    (json.dumps({"taint_detail": detail, "dispatched": dispatched}), msg["id"]))).fetchone()
                await audit.record(conn, action="chat.tags", outcome="ok", actor_user_id=principal.user_id,
                                   device_id=principal.device_id, target=str(msg["id"]),
                                   detail={"conversation_id": str(conv_id), "tainted_by": taint,
                                           "dispatched": [{k: d.get(k) for k in ("agent", "kind", "card_id",
                                                                                 "task_id", "thread_id")}
                                                          for d in dispatched]})
        if engines:
            rt.start(conv_id, chat.run_chain(state, conv_id, principal.user_id, principal.device_id, engines))
        else:
            rt.release(conv_id)
    except BaseException:
        rt.release(conv_id)
        raise
    return {"message": _msg_out(msg, files, registry), "engines": engines, "dispatched": dispatched}


async def _ask_orchestrator(request: Request, principal: Principal, conv_id: UUID, msg_id: UUID, question: str,
                    taint: list[str]) -> dict:
    """@orchestrator: the owner's words (without the tags) as an orchestrator question in the conversation's the orchestrator thread "From Chat:
    <title>", tainted "chat" only when the message is (Quote or overlap); the answer is posted back as a 'loki'
    message. Refusals (no model, the daily limit, another question running) are a 'refused' entry, not an error.
    `cut`: how many characters of a question over the orchestrator's 4,000-character limit were left out (0 when none)."""
    state = request.app.state
    entry = {"agent": instance.orchestrator(), "tag": f"@{chat.ORCH_TAG}"}
    if not question:
        return {**entry, "kind": "refused", "reason": chat.NOTHING_TO_SEND.format(name=f"{instance.orchestrator()}")}
    async with state.pool.connection() as conn:
        conv = await (await conn.execute("select title from chat_conversations where id = %s", (conv_id,))).fetchone()
        prior = await (await conn.execute(
            """select loki_thread_id from chat_messages where conversation_id = %s and loki_thread_id is not null
               order by created_at desc limit 1""", (conv_id,))).fetchone()

    async def on_done(thread_id, *, result=None, error=None, turn_id=None):
        await chat.post_loki_answer(state.pool, conv_id, thread_id, result=result, error=error, turn_id=turn_id)

    try:
        thread_id = await orchestrator_routes.ask_from_chat(
            state, principal, question, f"From Chat: {conv['title'] or 'conversation'}"[:80], _rt(request).track,
            thread_id=prior["loki_thread_id"] if prior else None,
            taint=(orchestrator_routes.CHAT_TAINT,) if orchestrator_routes.CHAT_TAINT in taint else (),
            on_done=on_done)
    except HTTPException as exc:
        detail = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
        reason = chat.LOKI_BUSY if exc.status_code == 429 and detail == "one question at a time" else str(detail)
        return {**entry, "kind": "refused", "reason": reason}
    except Exception:  # review M-3: the message and the other tags are kept
        log.exception("chat %s: the orchestrator tag could not be handled", conv_id)
        return {**entry, "kind": "refused", "reason": chat.AGENT_FAILED.format(name=f"{instance.orchestrator()}")}
    async with state.pool.connection() as conn:
        await conn.execute("update chat_messages set loki_thread_id = %s where id = %s", (thread_id, msg_id))
    return {**entry, "kind": "asked", "thread_id": str(thread_id), "link": f"#orchestrator?thread={thread_id}",
            "cut": max(0, len(question) - orchestrator_routes.QUESTION_CHARS)}


@router.post("/conversations/{conv_id}/quote")
async def quote(conv_id: UUID, body: QuoteIn, request: Request, principal: Principal = Depends(owner)):
    """Quote (spec 15.6): put an engine reply, an agent reply, an orchestrator answer or a sent attachment of this conversation
    into the owner's composer. The server keeps it as the composer's context, so his next message is tainted by it (a card
    from it says "Suggested after reading: ..."); that message clears it. Returns {quote: {kind, id, source, taint,
    text}, pending_quotes}: `text` is the quoted lines ("> ..."), at most 2,000 characters of it."""
    if (body.message_id is None) == (body.attachment_id is None):
        raise HTTPException(422, "quote exactly one message or one file")
    registry = request.app.state.registry
    async with request.app.state.pool.connection() as conn, conn.transaction():
        conv = await _conversation(conn, principal, conv_id, lock=True)
        if body.message_id is not None:
            row = await (await conn.execute(
                "select * from chat_messages where id = %s and conversation_id = %s", (body.message_id, conv_id))
                ).fetchone()
            if not row:
                raise HTTPException(404, "message not found")
            if row["role"] == "owner" or row["status"] != "done":
                raise HTTPException(409, f"only a finished reply, agent message or {instance.orchestrator()} answer can be quoted")
            kind, ref, raw = "message", row["id"], row["text"] or ""
        else:
            row = await (await conn.execute(
                """select id, name, text from chat_attachments where id = %s and conversation_id = %s
                   and user_id = %s and message_id is not null""",
                (body.attachment_id, conv_id, principal.user_id))).fetchone()
            if not row:
                raise HTTPException(404, "file not found")
            if not (row["text"] or "").strip():
                raise HTTPException(409, "this file has no text to quote")
            kind, ref, raw = "attachment", row["id"], row["text"]
        taint, source = chat._source_taint(kind, row, registry)
        pending = [q for q in conv["pending_quotes"] or [] if q.get("id") != str(ref)]
        pending = (pending + [{"kind": kind, "id": str(ref)}])[-QUOTES_MAX:]
        await conn.execute("update chat_conversations set pending_quotes = %s where id = %s",
                           (json.dumps(pending), conv_id))
    cut = raw.strip()[:chat.QUOTE_CHARS]
    lines = "\n".join(f"> {ln}" if ln.strip() else ">" for ln in cut.splitlines())
    return {"quote": {"kind": kind, "id": str(ref), "source": source, "taint": taint, "text": lines + "\n"},
            "pending_quotes": pending}


@router.delete("/conversations/{conv_id}/quote")
async def clear_quotes(conv_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The owner cleared his composer: the quoted context is dropped (his next message is not tainted by it)."""
    async with request.app.state.pool.connection() as conn:
        await _conversation(conn, principal, conv_id)
        await conn.execute("update chat_conversations set pending_quotes = '[]' where id = %s", (conv_id,))
    return {"pending_quotes": []}


@router.delete("/conversations/{conv_id}/quote/{ref_id}")
async def drop_quote(conv_id: UUID, ref_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The owner removed one quote from his composer: only that source leaves the quoted context; the others stay, so his
    next message is tainted by exactly what he still quotes (final review P2). Not quoted: nothing changes."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        conv = await _conversation(conn, principal, conv_id, lock=True)
        pending = [q for q in conv["pending_quotes"] or [] if q.get("id") != str(ref_id)]
        await conn.execute("update chat_conversations set pending_quotes = %s where id = %s",
                           (json.dumps(pending), conv_id))
    return {"pending_quotes": pending}


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: UUID, request: Request, only_if_empty: bool = False,
                              principal: Principal = Depends(owner)):
    """Delete conversation (owner, after the app's confirm step): a running chain is stopped first, then its
    messages and attachments (originals and text) go in one transaction. Archiving is the way to keep one.
    `only_if_empty=1` is the screen's own clean-up of a chat it made for a file that was then removed: 409 (and
    nothing deleted) when the conversation has any message or attachment, so a mistake can never destroy content."""
    rt, pool = _rt(request), request.app.state.pool
    async with pool.connection() as conn:
        await _conversation(conn, principal, conv_id)
    if rt.busy(conv_id):
        await rt.stop(conv_id)
    if not rt.reserve(conv_id):  # held for the delete: no new message can start a chain meanwhile
        raise HTTPException(409, "a reply is still being written in this conversation; try again")
    try:
        async with pool.connection() as conn, conn.transaction():
            await _conversation(conn, principal, conv_id, lock=True)
            if only_if_empty and await (await conn.execute(
                    """select 1 where exists (select 1 from chat_messages where conversation_id = %s)
                          or exists (select 1 from chat_attachments where conversation_id = %s)""",
                    (conv_id, conv_id))).fetchone():
                raise HTTPException(409, "this conversation is not empty; nothing was deleted")
            # Its cards stay as history (unlinked by the delete). One still open is decided first, in this transaction,
            # so it can never be approved without its conversation: dismissed, or expired if past its 24 h.
            closed = await (await conn.execute(
                """update proposals set status = case when expires_at <= now() then 'expired' else 'dismissed' end,
                       decided_at = case when expires_at <= now() then decided_at else now() end
                   where chat_conversation_id = %s and status = 'proposed' returning id, status""",
                (conv_id,))).fetchall()
            for c in closed:
                if c["status"] == "dismissed":
                    await audit.record(conn, action="proposal.dismiss", outcome="ok", actor_user_id=principal.user_id,
                                       device_id=principal.device_id, target=str(c["id"]),
                                       detail={"why": "its Chat conversation was deleted"})
            n_files = len(await (await conn.execute(
                "delete from chat_attachments where conversation_id = %s returning id", (conv_id,))).fetchall())
            n_msgs = len(await (await conn.execute(
                "delete from chat_messages where conversation_id = %s returning id", (conv_id,))).fetchall())
            await conn.execute("delete from chat_conversations where id = %s", (conv_id,))
            await audit.record(conn, action="chat.delete_conversation", outcome="ok", actor_user_id=principal.user_id,
                               device_id=principal.device_id, target=str(conv_id),
                               detail={"messages": n_msgs, "attachments": n_files, "cards_closed": len(closed)})
    finally:
        rt.release(conv_id)
    return {"deleted": True}


@router.post("/conversations/{conv_id}/stop")
async def stop(conv_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        await _conversation(conn, principal, conv_id)
    return {"stopped": await _rt(request).stop(conv_id)}


@router.post("/messages/{message_id}/to-loki")
async def to_loki(message_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Send a reply to the orchestrator (the owner's tap): a new orchestrator question tainted "chat", answered in the background."""
    state = request.app.state
    async with state.pool.connection() as conn:
        m = await (await conn.execute(
            """select m.* from chat_messages m join chat_conversations c on c.id = m.conversation_id
               where m.id = %s and c.user_id = %s""", (message_id, principal.user_id))).fetchone()
    if not m:
        raise HTTPException(404, "message not found")
    if m["role"] not in chat.ENGINES or m["status"] != "done":
        raise HTTPException(409, f"only a finished reply from Claude or ChatGPT can be sent to {instance.orchestrator()}")
    first_line = next((ln.strip() for ln in m["text"].splitlines() if ln.strip()), "")
    question = orchestrator_routes.cut_question(_loki_head(m), m["text"])
    thread_id = await orchestrator_routes.ask_from_chat(state, principal, question, f"From Chat: {first_line[:60]}",
                                                        _rt(request).track)
    async with state.pool.connection() as conn:
        await audit.record(conn, action="chat.to_loki", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(message_id),
                           detail={"thread_id": str(thread_id), "engine": m["role"]})
    return {"thread_id": str(thread_id)}


# --- engines and the ChatGPT sign-in --------------------------------------------------------------------------------

@router.get("/engines")
async def engines(request: Request, principal: Principal = Depends(owner)):
    return await chat.engines_status(request.app.state, principal.user_id)


@router.post("/chatgpt/login")
async def chatgpt_login(request: Request, principal: Principal = Depends(owner)):
    """Start "Sign in with ChatGPT" (device code): {login_id, url, code}. Needs the 10-minute passkey step-up."""
    _need_step_up(principal)
    try:
        out = await codex_login.start(principal.user_id)
    except codex_login.LoginError as exc:
        raise HTTPException(400, str(exc)) from None
    async with request.app.state.pool.connection() as conn:
        await audit.record(conn, action="chat.chatgpt_login", outcome="started", actor_user_id=principal.user_id,
                           device_id=principal.device_id)
    return out


@router.get("/chatgpt/login/{login_id}")
async def chatgpt_login_status(login_id: str, principal: Principal = Depends(owner)):
    """'pending' | 'done' | 'failed' | 'unknown' (not this person's, never existed, or long finished)."""
    return {"status": codex_login.status(login_id, principal.user_id),
            "signed_in": codex_login.signed_in(principal.user_id)}


@router.delete("/chatgpt/login")
async def chatgpt_logout(request: Request, principal: Principal = Depends(owner)):
    """Sign out of ChatGPT: the private Codex home is deleted (after a reply that is running). Needs the step-up."""
    _need_step_up(principal)
    await codex_login.sign_out(principal.user_id)
    async with request.app.state.pool.connection() as conn:
        await audit.record(conn, action="chat.chatgpt_logout", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id)
    return {"signed_in": False}
