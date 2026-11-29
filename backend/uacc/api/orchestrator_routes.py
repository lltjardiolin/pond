"""/api/v2/orchestrator: bring-your-own-model orchestrator that answers from command-center evidence and acts
through its tools (internal messages to main agents; anything outside the company becomes a card)."""
import asyncio
import contextlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from .. import (agent_loop, agent_tools, audit, channels, claude_login, codex_engine, orch_runs, memvault, orchestrator,
               skills, vault)
from . import memory_routes
from .proposal_routes import _out as proposal_out
from .proposal_routes import with_venture_options
from ..auth import Principal
from .deps import owner
from .. import instance

router = APIRouter(prefix="/api/v2/orchestrator")
log = logging.getLogger("uacc.orchestrator_routes")
DAILY_SPEND_CAP_USD = 5.0
DAILY_UNPRICED_QUESTIONS = 300


class QuestionGate:
    """One orchestrator question at a time per person. `users` counts the holder and everyone waiting, so a free gate
    (users == 0) means the lock is free too and the in-app path can take it without ever waiting: there is no
    instant between a release and the next waiter's wake-up where the app would queue behind a connector job."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0
        self.connector = 0  # how many of `users` are connector jobs (holding or queued)
        self.automation = 0  # how many are the unattended 07:00/18:00 runs (holding or queued)

    def busy_reason(self) -> str:
        """Why the app's question was refused: "connector" while a Claude/ChatGPT job holds or waits for the gate,
        "automation" while the morning plan or evening report does, else "in_app" (another tab or device)."""
        return "connector" if self.connector else "automation" if self.automation else "in_app"

    def try_enter(self) -> bool:
        """The app's non-blocking entry; on True the caller must use hold() (or leave())."""
        if self.users:
            return False
        self.users += 1
        return True

    def leave(self) -> None:
        self.users -= 1

    @contextlib.asynccontextmanager
    async def hold(self):
        """After try_enter(): the lock is free (users was 0), so acquiring it does not wait."""
        try:
            async with self.lock:
                yield
        finally:
            self.leave()

    @contextlib.asynccontextmanager
    async def wait(self, *, source: str = "connector"):
        """The connector's entry (source "connector") and the unattended runs' (source "automation"): queue behind
        whoever holds or waits (asyncio.Lock wakes waiters in order)."""
        if source not in ("connector", "automation"):
            raise ValueError(source)
        self.users += 1
        setattr(self, source, getattr(self, source) + 1)
        try:
            async with self.lock:
                yield
        finally:
            setattr(self, source, getattr(self, source) - 1)
            self.leave()


def busy(gate: QuestionGate, message: str) -> HTTPException:
    """The 429 for a refused in-app question: the message plus why (the UI words the connector case)."""
    return HTTPException(429, {"message": message, "reason": gate.busy_reason()})


_gates: dict[UUID, QuestionGate] = {}


def question_gate(user_id) -> QuestionGate:
    return _gates.setdefault(user_id, QuestionGate())


class ProviderIn(BaseModel):
    kind: str
    label: str = Field(default="", max_length=60)
    model: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._:/-]+$")
    api_key: str | None = Field(default=None, max_length=400)


class BackupIn(BaseModel):
    backup: bool


class ModelIn(BaseModel):
    model: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._:/-]+$")  # as ProviderIn.model


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    provider_id: UUID | None = None
    focus_session_id: UUID | None = None
    thread_id: UUID | None = None
    # The channel a NEW conversation starts in (one of the person's active channels); ignored for an existing one.
    channel_id: UUID | None = None
    # Release 3.4 Task 4 fix round 2: "app" when the client wrote or prefilled the question (tracker Check, retry,
    # About, card Edit, Ask again, Mail's draft ask, the suggestion chips): it is then not the owner's own words.
    composed: Literal["app"] | None = None


# The shapes of the questions the app writes itself around ids and titles (tracker Check / retry / About, Ask again,
# card Edit, Mail's draft ask): recognised here too, so a client that sends no marker is not trusted blindly.
_APP_COMPOSED = re.compile(r"\binstruction T:[0-9a-f-]{36}|\b[Cc]ard [0-9a-f]{8}-[0-9a-f]{4}-|\bE:[0-9a-f]{32}\b")


def own_words(body: AskIn, via: str | None) -> str | None:
    """The owner's own words for this turn (TurnContext.question, read by save_lead's own-words check), or None: a question
    the app composed or prefilled, one through the connector or an unattended run, or Chat's Send to the orchestrator (a model's
    reply; ask_from_chat marks it composed)."""
    if via not in (None, "chat") or body.composed is not None or _APP_COMPOSED.search(body.question):
        return None
    return body.question


class MemoryIn(BaseModel):
    content: str = Field(min_length=1, max_length=500)


HISTORY_TURNS = 6
MEMORY_MAX_NOTES = 2000        # storage; only the notes that fit the per-question budget are sent
MEMORY_PROMPT_NOTES = 30       # per question
MEMORY_PROMPT_CHARS = 6000     # per question
MEMORY_MAX_PINNED = 15
MEMORY_PINNED_CHARS = 3000     # pinned notes never crowd out relevant ones
# Agent names and their company names refer to the same thing; a note about one is relevant to the other.
_ALIASES = [{"atlas", "orbit"}, {"juno", "contoso"}, {"nova", "northwind"}]


def _memory_query(*texts: str) -> str:
    """OR of the meaningful words in the question (and the thread's previous one), as a to_tsquery string."""
    words: list[str] = []
    for text in texts:
        for w in re.findall(r"[a-z0-9]{3,}", (text or "").lower()):
            for group in _ALIASES:
                if w in group:
                    words.extend(sorted(group))
            words.append(w)
    return " | ".join(dict.fromkeys(words[:60]))


async def _recall(conn, user_id, question: str, previous: str | None) -> list[dict]:
    """Pinned notes, then the most relevant, then the newest, until the per-question budget is spent."""
    query = _memory_query(question, previous or "")
    rows = await (await conn.execute(
        """select id, content, pinned, created_at, outside_sources,
                  case when %(q)s <> '' then ts_rank_cd(search, to_tsquery('english', %(q)s)) else 0 end as rank
           from orchestrator_memory where user_id = %(u)s and status = 'active'
             and (pinned or (%(q)s <> '' and search @@ to_tsquery('english', %(q)s)))
           order by pinned desc, rank desc, created_at desc limit 100""", {"q": query, "u": user_id})).fetchall()
    rows += await (await conn.execute(
        """select id, content, pinned, created_at, outside_sources, 0 as rank from orchestrator_memory
           where user_id = %s and status = 'active' and not (id = any(%s)) order by created_at desc limit 10""",
        (user_id, [r["id"] for r in rows]))).fetchall()
    chosen, budget = [], MEMORY_PROMPT_CHARS
    for r in rows:
        if len(chosen) >= MEMORY_PROMPT_NOTES:
            break
        if len(r["content"]) <= budget:
            chosen.append(r)
            budget -= len(r["content"])
    return chosen


# Providers whose engine reaches the app's tools through the Pond bridge (the remember tool included).
SUBSCRIPTIONS = frozenset({"claude_subscription", "chatgpt_subscription"})
CHATGPT = "chatgpt_subscription"


def _provider_out(p: dict) -> dict:
    """Never the key, the token or their ciphertext."""
    out = {"id": str(p["id"]), "kind": p["kind"], "label": p["label"], "model": p["model"],
           "key_last4": p["key_last4"], "is_default": p["is_default"], "is_backup": bool(p.get("is_backup")),
           "created_at": p["created_at"]}
    if p["kind"] == "claude_subscription":
        out["signed_in"] = p.get("oauth_token_ciphertext") is not None
    elif p["kind"] == CHATGPT:
        out["signed_in"] = codex_engine.signed_in(p["user_id"])  # the sign-in lives in the private Codex home
    return out


# --- ChatGPT as the orchestrator's engine (spec 15.5) ---------------------------------------------------------------------

def chatgpt_reason(state: dict, signed_in: bool = True) -> str | None:
    """Why ChatGPT cannot be the orchestrator's engine now (None = it can): "off" (orchestrator_chatgpt_enabled), "version" (Codex is not
    the pinned version), "unchecked" (some the orchestrator tool set has no probe PASS on this binary) or "signed_out" (the
    ChatGPT sign-in from Chat is gone; the gate itself is open)."""
    if state["tools"]:
        return None if signed_in else "signed_out"
    if not state["enabled"]:
        return "off"
    return "version" if not state["version_ok"] else "unchecked"


def _checked_from(state: dict) -> str:
    return (state.get("probe") or {}).get("version") or state["pinned"]


def chatgpt_unavailable_text(state: dict, signed_in: bool = True) -> str:
    reason = chatgpt_reason(state, signed_in)
    if reason == "signed_out":
        return "ChatGPT is signed out (Settings → Chat)"
    if reason == "off":
        return f"ChatGPT is turned off for {instance.orchestrator()} on this server"
    if reason == "version":
        return (f"ChatGPT is unavailable for {instance.orchestrator()}: Codex changed from {_checked_from(state)} to "
                f"{state['version'] or 'an unreadable version'}, and its safety check has not been run on it")
    return f"ChatGPT for {instance.orchestrator()} has not passed its safety check on Codex {state['version']} yet"


async def _claude_fallback(conn, user_id) -> dict | None:
    """The owner's Claude subscription provider, which the orchestrator uses while ChatGPT is unavailable."""
    return await (await conn.execute(
        """select * from llm_providers where user_id = %s and kind = 'claude_subscription' and disabled_at is null
           order by is_default desc, created_at limit 1""", (user_id,))).fetchone()


async def _engine_for(conn, row: dict, state: dict | None = None) -> dict:
    """The provider an orchestrator turn runs on: `row`, or for a ChatGPT row while ChatGPT is not offered (flag off, Codex
    version changed, probe not passed for every orchestrator tool set) or is signed out, the owner's Claude subscription,
    carrying `engine_notice` (shown with the turn) and `chosen_id`. No Claude to fall back on: 409, nothing runs."""
    if row["kind"] != CHATGPT:
        return row
    state = state or await codex_engine.tools_state("loki")
    signed = codex_engine.signed_in(row["user_id"])
    if state["tools"] and signed:
        return row
    claude = await _claude_fallback(conn, row["user_id"])
    why = chatgpt_unavailable_text(state, signed)
    if not claude:
        raise HTTPException(409, f"{why}. Sign in with Claude ({instance.orchestrator()} → Models) so {instance.orchestrator()} can answer meanwhile.")
    return {**claude, "engine_notice": f"{why}, so {instance.orchestrator()} used Claude ({claude['model']}).", "chosen_id": row["id"]}


async def loki_provider(conn, user_id, state: dict | None = None) -> dict | None:
    """The provider the owner's next orchestrator turn runs on (the default, after the ChatGPT fallback), or None when there
    is none (no default, or ChatGPT unavailable with no Claude to fall back on)."""
    row = await (await conn.execute(
        "select * from llm_providers where user_id = %s and is_default and disabled_at is null",
        (user_id,))).fetchone()
    if not row:
        return None
    try:
        return await _engine_for(conn, row, state)
    except HTTPException:
        return None


async def _chatgpt_status(conn, user_id, rows: list[dict], state: dict) -> dict:
    """The orchestrator Models panel's ChatGPT card: sign-in, models, whether it is offered and why not, the probe's last
    PASS, and, while the orchestrator falls back from a chosen ChatGPT, since when and on which Claude model."""
    signed = codex_engine.signed_in(user_id)
    row = next((r for r in rows if r["kind"] == CHATGPT), None)
    fallback = None
    if row is not None and row["is_default"] and not (state["tools"] and signed):
        claude = await _claude_fallback(conn, user_id)
        times = await (await conn.execute(
            """select min(created_at) as since, max(created_at) as last from orchestrator_turns
               where user_id = %s and engine_notice is not null and created_at > coalesce(
                   (select max(created_at) from orchestrator_turns where provider_id = %s), '-infinity')""",
            (user_id, row["id"]))).fetchone()
        fallback = {"model": claude["model"] if claude else None, "since": times["since"], "last": times["last"]}
    probe = state.get("probe")
    return {"signed_in": signed, "models": codex_engine.models(user_id) if signed else [],
            "available": bool(state["tools"]), "reason": chatgpt_reason(state, signed), "version": state["version"],
            "pinned": state["pinned"], "checked_from": _checked_from(state),
            "checked": {"version": probe["version"], "at": probe.get("passed_at")} if probe else None,
            "provider_id": str(row["id"]) if row else None, "fallback": fallback}


