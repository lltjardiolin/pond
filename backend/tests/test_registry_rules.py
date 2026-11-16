"""Release 3.3 Task 1: the localhost/tailnet base-URL rule (in load_config and again by resolved address on every
probe) and the `role: planner` config field (Review Focus 4)."""
import asyncio
import json
import logging

import pytest
import respx

from uacc import registry
from uacc.registry import Registry, base_url_problem, load_config, sync_config

SUFFIX = "corp-tailnet.example"
PLANNER_URL = "https://planner-box.corp-tailnet.example:8642"


@pytest.mark.parametrize("url", [
    PLANNER_URL,
    "http://127.0.0.1:8642",
    "http://localhost:8650",
    "http://100.101.102.103:8642",
    "http://127.0.0.1:18789",
    "http://[::1]:8642",
    "http://[fd7a:115c:a1e0::1]:8642",
    "http://planner-box.corp-tailnet.example",
])
def test_base_url_rule_accepts(url):
    assert base_url_problem(url, SUFFIX) is None


@pytest.mark.parametrize("url", [
    "http://evil.example",
    "https://foo.other-tailnet.example",
    "http://10.0.0.5",
    "http://user@127.0.0.1",
    "http://2130706433",
    "https://planner-box.corp-tailnet.example.evil.example",
    "http://0177.0.0.1",                          # octal form: not an IP literal, not a tailnet name
    "http://0x7f000001",
    "ftp://127.0.0.1",
    "file:///etc/passwd",
    "http://127.0.0.1:8642/?x=1",
    "http://127.0.0.1:8642#frag",
    "http://user:pw@127.0.0.1",
    "http://127.0.0.1:0",
    "http://127.0.0.1:65536",
    "http://a.b.corp-tailnet.example",               # two labels before the suffix
    "http://corp-tailnet.example",                   # the suffix alone
    "http://under_score.corp-tailnet.example",
    "http://" + "a" * 64 + ".corp-tailnet.example",  # label over 63 characters
    "http://planner-box.corp-tailnet.example.",    # trailing dot
    "http://127.0.0.1\\@evil.example",
    "http://127.0.0.1 /",
    "http://[::ffff:127.0.0.1]",                  # IPv4-mapped IPv6 is not ::1
    "http://169.254.169.254",
    "http://100.128.0.1",                         # just outside 100.64.0.0/10
    "",
    None,
])
def test_base_url_rule_refuses(url):
    assert base_url_problem(url, SUFFIX)


def test_empty_suffix_allows_no_names():
    assert base_url_problem("http://foo.", "")
    assert base_url_problem("http://localhost:1", "") is None


def _entry(iid: str, url: str, **extra) -> dict:
    return {"id": iid, "runtime_kind": "hermes", "display_name": iid.upper(), "host": "h", "operator": "o",
            "base_url": url, "pinned_version": "0.23.0", "use_profile_prefix": False, "main_profile": "default",
            "profiles": [{"key": "default", "display_name": f"{iid} main", "role": None, "secret_ref": None}],
            **extra}


def _write(tmp_path, entries) -> object:
    path = tmp_path / "integrations.json"
    path.write_text(json.dumps({"integrations": entries}))
    return path


def test_load_config_drops_refused_entry(tmp_path, caplog):
    path = _write(tmp_path, [_entry("good", "http://127.0.0.1:8642"), _entry("evil", "http://evil.example")])
    with caplog.at_level(logging.ERROR, logger="uacc.registry"):
        out = load_config(path, tailnet_suffix=SUFFIX)
    assert [i["id"] for i in out] == ["good"]
    assert any(r.levelno == logging.ERROR and "integration evil refused" in r.getMessage() for r in caplog.records)


