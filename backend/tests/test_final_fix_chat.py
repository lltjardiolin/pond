"""Release 3.1 final fix round (Astra final review): deleting a conversation that made agent cards (P1), the task ids
that Approve all returns (P2) and removing one quote from the server-side context (P2)."""
import uuid

from uacc import board

from .test_chat import API, H, _conv, _env, _messages, claude_in, script  # noqa: F401
from .test_chat_tags import _post, _rows, online, nova  # noqa: F401


async def _card(client, cid, text):
    (d,) = (await _post(client, cid, text))["dispatched"]
    assert d["kind"] == "card", d
    return d["card_id"], (await _messages(client, cid))["cards"][d["card_id"]]["nonce"]


async def test_delete_conversation_with_approved_dismissed_expired_and_open_cards(app, client, claude_in, script,
                                                                                    online):
    cid = await _conv(client)
    approved, nonce = await _card(client, cid, "@wren check the the tender portal upload")
    r = await client.post(f"/api/v2/proposals/{approved}/approve", headers=H, json={"nonce": nonce})
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    dismissed, nonce = await _card(client, cid, "@wren draft the Metro summary")
    r = await client.post(f"/api/v2/proposals/{dismissed}/dismiss", headers=H, json={"nonce": nonce})
    assert r.status_code == 200, r.text
    expired, _ = await _card(client, cid, "@wren check the VAT line")
    open_, _ = await _card(client, cid, "@wren list the open bids")
    stale, _ = await _card(client, cid, "@wren list the late bids")  # open, but past its 24 h (never read since)
    async with app.state.pool.connection() as conn:
        await conn.execute("update proposals set status = 'expired', expires_at = now() - interval '1 minute' "
                           "where id = %s", (expired,))
        await conn.execute("update proposals set expires_at = now() - interval '1 minute' where id = %s", (stale,))

    r = await client.delete(f"{API}/conversations/{cid}", headers=H)
    assert r.status_code == 200, r.text

    ids = [approved, dismissed, expired, open_, stale]
    rows = {str(p["id"]): p for p in await _rows(app, "select * from proposals where id = any(%s::uuid[])", ids)}
    assert set(rows) == set(ids)  # the cards stay (history), unlinked from the deleted conversation
    assert all(p["chat_conversation_id"] is None and p["from_chat"] is True for p in rows.values())
    assert {k: rows[k]["status"] for k in ids} == {approved: "approved", dismissed: "dismissed", expired: "expired",
                                                   open_: "dismissed", stale: "expired"}
    assert rows[open_]["decided_at"] is not None and rows[open_]["nonce_hash"] is not None
    (t,) = await _rows(app, "select * from tasks where id = %s", task_id)
    assert t["chat_conversation_id"] is None and t["from_chat"] is True
    assert board._origin(t) == "chat"  # the board still says it came from Chat
    (a,) = await _rows(app, "select detail from audit_log where action = 'chat.delete_conversation' and target = %s",
                       cid)
    assert a["detail"]["cards_closed"] == 2
    (d,) = await _rows(app, "select count(*) as n from audit_log where action = 'proposal.dismiss' and target = %s",
                       open_)
    assert d["n"] == 1
    assert await _rows(app, "select 1 from chat_conversations where id = %s", cid) == []


async def test_a_card_with_no_turn_and_no_conversation_must_have_come_from_chat_and_be_decided(app, client,
                                                                                                claude_in, script,
                                                                                                online):
    """The check still holds: an open agent card needs an orchestrator turn or its Chat conversation."""
    import psycopg
    import pytest
    cid = await _conv(client)
    card, _ = await _card(client, cid, "@wren check the bank file")
    async with app.state.pool.connection() as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            async with conn.transaction():
                await conn.execute("update proposals set chat_conversation_id = null where id = %s", (card,))
        with pytest.raises(psycopg.errors.CheckViolation):
            async with conn.transaction():
                await conn.execute("update proposals set chat_conversation_id = null, from_chat = false, "
                                   "status = 'dismissed' where id = %s", (card,))
        await conn.execute("update proposals set chat_conversation_id = null, status = 'dismissed' where id = %s",
                           (card,))


async def test_approve_all_returns_each_cards_task(app, client, claude_in, script, nova):
    cid = await _conv(client)
    out = await _post(client, cid, "@wren @nova check the bid bond files")
    cards = (await _messages(client, cid))["cards"]
    batch = out["dispatched"][0]["batch_id"]
    r = await client.post(f"/api/v2/proposals/batch/{batch}/approve", headers=H,
                          json={"nonces": {k: c["nonce"] for k, c in cards.items()}})
    assert r.status_code == 200, r.text
    tasks = r.json()["tasks"]
    assert set(tasks) == set(cards)
    rows = await _rows(app, "select id, proposal_id from tasks where proposal_id = any(%s::uuid[])", list(cards))
    assert {str(x["proposal_id"]): str(x["id"]) for x in rows} == tasks


async def test_removing_one_quote_keeps_only_the_others_for_the_next_message(app, client, claude_in, script,
                                                                             online):
    cid = await _conv(client)
    async with app.state.pool.connection() as conn:
        for role, text in (("claude", "First engine reply, quoted and then removed."),
                           ("agent", "Wren says the upload went through.")):
            await conn.execute(
                "insert into chat_messages (conversation_id, role, text, status, agent_integration_id, "
                "agent_profile_key) values (%s, %s, %s, 'done', %s, %s)",
                (cid, role, text, "hermes-test" if role == "agent" else None, "wren" if role == "agent" else None))
    msgs = {m["role"]: m for m in (await _messages(client, cid))["messages"]}
    kept_q = None
    for role in ("agent", "claude"):
        r = await client.post(f"{API}/conversations/{cid}/quote", headers=H, json={"message_id": msgs[role]["id"]})
        assert r.status_code == 200, r.text
        if role == "claude":
            kept_q = r.json()["quote"]
    assert len(r.json()["pending_quotes"]) == 2
    r = await client.delete(f"{API}/conversations/{cid}/quote/{msgs['agent']['id']}", headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["pending_quotes"] == [{"kind": "message", "id": msgs["claude"]["id"]}]
    r = await client.delete(f"{API}/conversations/{cid}/quote/{uuid.uuid4()}", headers=H)  # not quoted: no change
    assert r.status_code == 200 and len(r.json()["pending_quotes"]) == 1
    out = await _post(client, cid, kept_q["text"] + "@wren check that again")
    (owner,) = await _rows(app, "select tainted_by, meta from chat_messages where id = %s", out["message"]["id"])
    assert owner["tainted_by"] == ["chat"]  # only the kept quote: not the removed agent reply's agent:wren
    assert not any("Wren" in x for x in owner["meta"]["taint_detail"])
