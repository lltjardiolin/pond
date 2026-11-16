"""Release 3.7 Task 4 (spec Part 1, call 5, Review Focus 2): choosing a shared agent's venture. An open agent_message
card of an agent in several ventures can be set to one of them or to Shared (PATCH .../venture, nonce-checked, owner
only, audited); Approve and Approve all use the stored value and approval checks it again. Cards show the venture and
the agent's ventures; a Chat conversation can be set to a venture, and a tag in it gives the card that venture when the
agent is in it."""
import uuid

from uacc import agent_tools, vault

from .test_chat import API, _conv, claude_in, script  # noqa: F401
from .test_chat_tags import _post, online  # noqa: F401
from .test_shared_agents import (DEFAULT, WREN, H, _approve, _card_for, _ctx, _rows, _set_agents, _task_venture,
                                 _venture, own_ventures, temp_master)  # noqa: F401


def _nonce(p) -> str:
    return vault.decrypt(p["nonce_ciphertext"])


async def _pick(client, p, venture_id, nonce=None):
    return await client.patch(f"/api/v2/proposals/{p['id']}/venture", headers=H,
                              json={"nonce": nonce or _nonce(p), "venture_id": venture_id})


async def _card_json(client, p):
    r = await client.get(f"/api/v2/proposals/{p['id']}")
    assert r.status_code == 200, r.text
    return r.json()


async def test_a_shared_agents_card_shows_its_ventures_and_takes_a_pick(app, client, signed_in):
    a = await _venture(client, "Alfa Ops", [WREN])
    b = await _venture(client, "Bravo Ops", [WREN])
    p = await _card_for(app, signed_in)
    card = await _card_json(client, p)
    assert card["venture_id"] is None and card["venture_title"] is None  # Shared until the owner picks
    assert card["venture_options"] == [{"id": a["id"], "title": "Alfa Ops"}, {"id": b["id"], "title": "Bravo Ops"}]

    r = await _pick(client, p, b["id"])
    assert r.status_code == 200, r.text
    assert r.json()["card"]["venture_id"] == b["id"] and r.json()["card"]["venture_title"] == "Bravo Ops"
    (audit,) = await _rows(app, "select outcome, detail, profile_key from audit_log where action = 'proposal.venture' "
                                "and target = %s", str(p["id"]))
    assert audit["outcome"] == "ok" and audit["detail"] == {"venture_id": b["id"], "was_stale": False}
    assert audit["profile_key"] == "wren"

    r = await _pick(client, p, None)  # back to Shared
    assert r.status_code == 200 and r.json()["card"]["venture_id"] is None
    (row,) = await _rows(app, "select venture_id, status from proposals where id = %s", p["id"])
    assert row["venture_id"] is None and row["status"] == "proposed"  # nothing approved or sent

    r = await _pick(client, p, b["id"])
    r = await _approve(client, p)
    assert r.status_code == 200, r.text
    assert await _task_venture(app, r.json()["task_id"]) == b["id"]  # Approve uses the stored pick


async def test_the_pick_is_refused_for_a_wrong_code_a_closed_card_and_another_venture(app, client, signed_in):
    await _venture(client, "Charlie Ops", [WREN])
    await _venture(client, "Delta Ops", [WREN])
    other = await _venture(client, "Echo Ops", [DEFAULT])
    p = await _card_for(app, signed_in)
    r = await _pick(client, p, None, nonce="x" * 32)
    assert r.status_code == 409 and "no longer open" in r.json()["detail"]
    r = await _pick(client, p, other["id"])
    assert r.status_code == 422
    assert r.json()["detail"] == "that is not one of this agent's ventures (Charlie Ops, Delta Ops)"
    r = await _pick(client, p, str(uuid.uuid4()))
    assert r.status_code == 422
    (row,) = await _rows(app, "select venture_id from proposals where id = %s", p["id"])
    assert row["venture_id"] is None
    assert not await _rows(app, "select 1 from audit_log where action = 'proposal.venture' and target = %s",
                           str(p["id"]))
    await client.post(f"/api/v2/proposals/{p['id']}/dismiss", headers=H, json={"nonce": _nonce(p)})
    r = await _pick(client, p, None)
    assert r.status_code == 409  # decided: nothing to choose


async def test_an_agent_in_one_venture_has_no_choice(app, client, signed_in):
    """Agents in one venture behave exactly as before 3.7: no picker options to change, the PATCH is refused."""
    a = await _venture(client, "Foxtrot Ops", [WREN])
    p = await _card_for(app, signed_in)
    assert str(p["venture_id"]) == a["id"]
    card = await _card_json(client, p)
    assert card["venture_options"] == [{"id": a["id"], "title": "Foxtrot Ops"}]
    r = await _pick(client, p, None)
    assert r.status_code == 409
    assert r.json()["detail"] == "this agent is in one venture at most, so its card has no venture to choose"


