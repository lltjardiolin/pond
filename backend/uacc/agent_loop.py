"""The acting orchestrator's turn: a tool-using loop over the owner's chosen model (release 1).

Anthropic uses the Messages API (`tool_use` -> `tool_result` blocks); OpenAI-compatible providers use
/chat/completions with function `tools` and `tool_calls`; the Claude subscription delegates to Claude Code.
Every tool runs through agent_tools.call_tool, which enforces effect classes and logs each step on the context.
Provider-specific message shaping stays in this module.
"""
import json
from dataclasses import dataclass

import anthropic

from . import agent_tools
from .agent_tools import TurnContext
from .orchestrator import (AGENT_SYSTEM_PROMPT, ProviderError, anthropic_create, anthropic_usage, claude_cost,
                           post_chat, refusal_text)

OPENAI_COMPATIBLE = {"openai", "xai", "minimax", "gemini", "ollama"}


@dataclass
class TurnResult:  # a failed turn's exception carries `partial_usage` instead
    text: str
    stop_reason: str | None
    usage: dict
    steps: list[dict]


def _stopped(text: str, max_steps: int) -> str:
    note = f"(Stopped after {max_steps} steps. Ask me to continue.)"
    return f"{text.rstrip()}\n\n{note}" if text.strip() else note


def _result_text(result: dict) -> str:
    return json.dumps(result, default=str, ensure_ascii=False)


MAX_CALLS = 8  # tool calls per turn, the same bound as the subscription engine (claude_code.MAX_STEPS)
STEP_LIMIT = "Step limit reached. Stop now and report what you did so far."


async def _call(ctx: TurnContext, budget: dict, name: str, args) -> dict:
    """Run one tool call unless the turn already ran MAX_CALLS; later calls get the step-limit error, unrun."""
    if budget["calls"] >= MAX_CALLS:
        budget["capped"] = True
        return {"error": STEP_LIMIT}
    budget["calls"] += 1
    return await agent_tools.call_tool(ctx, name, args)


async def run_turn(provider: dict, api_key: str | None, ctx: TurnContext, history: list[dict], prompt: str, *,
                   http_client=None, llm_http_client=None, max_steps: int = 8) -> TurnResult:
    kind, model = provider["kind"], provider["model"]
    if kind == "claude_subscription":
        from .claude_code import ClaudeCodeError, run_agent  # Task 6 engine; imported lazily

        try:
            # api_key carries the decrypted subscription OAuth token (None = the server's own Claude login).
            return await run_agent(model, AGENT_SYSTEM_PROMPT, history, prompt, ctx, oauth_token=api_key,
                                   toolset=agent_tools.toolset_for(ctx))
        except ClaudeCodeError as exc:
            raise ProviderError(str(exc)) from None
    if kind == "chatgpt_subscription":
        return await _chatgpt_turn(model, ctx, history, prompt)
    if kind == "anthropic":
        return await _anthropic_turn(api_key, model, ctx, history, prompt, llm_http_client, max_steps)
    if kind in OPENAI_COMPATIBLE:
        if http_client is None:
            raise ValueError("an HTTP client is required for OpenAI-compatible providers")
        return await _openai_turn(kind, api_key, model, ctx, history, prompt, http_client, max_steps)
    raise ProviderError(f"Unknown provider kind {kind!r}.")


# --- ChatGPT subscription (Codex CLI) ---------------------------------------------------------------

async def _chatgpt_turn(model, ctx: TurnContext, history, prompt) -> TurnResult:
    """The orchestrator on the owner's ChatGPT sign-in (spec 15.5): codex_engine's Chat lock-down with the orchestrator's tool set for this turn
    behind the Pond bridge. Every call goes through agent_tools.call_tool (effect classes, cards, gates, hard rules),
    the same MAX_STEPS bound and the same time limit as the Claude subscription. The sign-in lives in the private
    Codex home, so there is no key."""
    from . import claude_code, codex_engine  # imported lazily, like the Claude engine

    try:
        out = await codex_engine.run(model, AGENT_SYSTEM_PROMPT, history, prompt, ctx, user_id=ctx.user_id,
                                     tools=True, toolset=agent_tools.toolset_for(ctx),
                                     timeout_s=claude_code.TIMEOUT_S)
    except codex_engine.CodexError as exc:
        # Tools that ran before the stop (a card, an instruction) are kept and shown with the failed turn; say so.
        kept = " Anything it already did is shown above." if ctx.steps else ""
        raise ProviderError(exc.message + kept) from None
    return TurnResult(out["text"], "max_steps" if out["steps_capped"] else "end_turn", out["usage"], ctx.steps)


# --- Anthropic Messages API ------------------------------------------------------------------------