def provider_secret(provider: dict) -> str | None:
    """The credential to call this provider with: the decrypted API key, or for `claude_subscription` the owner's
    own decrypted subscription token. None when there is none (a subscription provider then uses the server login)."""
    column = "oauth_token_ciphertext" if provider["kind"] == "claude_subscription" else "api_key_ciphertext"
    ciphertext = provider.get(column)
    return vault.decrypt(ciphertext) if ciphertext is not None else None


@router.get("/providers")
async def providers(request: Request, principal: Principal = Depends(owner)):
    """The owner's providers and the presets to add. ChatGPT is a preset only while it is offered for the orchestrator
    (codex_engine.tools_state("loki")); `chatgpt` describes its card either way, and `loki` names the provider the
    next turn runs on (the Claude fallback while a chosen ChatGPT is unavailable) with its notice."""
    state = await codex_engine.tools_state("loki")
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            "select * from llm_providers where user_id = %s and disabled_at is null order by created_at",
            (principal.user_id,))).fetchall()
        chatgpt = await _chatgpt_status(conn, principal.user_id, rows, state)
        effective = await loki_provider(conn, principal.user_id, state)
    presets = [{"kind": k, "label": v["label"], "needs_key": v["needs_key"],
                "models": codex_engine.models(principal.user_id) if k == CHATGPT else v["models"]}
               for k, v in orchestrator.PROVIDERS.items() if k != CHATGPT or state["tools"]]
    return {"data": [_provider_out(r) for r in rows], "presets": presets, "chatgpt": chatgpt,
            "loki": {"provider_id": str(effective["id"]) if effective else None,
                     "notice": effective.get("engine_notice") if effective else None}}


async def _add_chatgpt(body: ProviderIn, request: Request, principal: Principal) -> dict:
    """Use ChatGPT for the orchestrator: one provider row per owner (no key, no token: the sign-in from Chat is reused), only
    while it is offered, signed in, and on a model the sign-in offers. An existing row just takes the model."""
    state = await codex_engine.tools_state("loki", force=True)
    if not state["tools"]:
        raise HTTPException(409, f"{chatgpt_unavailable_text(state)}.")
    if not codex_engine.signed_in(principal.user_id):
        raise HTTPException(409, "Sign in to ChatGPT first (Settings → Chat).")
    if body.model not in codex_engine.models(principal.user_id):
        raise HTTPException(422, "choose one of the models your ChatGPT sign-in offers")
    preset = orchestrator.PROVIDERS[CHATGPT]
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext('llm_providers:' || %s))", (str(principal.user_id),))
        existing = await (await conn.execute(
            "select id from llm_providers where user_id = %s and kind = %s and disabled_at is null",
            (principal.user_id, CHATGPT))).fetchone()
        if existing:
            row = await (await conn.execute("update llm_providers set model = %s where id = %s returning *",
                                            (body.model, existing["id"]))).fetchone()
        else:
            first = (await (await conn.execute(
                "select count(*) as n from llm_providers where user_id = %s and disabled_at is null",
                (principal.user_id,))).fetchone())["n"] == 0
            row = await (await conn.execute(
                """insert into llm_providers (user_id, kind, label, model, base_url, is_default)
                   values (%s, %s, %s, %s, null, %s) returning *""",
                (principal.user_id, CHATGPT, preset["label"], body.model, first))).fetchone()
        await audit.record(conn, action="llm_provider.add", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"kind": CHATGPT, "model": body.model, "codex": state["version"]})
    return {"provider": _provider_out(row)}


@router.post("/providers")
async def add_provider(body: ProviderIn, request: Request, principal: Principal = Depends(owner)):
    preset = orchestrator.PROVIDERS.get(body.kind)
    if not preset:
        raise HTTPException(422, "unknown provider")
    if body.kind == CHATGPT:
        return await _add_chatgpt(body, request, principal)
    key = (body.api_key or "").strip()
    if preset["needs_key"] and len(key) < 8:
        raise HTTPException(422, "this provider needs an API key")
    if preset["models"] and body.kind == "claude_subscription" and body.model not in preset["models"]:
        raise HTTPException(422, "choose one of the listed Claude models")
    async with request.app.state.pool.connection() as conn, conn.transaction():
        first = (await (await conn.execute(
            "select count(*) as n from llm_providers where user_id = %s and disabled_at is null",
            (principal.user_id,))).fetchone())["n"] == 0
        row = await (await conn.execute(
            """insert into llm_providers (user_id, kind, label, model, base_url, api_key_ciphertext, key_last4, is_default)
               values (%s, %s, %s, %s, %s, %s, %s, %s) returning *""",
            (principal.user_id, body.kind, body.label or preset["label"], body.model, preset["base_url"],
             vault.encrypt(key) if key else None, key[-4:] if key else None, first))).fetchone()
        await audit.record(conn, action="llm_provider.add", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"kind": body.kind, "model": body.model})
    return {"provider": _provider_out(row)}


@router.patch("/providers/{provider_id}")
async def change_model(provider_id: UUID, body: ModelIn, request: Request, principal: Principal = Depends(owner)):
    """Change the model an existing provider runs (the Claude subscription only takes the listed Claude models).
    The next turn's provider lookup reads the new model."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        current = await (await conn.execute(
            "select * from llm_providers where id = %s and user_id = %s and disabled_at is null for update",
            (provider_id, principal.user_id))).fetchone()
        if not current:
            raise HTTPException(404, "provider not found")
        if (current["kind"] == "claude_subscription"
                and body.model not in orchestrator.PROVIDERS["claude_subscription"]["models"]):
            raise HTTPException(400, "choose one of the listed Claude models")
        if current["kind"] == CHATGPT and body.model not in codex_engine.models(principal.user_id):
            raise HTTPException(400, "choose one of the models your ChatGPT sign-in offers")
        row = await (await conn.execute(
            "update llm_providers set model = %s where id = %s returning *", (body.model, provider_id))).fetchone()
        await audit.record(conn, action="llm_provider.model", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(provider_id),
                           detail={"kind": current["kind"], "from": current["model"], "to": body.model})
    return {"provider": _provider_out(row)}


@router.post("/providers/{provider_id}/default")
async def make_default(provider_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        chosen = await (await conn.execute(
            "select kind from llm_providers where id = %s and user_id = %s and disabled_at is null",
            (provider_id, principal.user_id))).fetchone()
        if chosen and chosen["kind"] == CHATGPT:
            if not (state := await codex_engine.tools_state("loki"))["tools"]:
                raise HTTPException(409, f"{chatgpt_unavailable_text(state)}.")
            if not codex_engine.signed_in(principal.user_id):  # as _add_chatgpt (Task 7 re-review N-1)
                raise HTTPException(409, "Sign in to ChatGPT first (Settings → Chat).")
        await conn.execute("update llm_providers set is_default = false where user_id = %s", (principal.user_id,))
        row = await (await conn.execute(  # the main model is never also the backup (Release 3.5 Task 5)
            "update llm_providers set is_default = true, is_backup = false where id = %s and user_id = %s "
            "and disabled_at is null returning id", (provider_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "provider not found")
    return {"ok": True}


@router.put("/providers/{provider_id}/backup")
async def set_backup(provider_id: UUID, body: BackupIn, request: Request, principal: Principal = Depends(owner)):
    """Release 3.5 Task 5: the one model that answers an orchestrator turn when the main model fails and the failed attempt
    changed nothing (run_ask). The main model cannot also be the backup; a new backup replaces the old one."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext('llm_providers:' || %s))", (str(principal.user_id),))
        current = await (await conn.execute(
            "select * from llm_providers where id = %s and user_id = %s and disabled_at is null for update",
            (provider_id, principal.user_id))).fetchone()
        if not current:
            raise HTTPException(404, "provider not found")
        if body.backup and current["is_default"]:
            raise HTTPException(409, "The main model cannot also be the backup.")
        if body.backup:
            await conn.execute("update llm_providers set is_backup = false where user_id = %s and id <> %s",
                               (principal.user_id, provider_id))
        row = await (await conn.execute("update llm_providers set is_backup = %s where id = %s returning *",
                                        (body.backup, provider_id))).fetchone()
        await audit.record(conn, action="llm_provider.backup", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(provider_id),
                           detail={"backup": body.backup, "kind": current["kind"], "model": current["model"]})
    return {"provider": _provider_out(row)}


@router.delete("/providers/{provider_id}")
async def remove_provider(provider_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Removal destroys the stored ciphertext; the row stays for the audit trail of past answers."""
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            """update llm_providers set disabled_at = now(), is_default = false, is_backup = false,
                   api_key_ciphertext = null, oauth_token_ciphertext = null
               where id = %s and user_id = %s and disabled_at is null returning id""",
            (provider_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "provider not found")
        await audit.record(conn, action="llm_provider.remove", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(provider_id))
    return {"ok": True}


async def _provider(conn, principal: Principal, provider_id: UUID | None, *, fallback: bool = True) -> dict:
    """The provider for an orchestrator turn: the one named, else the default. With `fallback` (every turn), a ChatGPT
    provider that is not offered right now gives way to the Claude subscription (see _engine_for)."""
    if provider_id:
        row = await (await conn.execute(
            "select * from llm_providers where id = %s and user_id = %s and disabled_at is null",
            (provider_id, principal.user_id))).fetchone()
    else:
        row = await (await conn.execute(
            "select * from llm_providers where user_id = %s and is_default and disabled_at is null",
            (principal.user_id,))).fetchone()
    if not row:
        raise HTTPException(409, "connect a model first (Orchestrator → Models)")
    return await _engine_for(conn, row) if fallback else row


async def _call(request: Request, provider: dict, history: list[dict], prompt: str) -> orchestrator.Answer:
    key = provider_secret(provider)
    if provider["kind"] == "claude_subscription":
        return await orchestrator.ask_claude_subscription(provider["model"], history, prompt, oauth_token=key)
    if provider["kind"] == CHATGPT:  # the connection check: one talk-only reply, no tools
        try:
            out = await codex_engine.run(provider["model"], "Reply briefly.", history, prompt, None,
                                         user_id=provider["user_id"], tools=False, timeout_s=60)
        except codex_engine.CodexError as exc:
            raise orchestrator.ProviderError(exc.message) from None
        return orchestrator.Answer(out["text"], "end_turn", out["usage"])
    if provider["kind"] == "anthropic":
        return await orchestrator.ask_claude(key, provider["model"], history, prompt,
                                             http_client=getattr(request.app.state, "llm_http_client", None))
    return await orchestrator.ask_openai_compatible(provider["kind"], key, provider["model"], history, prompt,
                                                    client=request.app.state.http)


class LoginFinishIn(BaseModel):
    login_id: str = Field(min_length=1, max_length=100)
    code: str = Field(min_length=1, max_length=1000)


@router.post("/claude-login/start")
async def claude_login_start(principal: Principal = Depends(owner)):
    """Start signing in this owner's own Claude subscription; they open the returned link and paste back the code."""
    try:
        return await claude_login.start(principal.user_id)
    except claude_login.LoginError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/claude-login/finish")
async def claude_login_finish(body: LoginFinishIn, request: Request, principal: Principal = Depends(owner)):
    """Store the subscription token encrypted on the owner's Claude subscription provider (created if they have
    none). The token is never returned or logged."""
    try:
        token = await claude_login.finish(body.login_id, principal.user_id, body.code)
    except claude_login.LoginError as exc:
        raise HTTPException(400, str(exc)) from None
    preset = orchestrator.PROVIDERS["claude_subscription"]
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext('llm_providers:' || %s))",
                           (str(principal.user_id),))  # one row per owner even if two finishes race
        existing = await (await conn.execute(
            """select id from llm_providers where user_id = %s and kind = 'claude_subscription' and disabled_at is null
               order by is_default desc, created_at limit 1""", (principal.user_id,))).fetchone()
        has_default = await (await conn.execute(
            "select 1 from llm_providers where user_id = %s and is_default and disabled_at is null",
            (principal.user_id,))).fetchone() is not None
        if existing:
            row = await (await conn.execute(
                """update llm_providers set oauth_token_ciphertext = %s, key_last4 = %s,
                       is_default = is_default or not %s
                   where id = %s returning *""",
                (vault.encrypt(token), token[-4:], has_default, existing["id"]))).fetchone()
        else:
            row = await (await conn.execute(
                """insert into llm_providers (user_id, kind, label, model, base_url, oauth_token_ciphertext,
                       key_last4, is_default)
                   values (%s, 'claude_subscription', %s, %s, null, %s, %s, %s) returning *""",
                (principal.user_id, preset["label"], preset["models"][0], vault.encrypt(token), token[-4:],
                 not has_default))).fetchone()
        await audit.record(conn, action="llm_provider.claude_login", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]),
                           detail={"created": existing is None})
    return {"provider": _provider_out(row)}