def test_profile_base_url_checked(tmp_path, caplog):
    e = _entry("orbit", "http://127.0.0.1:8642")
    e["profiles"].append({"key": "side", "display_name": "Side", "base_url": "http://10.0.0.5:8642"})
    e["profiles"].append({"key": "ok", "display_name": "Ok", "base_url": "http://100.64.0.9:8642"})
    bad_main = _entry("badmain", "http://127.0.0.1:8650")
    bad_main["profiles"][0]["base_url"] = "https://foo.other-tailnet.example"
    with caplog.at_level(logging.ERROR, logger="uacc.registry"):
        out = load_config(_write(tmp_path, [e, bad_main]), tailnet_suffix=SUFFIX)
    (orbit,) = out  # an integration whose main profile is refused is refused whole: its main agent cannot be reached
    assert [p["key"] for p in orbit["profiles"]] == ["default", "ok"]
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("integration orbit refused" in m and "side" in m for m in msgs)
    assert any("integration badmain refused" in m for m in msgs)


def test_planner_role(tmp_path, caplog):
    entries = [_entry("one", "http://127.0.0.1:1"), _entry("planner", PLANNER_URL, role="planner"),
               _entry("boss", "http://127.0.0.1:2", role="boss"), _entry("two", "http://127.0.0.1:3", role="planner")]
    with caplog.at_level(logging.ERROR, logger="uacc.registry"):
        out = load_config(_write(tmp_path, entries), tailnet_suffix=SUFFIX)
    assert [i["id"] for i in out] == ["one", "planner", "boss", "two"]  # the integrations themselves still load
    by = {i["id"]: i for i in out}
    assert by["planner"]["role"] == "planner" and "role" not in by["boss"] and "role" not in by["two"]
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("boss" in m and "role" in m for m in msgs) and any("two" in m and "planner" in m for m in msgs)
    assert Registry(out).planner() == ("planner", "default")
    assert Registry([i for i in out if i["id"] != "planner"]).planner() is None
    # a planner needs a main agent
    lone = _entry("lone", "http://127.0.0.1:4", role="planner")
    del lone["main_profile"]
    assert "role" not in load_config(_write(tmp_path, [lone]), tailnet_suffix=SUFFIX)[0]


EXAMPLE_HOSTS = ["hooks.example.com"]  # what UACC_WEBHOOK_HOSTS would list for the example's webhook agent


def _example():
    from uacc.config import ROOT
    return ROOT / "config" / "integrations.example.json"


def test_example_config_passes_the_rule():
    """Every entry of config/integrations.example.json loads under the default (empty) suffix with its webhook host
    listed (none is silently dropped)."""
    from uacc.config import Settings
    shipped = json.loads(_example().read_text())["integrations"]
    loaded = load_config(_example(), tailnet_suffix=Settings().tailnet_suffix, webhook_hosts=EXAMPLE_HOSTS)
    assert [i["id"] for i in loaded] == [i["id"] for i in shipped]


def test_example_config_has_one_planner():
    """Release 3.3 Task 12: the example shows the weekly planner: role planner, one profile `default` without a profile
    prefix, sending off until it is verified."""
    from uacc.config import Settings
    loaded = load_config(_example(), tailnet_suffix=Settings().tailnet_suffix)
    planner = next(i for i in loaded if i["id"] == "hermes-planner")
    assert planner["role"] == "planner" and planner["send_verified"] is False and planner["use_profile_prefix"] is False
    assert [p["key"] for p in planner["profiles"]] == ["default"]
    assert Registry(loaded).planner() == ("hermes-planner", "default")
    assert [i["id"] for i in loaded if i.get("role") == "planner"] == ["hermes-planner"]
    assert [i["id"] for i in loaded if i.get("runtime_kind") == "webhook"] == []  # its host is not listed here


