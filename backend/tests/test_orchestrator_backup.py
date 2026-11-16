"""Release 3.5 Task 5: a backup model answers when Orchestrator's main model fails (orchestrator.ProviderError), but only
when the failed attempt changed nothing (no card, no instruction, every step after pre_steps a read)."""
import asyncio
import dataclasses
import hashlib
import json
import secrets as pysecrets
from datetime import UTC, datetime, timedelta

import pytest

from uacc import agent_loop, agent_tools, orchestrator, vault
from uacc.agent_loop import TurnResult
from uacc.api import orchestrator_routes

H = {"x-uacc-request": "1"}
NOTICE = "Orchestrator's main model failed ({}), so Orchestrator used the backup ({})."


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
def engines(monkeypatch):
    """Orchestrator's model stubbed per model name: `script[model]` is a function (ctx) -> TurnResult that may raise.
    `calls` lists (model, api_key, the ctx's steps and taint as the attempt started)."""
    calls, script = [], {}

    async def build_evidence(*a, **kw):
        return orchestrator.Evidence()

    async def run_turn(provider, api_key, ctx, history, prompt, **kw):
        calls.append({"model": provider["model"], "api_key": api_key, "steps": [dict(s) for s in ctx.steps],
                      "taint": list(ctx.tainted_by), "prompt": prompt, "history": history})
        return await script[provider["model"]](ctx)

    monkeypatch.setattr(orchestrator, "build_evidence", build_evidence)
    monkeypatch.setattr(agent_loop, "run_turn", run_turn)
    return {"calls": calls, "script": script}


def _fails(message: str, usage: dict | None = None, before=None):
    async def run(ctx):
        if before:
            before(ctx)
        exc = orchestrator.ProviderError(message)
        exc.partial_usage = usage
        raise exc
    return run


def _answers(text: str, usage: dict | None = None):
    async def run(ctx):
        return TurnResult(text, "end_turn", usage or {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.02},
                          ctx.steps)
    return run


async def _add(client, kind, model, key):
    r = await client.post("/api/v2/orchestrator/providers", headers=H, json={"kind": kind, "model": model,
                                                                            "api_key": key})
    assert r.status_code == 200, r.text
    return r.json()["provider"]


async def _main_and_backup(client):
    main = await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    backup = await _add(client, "openai", "gpt-backup-1", "sk-openai-backup-123456789")
    assert main["is_default"] and not main["is_backup"] and not backup["is_backup"]
    r = await client.put(f"/api/v2/orchestrator/providers/{backup['id']}/backup", headers=H, json={"backup": True})
    assert r.status_code == 200, r.text
    assert r.json()["provider"]["is_backup"] is True
    return main, backup


async def _turns(app, uid):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(
            "select * from orchestrator_turns where user_id = %s order by created_at", (uid,))).fetchall()


async def test_backup_answers_when_main_fails(app, client, signed_in, engines):
    main, backup = await _main_and_backup(client)
    long_error = "Anthropic is overloaded: " + "x" * 300
    engines["script"]["claude-opus-5-5"] = _fails(long_error, {"input_tokens": 0, "output_tokens": 0,
                                                               "cost_usd": 0.0})
    engines["script"]["gpt-backup-1"] = _answers("ORBIT is up.")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Is ORBIT up?"})
    assert r.status_code == 200, r.text
    turn = r.json()["turn"]
    notice = NOTICE.format(long_error[:120], "gpt-backup-1")
    assert turn["answer"] == "ORBIT is up." and turn["engine_notice"] == notice
    assert turn["provider"]["id"] == backup["id"] and turn["provider"]["model"] == "gpt-backup-1"
    # the backup ran on its own key, with the same prompt and history
    a, b = engines["calls"]
    assert (a["model"], b["model"]) == ("claude-opus-5-5", "gpt-backup-1")
    assert a["api_key"] == "sk-ant-main-123456789" and b["api_key"] == "sk-openai-backup-123456789"
    assert a["prompt"] == b["prompt"] and a["history"] == b["history"]
    (row,) = await _turns(app, signed_in["user_id"])  # one turn row, the answering model's
    assert str(row["provider_id"]) == backup["id"] and row["model"] == "gpt-backup-1"
    assert row["engine_notice"] == notice and row["error"] is None and row["answer"] == "ORBIT is up."
    assert row["usage"]["cost_usd"] == pytest.approx(0.02)
    thread = (await client.get(f"/api/v2/orchestrator/threads/{turn['thread_id']}")).json()
    assert [t["engine_notice"] for t in thread["turns"]] == [notice]