@router.post("/providers/{provider_id}/test")
async def test_provider(provider_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        provider = await _provider(conn, principal, provider_id, fallback=False)  # test the one asked about
    gate = question_gate(principal.user_id)
    if not gate.try_enter():
        raise busy(gate, "one request at a time")
    async with gate.hold():
        try:
            answer = await _call(request, provider, [], "Connection check from the command center. Reply with: OK")
        except orchestrator.ProviderError as exc:
            return {"ok": False, "error": str(exc)}
        async with request.app.state.pool.connection() as conn:  # counts toward the daily caps
            await conn.execute(
                """insert into orchestrator_turns (user_id, device_id, provider_id, model, question, answer, usage)
                   values (%s, %s, %s, %s, '(connection test)', %s, %s)""",
                (principal.user_id, principal.device_id, provider["id"], provider["model"], answer.text[:200],
                 json.dumps(answer.usage)))
    return {"ok": True, "reply": answer.text[:200], "usage": answer.usage}


def card_out(p: dict) -> dict:
    """A proposal as an orchestrator card: the proposal shape plus its effect class, why it needs a tap, which
    untrusted sources the turn had read, and the batch it can be approved with."""
    return {**proposal_out(p), "effect": p["effect"], "reason": p["reason"], "taint_source": p["taint_source"],
            "batch_id": str(p["batch_id"]) if p["batch_id"] else None,
            "thread_id": str(p["thread_id"]) if p["thread_id"] else None,
            "chat_conversation_id": str(p["chat_conversation_id"]) if p.get("chat_conversation_id") else None}


def _instruction_out(registry, t: dict) -> dict:
    """An orchestrator instruction with the agent's reply (result_excerpt is agent-written: show it as data)."""
    return {"id": str(t["id"]), "title": t["title"], "agent": registry.display_name(t["integration_id"], t["profile_key"]),
            "integration_id": t["integration_id"],
            "profile_key": t["profile_key"], "tracker_state": t["tracker_state"] or "queued",
            "execution_state": t["execution_state"], "verification_status": t["verification_status"],
            "result_excerpt": t["result_excerpt"], "nudge_count": t["nudge_count"],
            "proposal_id": str(t["proposal_id"]) if t["proposal_id"] else None,
            "created_at": t["created_at"], "updated_at": t["updated_at"]}


_AGENT_TEXT = re.compile(r"<agent_content>(?!</agent_content>)")


def initial_taint(ev: orchestrator.Evidence, prior: list[dict], filing: dict | None = None, *,
                  thread_taint=(), recalled=()) -> list[str]:
    """Untrusted sources already in the prompt before any tool runs (design 6.1: the app decides, not the model):
    "evidence" when the snapshot holds agent-written text, "history" when a replayed earlier turn carried agent
    text or tool results (a turn stored before taint was recorded counts as tainted), "filing" when the
    conversation's topic was filed during a tainted turn.
    Release 3.4 Task 6 fix round 1 (I-1): what came from email or Apollo keeps that origin. "history:email" /
    "history:apollo" when any earlier turn of this conversation (`thread_taint`: every turn's tainted_by, not only the
    replayed ones) read email or Apollo, directly or derived; "filing:<origin>" for a topic filed in such a turn;
    "memory:<origin>" for a recalled memory note saved in one (`recalled`: rows with outside_sources)."""
    taint = []
    if any(_AGENT_TEXT.search(line) for line in ev.lines):
        taint.append("evidence")
    if any(t["tainted_by"] is None or t["tainted_by"] or _tainting_steps(t["steps"]) for t in prior):
        taint.append("history")
    if filing and filing.get("topic_tainted"):
        taint.append("filing")
    taint += agent_tools.derived_labels("history", agent_tools.outside_origins(
        [t for row in thread_taint for t in row or []]))
    taint += agent_tools.derived_labels("filing", (filing or {}).get("topic_outside") or [])
    taint += agent_tools.derived_labels("memory", agent_tools.outside_origins(
        [o for r in recalled for o in r.get("outside_sources") or []]))
    return taint


# Tools whose results hold only app-written data (or that read nothing): a replayed step of one of these does not
# taint the history. Fail closed: any other or unknown tool (recent_sessions, read_session, tracker...) still does.
# search_documents/read_document and search_memory/memory_links are not here: their steps record whether they read
# untrusted text (step["untrusted"], see _step_taints).
NON_TAINTING_TOOLS = frozenset({"file_conversation", "list_channels", "agents_status", "remember", "mark_instruction",
                                "mark_instructions",  # Release 3.5: app-written results only (ids, errors)
                                "request_from_agent", "message_agent", "create_reminder",
                                # Task 5: app-stored, owner-approved playbook text; the orchestrator's own plan/playbook drafts
                                "read_playbook", "propose_playbook", "propose_morning_plan",
                                # Release 3.3: the owner-approved weekly plan; the orchestrator's own weekly plan draft
                                "read_weekly_plan", "propose_weekly_plan",
                                # their results hold only the orchestrator's own draft fields and a card id; the turn that wrote
                                # them keeps its own taint (search_email, read_email, draft_reply read mail: not here)
                                "draft_email", "send_email",
                                # Release 3.4: the Leads list holds only rows the owner saved or confirmed (pending ones are
                                # never listed); save_lead/update_lead return only the fields the orchestrator gave
                                "list_leads", "save_lead", "update_lead",
                                # Release 3.4 Task 5: the same for the Ideas list and the orchestrator's idea saves and updates
                                "list_ideas", "save_idea", "update_idea",
                                # Release 3.6 Task 6: their results hold only the target or panel kind the orchestrator gave
                                "show_link", "show_panel"})


# Release 3.3 (designer's call 8): the orchestrator standing in for the planner in the Friday weekly review gets no mail tools at all.
NO_EMAIL_AUTOMATIONS = frozenset({"weekly_review"})


def email_allowed(settings, via: str | None) -> bool:
    """Whether an orchestrator turn gets the email tools: email on, and not a question asked through the connector (Claude
    or ChatGPT never reach the owner's mail, directly or through the orchestrator)."""
    return bool(getattr(settings, "email_enabled", False)) and via != "connector"


def _step_taints(step) -> bool:
    if not isinstance(step, dict):
        return True
    if step.get("tool") in agent_tools.DOCUMENT_TOOLS | agent_tools.MEMORY_TOOLS:
        # A document read (or a memory vault search or links step, release 3.2a) taints only when it read untrusted
        # or agent-reported text; a step without the marker counts as tainting.
        return step.get("untrusted") is not False
    return step.get("tool") not in NON_TAINTING_TOOLS


def _tainting_steps(steps) -> bool:
    if not steps:
        return False
    if not isinstance(steps, list):
        return True
    return any(_step_taints(s) for s in steps)


async def daily_cap_reached(conn, user_id) -> str | None:
    """The refusal message when the person's daily orchestrator limit is reached, else None."""
    spend = await (await conn.execute(
        """select coalesce(sum((usage->>'cost_usd')::numeric), 0) as usd,
                  count(*) filter (where usage->>'cost_usd' is null
                                   or coalesce((usage->>'unpriced')::boolean, false)) as unpriced
           from orchestrator_turns where user_id = %s and created_at > now() - interval '1 day'
                and pond_agent_id is null""",
        (user_id,))).fetchone()
    if spend["usd"] >= DAILY_SPEND_CAP_USD or spend["unpriced"] >= DAILY_UNPRICED_QUESTIONS:
        return (f"daily orchestrator limit reached (${DAILY_SPEND_CAP_USD:.0f} or "
                f"{DAILY_UNPRICED_QUESTIONS} questions on unpriced models)")
    return None


# Release 3.5 Task 5: how much of the main model's error the backup notice quotes.
BACKUP_ERROR_CHARS = 120


# The sentence agent_loop adds to a ChatGPT error after any tool step; inside the notice's parentheses it misleads.
_KEPT_NOTE = " Anything it already did is shown above."


def _quoted(error: str) -> str:
    return error.replace(_KEPT_NOTE, "")[:BACKUP_ERROR_CHARS]


def backup_notice(error: str, model: str) -> str:
    return f"{instance.orchestrator()}'s main model failed ({_quoted(error)}), so {instance.orchestrator()} used the backup ({model})."


def backup_failed_notice(error: str, model: str) -> str:
    """The notice of a turn whose backup failed too (fix 1, M1): the row then carries the backup's error."""
    return f"{instance.orchestrator()}'s main model failed ({_quoted(error)}), and the backup ({model}) failed too."


def changed_nothing(ctx, pre_count: int, taint_before: list[str] = ()) -> bool:
    """Whether a failed attempt left nothing a second attempt could repeat:
    - no card and no instruction;
    - every step it recorded after the turn's `pre_count` preloaded steps is a read (agent_tools.READ_ONLY_TOOLS);
      any other step, even a failed or refused one, counts as a write;
    - every tool call it STARTED is a read (fix 1, C1: a call cut off by the engine's timeout, or one that raised
      inside a bridge, records no step but is in ctx.started, recorded before it ran);
    - no call is still in flight (fix 1, I2: a bridge that did not close in time may still be running one);
    - it did not newly read Apollo (the "apollo" taint appears before any Apollo result: a quota was spent)."""
    if ctx.cards or ctx.instructions or getattr(ctx, "running", 0):
        return False
    if any(name not in agent_tools.READ_ONLY_TOOLS for name in getattr(ctx, "started", ())):
        return False
    if agent_tools.APOLLO_TAINT in ctx.tainted_by and agent_tools.APOLLO_TAINT not in taint_before:
        return False
    return all(st.get("tool") in agent_tools.READ_ONLY_TOOLS for st in ctx.steps[pre_count:])


async def _backup_for(pool, user_id, failed: dict) -> dict | None:
    """The owner's backup provider for a turn whose model `failed` (after _engine_for): None when there is none, it
    is not offered (a ChatGPT backup with no Claude to fall back on), or it resolves to the provider that failed."""
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "select * from llm_providers where user_id = %s and is_backup and not is_default and disabled_at is null",
            (user_id,))).fetchone()
        if not row:
            return None
        try:
            engine = await _engine_for(conn, row)
        except HTTPException:
            return None
    return None if engine["id"] == failed["id"] else engine


def _used(usage: dict | None) -> bool:
    return bool(usage) and any(isinstance(v, (int, float)) and not isinstance(v, bool) and v
                               for k, v in usage.items() if k != "cost_usd")


def added_usage(first: dict | None, second: dict | None) -> dict | None:
    """Two attempts' usage as one turn's (Release 3.5 Task 5): token counts added up, `served_by` the later one's,
    and `cost_usd` the sum of the priced attempts (None when none was priced). When one attempt that used tokens
    was priced and the other was not, the turn also carries `"unpriced": true` (fix 1, I1), so daily_cap_reached
    counts both its dollars and an unpriced question. An attempt that used nothing adds nothing."""
    if not _used(first):
        return second
    if not _used(second):
        # the later attempt names the model that answered (the answer's footer: served_by, billing)
        return {**second, **first, **{k: second[k] for k in ("served_by", "billing") if k in second}} \
            if second else first
    out = dict(second)
    for key, value in first.items():
        if key not in ("cost_usd", "served_by", "unpriced") and isinstance(value, (int, float)) \
                and not isinstance(value, bool):
            out[key] = (out.get(key) or 0) + value
    costs = [u.get("cost_usd") for u in (first, second)]
    known = [c for c in costs if c is not None]
    out["cost_usd"] = round(sum(known), 5) if known else None
    if known and (None in costs or first.get("unpriced") or second.get("unpriced")):
        out["unpriced"] = True
    else:
        out.pop("unpriced", None)
    return out


