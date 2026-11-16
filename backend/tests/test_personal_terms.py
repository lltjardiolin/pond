"""Each owner's private list of personal details (address, ID numbers, family names) that the orchestrator must never
send to an agent: stored encrypted, own list only, step-up to change, and used by the hard rules."""
import hashlib
import uuid

import pytest

from uacc import agent_tools, vault
from uacc.orchestrator import Evidence

H = {"x-uacc-request": "1"}
URL = "/api/v2/people/me/private-terms"


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


async def _raw(app, user_id):
    async with app.state.pool.connection() as conn:
        return (await (await conn.execute("select personal_terms_ciphertext as c from users where id = %s",
                                          (user_id,))).fetchone())["c"]


async def test_terms_round_trip_encrypted(app, client, signed_in):
    assert (await client.get(URL)).json() == {"terms": [], "masked": False}
    r = await client.put(URL, headers=H, json={"terms": ["  12 Maple St ", "John Doe", "12 maple st",
                                                         "0900 000 0002"]})
    assert r.status_code == 200, r.text
    assert r.json() == {"terms": ["12 Maple St", "John Doe", "0900 000 0002"],  # trimmed, duplicates removed
                        "masked": False}
    assert (await client.get(URL)).json() == r.json()

    raw = bytes(await _raw(app, signed_in["user_id"]))
    assert b"Maple" not in raw and b"John" not in raw and b"0900 000" not in raw
    async with app.state.pool.connection() as conn:
        assert await agent_tools.load_personal_terms(conn, signed_in["user_id"]) == r.json()["terms"]
        audit = await (await conn.execute(
            "select detail from audit_log where action = 'person.private_terms' and actor_user_id = %s",
            (signed_in["user_id"],))).fetchone()
    assert audit["detail"] == {"count": 3}  # only the count, never the terms

    assert (await client.put(URL, headers=H, json={"terms": []})).json() == {"terms": [], "masked": False}
    assert (await client.get(URL)).json() == {"terms": [], "masked": False}


@pytest.mark.parametrize("terms", [["x"], ["  a "], ["ab"], [" qz  "], ["y" * 121], [f"term {i}" for i in range(51)], "not a list"])
async def test_terms_validation(app, client, signed_in, terms):
    r = await client.put(URL, headers=H, json={"terms": terms})
    assert r.status_code == 422
    assert await _raw(app, signed_in["user_id"]) is None


async def test_terms_need_step_up(app, client, signed_in):
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where token_hash = %s",
                           (hashlib.sha256(signed_in["token"].encode()).digest(),))
    r = await client.put(URL, headers=H, json={"terms": ["12 Maple St"]})
    assert r.status_code == 401 and r.json()["detail"]["step_up_required"] is True
    assert await _raw(app, signed_in["user_id"]) is None


async def test_terms_are_own_list_only(app, client, signed_in):
    async with app.state.pool.connection() as conn:
        other = (await (await conn.execute(
            "insert into users (display_name, personal_terms_ciphertext, role) values ('Owner', %s, 'owner') returning id",
            (vault.encrypt('["Owner Secret Address"]'),))).fetchone())["id"]
    assert (await client.get(URL)).json() == {"terms": [], "masked": False}
    assert (await client.put(URL, headers=H, json={"terms": ["12 Maple St"]})).status_code == 200
    async with app.state.pool.connection() as conn:
        assert await agent_tools.load_personal_terms(conn, other) == ["Owner Secret Address"]


async def test_unreadable_terms_are_reported(app, client, signed_in):
    async with app.state.pool.connection() as conn:
        await conn.execute("update users set personal_terms_ciphertext = %s where id = %s",
                           (b"not a fernet token", signed_in["user_id"]))
    r = await client.get(URL)
    assert r.status_code == 409 and "save it again" in r.json()["detail"]