async def test_no_backup_after_a_write(app, client, signed_in, engines):
    await _main_and_backup(client)

    def wrote(ctx):
        ctx.steps.append({"tool": "message_agent", "args": {"agent": "wren"}, "ok": True, "summary": "card x"})
    engines["script"]["claude-opus-5-5"] = _fails("model down", {}, before=wrote)
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Tell Wren to send it"})
    assert r.status_code == 502 and r.json()["detail"]["message"] == "model down"
    assert [c["model"] for c in engines["calls"]] == ["claude-opus-5-5"]
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["error"] == "model down" and row["model"] == "claude-opus-5-5" and row["engine_notice"] is None


async def test_no_backup_after_a_card_or_a_failed_write_step(app, client, signed_in, engines):
    """A card or instruction on the context, or a refused write step, is something the attempt did: no backup."""
    await _main_and_backup(client)
    engines["script"]["gpt-backup-1"] = _answers("should not run")

    def card(ctx):
        ctx.cards.append("00000000-0000-0000-0000-000000000001")
    engines["script"]["claude-opus-5-5"] = _fails("down", {}, before=card)
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "one"})
    assert r.status_code == 502

    def refused(ctx):
        ctx.steps.append({"tool": "send_email", "args": {}, "ok": False, "summary": "blocked"})
    engines["script"]["claude-opus-5-5"] = _fails("down", {}, before=refused)
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "two"})
    assert r.status_code == 502

    def apollo(ctx):  # a read that spends the daily Apollo quota counts as a write here
        ctx.steps.append({"tool": "apollo_search_people", "args": {"query": "x"}, "ok": True, "summary": "0"})
    engines["script"]["claude-opus-5-5"] = _fails("down", {}, before=apollo)
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "three"})
    assert r.status_code == 502
    assert {c["model"] for c in engines["calls"]} == {"claude-opus-5-5"}


async def test_reads_then_failure_falls_back_and_keeps_taint(app, client, signed_in, engines):
    _, backup = await _main_and_backup(client)
    read = {"tool": "tracker", "args": {}, "ok": True, "summary": "3 instructions"}

    def tracked(ctx):
        ctx.steps.append(dict(read))
        agent_tools._taint(ctx, "tracker")
    engines["script"]["claude-opus-5-5"] = _fails("timed out", {"input_tokens": 100, "output_tokens": 10,
                                                                "cost_usd": 0.01}, before=tracked)
    engines["script"]["gpt-backup-1"] = _answers("Three open.", {"input_tokens": 50, "output_tokens": 5,
                                                                 "cost_usd": 0.03})
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "What is open?"})
    assert r.status_code == 200, r.text
    second = engines["calls"][1]
    assert second["model"] == "gpt-backup-1" and second["steps"] == [read] and "tracker" in second["taint"]
    (row,) = await _turns(app, signed_in["user_id"])
    assert "tracker" in row["tainted_by"] and row["steps"] == [read]
    assert str(row["provider_id"]) == backup["id"]
    assert row["usage"]["cost_usd"] == pytest.approx(0.04)  # both attempts count toward the daily cap
    assert row["usage"]["input_tokens"] == 150 and row["usage"]["output_tokens"] == 15