@router.post("/ask")
async def ask(body: AskIn, request: Request, principal: Principal = Depends(owner)):
    gate = question_gate(principal.user_id)
    if not gate.try_enter():  # never waits: a held or queued gate is a 429 at once
        raise busy(gate, "one question at a time")
    async with gate.hold():
        return await run_ask(request.app.state, principal, body)


# Release 3.6 Task 1: how long POST /runs waits for the turn row (RUN_STARTED) before it gives up with a 500 (fix
# round 1: past build_evidence's slowest case, one hanging agent at the 20 s connector timeout).
RUN_START_S = 60


@router.post("/runs", status_code=202)
async def start_run(body: AskIn, request: Request, principal: Principal = Depends(owner)):
    """Start an orchestrator turn that runs on its own (a viewer leaving never stops it): 202 {turn_id, thread_id} as soon as
    the turn row exists; follow it with GET /runs/{turn_id}/events. Refuses exactly as POST /ask does, before any task
    or row exists: 429 while another question runs, then turn_refusals' 409 / 404 / 429."""
    state = request.app.state
    gate = question_gate(principal.user_id)
    if not gate.try_enter():  # never waits, as /ask
        raise busy(gate, "one question at a time")
    try:
        async with state.pool.connection() as conn:
            await turn_refusals(conn, state, principal, body)
    except BaseException:
        gate.leave()
        raise
    run = orch_runs.Run(principal.user_id)
    run.task = start_run_task(state, principal, body, gate, run)
    state.orch_runs.register(run)
    started = asyncio.create_task(run.started.wait())
    try:
        await asyncio.wait({started, run.task}, timeout=RUN_START_S, return_when=asyncio.FIRST_COMPLETED)
    finally:
        started.cancel()
    if run.turn_id is None:
        if run.task.done() and not run.task.cancelled():
            raise run.task.exception() or HTTPException(500, f"{instance.orchestrator()} could not start.")  # e.g. a refusal raced in
        raise HTTPException(500, f"{instance.orchestrator()} could not start.")
    return {"turn_id": str(run.turn_id), "thread_id": str(run.thread_id)}


def start_run_task(state, principal: Principal, body: AskIn, gate: QuestionGate, run: orch_runs.Run) -> asyncio.Task:
    """The detached job of a run whose gate the caller entered (try_enter): it holds the gate for the turn. A task
    cancelled before it first runs never reaches hold(), so its done callback gives the gate back instead."""
    held = [False]

    async def job() -> dict:
        held[0] = True  # from here hold()'s finally gives the gate back (no await before its try)
        async with gate.hold():
            return await run_ask(state, principal, body, sink=run)

    task = asyncio.create_task(job())
    task.add_done_callback(lambda _: None if held[0] else gate.leave())
    return task


@router.get("/runs/current")
async def current_run(request: Request, principal: Principal = Depends(owner)):
    """The person's orchestrator run: running, or finished less than orch_runs.KEEP_S seconds ago; else {"run": null}."""
    run = request.app.state.orch_runs.current(principal.user_id)
    if run is None:
        return {"run": None}
    return {"turn_id": str(run.turn_id), "thread_id": str(run.thread_id), "done": run.done}