async def _anthropic_turn(api_key, model, ctx, history, prompt, http_client, max_steps) -> TurnResult:
    client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=2, timeout=180.0,
                                      **({"http_client": http_client} if http_client else {}))
    messages = history + [{"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
             "served_by": model}
    rounds, budget = 0, {"calls": 0, "capped": False}
    try:
        while True:
            params = dict(
                model=model, max_tokens=16000,
                # Tools and the system prompt never change, so the prefix is cached across rounds and questions.
                system=[{"type": "text", "text": AGENT_SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                # The orchestrator's set without the email tools when the turn may not use them (connector, email off)
                tools=agent_tools.schemas(agent_tools.TOOLSETS[agent_tools.toolset_for(ctx)]), messages=messages,
                output_config={"effort": "medium"})
            resp = await anthropic_create(client, model, params)
            for key, value in anthropic_usage(resp).items():
                usage[key] = value if key == "served_by" else usage[key] + value
            if resp.stop_reason == "refusal":
                return _anthropic_result(refusal_text(resp), "refusal", usage, ctx)
            text = "".join(b.text for b in resp.content if b.type == "text")
            if resp.stop_reason != "tool_use":
                if budget["capped"]:
                    return _anthropic_result(_stopped(text, MAX_CALLS), "max_steps", usage, ctx)
                return _anthropic_result(text, resp.stop_reason, usage, ctx)
            if rounds >= max_steps or budget["calls"] >= MAX_CALLS:
                return _anthropic_result(_stopped(text, MAX_CALLS), "max_steps", usage, ctx)
            # Send the assistant turn back as given (thinking blocks and their signatures included).
            messages = messages + [{"role": "assistant",
                                    "content": [b.model_dump(mode="json", exclude_none=True) for b in resp.content]}]
            results = []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                result = await _call(ctx, budget, block.name, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": _result_text(result),
                                **({"is_error": True} if "error" in result else {})})
            messages = messages + [{"role": "user", "content": results}]
            rounds += 1
    except Exception as exc:  # a later round failed: what the earlier rounds cost still counts toward the caps
        usage["cost_usd"] = claude_cost(usage["served_by"], usage)
        exc.partial_usage = dict(usage)
        raise
    finally:
        if http_client is None:  # never close a shared, injected HTTP client
            await client.close()


def _anthropic_result(text: str, stop_reason, usage: dict, ctx: TurnContext) -> TurnResult:
    usage["cost_usd"] = claude_cost(usage["served_by"], usage)
    return TurnResult(text, stop_reason, usage, ctx.steps)


# --- OpenAI-compatible /chat/completions -----------------------------------------------------------

def _openai_tools(ctx=None) -> list[dict]:
    names = agent_tools.TOOLSETS[agent_tools.toolset_for(ctx)]
    return [{"type": "function", "function": {"name": s["name"], "description": s["description"],
                                              "parameters": s["input_schema"]}} for s in agent_tools.schemas(names)]


def _arguments(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return raw  # call_tool answers non-objects with "arguments must be an object"


async def _openai_turn(kind, api_key, model, ctx, history, prompt, client, max_steps) -> TurnResult:
    messages = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}, *history, {"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0, "served_by": model, "cost_usd": None}
    rounds, budget = 0, {"calls": 0, "capped": False}
    while True:
        try:
            data = await post_chat(kind, api_key, {"model": model, "max_tokens": 4000, "messages": messages,
                                                   "tools": _openai_tools(ctx)}, client=client)
        except Exception as exc:  # keep the tokens of the rounds that did run
            exc.partial_usage = dict(usage)
            raise
        u = data.get("usage") or {}
        usage["input_tokens"] += u.get("prompt_tokens") or 0
        usage["output_tokens"] += u.get("completion_tokens") or 0
        usage["served_by"] = data.get("model") or usage["served_by"]
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        text = str(message.get("content") or "")
        calls = [c for c in (message.get("tool_calls") or []) if isinstance(c, dict)]
        if not calls:
            if budget["capped"]:
                return TurnResult(_stopped(text, MAX_CALLS), "max_steps", usage, ctx.steps)
            return TurnResult(text, choice.get("finish_reason"), usage, ctx.steps)
        if rounds >= max_steps or budget["calls"] >= MAX_CALLS:
            return TurnResult(_stopped(text, MAX_CALLS), "max_steps", usage, ctx.steps)
        messages = messages + [{"role": "assistant", "content": message.get("content"), "tool_calls": calls}]
        for call in calls:
            fn = call.get("function") or {}
            result = await _call(ctx, budget, str(fn.get("name") or ""), _arguments(fn.get("arguments")))
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": _result_text(result)})
        rounds += 1