async def test_preloaded_steps_do_not_block_the_backup(app, client, signed_in, engines):
    """The 07:00 run's reads (pre_steps) lead the turn's steps; they are the app's, not the failed model's."""
    from uacc.auth import Principal
    await _main_and_backup(client)
    engines["script"]["claude-opus-5-5"] = _fails("down", {})
    engines["script"]["gpt-backup-1"] = _answers("Plan ready.")
    pre = ({"tool": "message_agent", "args": {}, "ok": True, "summary": "x", "preloaded": True},)
    principal = Principal(user_id=signed_in["user_id"], device_id=signed_in["device_id"], role="owner")
    out = await orchestrator_routes.run_ask(app.state, principal, orchestrator_routes.AskIn(question="plan"),
                                            via="automation", automation="morning_plan", pre_steps=pre)
    assert out["turn"]["answer"] == "Plan ready." and out["turn"]["provider"]["model"] == "gpt-backup-1"


async def test_backup_fails_too(app, client, signed_in, engines):
    _, backup = await _main_and_backup(client)
    engines["script"]["claude-opus-5-5"] = _fails("main down", {"input_tokens": 100, "output_tokens": 0,
                                                                "cost_usd": 0.01})
    engines["script"]["gpt-backup-1"] = _fails("backup down", {"input_tokens": 40, "output_tokens": 0,
                                                               "cost_usd": 0.02})
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Anything new?"})
    assert r.status_code == 502 and r.json()["detail"]["message"] == "backup down"
    assert len(engines["calls"]) == 2  # one backup attempt only
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["error"] == "backup down" and row["usage"]["cost_usd"] == pytest.approx(0.03)
    assert row["usage"]["input_tokens"] == 140


async def test_priced_and_unpriced_attempts_both_count_toward_the_caps(app, client, signed_in, engines, monkeypatch):
    """Fix 1, I1: the priced attempt's dollars reach the $ cap, and the unpriced one still counts as an unpriced
    question."""
    await _main_and_backup(client)
    engines["script"]["claude-opus-5-5"] = _fails("down", {"input_tokens": 100, "output_tokens": 3,
                                                           "cost_usd": 0.9})
    engines["script"]["gpt-backup-1"] = _answers("ok", {"input_tokens": 10, "output_tokens": 1, "cost_usd": None})
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 200
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["usage"]["cost_usd"] == pytest.approx(0.9) and row["usage"]["unpriced"] is True
    assert row["usage"]["input_tokens"] == 110
    async with app.state.pool.connection() as conn:
        monkeypatch.setattr(orchestrator_routes, "DAILY_SPEND_CAP_USD", 0.5)  # the dollars count
        monkeypatch.setattr(orchestrator_routes, "DAILY_UNPRICED_QUESTIONS", 1000)
        assert await orchestrator_routes.daily_cap_reached(conn, signed_in["user_id"])
        monkeypatch.setattr(orchestrator_routes, "DAILY_SPEND_CAP_USD", 1000)  # and so does the unpriced question
        monkeypatch.setattr(orchestrator_routes, "DAILY_UNPRICED_QUESTIONS", 1)
        assert await orchestrator_routes.daily_cap_reached(conn, signed_in["user_id"])
        monkeypatch.setattr(orchestrator_routes, "DAILY_UNPRICED_QUESTIONS", 2)
        assert await orchestrator_routes.daily_cap_reached(conn, signed_in["user_id"]) is None


def test_added_usage_rules():
    add = orchestrator_routes.added_usage
    both = add({"input_tokens": 5, "cost_usd": 0.1}, {"input_tokens": 5, "cost_usd": 0.2})
    assert both["cost_usd"] == pytest.approx(0.3) and "unpriced" not in both
    none = add({"input_tokens": 5, "cost_usd": None}, {"input_tokens": 5, "cost_usd": None})
    assert none["cost_usd"] is None and "unpriced" not in none  # a null cost already counts as unpriced
    assert add({"input_tokens": 0, "cost_usd": None}, {"input_tokens": 5, "cost_usd": 0.2}) == \
        {"input_tokens": 5, "cost_usd": 0.2}  # an attempt that used nothing adds nothing