@router.post("/runs/{turn_id}/stop")
async def stop_run(turn_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """Stop the person's running orchestrator turn: what it already did stays, nothing new starts, and the turn is stored
    stopped (orch_runs.Run.stop). {"stopped": false} when the run already finished or is not theirs or not live."""
    run = request.app.state.orch_runs.get(principal.user_id, turn_id)
    return {"stopped": bool(run is not None and await run.stop())}


@router.get("/runs/{turn_id}/events")
async def run_events(turn_id: UUID, request: Request, after: int | None = None,
                     principal: Principal = Depends(owner)):
    """The run's events as text/event-stream: those after `after` (or the Last-Event-ID header), then live ones; the
    stream ends after RUN_FINISHED or RUN_ERROR. 404 once the run is no longer kept (the saved turn remains)."""
    run = request.app.state.orch_runs.get(principal.user_id, turn_id)
    if run is None:
        raise HTTPException(404, {"message": "This answer is no longer live."})
    if after is None:
        try:
            after = int(request.headers.get("last-event-id", "0"))
        except ValueError:
            after = 0
    return StreamingResponse(orch_runs.sse(run, after), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no"})


async def turn_refusals(conn, state, principal: Principal, body: AskIn) -> tuple[dict, UUID | None, dict | None]:
    """The refusals an orchestrator turn meets before anything is created (run_ask's first read, and POST /runs before it
    starts a run, so the two cannot drift): 409 with no model connected, 404 for a conversation or channel that is
    not the person's, 429 at the daily limit. Returns (provider, the existing thread's id or None, the channel row a
    new conversation starts in or None)."""
    provider = await _provider(conn, principal, body.provider_id)
    await channels.ensure_defaults(conn, principal.user_id, state.registry)
    thread_id, start_channel = None, None
    if body.thread_id:
        thread = await (await conn.execute(
            "select id from orchestrator_threads where id = %s and user_id = %s and archived_at is null "
            "and pond_agent_id is null", (body.thread_id, principal.user_id))).fetchone()
        if not thread:
            raise HTTPException(404, "conversation not found")
        thread_id = thread["id"]
    elif body.channel_id:
        start_channel = await (await conn.execute(
            """select id, slug, title, integration_id, profile_key from channels
               where id = %s and user_id = %s and archived_at is null""",
            (body.channel_id, principal.user_id))).fetchone()
        if not start_channel:
            raise HTTPException(404, "channel not found")
    if capped := await daily_cap_reached(conn, principal.user_id):
        raise HTTPException(429, capped)
    return provider, thread_id, start_channel


async def run_ask(state, principal: Principal, body: AskIn, *, extra_taint: tuple[str, ...] = (),
                  via: str | None = None, on_turn=None, automation: str | None = None, now=None,
                  pre_steps: tuple[dict, ...] = (), context: str | None = None,
                  sink: orch_runs.Run | None = None, readonly: bool = False) -> dict:
    """One orchestrator turn (the body of POST /ask). The caller holds question_gate(principal.user_id). `extra_taint` names
    untrusted sources the question itself comes from (the connector passes "connector"); they lead the turn's taint.
    `on_turn(conn, turn_id)`, if given, runs in the transaction that creates the turn row (the connector records
    its job's turn there). `via` ("chat", "connector", "automation") picks the turn's tool set
    (agent_tools.toolset_for); `automation` names the unattended run ("morning_plan" | "evening_report" |
    "weekly_review", which gets no email tools). `pre_steps`: tool steps the app already ran for this turn before
    the model (the 07:00 run's reads, Release 3.4 Task 14): they lead the turn's stored steps, so replaying the turn
    taints a later one exactly as when the model made those calls; they do not count toward the model's budget.
    `context`: data the app read for this turn (the 07:00 run's playbooks, tracker, report...), given to the model as
    an <app_context> block after the evidence; it is never stored with the turn, replayed as history or used for
    recall (Task 14 fix round 1), and its taint comes in through extra_taint. Raises HTTPException as the route
    does.
    `sink` (Release 3.6 Task 1, POST /runs only): the live run this turn reports to. run_ask then sets its turn and
    thread ids, sends the tools' step events there (ctx.on_event) and emits RUN_STARTED once the turn row exists,
    then RUN_FINISHED with {"turn": <this function's return value>} or RUN_ERROR (code "failed" with the 502's
    message and thread id, or "internal"). Every other caller passes none, and its turn emits nothing.
    `readonly` (Release 3.7 Task 7 fix round 1): the turn's tool set is agent_tools' read-only "chat_wrapup"."""
    if sink is None:
        return await _run_ask(state, principal, body, extra_taint=extra_taint, via=via, on_turn=on_turn,
                              automation=automation, now=now, pre_steps=pre_steps, context=context,
                              readonly=readonly)
    try:
        result = await _run_ask(state, principal, body, extra_taint=extra_taint, via=via, on_turn=on_turn,
                                automation=automation, now=now, pre_steps=pre_steps, context=context, sink=sink,
                                readonly=readonly)
    except Exception as exc:
        if sink.events:  # a refusal before the turn row existed has no run to end: POST /runs re-raises it
            if isinstance(exc, HTTPException) and exc.status_code == 502:
                detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
                sink.emit("RUN_ERROR", message=str(detail.get("message") or f"{instance.orchestrator()} could not answer."),
                          code="failed", threadId=detail.get("thread_id"))
            else:  # /ask's 500 names no conversation; /ask's `shown` rule picks whether this one does
                ctx = sink.ctx
                shown = body.thread_id is not None or (ctx is not None and (ctx.cards or ctx.instructions))
                sink.emit("RUN_ERROR", message="The orchestrator hit an internal error.", code="internal",
                          threadId=str(sink.thread_id) if shown else None)
        raise
    sink.emit("RUN_FINISHED", threadId=result["turn"]["thread_id"], runId=result["turn"]["id"],
              result=jsonable_encoder(result))
    return result


async def _run_ask(state, principal: Principal, body: AskIn, *, extra_taint: tuple[str, ...], via: str | None,
                   on_turn, automation: str | None, now, pre_steps: tuple[dict, ...], context: str | None,
                   sink: orch_runs.Run | None = None, readonly: bool = False) -> dict:
    async with state.pool.connection() as conn:
        provider, thread_id, start_channel = await turn_refusals(conn, state, principal, body)
        # 1: only real answers become history; empty or failed turns would break the provider request.
        prior = list(reversed(await (await conn.execute(
            """select question, answer, steps, tainted_by from orchestrator_turns
               where thread_id = %s and error is null and coalesce(answer, '') <> ''
               order by created_at desc limit %s""",
            (thread_id, HISTORY_TURNS))).fetchall())) if thread_id else []
        filing = ({**start_channel, "topic": None, "topic_tainted": False} if start_channel
                  else await _filing(conn, principal.user_id, thread_id))
        thread_taint = [r["tainted_by"] for r in await (await conn.execute(
            "select tainted_by from orchestrator_turns where thread_id = %s", (thread_id,))).fetchall()] \
            if thread_id else []
        recalled = await _recall(conn, principal.user_id, body.question,
                                 prior[-1]["question"] if prior else None)
        # Release 3.9 Task 8: the orchestrator's skills (the built-in and the ones the person attached), listed after
        # the memory
        loki_skills = await skills.loki_skills(conn, principal.user_id)
    skills_text = skills.skills_block(loki_skills)  # R11: the same <skills> block as a Pond agent's turn
    skills_text = f"{skills_text}\n\n" if skills_text else ""
    history = [m for t in prior for m in ({"role": "user", "content": t["question"]},
                                          {"role": "assistant", "content": t["answer"]})]

    observed_at = datetime.now(UTC)
    ev = await orchestrator.build_evidence(state.pool, state.registry, state.hermes, principal.user_id,
                                           focus_session_id=str(body.focus_session_id) if body.focus_session_id else None)
    app_context = f"<app_context>\n{context}\n</app_context>\n\n" if context else ""
    prompt = (f"{orchestrator.memory_block([r["content"] for r in recalled])}"
              f"{skills_text}{orchestrator.now_line(observed_at)}"
              f"{ev.text(observed_at)}\n\n{app_context}"
              f"{_conversation_block(filing, state.registry)}\n<question>{body.question}</question>")
    api_key = provider_secret(provider)

    # The thread and turn rows exist before the loop: cards and instructions the tools create point at both.
    new_thread = thread_id is None
    async with state.pool.connection() as conn, conn.transaction():
        if new_thread:
            thread_id = (await (await conn.execute(
                "insert into orchestrator_threads (user_id, title, channel_id) values (%s, %s, %s) returning id",
                (principal.user_id, body.question.strip()[:80],
                 start_channel["id"] if start_channel else await channels.general_id(conn, principal.user_id)))
                ).fetchone())["id"]
        turn = await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, provider_id, model, question, thread_id,
                   memory_ids, evidence_count, engine_notice)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id, created_at""",
            (principal.user_id, principal.device_id, provider["id"], provider["model"], body.question, thread_id,
             [r["id"] for r in recalled], len(ev.links), provider.get("engine_notice")))).fetchone()
        if on_turn is not None:
            await on_turn(conn, turn["id"])
    ctx = agent_tools.TurnContext(
        pool=state.pool, registry=state.registry, hermes=state.hermes, user_id=principal.user_id,
        device_id=principal.device_id, thread_id=thread_id, turn_id=turn["id"], evidence=ev,
        tainted_by=list(dict.fromkeys([*extra_taint, *initial_taint(ev, prior, filing, thread_taint=thread_taint,
                                                                    recalled=recalled)])),
        batch_id=uuid.uuid4(),
        steps=[dict(st) for st in pre_steps],
        email=email_allowed(getattr(state, "settings", None), via) and automation not in NO_EMAIL_AUTOMATIONS,
        via=via, automation=automation, now=now, readonly=readonly,
        question=own_words(body, via))
    text_shown = {"any": False, "open": None}  # Release 3.6 Task 3: live answer text since the last reset

    def on_event(type_, fields):
        if type_ == "TEXT_MESSAGE_START":
            text_shown["open"] = fields.get("messageId")
        elif type_ == "TEXT_MESSAGE_CONTENT":
            text_shown["any"] = True
        elif type_ == "TEXT_MESSAGE_END":
            text_shown["open"] = None
        sink.emit(type_, **fields)

    def reset_text(reason: str, *, always: bool = False) -> None:
        """The streamed text is discarded (a backup switch, a breach, a failure): a message the failed engine left
        open is ended first, then CUSTOM text_reset. Nothing for a turn with no viewer."""
        if sink is None or not (always or text_shown["any"] or text_shown["open"]):
            return
        if text_shown["open"] is not None:
            sink.emit("TEXT_MESSAGE_END", messageId=text_shown["open"])
        text_shown.update(any=False, open=None)
        sink.emit("CUSTOM", name="text_reset", value={"reason": reason})

    if sink is not None:  # a viewer can watch this turn: its steps and text go live from here
        sink.turn_id, sink.thread_id, sink.ctx = turn["id"], thread_id, ctx
        ctx.on_event = on_event
        sink.emit("RUN_STARTED", threadId=str(thread_id), runId=str(turn["id"]))

    async def attempt(engine: dict, key: str | None, earlier_usage: dict | None = None):
        """One run of the model loop: (result, None, None) or, on a ProviderError, (None, error, usage so far).
        Any other exception stores the failed turn and propagates (it never falls back)."""
        try:
            done = await agent_loop.run_turn(engine, key, ctx, history, prompt, http_client=state.http,
                                             llm_http_client=getattr(state, "llm_http_client", None))
        except orchestrator.ProviderError as exc:
            no_backup[0] = bool(getattr(exc, "no_backup", False))
            return None, str(exc), added_usage(earlier_usage, getattr(exc, "partial_usage", None))
        except Exception as exc:
            reset_text("error")
            await _finish_failed(state.pool, principal, engine, turn["id"], thread_id, ctx, ev,
                                 "The orchestrator hit an internal error.",
                                 added_usage(earlier_usage, getattr(exc, "partial_usage", None)))
            raise
        done.usage = added_usage(earlier_usage, done.usage)
        return done, None, None

    partial_usage = None  # the usage known so far: a failed main attempt's, while the backup runs
    answered = False
    try:
        no_backup = [False]  # the engine said its failure may hide a side effect (a lock-down breach): never fall back
        taint_before = list(ctx.tainted_by)
        result, error, partial_usage = await attempt(provider, api_key)
        main, main_error = provider, error
        # never after Stop (Release 3.6 Task 2): a stopped turn ends, it does not move to another model
        if error and not no_backup[0] and not ctx.stopping and changed_nothing(ctx, len(pre_steps), taint_before):
            # Release 3.5 Task 5: the owner's backup model answers instead, once, in the same turn row, with the same
            # history, prompt and context (the reads already done stay in ctx.steps, the taint as accumulated). The
            # evidence `ev` is shared too, so the backup may cite what the main attempt's reads added (fix 1, M3): those
            # reads stay in the turn's steps and taint, so that is never looser.
            try:
                backup = await _backup_for(state.pool, principal.user_id, provider)
                if backup is not None:
                    engine = {**backup, "engine_notice": backup_notice(error, backup["model"])}
                    async with state.pool.connection() as conn:
                        await conn.execute(
                            "update orchestrator_turns set provider_id = %s, model = %s, engine_notice = %s "
                            "where id = %s",
                            (engine["id"], engine["model"], engine["engine_notice"], turn["id"]))
            except Exception:  # fix 1, M4: the turn keeps the main model's error and usage
                await _finish_failed(state.pool, principal, provider, turn["id"], thread_id, ctx, ev, error,
                                     partial_usage)
                raise
            if backup is not None:
                provider = engine

                # fix 1, M1: the failed row says both failed, not that the backup answered
                async def say_backup_failed():
                    nonlocal provider
                    provider = {**provider, "engine_notice": backup_failed_notice(main_error, provider["model"])}
                    async with state.pool.connection() as conn:
                        await conn.execute("update orchestrator_turns set engine_notice = %s where id = %s",
                                           (provider["engine_notice"], turn["id"]))
                # Release 3.6 Task 3: the main model's streamed text goes, and the viewer is told who answers now
                reset_text("backup", always=True)
                if sink is not None:
                    sink.emit("CUSTOM", name="backup_switch", value={"notice": engine["engine_notice"]})
                try:
                    result, error, partial_usage = await attempt(provider, provider_secret(provider), partial_usage)
                except Exception:  # final review Minor 3: an internal error in the backup is a failed backup too
                    await say_backup_failed()
                    raise
                if error:
                    await say_backup_failed()

        if error:
            # a lock-down breach always resets (the viewer must not keep what the session wrote); a plain failure
            # only when text was shown
            if no_backup[0]:
                reset_text("lockdown", always=True)
            else:
                reset_text("error")
            await _finish_failed(state.pool, principal, provider, turn["id"], thread_id, ctx, ev, error, partial_usage)
            # A brand-new conversation that did nothing stays hidden; one the turn acted in is worth opening.
            shown = not new_thread or ctx.cards or ctx.instructions
            raise HTTPException(502, {"message": error, "thread_id": str(thread_id) if shown else None})

        # final fix M6: an internal error in the finalising tail (the transaction, the buttons, the audit row, the
        # filing) stores the turn failed before it propagates, so it never stays running until the next restart
        try:
            text, memory_notes = result.text, []
            if provider["kind"] not in SUBSCRIPTIONS:  # fallback alongside the remember tool
                text, memory_notes = orchestrator.extract_memory_suggestions(text)
            if automation == "evening_report":  # spec 15.3: a "done" line with no T: citation: "Reported, not cited"
                from .. import board  # board imports agent_tools, as this module does; lazy keeps the import simple

                text = board.post_check(text)
            if automation == "weekly_review":  # the stand-in assessment is stored masked from the start (parked T7 M1)
                from .. import weekly  # weekly imports this package's modules; lazy keeps the import order simple

                text = weekly.mask_untrusted(text)
            citations, invalid = orchestrator.check_citations(text, ev)

            async with state.pool.connection() as conn, conn.transaction():
                for note in memory_notes:
                    await agent_tools.suggest_memory(conn, principal.user_id, note, turn["id"],  # 8: skips duplicates
                                                     tainted_by=ctx.tainted_by)
                suggested = [{**m, "id": str(m["id"])} for m in await (await conn.execute(
                    """select id, content, status from orchestrator_memory where turn_id = %s and status = 'pending'
                       order by created_at""", (turn["id"],))).fetchall()]
                cards = [card_out(p) for p in await with_venture_options(conn, await (await conn.execute(
                    "select * from proposals where turn_id = %s order by created_at", (turn["id"],))).fetchall())]
                if not text.strip():
                    text = "(See the suggestion below.)" if (cards or suggested) else "(No answer text.)"
                await conn.execute(
                    """update orchestrator_turns set answer = %s, stop_reason = %s, citations = %s,
                           invalid_citations = %s, evidence_count = %s, usage = %s, steps = %s, tainted_by = %s
                       where id = %s""",
                    (text, result.stop_reason, json.dumps(citations), json.dumps(invalid), len(ev.links),
                     json.dumps(result.usage), json.dumps(result.steps), ctx.tainted_by, turn["id"]))
                await conn.execute("update orchestrator_threads set updated_at = now() where id = %s", (thread_id,))
                filed = await _filing(conn, principal.user_id, thread_id)
                # Release 3.6 Task 6: the buttons and panels, made from the stored steps as every read makes them
                ((links, panels),) = await agent_tools.views_for(conn, principal.user_id, [result.steps])
                await audit.record(conn, action="orchestrator.ask", outcome="ok",
                                   actor_user_id=principal.user_id, device_id=principal.device_id,
                                   target=str(turn["id"]),
                                   detail={"provider": provider["kind"], "model": provider["model"],
                                           "evidence": len(ev.links),
                                           "steps": sum(1 for st in result.steps if not st.get("preloaded")),
                                           "cards": len(ctx.cards), "instructions": len(ctx.instructions),
                                           **({"via": via} if via else {}),
                                           **({"backup_for": {"provider": main["kind"], "model": main["model"]}}
                                              if provider is not main else {})})
                answered = True  # the answer's transaction body is complete (final fix M2)
        except Exception:
            answered = False  # nothing of the answer was saved (a failed commit included)
            reset_text("error")
            try:
                await _finish_failed(state.pool, principal, provider, turn["id"], thread_id, ctx, ev,
                                     "The orchestrator hit an internal error.", result.usage)
            except Exception:
                log.exception("orchestrator turn %s: could not store its failed state", turn["id"])
            raise
    except asyncio.CancelledError:
        # Release 3.6 Task 2: Stop (orch_runs.Run.stop) or shutdown cancelled the turn. It is stored stopped (the owner's
        # Stop) or interrupted (the app is closing), keeping what the turn did; never the backup model. A cancel
        # with no sink outside shutdown (the connector's revocation) is left to the caller's own handling.
        registry = getattr(state, "orch_runs", None)
        closing = bool(getattr(registry, "closing", False))
        if closing or sink is not None:
            wrote = True  # unknown (the write failed or was cut short): reported stopped, as before
            try:  # shielded: a second cancel (Stop twice, shutdown) cannot cut the write short
                wrote = await orch_runs.settle(_finish_cancelled(state.pool, principal, provider, turn["id"],
                                                                 thread_id, ctx, ev, stopped=not closing,
                                                                 usage=partial_usage))
            except Exception:
                log.exception("orchestrator turn %s: could not store its stopped state", turn["id"])
            finally:  # after the write, so a viewer that reloads the thread finds the turn as stored
                if sink is not None and (wrote or not answered):
                    sink.emit("RUN_ERROR", code="interrupted" if closing else "stopped",
                              message=orch_runs.INTERRUPTED_TEXT if closing else orch_runs.STOPPED_TEXT,
                              threadId=str(thread_id))
            if answered and not wrote:
                # final fix M2: the cancel landed after the answer committed: the turn finished, and ends as such
                # (RUN_FINISHED with the saved turn through run_ask; Run.stop then reports it did not stop)
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()
            else:
                raise
        else:
            raise

    # spec 19.4: an answer that could not find what the vault holds is counted in the background (never waits)
    memory_routes.schedule_post_check(state.pool, principal.user_id, turn["id"], text, result.steps)
    return {"turn": {"id": str(turn["id"]), "question": body.question, "answer": text,
                     "stop_reason": result.stop_reason, "citations": citations, "invalid_citations": invalid,
                     "evidence_count": len(ev.links), "observed_at": observed_at, "usage": result.usage,
                     "provider": _provider_out(provider), "created_at": turn["created_at"],
                     "engine_notice": provider.get("engine_notice"),
                     "steps": result.steps, "cards": cards, "proposals": cards, "stopped": False,
                     "links": links, "panels": panels,
                     "feedback": None,
                     "instructions": [str(i) for i in ctx.instructions],
                     "thread_id": str(thread_id), "memory_suggestions": suggested,
                     "channel": {"id": str(filed["id"]), "slug": filed["slug"], "title": filed["title"]},
                     "topic": filed["topic"],
                     "memory_used": [{"id": str(r["id"]), "content": r["content"]} for r in recalled]}}


CHAT_TAINT = "chat"
# The orchestrator's question text is cut to AskIn's limit; a forwarded reply longer than that says so in the question itself.
QUESTION_CHARS = 4000
# Conversations whose Send to the orchestrator answer is still being written (this process; the service runs one).
_answering: set[UUID] = set()


def question_room(head: str, body: str, limit: int = QUESTION_CHARS) -> int:
    """How many characters of `body` fit after `head` (all of it when it fits; else room for the cut marker)."""
    body = body.strip()
    return len(body) if len(head) + len(body) <= limit else max(0, limit - len(head) - 40)


def cut_question(head: str, body: str, limit: int = QUESTION_CHARS) -> str:
    """`head` + `body`, cut to `limit` characters. When `body` does not fit, it is cut (never `head`) and the
    question ends with "(cut: N more characters)" so the orchestrator and the owner both see the reply was not sent whole."""
    body = body.strip()
    room = question_room(head, body, limit)
    if room >= len(body):
        return head + body
    return f"{head}{body[:room].rstrip()}\n\n(cut: {len(body) - room} more characters)"


async def ask_from_chat(state, principal: Principal, question: str, title: str, track, *,
                        thread_id: UUID | None = None, taint: tuple[str, ...] = (CHAT_TAINT,), on_done=None,
                        typed: bool = False, context: str | None = None, readonly: bool = False) -> UUID:
    """An orchestrator question from the Chat tab, answered in the background. Send to the orchestrator (the owner's tap on a reply): a new
    conversation whose question is the reply, tainted "chat" (the default `taint`). @orchestrator in the owner's own message
    (Release 3.1 Task 8): their words, tainted only when they quoted or copied untrusted text (`taint` then "chat", else
    empty), in the conversation's orchestrator thread `thread_id` when it still exists (else a new one titled `title`).
    `typed`: the question is the owner's own @orchestrator text with nothing the app prefilled (Chat's composer); only then, and
    only untainted, does the turn get it as their own words (TurnContext.question). Returns the thread's id at once; `track(task)` registers the background task (cancelled on shutdown);
    `on_done(thread_id, result=<run_ask's result> | error=<text>, turn_id=)` runs when it is answered or failed.
    Refuses like POST /ask before anything is created: 409 with no model connected, 429 at the daily limit or while
    another question runs (one orchestrator turn at a time per person). A failure after that leaves a failed turn in the
    thread, so the conversation says what went wrong.
    `context` (Release 3.7 Task 7, an agent session's wrap-up): data the app read for the turn, run_ask's <app_context>
    (never stored with the turn); its taint comes in through `taint`; `readonly`: the read-only tool set (run_ask)."""
    question = question.strip()[:QUESTION_CHARS]
    async with state.pool.connection() as conn:
        provider = await _provider(conn, principal, None)
        capped = await daily_cap_reached(conn, principal.user_id)
        if thread_id is not None:
            found = await (await conn.execute(
                "select id from orchestrator_threads where id = %s and user_id = %s and archived_at is null",
                (thread_id, principal.user_id))).fetchone()
            thread_id = found["id"] if found else None
    if capped:
        raise HTTPException(429, capped)
    gate = question_gate(principal.user_id)
    if not gate.try_enter():
        raise busy(gate, "one question at a time")
    try:
        if thread_id is None:
            async with state.pool.connection() as conn, conn.transaction():
                await channels.ensure_defaults(conn, principal.user_id, state.registry)
                thread_id = (await (await conn.execute(
                    "insert into orchestrator_threads (user_id, title, channel_id) values (%s, %s, %s) returning id",
                    (principal.user_id, title.strip()[:80] or "From Chat",
                     await channels.general_id(conn, principal.user_id)))).fetchone())["id"]
    except BaseException:
        gate.leave()
        raise
    turn_ref: dict = {}

    async def on_turn(conn, turn_id) -> None:
        turn_ref["id"] = turn_id

    async def failed(error: str) -> None:
        """Unless run_ask already stored the failed turn, store one: the thread shows the error, never nothing. A
        failure here (e.g. the database is down) is logged, never raised out of the background task."""
        if "id" in turn_ref:
            return
        try:
            async with state.pool.connection() as conn:
                row = await (await conn.execute(
                    """insert into orchestrator_turns (user_id, device_id, provider_id, model, question, thread_id,
                           error, tainted_by)
                       values (%s, %s, %s, %s, %s, %s, %s, %s) returning id""",
                    (principal.user_id, principal.device_id, provider["id"], provider["model"], question, thread_id,
                     error, list(taint)))).fetchone()
                turn_ref["id"] = row["id"]
                await conn.execute("update orchestrator_threads set updated_at = now() where id = %s", (thread_id,))
        except Exception:
            log.exception(f"{instance.orchestrator()} question from Chat: could not store the failed turn")

    async def done(**kw) -> None:
        if on_done is not None:
            try:
                await on_done(thread_id, turn_id=turn_ref.get("id"), **kw)
            except Exception:
                log.exception(f"{instance.orchestrator()} question from Chat: could not post the answer back")

    async def job() -> None:
        async with gate.hold():
            try:
                # Send to the orchestrator (a model's reply) or a tainted or prefilled @orchestrator: never the owner's own words
                composed = "app" if taint or not typed else None
                result = await run_ask(state, principal, AskIn(question=question, thread_id=thread_id,
                                                               composed=composed),
                                       extra_taint=tuple(taint), via="chat", on_turn=on_turn, context=context,
                                       readonly=readonly)
            except HTTPException as exc:
                detail = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
                log.warning(f"{instance.orchestrator()} question from Chat failed: %s", detail)
                await failed(str(detail or f"{instance.orchestrator()} could not answer."))
                await done(error=str(detail or f"{instance.orchestrator()} could not answer."))
            except Exception:
                log.exception(f"{instance.orchestrator()} question from Chat failed")
                await failed(f"{instance.orchestrator()} hit an internal error.")
                await done(error=f"{instance.orchestrator()} hit an internal error.")
            else:
                await done(result=result)
            finally:
                _answering.discard(thread_id)

    _answering.add(thread_id)
    track(asyncio.create_task(job()))
    return thread_id


async def _filing(conn, user_id, thread_id) -> dict:
    """The conversation's channel (#general when it has none, its channel is archived, or for a conversation not
    created yet) and topic."""
    row = await (await conn.execute(
        """select c.id, c.slug, c.title, c.integration_id, c.profile_key, t.topic, t.topic_tainted, t.topic_outside
           from orchestrator_threads t join channels c on c.id = t.channel_id and c.user_id = t.user_id
                                         and c.archived_at is null
           where t.id = %s and t.user_id = %s""", (thread_id, user_id))).fetchone() if thread_id else None
    if row:
        return row
    general = await (await conn.execute(
        "select id, slug, title, integration_id, profile_key from channels where id = %s",
        (await channels.general_id(conn, user_id),))).fetchone()
    # A conversation in an archived channel keeps its topic; only the channel falls back to #general.
    thread = (await (await conn.execute(
        "select topic, topic_tainted, topic_outside from orchestrator_threads where id = %s and user_id = %s",
        (thread_id, user_id))).fetchone() or {}) if thread_id else {}
    return {**general, "topic": thread.get("topic"), "topic_tainted": bool(thread.get("topic_tainted")),
            "topic_outside": list(thread.get("topic_outside") or [])}


def _conversation_block(filing: dict, registry) -> str:
    """Where this conversation is filed, for the orchestrator: channel, its main agent (if any) and the topic."""
    agent = registry.display_name(filing["integration_id"], filing["profile_key"]) if filing["integration_id"] else ""
    attrs = (f'channel="#{orchestrator._esc(filing["slug"])}" title="{orchestrator._esc(filing["title"])}" '
             f'main_agent="{orchestrator._esc(agent)}" ')
    # Filed = given a topic. A conversation already in a channel other than #general (started there, or moved
    # there by the owner) without a topic still needs the orchestrator to name one, in that channel.
    if filing["topic"]:
        attrs += 'filed="yes"'
    elif filing["slug"] != "general":
        attrs += 'filed="needs_topic"'
    else:
        attrs += 'filed="no"'
    if filing["topic"]:
        attrs += f' topic="{orchestrator._esc(filing["topic"])}"'
    return f"<conversation {attrs}/>\n"


async def _finish_failed(pool, principal: Principal, provider: dict, turn_id, thread_id, ctx, ev, error: str,
                         usage: dict | None = None) -> None:
    """A failed turn keeps its row, with the error, whatever steps ran before the failure and the usage (cost
    included) of the model rounds that did run, so they count toward the daily caps."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            # usage is not null: an error with no partial usage (the subscription engines) keeps the row's own
            "update orchestrator_turns set error = %s, steps = %s, evidence_count = %s, tainted_by = %s, "
            "usage = coalesce(%s::jsonb, usage) where id = %s",
            (error, json.dumps(ctx.steps), len(ev.links), ctx.tainted_by,
             json.dumps(usage) if usage is not None else None, turn_id))
        if ctx.cards or ctx.instructions:
            await conn.execute("update orchestrator_threads set updated_at = now() where id = %s", (thread_id,))
        await audit.record(conn, action="orchestrator.ask", outcome="error", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(turn_id),
                           detail={"provider": provider["kind"], "model": provider["model"],
                                   "evidence": len(ev.links),
                                   "steps": sum(1 for st in ctx.steps if not st.get("preloaded")),
                                   "cards": len(ctx.cards), "instructions": len(ctx.instructions)})