async def test_terms_block_agent_message(app, client, signed_in):
    assert (await client.put(URL, headers=H, json={"terms": ["12 maple st"]})).status_code == 200
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
        await conn.execute("update profiles set connectivity = 'online' where integration_id = 'hermes-test'")
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'Terms test') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'terms test', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
    ctx = agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(), tainted_by=[],
        steps=[], cards=[], instructions=[], batch_id=uuid.uuid4())
    try:
        out = await agent_tools.call_tool(ctx, "message_agent",
                                          {"agent": "wren", "title": "Meeting", "message": "Meet at 12 Maple St"})
        assert out["blocked"] == ["personal_info"]
        async with app.state.pool.connection() as conn:
            n = (await (await conn.execute("select count(*) as n from tasks where thread_id = %s",
                                           (thread,))).fetchone())["n"]
        assert n == 0
    finally:
        async with app.state.pool.connection() as conn:  # leave no queued work for later tests
            await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")
            await conn.execute("update message_commands set state = 'acknowledged' where state in ('sent', 'prepared') "
                               "and authority in ('orchestrator', 'card')")


async def test_unverified_get_is_masked(app, client, signed_in):
    terms = ["12 Maple St", "John Doe", "0900 000 0002", "abc"]
    assert (await client.put(URL, headers=H, json={"terms": terms})).status_code == 200
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = null where token_hash = %s",
                           (hashlib.sha256(signed_in["token"].encode()).digest(),))
    r = await client.get(URL)
    assert r.status_code == 200
    body = r.json()
    assert body == {"terms": ["12\u2026", "Jo\u2026", "09\u2026", "ab\u2026"], "masked": True}
    # Nothing in the masked response reveals more than the first 2 characters of any term.
    text = r.text
    for t in terms:
        for i in range(len(t) - 2):
            assert t[i:i + 3] not in text
    assert all(len(m) <= 3 and m.endswith("\u2026") for m in body["terms"])


async def test_verified_get_is_full(app, client, signed_in):
    terms = ["12 Maple St", "John Doe"]
    assert (await client.put(URL, headers=H, json={"terms": terms})).status_code == 200
    assert (await client.get(URL)).json() == {"terms": terms, "masked": False}


async def test_a5_legacy_short_terms_are_ignored_with_a_log_line(app, signed_in, caplog):
    async with app.state.pool.connection() as conn:
        await conn.execute("update users set personal_terms_ciphertext = %s where id = %s",
                           (vault.encrypt('["qz", "12 Maple St"]'), signed_in["user_id"]))
        with caplog.at_level("WARNING", logger="uacc.agent_tools"):
            assert await agent_tools.load_personal_terms(conn, signed_in["user_id"]) == ["12 Maple St"]
    assert any("shorter than 3" in r.getMessage() for r in caplog.records)
    assert not any("qz" in r.getMessage() for r in caplog.records)  # the log never names the term


async def _terms_ctx(app, signed_in):
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', send_verified = true "
                           "where id = 'hermes-test'")
        thread = (await (await conn.execute(
            "insert into orchestrator_threads (user_id, title) values (%s, 'C5') returning id",
            (signed_in["user_id"],))).fetchone())["id"]
        turn = (await (await conn.execute(
            """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
               values (%s, %s, 'test-model', 'c5', %s) returning id""",
            (signed_in["user_id"], signed_in["device_id"], thread))).fetchone())["id"]
        await conn.execute("update users set personal_terms_ciphertext = %s where id = %s",
                           (b"not a fernet token", signed_in["user_id"]))
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(), batch_id=uuid.uuid4())


async def test_c5_unreadable_terms_still_apply_the_fixed_rules_first(app, signed_in):
    ctx = await _terms_ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Pay",
                                                            "message": "Use card 4111 1111 1111 1111"})
    assert out["blocked"] == ["card_number"]
    assert ctx.steps[-1]["args"]["message"].startswith("[redacted")


async def test_c5_unreadable_terms_error_redacts_the_step(app, signed_in):
    ctx = await _terms_ctx(app, signed_in)
    out = await agent_tools.call_tool(ctx, "message_agent", {"agent": "wren", "title": "Meet Ana",
                                                            "message": "Meet Ana at her house"})
    assert "unreadable" in out["error"]
    step = ctx.steps[-1]
    assert step["ok"] is False and "Ana" not in str(step["args"])
    assert step["args"]["title"].startswith("[redacted") and step["args"]["message"].startswith("[redacted")
