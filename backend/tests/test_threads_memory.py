import json

import anthropic
import httpx2
import pytest
import respx

from uacc import vault

H = {"x-uacc-request": "1"}


@pytest.fixture(autouse=True)
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
def claude(app):
    seen = {"bodies": [], "text": "Noted [I:hermes-test].\n```uacc-memory\n{\"note\": \"Owner prefers short answers.\"}\n```"}

    def handler(request):
        seen["bodies"].append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": seen["text"]}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 10}})
    app.state.llm_http_client = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    yield seen
    del app.state.llm_http_client


async def _ask(client, q, thread_id=None):
    with respx.mock(assert_all_called=False) as router:
        router.route(host="hermes.test").respond(json={"data": [], "has_more": False})
        r = await client.post("/api/v2/orchestrator/ask", headers=H,
                              json={"question": q, **({"thread_id": thread_id} if thread_id else {})})
    assert r.status_code == 200, r.text
    return r.json()["turn"]


async def test_threads_persist_and_carry_context(client, signed_in, claude):
    await client.post("/api/v2/orchestrator/providers", headers=H,
                      json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
    first = await _ask(client, "Keep answers short please")
    tid = first["thread_id"]
    second = await _ask(client, "What about ORBIT?", tid)
    assert second["thread_id"] == tid
    msgs = claude["bodies"][-1]["messages"]
    assert msgs[0] == {"role": "user", "content": "Keep answers short please"} and msgs[1]["role"] == "assistant"
    listing = (await client.get("/api/v2/orchestrator/threads")).json()["data"]
    assert any(t["id"] == tid and t["turns"] == 2 for t in listing)
    full = (await client.get(f"/api/v2/orchestrator/threads/{tid}")).json()
    assert [t["question"] for t in full["turns"]] == ["Keep answers short please", "What about ORBIT?"]
    fresh = await _ask(client, "New topic")
    assert fresh["thread_id"] != tid and len(claude["bodies"][-1]["messages"]) == 1  # new thread starts clean


async def test_memory_needs_owner_confirmation(client, signed_in, claude):
    await client.post("/api/v2/orchestrator/providers", headers=H,
                      json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
    turn = await _ask(client, "I like short answers")
    assert "uacc-memory" not in turn["answer"]
    sug = turn["memory_suggestions"][0]
    assert sug["status"] == "pending"
    await _ask(client, "anything else?")
    assert "<owner_memory>" not in claude["bodies"][-1]["messages"][-1]["content"]  # pending is not used

    assert (await client.post(f"/api/v2/orchestrator/memory/{sug['id']}/confirm", headers=H)).status_code == 200
    await client.post("/api/v2/orchestrator/memory", headers=H, json={"content": "Juno handles Contoso tenders."})
    claude["text"] = "ok"
    await _ask(client, "status?")
    prompt = claude["bodies"][-1]["messages"][-1]["content"]
    assert "<owner_memory>" in prompt and "Owner prefers short answers." in prompt and "Juno handles" in prompt

    notes = (await client.get("/api/v2/orchestrator/memory")).json()["data"]
    target = next(n for n in notes if n["content"].startswith("Juno"))
    assert (await client.delete(f"/api/v2/orchestrator/memory/{target['id']}", headers=H)).status_code == 200
    await _ask(client, "status again?")
    assert "Juno handles" not in claude["bodies"][-1]["messages"][-1]["content"]


async def test_suggestion_only_answer_is_not_replayed_empty(client, signed_in, claude):
    await client.post("/api/v2/orchestrator/providers", headers=H,
                      json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
    claude["text"] = "```uacc-memory\n{\"note\": \"Weekly summary on Fridays.\"}\n```"
    t = await _ask(client, "Remember Friday summaries")
    assert t["answer"] == "(See the suggestion below.)"
    claude["text"] = "ok"
    await _ask(client, "follow-up", t["thread_id"])
    history = claude["bodies"][-1]["messages"][:-1]
    assert all(m["content"].strip() for m in history)  # never an empty assistant turn


async def test_failed_or_capped_questions_leave_no_empty_threads(app, client, signed_in, claude):
    await client.post("/api/v2/orchestrator/providers", headers=H,
                      json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
    before = len((await client.get("/api/v2/orchestrator/threads")).json()["data"])
    app.state.llm_http_client = anthropic.DefaultAsyncHttpxClient(
        transport=httpx2.MockTransport(lambda r: httpx2.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "bad"}})))
    with respx.mock(assert_all_called=False) as router:
        router.route(host="hermes.test").respond(json={"data": [], "has_more": False})
        r = await client.post("/api/v2/orchestrator/ask", headers=H, json={"question": "will fail"})
    assert r.status_code == 502 and r.json()["detail"]["thread_id"] is None
    assert len((await client.get("/api/v2/orchestrator/threads")).json()["data"]) == before


async def test_duplicate_suggestions_and_memory_cap(app, client, signed_in, claude, monkeypatch):
    from uacc.api import orchestrator_routes
    monkeypatch.setattr(orchestrator_routes, "MEMORY_MAX_NOTES", 30)
    await client.post("/api/v2/orchestrator/providers", headers=H,
                      json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
    claude["text"] = "ok\n```uacc-memory\n{\"note\": \"Prefers tables.\"}\n```"
    first = await _ask(client, "I like tables")
    second = await _ask(client, "tables please", first["thread_id"])
    assert len(first["memory_suggestions"]) == 1 and second["memory_suggestions"] == []
    async with app.state.pool.connection() as conn:
        await conn.execute("update orchestrator_memory set status = 'deleted' where status = 'active'")
    for n in range(30):
        assert (await client.post("/api/v2/orchestrator/memory", headers=H, json={"content": f"note {n}"})).status_code == 200
    r = await client.post("/api/v2/orchestrator/memory", headers=H, json={"content": "one too many"})
    assert r.status_code == 409 and "full" in r.json()["detail"]
    notes = (await client.get("/api/v2/orchestrator/memory")).json()["data"]
    oldest_saved = next(n for n in notes if n["status"] == "active" and n["content"] == "note 0")
    assert (await client.delete(f"/api/v2/orchestrator/memory/{oldest_saved['id']}", headers=H)).status_code == 200
    dup = await client.post("/api/v2/orchestrator/memory", headers=H, json={"content": "NOTE 3"})
    assert dup.status_code == 409 and dup.json()["detail"] == "already remembered"


async def test_smart_memory_sends_pinned_and_relevant_notes(app, client, signed_in, claude, monkeypatch):
    from uacc.api import orchestrator_routes
    monkeypatch.setattr(orchestrator_routes, "MEMORY_PROMPT_NOTES", 4)
    await client.post("/api/v2/orchestrator/providers", headers=H,
                      json={"kind": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-test-abcdefgh"})
    claude["text"] = "ok"
    ids = {}
    for text in ["Always answer in English.", "Juno owns the government tender pipeline.",
                 "Nova publishes the weekly threat brief on Mondays."] + [f"Filler fact {n} about logistics." for n in range(40)]:
        ids[text] = (await client.post("/api/v2/orchestrator/memory", headers=H, json={"content": text})).json()["memory"]["id"]
    assert (await client.post(f"/api/v2/orchestrator/memory/{ids['Always answer in English.']}/pin",
                              headers=H, json={"pinned": True})).status_code == 200

    turn = await _ask(client, "What is Contoso doing on tenders?")
    prompt = claude["bodies"][-1]["messages"][-1]["content"]
    assert "Always answer in English." in prompt                     # pinned: always
    assert "Juno owns the government tender pipeline." in prompt   # relevant via the Contoso alias
    assert "weekly threat brief" not in prompt                       # unrelated and not among the newest
    assert prompt.count("Filler fact") <= 2                          # only the newest fill the rest
    assert {m["content"] for m in turn["memory_used"]} >= {"Always answer in English.",
                                                           "Juno owns the government tender pipeline."}
    full = (await client.get(f"/api/v2/orchestrator/threads/{turn['thread_id']}")).json()
    assert full["turns"][0]["memory_used"] == turn["memory_used"]

    await _ask(client, "When is the NORTHWIND brief?")
    assert "weekly threat brief" in claude["bodies"][-1]["messages"][-1]["content"]


async def test_pinned_notes_are_capped(client, signed_in, monkeypatch):
    from uacc.api import orchestrator_routes
    monkeypatch.setattr(orchestrator_routes, "MEMORY_MAX_PINNED", 2)
    ids = [(await client.post("/api/v2/orchestrator/memory", headers=H, json={"content": f"pin me {n}"})).json()["memory"]["id"]
           for n in range(3)]
    for i in ids[:2]:
        assert (await client.post(f"/api/v2/orchestrator/memory/{i}/pin", headers=H, json={"pinned": True})).status_code == 200
    r = await client.post(f"/api/v2/orchestrator/memory/{ids[2]}/pin", headers=H, json={"pinned": True})
    assert r.status_code == 409 and "pinned" in r.json()["detail"]
    notes = (await client.get("/api/v2/orchestrator/memory")).json()["data"]
    assert [n["pinned"] for n in notes[:2]] == [True, True]