async def _finish_cancelled(pool, principal: Principal, provider: dict, turn_id, thread_id, ctx, ev, *,
                            stopped: bool, usage: dict | None = None) -> bool:
    """Release 3.6 Task 2: a turn whose task was cancelled, as _finish_failed stores a failed one (the steps that
    ran, the taint, the usage known; the thread bumped if it acted): stopped by the owner (error STOPPED_TEXT,
    stopped_at now) or interrupted by a shutdown (error INTERRUPTED_TEXT, stopped_at null). Only a turn still
    running changes, so a late cancel never overwrites a stored answer or error. Returns whether it wrote."""
    async with pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            "update orchestrator_turns set error = %s, stopped_at = case when %s then now() end, steps = %s, "
            "evidence_count = %s, tainted_by = %s, usage = coalesce(%s::jsonb, usage) "
            "where id = %s and answer is null and error is null returning id",
            (orch_runs.STOPPED_TEXT if stopped else orch_runs.INTERRUPTED_TEXT, stopped, json.dumps(ctx.steps),
             len(ev.links), ctx.tainted_by, json.dumps(usage) if usage is not None else None, turn_id))).fetchone()
        if row is None:
            return False
        if ctx.cards or ctx.instructions:
            await conn.execute("update orchestrator_threads set updated_at = now() where id = %s", (thread_id,))
        await audit.record(conn, action="orchestrator.ask", outcome="stopped" if stopped else "interrupted",
                           actor_user_id=principal.user_id, device_id=principal.device_id, target=str(turn_id),
                           detail={"provider": provider["kind"], "model": provider["model"],
                                   "evidence": len(ev.links),
                                   "steps": sum(1 for st in ctx.steps if not st.get("preloaded")),
                                   "cards": len(ctx.cards), "instructions": len(ctx.instructions)})
    return True


async def sweep_interrupted_turns(pool, before: datetime) -> int:
    """At startup (Release 3.6 Task 2): an orchestrator turn created before this process started that has neither an answer
    nor an error was cut off by a restart (the turn ran in the old process): it is stored interrupted, so it never
    shows as running forever. Returns how many."""
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            """update orchestrator_turns set error = %s
               where answer is null and error is null and created_at < %s returning id""",
            (orch_runs.INTERRUPTED_TEXT, before))).fetchall()
    if rows:
        log.warning("%d orchestrator turn(s) a restart interrupted were marked interrupted", len(rows))
    return len(rows)