async def test_review_focus_2_refused_approval_then_owner_picks_again(app, client, signed_in):
    """The agent leaves the card's venture before approval: approval refuses and names its ventures; the card shows its
    stale venture and the agent's ventures now, Owner picks again, and approval stores only a venture it is in."""
    a = await _venture(client, "Golf Ops", [WREN])
    b = await _venture(client, "Hotel Ops", [WREN])
    p = await _card_for(app, signed_in, venture_id=uuid.UUID(b["id"]))
    await _set_agents(client, b, [])
    r = await _approve(client, p)
    assert r.status_code == 409
    assert r.json()["detail"] == ("Wren is no longer in Hotel Ops, the venture this card is for (Wren's ventures: "
                                  "Golf Ops); nothing was sent")
    card = await _card_json(client, p)
    assert card["venture_id"] == b["id"] and card["venture_title"] == "Hotel Ops"
    assert card["venture_options"] == [{"id": a["id"], "title": "Golf Ops"}]
    r = await _pick(client, p, b["id"])  # the old venture again: refused
    assert r.status_code == 422
    r = await _pick(client, p, a["id"])  # a stale card may be re-picked even though Wren is now in one venture
    assert r.status_code == 200, r.text
    (audit,) = await _rows(app, "select detail from audit_log where action = 'proposal.venture' and target = %s",
                           str(p["id"]))
    assert audit["detail"] == {"venture_id": a["id"], "was_stale": True}
    r = await _approve(client, p)
    assert r.status_code == 200, r.text
    assert await _task_venture(app, r.json()["task_id"]) == a["id"]


async def test_approve_all_uses_each_cards_stored_venture(app, client, signed_in):
    a = await _venture(client, "India Ops", [WREN])
    b = await _venture(client, "Juliet Ops", [WREN])
    ctx = await _ctx(app, signed_in)
    ids = []
    async with app.state.pool.connection() as conn, conn.transaction():
        for _ in range(2):
            out = await agent_tools.make_agent_card(conn, ctx, "hermes-test", "wren", "Wren", "Prep",
                                                    "Prepare the weekly backup report for the team.")
            ids.append(out["card_id"])
    cards = [(await _rows(app, "select * from proposals where id = %s", i))[0] for i in ids]
    assert (await _pick(client, cards[0], a["id"])).status_code == 200
    assert (await _pick(client, cards[1], b["id"])).status_code == 200
    await _set_agents(client, b, [])  # the second pick goes stale before Approve all
    r = await client.post(f"/api/v2/proposals/batch/{ctx.batch_id}/approve", headers=H,
                          json={"nonces": {str(c["id"]): _nonce(c) for c in cards}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["approved"] == [str(cards[0]["id"])]
    assert await _task_venture(app, body["tasks"][str(cards[0]["id"])]) == a["id"]
    (skip,) = body["skipped"]
    assert skip["id"] == str(cards[1]["id"]) and "no longer in Juliet Ops" in skip["reason"]


async def test_chat_conversation_venture_picker_and_tag_default(app, client, claude_in, script, online):
    a = await _venture(client, "Kilo Ops", [WREN])
    b = await _venture(client, "Lima Ops", [WREN])
    gone = await _venture(client, "Mike Ops", [])
    await client.post(f"/api/v2/ventures/{gone['id']}/archive", headers=H)
    cid = await _conv(client)
    body = (await client.get(f"{API}/conversations/{cid}/messages")).json()
    assert body["conversation"]["venture_id"] is None and body["shared_agents"] is True
    assert [v["title"] for v in body["venture_options"]] == ["Kilo Ops", "Lima Ops"]  # active only

    r = await client.patch(f"{API}/conversations/{cid}", headers=H, json={"venture_id": gone["id"]})
    assert r.status_code == 422
    r = await client.patch(f"{API}/conversations/{cid}", headers=H, json={"venture_id": str(uuid.uuid4())})
    assert r.status_code == 422
    r = await client.patch(f"{API}/conversations/{cid}", headers=H, json={"venture_id": b["id"]})
    assert r.status_code == 200 and r.json()["conversation"]["venture_id"] == b["id"]

    out = await _post(client, cid, "@wren please list the open quotes for this week")
    (d,) = out["dispatched"]
    assert d["kind"] == "card"
    body = (await client.get(f"{API}/conversations/{cid}/messages")).json()
    card = body["cards"][d["card_id"]]
    assert card["venture_id"] == b["id"] and card["venture_title"] == "Lima Ops"  # the conversation's venture
    assert [o["title"] for o in card["venture_options"]] == ["Kilo Ops", "Lima Ops"]

    r = await client.patch(f"{API}/conversations/{cid}", headers=H, json={"title": "Quotes"})
    assert r.json()["conversation"]["venture_id"] == b["id"]  # a patch without it keeps it
    r = await client.patch(f"{API}/conversations/{cid}", headers=H, json={"venture_id": None})
    assert r.status_code == 200 and r.json()["conversation"]["venture_id"] is None

    # a new chat can start with a venture
    r = await client.post(f"{API}/conversations", headers=H, json={"venture_id": a["id"]})
    assert r.status_code == 201 and r.json()["conversation"]["venture_id"] == a["id"]
    r = await client.post(f"{API}/conversations", headers=H, json={"venture_id": gone["id"]})
    assert r.status_code == 422


async def test_no_shared_agent_means_no_conversation_picker(app, client, claude_in, script, online):
    await _venture(client, "November Ops", [WREN])
    await _venture(client, "Oscar Two Ops", [DEFAULT])
    cid = await _conv(client)
    body = (await client.get(f"{API}/conversations/{cid}/messages")).json()
    assert body["shared_agents"] is False