async def test_internal_error_never_falls_back(app, client, signed_in, engines):
    await _main_and_backup(client)

    async def boom(ctx):
        raise RuntimeError("bug")
    engines["script"]["claude-opus-5-5"] = boom
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    with pytest.raises(RuntimeError):
        await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert [c["model"] for c in engines["calls"]] == ["claude-opus-5-5"]


async def test_no_backup_set_is_a_502_as_before(app, client, signed_in, engines):
    await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    engines["script"]["claude-opus-5-5"] = _fails("down", {})
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502 and len(engines["calls"]) == 1


async def test_removed_backup_is_ignored(app, client, signed_in, engines):
    _, backup = await _main_and_backup(client)
    assert (await client.delete(f"/api/v2/orchestrator/providers/{backup['id']}", headers=H)).status_code == 200
    engines["script"]["claude-opus-5-5"] = _fails("down", {})
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502 and len(engines["calls"]) == 1


async def test_backup_that_resolves_to_the_failed_provider_is_skipped(app, client, signed_in, engines, monkeypatch):
    """A ChatGPT backup that is not offered resolves (via _engine_for) to the Claude subscription; when that is the
    main that just failed, there is no second attempt."""
    main, backup = await _main_and_backup(client)
    real = orchestrator_routes._engine_for

    async def engine_for(conn, row, state=None):
        if str(row["id"]) == backup["id"]:
            failed = await (await conn.execute("select * from llm_providers where id = %s",
                                               (main["id"],))).fetchone()
            return {**failed, "engine_notice": "x", "chosen_id": row["id"]}
        return await real(conn, row, state)
    monkeypatch.setattr(orchestrator_routes, "_engine_for", engine_for)
    engines["script"]["claude-opus-5-5"] = _fails("down", {})
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502 and len(engines["calls"]) == 1


async def _member_session(app) -> str:
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role) values ('Mem', 'member') returning id")).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'T', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1)))
    return token


async def test_backup_route_rules(app, client, signed_in):
    main = await _add(client, "anthropic", "claude-opus-5-5", "sk-ant-main-123456789")
    one = await _add(client, "openai", "gpt-one", "sk-openai-one-123456789")
    two = await _add(client, "xai", "grok-two", "sk-xai-two-123456789")
    url = "/api/v2/orchestrator/providers/{}/backup"
    r = await client.put(url.format(main["id"]), headers=H, json={"backup": True})
    assert r.status_code == 409 and r.json()["detail"] == "The main model cannot also be the backup."
    assert (await client.put(url.format(one["id"]), headers=H, json={"backup": True})).status_code == 200
    assert (await client.put(url.format(two["id"]), headers=H, json={"backup": True})).status_code == 200

    async def flags():
        data = (await client.get("/api/v2/orchestrator/providers")).json()["data"]
        return {p["id"]: p["is_backup"] for p in data}
    assert await flags() == {main["id"]: False, one["id"]: False, two["id"]: True}  # the new backup clears the old
    async with app.state.pool.connection() as conn:
        audits = await (await conn.execute(
            "select target, detail from audit_log where action = 'llm_provider.backup' and actor_user_id = %s "
            "order by id", (signed_in["user_id"],))).fetchall()
    assert [(a["target"], a["detail"]["backup"]) for a in audits] == [(one["id"], True), (two["id"], True)]
    # making the backup the main model clears its backup flag
    assert (await client.post(f"/api/v2/orchestrator/providers/{two['id']}/default", headers=H)).status_code == 200
    assert await flags() == {main["id"]: False, one["id"]: False, two["id"]: False}
    # switching it off
    assert (await client.put(url.format(one["id"]), headers=H, json={"backup": True})).status_code == 200
    r = await client.put(url.format(one["id"]), headers=H, json={"backup": False})
    assert r.status_code == 200 and r.json()["provider"]["is_backup"] is False
    r = await client.put(url.format("00000000-0000-0000-0000-000000000000"), headers=H, json={"backup": True})
    assert r.status_code == 404
    # a member is refused
    client.cookies.set("uacc_session", await _member_session(app))
    r = await client.put(url.format(one["id"]), headers=H, json={"backup": True})
    assert r.status_code == 403