# A conversation shows in the lists once a turn answered or acted (a card or an instruction). Release 3.9 (design
# note 3): a Pond agent's conversations are its own, never the orchestrator's.
_VISIBLE_THREAD = """t.pond_agent_id is null
                     and (exists (select 1 from orchestrator_turns a where a.thread_id = t.id and a.error is null
                                  and a.answer is not null)
                      or exists (select 1 from proposals p where p.thread_id = t.id)
                      or exists (select 1 from tasks k where k.thread_id = t.id))"""
# The conversation's own channel while it is active; no match (no channel, or an archived one) means #general.
_ACTIVE_CHANNEL_JOIN = """left join channels c on c.id = t.channel_id and c.user_id = t.user_id
                                and c.archived_at is null"""
TOPICS_PER_CHANNEL = 20


async def _general(conn, user_id) -> dict:
    """The person's #general for display: a plain read, creating or restoring it only when it is missing or
    archived (so polling the conversation list never rewrites the row)."""
    row = await (await conn.execute(
        "select id, slug, title from channels where user_id = %s and slug = 'general' and archived_at is null",
        (user_id,))).fetchone()
    return row or await (await conn.execute(
        "select id, slug, title from channels where id = %s", (await channels.general_id(conn, user_id),))).fetchone()


def _channel_ref(row: dict, general: dict) -> dict:
    """{id, slug, title} of a row's active channel (channel_id, slug, ctitle), else of #general."""
    if row.get("channel_id"):
        return {"id": str(row["channel_id"]), "slug": row["slug"], "title": row["ctitle"]}
    return {"id": str(general["id"]), "slug": general["slug"], "title": general["title"]}


@router.get("/threads")
async def threads(request: Request, channel_id: UUID | None = None,
                  principal: Principal = Depends(owner)):
    """Conversations with at least one answered turn, or in which a turn acted (a card or an instruction): a
    question that failed without doing anything leaves no empty conversation in the list. With `channel_id`, only
    that channel's conversations (up to 200; for #general also those with no channel or an archived one)."""
    async with request.app.state.pool.connection() as conn:
        general = await _general(conn, principal.user_id)
        in_channel = "and coalesce(c.id, %s) = %s" if channel_id else ""
        args = (principal.user_id, general["id"], channel_id) if channel_id else (principal.user_id,)
        rows = await (await conn.execute(
            f"""select t.id, t.title, t.created_at, t.updated_at, t.topic, c.id as channel_id, c.slug, c.title as ctitle,
                       count(u.id) as turns
               from orchestrator_threads t left join orchestrator_turns u on u.thread_id = t.id
               {_ACTIVE_CHANNEL_JOIN}
               where t.user_id = %s and t.archived_at is null and {_VISIBLE_THREAD} {in_channel}
               group by t.id, c.id order by t.updated_at desc limit {200 if channel_id else 100}""", args)).fetchall()
    return {"data": [{"id": str(r["id"]), "title": r["title"], "created_at": r["created_at"],
                      "updated_at": r["updated_at"], "turns": r["turns"], "topic": r["topic"],
                      "channel": _channel_ref(r, general)} for r in rows]}


@router.get("/threads/{thread_id}")
async def thread(thread_id: UUID, request: Request, principal: Principal = Depends(owner)):
    """The conversation in time order: turns (with their tool steps), the cards its turns made, and the
    instructions sent to agents with each agent's reply so far."""
    registry = request.app.state.registry
    async with request.app.state.pool.connection() as conn:
        t = await (await conn.execute(
            "select * from orchestrator_threads where id = %s and user_id = %s and archived_at is null "
            "and pond_agent_id is null", (thread_id, principal.user_id))).fetchone()
        if not t:
            raise HTTPException(404, "conversation not found")
        general = await _general(conn, principal.user_id)
        filed = await (await conn.execute(
            "select id as channel_id, slug, title as ctitle from channels "
            "where id = %s and user_id = %s and archived_at is null", (t["channel_id"], principal.user_id))).fetchone() \
            if t["channel_id"] else None
        turns = await (await conn.execute(
            """select id, question, answer, stop_reason, citations, invalid_citations, evidence_count, usage, error,
                      created_at, model, memory_ids, steps, engine_notice, apollo_purged_at,
                      stopped_at is not null as stopped,
                      (select json_build_object('rating', f.rating, 'note', f.note) from orchestrator_feedback f
                        where f.turn_id = orchestrator_turns.id and f.user_id = %s) as feedback
               from orchestrator_turns
               where thread_id = %s
               order by created_at""", (principal.user_id, thread_id))).fetchall()
        ids = [x["id"] for x in turns]
        props = await (await conn.execute(
            "select * from proposals where (turn_id = any(%s) or thread_id = %s) and user_id = %s order by created_at",
            (ids, thread_id, principal.user_id))).fetchall()
        props = await with_venture_options(conn, props)
        tasks = await (await conn.execute(
            """select * from tasks where thread_id = %s and owner_user_id = %s and origin = 'orchestrator'
               order by created_at""", (thread_id, principal.user_id))).fetchall()
        mems = await (await conn.execute(
            "select id, content, status, turn_id from orchestrator_memory where turn_id = any(%s) order by created_at",
            (ids,))).fetchall() if ids else []
        used_ids = list({i for x in turns for i in x["memory_ids"]})
        used = {m["id"]: m["content"] for m in await (await conn.execute(
            "select id, content from orchestrator_memory where id = any(%s) and status = 'active'",
            (used_ids,))).fetchall()} if used_ids else {}
        # Release 3.6 Task 6: an answered turn's buttons and panels, labelled from the app's rows as they are now
        views = await agent_tools.views_for(conn, principal.user_id, [
            x["steps"] if x["answer"] is not None and x["error"] is None and not x["apollo_purged_at"] else []
            for x in turns])
    out = []
    for x, (links, panels) in zip(turns, views):
        memory_ids = x.pop("memory_ids")
        out.append({**x, "id": str(x["id"]),
                    "memory_used": [{"id": str(i), "content": used[i]} for i in memory_ids if i in used], "answer": x["answer"] or (f"(error: {x['error']})" if x["error"] else ""),
                    "links": links, "panels": panels,
                    "proposals": [proposal_out(p) for p in props if p["turn_id"] == x["id"]],
                    "memory_suggestions": [{"id": str(m["id"]), "content": m["content"], "status": m["status"]}
                                           for m in mems if m["turn_id"] == x["id"]]})
    # Still being answered: a Send to the orchestrator job runs for it, or its last turn has neither an answer nor an error
    # while a question holds the orchestrator (another tab). The screen shows "the orchestrator is working…" and polls until it ends.
    last = turns[-1] if turns else None
    pending = thread_id in _answering or bool(
        last and last["answer"] is None and last["error"] is None and question_gate(principal.user_id).users)
    return {"thread": {"id": str(t["id"]), "title": t["title"]}, "turns": out, "pending": pending,
            "channel": _channel_ref(filed or {}, general), "topic": t["topic"],
            "cards": [card_out(p) for p in props if p["effect"] is not None],
            "instructions": [_instruction_out(registry, k) for k in tasks]}


@router.delete("/threads/{thread_id}")
async def archive_thread(thread_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "update orchestrator_threads set archived_at = now() where id = %s and user_id = %s and archived_at is null "
            "returning id", (thread_id, principal.user_id))).fetchone()
    if not row:
        raise HTTPException(404, "conversation not found")
    await memvault.hook_thread(request.app.state.pool, principal.user_id, thread_id)  # its plan and report notes go
    return {"ok": True}


# --- channels (release 1.1) --------------------------------------------------------------------------------

class ChannelIn(BaseModel):
    title: str = Field(max_length=200)


class ChannelPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    archived: bool | None = None


class MoveIn(BaseModel):
    channel_id: UUID
    topic: str | None = Field(default=None, max_length=400)


def _label(raw: str, what: str) -> str:
    """Cleaned like the orchestrator's filing labels (trimmed, control characters removed), 1-80 characters, or 422."""
    text = agent_tools._clean_label(raw)
    if not 1 <= len(text) <= agent_tools.TOPIC_CHARS:
        raise HTTPException(422, f"{what} must be 1-{agent_tools.TOPIC_CHARS} characters")
    return text


def _slug_for(title: str) -> str:
    try:
        return channels.normalise_slug(title)
    except ValueError:
        raise HTTPException(422, "channel name needs 2-30 lowercase letters, digits or dashes") from None


def _channel_out(registry, c: dict, topics: list | None = None) -> dict:
    return {"id": str(c["id"]), "slug": c["slug"], "title": c["title"],
            "main_agent": registry.display_name(c["integration_id"], c["profile_key"]) if c["integration_id"] else None,
            "created_by": c["created_by"], "archived": c["archived_at"] is not None,
            **({"topics": topics} if topics is not None else {})}


@router.get("/channels")
async def list_channels(request: Request, archived: bool = False, principal: Principal = Depends(owner)):
    """Active channels, #general first and then by most recent conversation, each with its newest topics. A
    conversation with no channel or in an archived channel is listed under #general. With `archived=1`, the
    archived channels instead (most recently archived first, no topics: their conversations show under #general)."""
    registry = request.app.state.registry
    if archived:
        async with request.app.state.pool.connection() as conn:
            rows = await (await conn.execute(
                "select * from channels where user_id = %s and archived_at is not null order by archived_at desc",
                (principal.user_id,))).fetchall()
        return {"data": [_channel_out(registry, c, []) for c in rows]}
    async with request.app.state.pool.connection() as conn:
        await channels.ensure_defaults(conn, principal.user_id, registry)
        general = await _general(conn, principal.user_id)
        rows = await (await conn.execute(
            "select * from channels where user_id = %s and archived_at is null order by created_at, slug",
            (principal.user_id,))).fetchall()
        threads_ = await (await conn.execute(
            f"""select coalesce(c.id, %s) as channel, t.id, coalesce(t.topic, t.title) as topic, t.updated_at
                from orchestrator_threads t {_ACTIVE_CHANNEL_JOIN}
                where t.user_id = %s and t.archived_at is null and {_VISIBLE_THREAD}
                order by t.updated_at desc""", (general["id"], principal.user_id))).fetchall()
    by_channel: dict = {}
    last: dict = {}
    for t in threads_:
        last.setdefault(t["channel"], t["updated_at"])
        items = by_channel.setdefault(t["channel"], [])
        if len(items) < TOPICS_PER_CHANNEL:
            items.append({"thread_id": str(t["id"]), "topic": t["topic"], "updated_at": t["updated_at"]})
    rows.sort(key=lambda c: (c["id"] != general["id"], -(last.get(c["id"]) or c["created_at"]).timestamp()))
    return {"data": [_channel_out(registry, c, by_channel.get(c["id"], [])) for c in rows]}


@router.post("/channels")
async def create_channel(body: ChannelIn, request: Request, principal: Principal = Depends(owner)):
    """A channel the owner adds; its slug comes from the title. An archived channel's name is refused (restore it
    with PATCH instead)."""
    title = _label(body.title, "channel title")
    slug = _slug_for(title)
    async with request.app.state.pool.connection() as conn, conn.transaction():
        # Same per-person lock as channels.get_or_create and PATCH: concurrent creates of one name give one 409.
        await conn.execute("select pg_advisory_xact_lock(hashtextextended('channels:' || %s::text, 0))",
                           (principal.user_id,))
        await channels.ensure_defaults(conn, principal.user_id, request.app.state.registry)
        existing = await (await conn.execute(
            "select archived_at from channels where user_id = %s and slug = %s", (principal.user_id, slug))).fetchone()
        if existing and existing["archived_at"] is not None:
            raise HTTPException(409, "That channel is archived; restore it instead.")
        if existing:
            raise HTTPException(409, f"#{slug} already exists")
        try:
            row = await channels.get_or_create(conn, principal.user_id, slug, title=title, created_by="owner")
        except channels.ChannelLimit:
            raise HTTPException(409, f"you already have {channels.MAX_ACTIVE} active channels: archive one first") \
                from None
        await audit.record(conn, action="orchestrator.channel_create", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]), detail={"channel": slug})
    return {"channel": _channel_out(request.app.state.registry, row)}


