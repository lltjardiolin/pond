"""Nova's sessions: fixed read-only argv, key validation, and mapping to the Hermes-shaped API."""
import json

import pytest

from uacc import openclaw_sessions as oc
from uacc.connectors.base import ContractMismatch, NotFound


def test_argv_is_fixed_and_read_only():
    assert oc.sessions_argv(50)[1:] == ["sessions", "--agent", "main", "--json", "--limit", "50"]
    argv = oc.history_argv("agent:main:telegram:direct:123", 200)
    assert argv[1:4] == ["gateway", "call", "chat.history"]
    assert json.loads(argv[argv.index("--params") + 1]) == {"sessionKey": "agent:main:telegram:direct:123",
                                                             "limit": 200}


@pytest.mark.parametrize("key", ["agent:other:main", "agent:main:", "agent:main:x\"; rm -rf /", "", "main",
                                 "agent:main:a b"])
def test_bad_session_keys_are_refused(key):
    with pytest.raises(NotFound):
        oc.history_argv(key, 10)


def test_map_session():
    s = oc.map_session({"key": "agent:main:telegram:direct:123", "sessionStartedAt": 1_700_000_000_000,
                        "updatedAt": 1_700_000_500_000, "model": "claude-opus-4-8", "totalTokens": 900,
                        "participants": [{"identity": {"type": "agent", "id": "execution-ops"}}]})
    assert s["id"] == "agent:main:telegram:direct:123" and s["source"] == "telegram"
    assert s["title"] == "telegram direct 123" and s["started_at"] == 1_700_000_000
    assert s["last_active"] == 1_700_000_500 and s["participants"] == ["execution-ops"]
    assert oc.map_session({"key": "agent:main:main"})["title"] == "Main session"
    assert oc.map_session({"key": "agent:main:cron:x", "label": "Daily brief"})["title"] == "Daily brief"


def test_map_messages_splits_text_and_tools():
    raw = [
        {"role": "system", "content": [{"type": "text", "text": "Reset"}], "timestamp": 1000,
         "__openclaw": {"id": "a"}},
        {"role": "assistant", "timestamp": 2000, "senderLabel": "Forwarded from competitive-intel",
         "__openclaw": {"id": "b"},
         "content": [{"type": "toolcall", "name": "Skill", "arguments": {"skill": "x"}},
                     {"type": "tool_result", "name": "Skill", "content": "done"},
                     {"type": "text", "text": "All checks green."}]},
        {"role": "assistant", "content": "plain string", "timestamp": 3000},
    ]
    out = oc.map_messages(raw)
    assert [(m["role"], m["display_kind"]) for m in out] == [
        ("system", None), ("assistant", None), ("tool", "tool"), ("tool", "tool"), ("assistant", None)]
    assert out[1]["content"] == "All checks green."
    assert out[1]["sender_label"] == "Forwarded from competitive-intel"
    assert out[2]["content"].startswith("Skill call:") and out[3]["content"] == "Skill result: done"
    assert out[0]["timestamp"] == 1 and len({m["id"] for m in out}) == len(out)


async def test_list_sessions_sorts_pages_and_drops_foreign_keys(monkeypatch):
    payload = {"totalCount": 3, "sessions": [
        {"key": "agent:main:cron:a", "updatedAt": 1},
        {"key": "agent:main:main", "updatedAt": 3},
        {"key": "agent:zen:main", "updatedAt": 9},
        {"key": "agent:main:telegram:direct:1", "updatedAt": 2}]}

    async def fake_run(argv):
        return ("Config warnings: x\n" + json.dumps(payload)).encode()
    monkeypatch.setattr(oc, "_run", fake_run)
    page = await oc.list_sessions(limit=2, offset=0)
    assert [s["id"] for s in page["data"]] == ["agent:main:main", "agent:main:telegram:direct:1"]
    assert page["has_more"] is True


async def test_unexpected_output_is_a_contract_mismatch(monkeypatch):
    async def fake_run(argv):
        return b"not json"
    monkeypatch.setattr(oc, "_run", fake_run)
    with pytest.raises(ContractMismatch):
        await oc.list_sessions()
    with pytest.raises(ContractMismatch):
        await oc.get_messages("agent:main:main")


@pytest.mark.parametrize("key,ok", [
    ("agent:main:main", True),
    ("agent:main:telegram:direct:1234567890", True),
    ("agent:main:telegram:group:-1001234567890:topic:1", True),
    ("agent:main:discord:channel:123", True),
    ("agent:main:uacc-3f2a9c1e-5b7d", True),
    ("agent:main:cron:abc", False),
    ("agent:main:subagent:abc", False),
    ("agent:main:recovered:abc", False),
    ("agent:execution-ops:main", False),
    ("agent:main:telegram:x; rm -rf /", False),
])
def test_sendable_keys(key, ok):
    from uacc.openclaw_cli import OpenClawError, build_argv, sendable
    from pathlib import Path
    assert sendable(key) is ok
    if ok:
        argv = build_argv(Path("/tmp/m.txt"), key)
        assert "--deliver" not in argv and argv[argv.index("--session-key") + 1] == key
    else:
        with pytest.raises(OpenClawError):
            build_argv(Path("/tmp/m.txt"), key)