def test_every_tool_is_classified():
    """Every Orchestrator tool is either a read the backup may follow (READ_ONLY_TOOLS) or a write (anything else that is
    not Effect.READ, plus the reads that spend an outside quota). A new READ tool must be put in one of them."""
    from uacc.policy import Effect
    writes = {n for n, t in agent_tools.TOOLS.items() if t.effect != Effect.READ} | agent_tools.QUOTA_READ_TOOLS
    assert not (agent_tools.READ_ONLY_TOOLS & writes)
    assert agent_tools.READ_ONLY_TOOLS | writes == set(agent_tools.TOOLS)
    assert all(agent_tools.TOOLS[n].effect == Effect.READ for n in agent_tools.READ_ONLY_TOOLS)


async def test_error_without_partial_usage_is_still_a_502(app, client, signed_in, engines):
    """The subscription engines raise ProviderError with no partial_usage: the failed turn keeps its usage ({}),
    never a null that the not-null column refuses (which turned the 502 into a 500)."""
    _, backup = await _main_and_backup(client)
    engines["script"]["claude-opus-5-5"] = _fails("main down", None)
    engines["script"]["gpt-backup-1"] = _fails("backup down", None)
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502 and r.json()["detail"]["message"] == "backup down"
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["usage"] == {} and row["error"] == "backup down" and str(row["provider_id"]) == backup["id"]


# --- fix 1: a started write is never repeated (C1), nothing in flight (I2), lock-down breaches (Codex/Claude) ------

async def _bridge_call(tmp_path, ctx, name, args, *, entered=None):
    """Start the subscription engines' tool socket on `ctx` and send one call, as the Pond bridge does."""
    from uacc import claude_code
    path = str(tmp_path / f"t{len(ctx.steps)}{len(ctx.started)}.sock")
    server = await claude_code.start_tools_server(ctx, path)
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(json.dumps({"name": name, "args": args}).encode() + b"\n")
    await writer.drain()
    return server, reader, writer


def _patch_tool(monkeypatch, name, handler):
    monkeypatch.setitem(agent_tools.TOOLS, name, dataclasses.replace(agent_tools.TOOLS[name], handler=handler))


async def test_write_cancelled_mid_call_never_falls_back(app, client, signed_in, engines, monkeypatch, tmp_path):
    """The engine's timeout cancels a write after it committed and before its step: no step, but it started."""
    from uacc import claude_code
    await _main_and_backup(client)
    wrote, entered = [], asyncio.Event()

    async def remember(ctx, args):
        wrote.append(args["note"])  # the write is done ...
        entered.set()
        await asyncio.sleep(30)  # ... and the timeout lands before the handler returns
        return {"ok": True}
    _patch_tool(monkeypatch, "remember", remember)

    async def main(ctx):
        server, _, writer = await _bridge_call(tmp_path, ctx, "remember", {"note": "Owner likes tea"})
        await asyncio.wait_for(entered.wait(), 5)
        await claude_code.stop_tools_server(server)  # what run_agent does on "Claude Code timed out"
        writer.close()
        exc = orchestrator.ProviderError("Claude Code timed out")
        raise exc
    engines["script"]["claude-opus-5-5"] = main
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "Remember I like tea"})
    assert r.status_code == 502 and r.json()["detail"]["message"] == "Claude Code timed out"
    assert wrote == ["Owner likes tea"] and [c["model"] for c in engines["calls"]] == ["claude-opus-5-5"]
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["steps"] == []  # the cancelled call left no step: only ctx.started knew