@router.patch("/channels/{channel_id}")
async def update_channel(channel_id: UUID, body: ChannelPatch, request: Request,
                         principal: Principal = Depends(owner)):
    """Rename (title and slug together) and/or archive or restore a channel. #general cannot be renamed or archived;
    archiving moves no conversation (they show under #general until moved)."""
    title = _label(body.title, "channel title") if body.title is not None else None
    slug = _slug_for(title) if title is not None else None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        # Same per-person lock as channels.get_or_create, so a restore cannot race past the active-channel cap.
        await conn.execute("select pg_advisory_xact_lock(hashtextextended('channels:' || %s::text, 0))",
                           (principal.user_id,))
        row = await (await conn.execute(
            "select * from channels where id = %s and user_id = %s for update",
            (channel_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "channel not found")
        if row["slug"] == "general" and (title is not None or body.archived):
            raise HTTPException(409, "#general cannot be renamed or archived")
        if slug is not None and slug != row["slug"]:
            if await (await conn.execute(
                    "select 1 from channels where user_id = %s and slug = %s and id <> %s",
                    (principal.user_id, slug, channel_id))).fetchone():
                raise HTTPException(409, f"#{slug} already exists")
        if title is not None:
            row = await (await conn.execute(
                "update channels set title = %s, slug = %s where id = %s returning *",
                (title, slug, channel_id))).fetchone()
        if body.archived is True and row["archived_at"] is None:
            row = await (await conn.execute(
                "update channels set archived_at = now() where id = %s returning *", (channel_id,))).fetchone()
        elif body.archived is False and row["archived_at"] is not None:
            active = (await (await conn.execute(
                "select count(*) as n from channels where user_id = %s and archived_at is null",
                (principal.user_id,))).fetchone())["n"]
            if active >= channels.MAX_ACTIVE:
                raise HTTPException(409, f"you already have {channels.MAX_ACTIVE} active channels: archive one first")
            row = await (await conn.execute(
                "update channels set archived_at = null where id = %s returning *", (channel_id,))).fetchone()
        await audit.record(conn, action="orchestrator.channel_update", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(channel_id),
                           detail={"slug": row["slug"], "renamed": title is not None, "archived": body.archived})
    return {"channel": _channel_out(request.app.state.registry, row)}


@router.post("/threads/{thread_id}/move")
async def move_thread(thread_id: UUID, body: MoveIn, request: Request, principal: Principal = Depends(owner)):
    """File a conversation in another of the person's active channels, optionally with a new topic."""
    topic = _label(body.topic, "topic") if body.topic is not None else None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        t = await (await conn.execute(
            "select id, topic from orchestrator_threads where id = %s and user_id = %s and archived_at is null "
            "for update", (thread_id, principal.user_id))).fetchone()
        if not t:
            raise HTTPException(404, "conversation not found")
        c = await (await conn.execute(
            "select id, slug, title, archived_at from channels where id = %s and user_id = %s",
            (body.channel_id, principal.user_id))).fetchone()
        if not c:
            raise HTTPException(404, "channel not found")
        if c["archived_at"] is not None:
            raise HTTPException(409, f"#{c['slug']} is archived: restore it first")
        topic = topic if topic is not None else t["topic"]
        # The owner filing it themselves vouches for the topic: it no longer counts as agent-influenced.
        await conn.execute("update orchestrator_threads set channel_id = %s, topic = %s, topic_tainted = false, "
                           "topic_outside = '{}' where id = %s", (c["id"], topic, thread_id))
        await audit.record(conn, action="orchestrator.move", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(thread_id),
                           detail={"channel": c["slug"], "topic_changed": body.topic is not None})
    return {"ok": True, "channel": {"id": str(c["id"]), "slug": c["slug"], "title": c["title"]}, "topic": topic}


@router.get("/memory")
async def memory(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select id, content, origin, status, pinned, created_at from orchestrator_memory
               where user_id = %s and status in ('active', 'pending') order by pinned desc, created_at desc""",
            (principal.user_id,))).fetchall()
    return {"data": [{**r, "id": str(r["id"])} for r in rows]}


async def _check_memory_room(conn, principal: Principal, extra: str) -> None:
    used = await (await conn.execute(
        "select count(*) as n from orchestrator_memory where user_id = %s and status = 'active'",
        (principal.user_id,))).fetchone()
    if used["n"] >= MEMORY_MAX_NOTES:
        raise HTTPException(409, f"memory is full ({MEMORY_MAX_NOTES} notes); forget an older note first")


@router.post("/memory")
async def add_memory(body: MemoryIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await _check_memory_room(conn, principal, body.content.strip())
        exists = await (await conn.execute(
            "select 1 from orchestrator_memory where user_id = %s and status = 'active' and lower(content) = lower(%s)",
            (principal.user_id, body.content.strip()))).fetchone()
        if exists:
            raise HTTPException(409, "already remembered")
        row = await (await conn.execute(
            """insert into orchestrator_memory (user_id, content, origin, status, decided_at)
               values (%s, %s, 'owner', 'active', now()) returning id, content, origin, status, pinned, created_at""",
            (principal.user_id, body.content.strip()))).fetchone()
        await audit.record(conn, action="memory.add", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(row["id"]))
    await memvault.hook(request.app.state.pool, principal.user_id, "memory", row["id"])  # Release 3.2a, after commit
    return {"memory": {**row, "id": str(row["id"])}}


async def _set_memory(request: Request, principal: Principal, memory_id: UUID, new: str, allowed_from: tuple):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        row = await (await conn.execute(
            """update orchestrator_memory set status = %s, decided_at = now()
               where id = %s and user_id = %s and status = any(%s) returning id""",
            (new, memory_id, principal.user_id, list(allowed_from)))).fetchone()
        if not row:
            raise HTTPException(404, "memory note not found")
        await audit.record(conn, action=f"memory.{new}", outcome="ok", actor_user_id=principal.user_id,
                           device_id=principal.device_id, target=str(memory_id))
    # confirm writes the note, delete and discard remove it, in the same request (after the commit)
    await memvault.hook(request.app.state.pool, principal.user_id, "memory", memory_id)
    return {"ok": True}


@router.post("/memory/{memory_id}/confirm")
async def confirm_memory(memory_id: UUID, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute("select content from orchestrator_memory where id = %s and user_id = %s",
                                        (memory_id, principal.user_id))).fetchone()
        if row:
            await _check_memory_room(conn, principal, row["content"])
    return await _set_memory(request, principal, memory_id, "active", ("pending",))


@router.post("/memory/{memory_id}/discard")
async def discard_memory(memory_id: UUID, request: Request, principal: Principal = Depends(owner)):
    return await _set_memory(request, principal, memory_id, "discarded", ("pending",))


@router.delete("/memory/{memory_id}")
async def delete_memory(memory_id: UUID, request: Request, principal: Principal = Depends(owner)):
    return await _set_memory(request, principal, memory_id, "deleted", ("active",))


@router.get("/turns")
async def turns(request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select t.id, t.question, t.answer, t.stop_reason, t.citations, t.invalid_citations, t.evidence_count,
                      t.usage, t.error, t.created_at, t.model
               from orchestrator_turns t where t.user_id = %s and t.pond_agent_id is null
               order by t.created_at desc limit 30""",
            (principal.user_id,))).fetchall()
    return {"data": [{**r, "id": str(r["id"])} for r in rows]}


# Release 3.6 Task 5: the owner rates the orchestrator's answers for their own review (Settings → orchestrator feedback). Nothing that builds a
# prompt, the history, memory or evidence reads orchestrator_feedback; only these routes, the thread GET above and the
# Apollo purge (which nulls a purged turn's note) touch it.
FEEDBACK_NOTE_CHARS = 500
FEEDBACK_LIST = 100
FEEDBACK_QUESTION_CHARS = 200
ONLY_ANSWERS = "Only answers can be rated."


class FeedbackIn(BaseModel):
    rating: Literal[-1, 0, 1]
    note: str | None = None

    @field_validator("note")
    @classmethod
    def _trimmed(cls, v: str | None) -> str | None:
        v = (v or "").strip() or None
        if v is not None and len(v) > FEEDBACK_NOTE_CHARS:
            raise ValueError(f"a note is at most {FEEDBACK_NOTE_CHARS} characters")
        return v


@router.put("/turns/{turn_id}/feedback")
async def rate_turn(turn_id: UUID, body: FeedbackIn, request: Request, principal: Principal = Depends(owner)):
    """Thumbs up (1) or down (-1) on one of the owner's answered turns, with an optional note (trimmed; empty is none).
    0 clears the rating and its note. Another person's turn reads as not found; a turn without an answer (still
    running, failed, stopped or interrupted) cannot be rated. A turn already purged of Apollo results keeps no note
    (the purge runs once per turn, so nothing would clear a note written after it)."""
    note = body.note
    async with request.app.state.pool.connection() as conn, conn.transaction():
        turn = await (await conn.execute(
            """select answer, error, stopped_at, apollo_purged_at from orchestrator_turns
               where id = %s and user_id = %s for update""", (turn_id, principal.user_id))).fetchone()
        if not turn:
            raise HTTPException(404, "turn not found")
        if not turn["answer"] or turn["error"] is not None or turn["stopped_at"] is not None:
            raise HTTPException(404, ONLY_ANSWERS)
        if body.rating == 0:
            await conn.execute("delete from orchestrator_feedback where turn_id = %s and user_id = %s",
                               (turn_id, principal.user_id))
            return {"feedback": None}
        if turn["apollo_purged_at"] is not None:
            note = None
        row = await (await conn.execute(
            """insert into orchestrator_feedback (turn_id, user_id, rating, note) values (%s, %s, %s, %s)
               on conflict (turn_id) do update set rating = excluded.rating, note = excluded.note, updated_at = now()
               where orchestrator_feedback.user_id = excluded.user_id
               returning rating, note""", (turn_id, principal.user_id, body.rating, note))).fetchone()
    return {"feedback": {"rating": row["rating"], "note": row["note"]}}


@router.get("/feedback")
async def feedback_list(request: Request, rating: int | None = None, principal: Principal = Depends(owner)):
    """The owner's rated answers, newest first (at most 100), optionally only the thumbs down (-1) or up (1)."""
    if rating not in (None, -1, 1):
        raise HTTPException(422, "rating must be -1 or 1")
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select f.turn_id, t.thread_id, f.rating, f.note, left(t.question, %s) as question, f.created_at
               from orchestrator_feedback f join orchestrator_turns t on t.id = f.turn_id
               where f.user_id = %s and t.user_id = %s and t.pond_agent_id is null
                     and (%s::smallint is null or f.rating = %s::smallint)
               order by f.created_at desc, f.turn_id limit %s""",
            (FEEDBACK_QUESTION_CHARS, principal.user_id, principal.user_id, rating, rating,
             FEEDBACK_LIST))).fetchall()
    return {"data": [{**r, "turn_id": str(r["turn_id"]),
                      "thread_id": str(r["thread_id"]) if r["thread_id"] else None} for r in rows]}


class PinIn(BaseModel):
    pinned: bool


@router.post("/memory/{memory_id}/pin")
async def pin_memory(memory_id: UUID, body: PinIn, request: Request, principal: Principal = Depends(owner)):
    async with request.app.state.pool.connection() as conn, conn.transaction():
        if body.pinned:
            used = await (await conn.execute(
                """select count(*) as n, coalesce(sum(length(content)), 0) as chars from orchestrator_memory
                   where user_id = %s and status = 'active' and pinned and id <> %s""",
                (principal.user_id, memory_id))).fetchone()
            note = await (await conn.execute(
                "select content from orchestrator_memory where id = %s and user_id = %s and status = 'active'",
                (memory_id, principal.user_id))).fetchone()
            if note and (used["n"] >= MEMORY_MAX_PINNED or used["chars"] + len(note["content"]) > MEMORY_PINNED_CHARS):
                raise HTTPException(409, f"up to {MEMORY_MAX_PINNED} pinned notes ({MEMORY_PINNED_CHARS} characters); "
                                         "unpin one first")
        row = await (await conn.execute(
            """update orchestrator_memory set pinned = %s where id = %s and user_id = %s and status = 'active'
               returning id""", (body.pinned, memory_id, principal.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "memory note not found")
        await audit.record(conn, action="memory.pin" if body.pinned else "memory.unpin", outcome="ok",
                           actor_user_id=principal.user_id, device_id=principal.device_id, target=str(memory_id))
    await memvault.hook(request.app.state.pool, principal.user_id, "memory", memory_id)
    return {"ok": True}