def test_example_config_has_a_bearer_webhook_agent(caplog):
    """Release 3.6.1 Task 2: the example's webhook agent takes a bearer token, replies on the public host, sending off
    until its Test connection passes; refused at load while its host is not listed."""
    from uacc.config import Settings
    from uacc.connectors import webhook as webhook_conn
    bot = next(i for i in load_config(_example(), tailnet_suffix=Settings().tailnet_suffix, webhook_hosts=EXAMPLE_HOSTS)
               if i["id"] == "webhook-bot")
    assert bot["runtime_kind"] == "webhook" and bot["send_verified"] is False and bot["main_profile"] == "bot"
    assert bot["base_url"] == "https://hooks.example.com"
    assert [p["key"] for p in bot["profiles"]] == ["bot"] and bot["profiles"][0]["secret_ref"].startswith("vault:")
    w = bot["webhook"]
    assert w["auth"] == "bearer" and w["reply_public"] is True and w["health_url"] is None
    assert w["reply_field"] is None and "extra_headers" not in w
    assert {k: v for k, v in w["body"].items() if k != "how_to_reply"} == webhook_conn.DEFAULT_BODY
    assert len(w["body"]["how_to_reply"]) <= webhook_conn.MAX_LITERAL
    reg = Registry([bot])
    assert reg.reply_public()
    target = reg.target("webhook-bot", "bot")
    assert target.auth == "bearer" and target.reply_public is True
    with caplog.at_level(logging.ERROR, logger="uacc.registry"):
        refused = load_config(_example(), tailnet_suffix=Settings().tailnet_suffix)
    assert "webhook-bot" not in [i["id"] for i in refused]
    assert "integration webhook-bot refused: webhook.url: host hooks.example.com is not in this tailnet" in caplog.text


@pytest.fixture
async def planner(app):
    base = app.state.registry.integration("hermes-test")
    secret = next(p["secret_ref"] for p in base["profiles"] if p["key"] == "wren")
    entry = _entry("hermes-planner-rule", PLANNER_URL, send_verified=False)
    entry["profiles"][0].update(display_name="Remy", secret_ref=secret)
    await sync_config(app.state.pool, [entry])
    yield Registry([entry])
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from profiles where integration_id = 'hermes-planner-rule'")
        await conn.execute("delete from integrations where id = 'hermes-planner-rule'")


def _fake_getaddrinfo(address: str, seen: list):
    async def getaddrinfo(host, port, *a, **kw):
        seen.append((host, port))
        family = 10 if ":" in address else 2
        return [(family, 1, 6, "", (address, port))]
    return getaddrinfo


async def _probe_row(app):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute("select * from integrations where id = 'hermes-planner-rule'")).fetchone()


async def test_probe_refuses_resolved_outside_tailnet(app, planner, monkeypatch):
    seen = []
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _fake_getaddrinfo("93.184.216.34", seen))
    with respx.mock(assert_all_called=False) as router:
        route = router.route(host="planner-box.corp-tailnet.example")
        out = await registry.probe(app.state.pool, planner, app.state.hermes, "hermes-planner-rule")
    assert seen == [("planner-box.corp-tailnet.example", 8642)]
    assert not route.called  # no HTTP request at all
    assert out["connectivity"] == "offline"
    row = await _probe_row(app)
    assert row["connectivity"] == "offline" and row["last_error_class"] == "base_url_refused"


@pytest.mark.parametrize("address", ["10.0.0.5", "fd00::1", "::ffff:100.64.0.1"])
async def test_probe_refuses_private_and_mapped_addresses(app, planner, monkeypatch, address):
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _fake_getaddrinfo(address, []))
    with respx.mock(assert_all_called=False) as router:
        route = router.route(host="planner-box.corp-tailnet.example")
        await registry.probe(app.state.pool, planner, app.state.hermes, "hermes-planner-rule")
    assert not route.called
    assert (await _probe_row(app))["last_error_class"] == "base_url_refused"


async def test_probe_goes_ahead_when_the_name_resolves_into_the_tailnet(app, planner, monkeypatch):
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _fake_getaddrinfo("100.101.102.103", []))
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{PLANNER_URL}/health").respond(json={"status": "ok", "platform": "hermes-agent",
                                                     "version": "0.23.0"})
        router.get(f"{PLANNER_URL}/v1/capabilities").respond(json={"features": {}, "endpoints": {}})
        out = await registry.probe(app.state.pool, planner, app.state.hermes, "hermes-planner-rule")
    assert out["connectivity"] == "online" and out["contract_state"] == "ok"
    row = await _probe_row(app)
    assert row["connectivity"] == "online" and row["last_error_class"] is None