async def test_write_raising_inside_the_bridge_never_falls_back(app, client, signed_in, engines, monkeypatch,
                                                                tmp_path):
    """A write that raises a plain Exception is caught by the bridge (an error result, no step): still no backup."""
    await _main_and_backup(client)

    async def remember(ctx, args):
        raise RuntimeError("database went away after the insert")
    _patch_tool(monkeypatch, "remember", remember)

    async def main(ctx):
        from uacc import claude_code
        server, reader, writer = await _bridge_call(tmp_path, ctx, "remember", {"note": "x"})
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        assert "failed" in reply["error"]
        await claude_code.stop_tools_server(server)
        writer.close()
        raise orchestrator.ProviderError("Claude Code failed")
    engines["script"]["claude-opus-5-5"] = main
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502 and len(engines["calls"]) == 1
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["steps"] == []


async def test_read_cancelled_mid_call_still_falls_back(app, client, signed_in, engines, monkeypatch, tmp_path):
    """A read cut off by the timeout changed nothing: the backup answers."""
    from uacc import claude_code
    await _main_and_backup(client)
    entered = asyncio.Event()

    async def tracker(ctx, args):
        entered.set()
        await asyncio.sleep(30)
    _patch_tool(monkeypatch, "tracker", tracker)

    async def main(ctx):
        server, _, writer = await _bridge_call(tmp_path, ctx, "tracker", {})
        await asyncio.wait_for(entered.wait(), 5)
        await claude_code.stop_tools_server(server)
        writer.close()
        raise orchestrator.ProviderError("Claude Code timed out")
    engines["script"]["claude-opus-5-5"] = main
    engines["script"]["gpt-backup-1"] = _answers("Nothing open.")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 200 and r.json()["turn"]["answer"] == "Nothing open."


async def test_no_backup_while_a_call_is_still_in_flight(app, client, signed_in, engines, monkeypatch, tmp_path):
    """Fix 1, I2: a handler that does not unwind within CLOSE_TIMEOUT_S is still running when the engine gives up;
    even a read then blocks the backup (it could still change the shared context)."""
    from uacc import claude_code
    monkeypatch.setattr(claude_code, "CLOSE_TIMEOUT_S", 0.05)
    await _main_and_backup(client)
    entered, release = asyncio.Event(), asyncio.Event()

    async def tracker(ctx, args):
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await release.wait()  # slow cleanup: still running after the socket gave up waiting
        return {"instructions": []}
    _patch_tool(monkeypatch, "tracker", tracker)
    seen = {}

    async def main(ctx):
        server, _, writer = await _bridge_call(tmp_path, ctx, "tracker", {})
        await asyncio.wait_for(entered.wait(), 5)
        await claude_code.stop_tools_server(server)
        seen["running"] = ctx.running
        writer.close()
        raise orchestrator.ProviderError("Claude Code timed out")
    engines["script"]["claude-opus-5-5"] = main
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    release.set()
    assert seen["running"] == 1
    assert r.status_code == 502 and len(engines["calls"]) == 1


async def test_new_apollo_taint_blocks_the_backup(app, client, signed_in, engines):
    await _main_and_backup(client)

    def apollo(ctx):  # the hook taints before any result, even when the call never records a step
        agent_tools.taint_apollo(ctx)
    engines["script"]["claude-opus-5-5"] = _fails("down", {}, before=apollo)
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502 and len(engines["calls"]) == 1


async def test_lockdown_breach_never_falls_back(app, client, signed_in, engines):
    await _main_and_backup(client)

    async def breach(ctx):
        exc = orchestrator.ProviderError("ChatGPT tried to use a tool it is not allowed. The reply was stopped.")
        exc.no_backup = True
        raise exc
    engines["script"]["claude-opus-5-5"] = breach
    engines["script"]["gpt-backup-1"] = _answers("should not run")
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502 and len(engines["calls"]) == 1


async def test_engines_mark_lockdown_breaches(monkeypatch):
    """Claude's LockdownError and Codex's lock-down CodexError become a ProviderError with no_backup; a plain
    timeout does not."""
    from types import SimpleNamespace

    from uacc import claude_code, codex_engine
    ctx = SimpleNamespace(steps=[], via=None, email=False, chat=None)

    async def claude_breach(*a, **kw):
        raise claude_code.LockdownError("Claude had a tool it is not allowed. The reply was stopped.")

    async def claude_timeout(*a, **kw):
        raise claude_code.ClaudeCodeError("Claude Code timed out")
    for fake, expected in ((claude_breach, True), (claude_timeout, False)):
        monkeypatch.setattr(claude_code, "run_agent", fake)
        with pytest.raises(orchestrator.ProviderError) as info:
            await agent_loop.run_turn({"kind": "claude_subscription", "model": "claude-opus-5-5"}, None, ctx, [], "q")
        assert info.value.no_backup is expected

    for err, expected in ((codex_engine.CodexError("failed", "no", lockdown=True), True),
                          (codex_engine.CodexError("timeout", "late"), False)):
        async def codex_run(*a, err=err, **kw):
            raise err
        monkeypatch.setattr(codex_engine, "run", codex_run)
        with pytest.raises(orchestrator.ProviderError) as info:
            await agent_loop.run_turn({"kind": "chatgpt_subscription", "model": "gpt-x"}, None,
                                      SimpleNamespace(steps=[], via=None, email=False, chat=None, user_id="u"),
                                      [], "q")
        assert info.value.no_backup is expected


async def test_backup_failure_notice_and_kept_note(app, client, signed_in, engines):
    """Fix 1, M1 and M2: a failed backup says both failed; the ChatGPT "shown above" sentence is not quoted."""
    await _main_and_backup(client)
    engines["script"]["claude-opus-5-5"] = _fails("ChatGPT did not answer within the time limit. Anything it "
                                                  "already did is shown above.", {})
    engines["script"]["gpt-backup-1"] = _fails("backup down", {})
    r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert r.status_code == 502
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["engine_notice"] == ("Orchestrator's main model failed (ChatGPT did not answer within the time limit.), and "
                                    "the backup (gpt-backup-1) failed too.")


async def test_backup_internal_error_notice_says_the_backup_failed(app, client, signed_in, engines):
    """Final review Minor 3: a backup attempt that dies with an internal error must not keep the "so Orchestrator used the
    backup" notice; the stored row says both failed and keeps the internal error."""
    await _main_and_backup(client)
    engines["script"]["claude-opus-5-5"] = _fails("main down", {})

    async def boom(ctx):
        raise RuntimeError("bug")
    engines["script"]["gpt-backup-1"] = boom
    with pytest.raises(RuntimeError):
        await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    assert [c["model"] for c in engines["calls"]] == ["claude-opus-5-5", "gpt-backup-1"]
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["engine_notice"] == "Orchestrator's main model failed (main down), and the backup (gpt-backup-1) failed too."
    assert row["error"] == "The orchestrator hit an internal error." and row["model"] == "gpt-backup-1"


async def test_db_error_choosing_the_backup_keeps_the_main_error(app, client, signed_in, engines, monkeypatch):
    """Fix 1, M4: the turn row keeps the main model's error and usage when choosing the backup fails."""
    await _main_and_backup(client)

    async def broken(*a, **kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(orchestrator_routes, "_backup_for", broken)
    engines["script"]["claude-opus-5-5"] = _fails("main down", {"input_tokens": 9, "cost_usd": 0.05})
    with pytest.raises(RuntimeError):
        await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "q"})
    (row,) = await _turns(app, signed_in["user_id"])
    assert row["error"] == "main down" and row["usage"]["cost_usd"] == pytest.approx(0.05)


def test_added_usage_footer_names_the_later_attempt():
    out = orchestrator_routes.added_usage({"input_tokens": 5, "cost_usd": 0.1, "served_by": "claude-opus-5-5"},
                                          {"input_tokens": 0, "served_by": "claude-sonnet-5-5",
                                           "billing": "subscription", "cost_usd": None})
    assert out["served_by"] == "claude-sonnet-5-5" and out["billing"] == "subscription"
    assert out["cost_usd"] == pytest.approx(0.1)
