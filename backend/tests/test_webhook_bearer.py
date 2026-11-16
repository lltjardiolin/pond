"""Release 3.6.1 Task 1: a webhook agent (Echo through their outside automation webhook) can authenticate Pond with
`Authorization: Bearer <secret>` instead of an HMAC signature (`webhook.auth: "bearer"`). The default stays "hmac",
byte-for-byte; the bearer token never reaches a log line, a result, an audit row or a task row; a redirect is never
followed; and changing `auth` voids a passed Test connection like any other change to the webhook block."""
import hashlib
import hmac
import json
import logging
import uuid

import httpcore
import httpx
import pytest
import respx

from uacc import registry, worker
from uacc.connectors import webhook
from uacc.registry import Registry, load_config, webhook_config_hash, webhook_config_problem

from .test_webhook import (  # noqa: F401  (fixtures)
    FIXED, ECHO_ID, ECHO_KEY, ECHO_URL, REPLY, SECRET, SUFFIX, FakeBackend, _client, _delivered, _drop_echo, _echo,
    _echo_in_app, _resolves, _send_job, _target, _wire, ctx, hooks, secret_ref, temp_master)

TAIL_URL = "https://echo.corp-tailnet.example/hook"


@pytest.fixture
async def echo(app, monkeypatch, tmp_path):
    """Echo in the app with bearer auth (overrides test_webhook's `echo`, so its `ctx` uses this one)."""
    yield await _echo_in_app(app, monkeypatch, tmp_path, auth="bearer")
    await _drop_echo(app)


def _load(tmp_path, entry) -> list[dict]:
    path = tmp_path / "integrations.json"
    path.write_text(json.dumps({"integrations": [entry]}))
    return load_config(path, tailnet_suffix=SUFFIX)


# --- the request ----------------------------------------------------------------------------------------------------

async def test_bearer_sends_the_secret_as_authorization_and_no_signature(monkeypatch, secret_ref):
    _resolves(monkeypatch, {"hooks.example": ["93.184.216.34"]})
    inner = FakeBackend(202)
    task_id = uuid.uuid4()
    target = _target(secret_ref=secret_ref, auth="bearer", extra_headers={"X-Bot": "echo"})
    async with _client(inner, ["hooks.example"]) as c:
        out = await webhook.WebhookConnector(c).send(target, task_id=task_id, text="hi", reply_url="https://pond/r",
                                                     reply_token="tok")
    assert out == {"outcome": "delivered", "status_code": 202, "error": None}
    head, raw = _wire(inner.streams[0])
    assert head["authorization"] == f"Bearer {SECRET}"
    assert "x-pond-signature" not in head
    assert head["x-bot"] == "echo" and head["idempotency-key"] == f"uacc-task-{task_id}"
    assert head["content-type"] == "application/json"
    assert json.loads(raw)["reply_token"] == "tok"


async def test_bearer_health_uses_the_same_header(monkeypatch, secret_ref):
    _resolves(monkeypatch, {"hooks.example": ["93.184.216.34"]})
    inner = FakeBackend(200)
    target = _target(secret_ref=secret_ref, auth="bearer", health_url="https://hooks.example/health")
    async with _client(inner, ["hooks.example"]) as c:
        out = await webhook.WebhookConnector(c).health(target)
    assert out["outcome"] == "delivered"
    head, _ = _wire(inner.streams[0])
    assert head["request_line"] == "GET /health HTTP/1.1"
    assert head["authorization"] == f"Bearer {SECRET}" and "x-pond-signature" not in head


async def test_hmac_is_unchanged_without_auth(monkeypatch, secret_ref):
    _resolves(monkeypatch, {"hooks.example": ["93.184.216.34"]})
    for target in (_target(secret_ref=secret_ref), _target(secret_ref=secret_ref, auth="hmac")):
        inner = FakeBackend(200)
        async with _client(inner, ["hooks.example"]) as c:
            await webhook.WebhookConnector(c).send(target, task_id=uuid.uuid4(), text="hi", reply_url="u",
                                                   reply_token="t")
        head, raw = _wire(inner.streams[0])
        assert head["x-pond-signature"] == "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        assert "authorization" not in head
    assert webhook.WebhookTarget(integration_id="i", profile_key="p", agent="A", url="u", secret_ref=None).auth \
        == "hmac"


async def test_redirect_is_not_followed_with_bearer(monkeypatch, secret_ref):
    _resolves(monkeypatch, {"hooks.example": ["93.184.216.34"], "elsewhere.example": ["93.184.216.35"]})
    inner = FakeBackend(302, headers="Location: https://elsewhere.example/x\r\n")
    async with _client(inner, ["hooks.example", "elsewhere.example"]) as c:
        out = await webhook.WebhookConnector(c).send(_target(secret_ref=secret_ref, auth="bearer"),
                                                     task_id=uuid.uuid4(), text="hi", reply_url="u", reply_token="t")
    assert out == {"outcome": "failed", "status_code": 302, "error": "HTTP 302"}
    assert inner.connects == [("93.184.216.34", 443)] and len(inner.streams) == 1  # one request, to the one host


async def test_bearer_without_a_usable_secret_is_auth_error_and_nothing_is_sent(monkeypatch, tmp_path):
    _resolves(monkeypatch, {"hooks.example": ["93.184.216.34"]})
    bad = tmp_path / "bad.secret"
    bad.write_text("two\nlines")  # would split the header: refused before any request
    bad.chmod(0o600)
    for ref in ("file:/nonexistent", f"file:{bad}"):
        inner = FakeBackend()
        target = _target(secret_ref=ref, auth="bearer", health_url="https://hooks.example/health")
        async with _client(inner, ["hooks.example"]) as c:
            conn = webhook.WebhookConnector(c)
            out = await conn.send(target, task_id=uuid.uuid4(), text="hi", reply_url="u", reply_token="t")
            health = await conn.health(target)
        assert out["outcome"] == health["outcome"] == "auth_error" and inner.connects == []
        assert "two" not in json.dumps([out, health])


# --- the config -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("auth,ok", [("hmac", True), ("bearer", True), ("Bearer", False), ("basic", False),
                                     ("", False), (None, False), (1, False), (True, False)])
def test_auth_must_be_hmac_or_bearer(tmp_path, secret_ref, auth, ok):
    entry = _echo(secret_ref, url=TAIL_URL, auth=auth)
    problem = webhook_config_problem(entry, SUFFIX, [])
    assert (problem is None) == ok, problem
    if not ok:
        assert "webhook.auth" in problem
    assert bool(_load(tmp_path, entry)) == ok


def test_a_loaded_bearer_entry_builds_a_bearer_target(tmp_path, secret_ref):
    out = _load(tmp_path, _echo(secret_ref, url=TAIL_URL, auth="bearer"))
    assert Registry(out).target(ECHO_ID, ECHO_KEY).auth == "bearer"
    out = _load(tmp_path, _echo(secret_ref, url=TAIL_URL))
    assert Registry(out).target(ECHO_ID, ECHO_KEY).auth == "hmac"


@pytest.mark.parametrize("name", ["Authorization", "authorization", "AUTHORIZATION", "AuThOrIzAtIoN"])
def test_bearer_refuses_an_authorization_extra_header(tmp_path, secret_ref, caplog, name):
    entry = _echo(secret_ref, url=TAIL_URL, auth="bearer", extra_headers={name: "Bearer something-else"})
    assert "Authorization" in webhook_config_problem(entry, SUFFIX, [])
    with caplog.at_level(logging.ERROR, logger="uacc.registry"):
        assert _load(tmp_path, entry) == []
    assert "something-else" not in caplog.text
    # with hmac an Authorization extra header stays allowed, as before
    assert webhook_config_problem(_echo(secret_ref, url=TAIL_URL, extra_headers={name: "x"}), SUFFIX, []) is None


# --- the secret stays secret ----------------------------------------------------------------------------------------

async def test_bearer_token_never_in_logs_or_results(app, ctx, caplog, monkeypatch, secret_ref):
    _resolves(monkeypatch, {"hooks.example": ["93.184.216.34"]})
    results = []
    with caplog.at_level(logging.DEBUG):
        # the connector alone: a 401, a transport error after the write, a refused connection
        for inner in (FakeBackend(401), FakeBackend(read_error=httpcore.ReadTimeout("slow")),
                      FakeBackend(read_error=httpcore.RemoteProtocolError("broken"))):
            async with _client(inner, ["hooks.example"]) as c:
                conn = webhook.WebhookConnector(c)
                t = _target(secret_ref=secret_ref, auth="bearer", health_url="https://hooks.example/health")
                results.append(await conn.send(t, task_id=uuid.uuid4(), text="hi", reply_url="u", reply_token="t"))
                results.append(await conn.health(t))
        # the worker: 401, a connect failure and a timeout, with audit and task rows written
        tasks = []
        for respond in ({"status_code": 401}, {"side_effect": httpx.ConnectError("refused")},
                        {"side_effect": httpx.ReadTimeout("slow")}):
            job, task_id = await _send_job(app, ctx, FIXED)
            tasks.append(task_id)
            with respx.mock() as router:
                route = router.post(ECHO_URL)
                route.side_effect = respond["side_effect"] if "side_effect" in respond else None
                if "status_code" in respond:
                    route.respond(respond["status_code"])
                await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
            assert route.calls[0].request.headers["authorization"] == f"Bearer {SECRET}"
            async with app.state.pool.connection() as conn:
                await conn.execute("update message_commands set state = 'acknowledged' where id = "
                                   "(select message_command_id from tasks where id = %s)", (task_id,))
    assert any(r["outcome"] == "auth_error" and r["status_code"] == 401 for r in results)
    assert any(r["outcome"] == "uncertain" for r in results)
    assert SECRET not in json.dumps(results) and SECRET not in caplog.text
    async with app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            """select (select coalesce(json_agg(row_to_json(a)), '[]')::text from audit_log a
                        where a.integration_id = %s or a.target = any(%s)) as audits,
                      (select coalesce(json_agg(row_to_json(t)), '[]')::text from tasks t
                        where t.id = any(%s)) as tasks,
                      (select coalesce(json_agg(row_to_json(c)), '[]')::text from message_commands c
                        where c.integration_id = %s) as commands,
                      (select coalesce(json_agg(row_to_json(j)), '[]')::text from jobs j where j.queue = %s) as jobs,
                      (select coalesce(json_agg(row_to_json(i)), '[]')::text from integrations i where i.id = %s)
                        as integrations""",
            (ECHO_ID, [str(t) for t in tasks], tasks, ECHO_ID, ECHO_ID, ECHO_ID))).fetchone()
    for name, text in rows.items():
        assert SECRET not in text, name


async def test_the_outbound_bearer_is_not_a_reply_token(app, ctx, hooks):
    """Review Focus 4: Echo's outbound bearer and the per-task reply token are different values, and the reply route
    accepts only the reply token, wherever it is carried."""
    tid, token, _ = await _delivered(app, ctx)
    assert token and token != SECRET
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:9140") as c:
        r = await c.post(REPLY.format(tid), json={"text": "with the outbound secret"},
                         headers={"Authorization": f"Bearer {SECRET}"})
        assert r.status_code == 401 and SECRET not in r.text
        r = await c.post(REPLY.format(tid), json={"text": "in the body", "reply_token": SECRET})
        assert r.status_code == 401 and SECRET not in r.text
        r = await c.post(REPLY.format(tid), json={"text": "the reply token"},
                         headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text


# --- Test connection's fingerprint ----------------------------------------------------------------------------------

def test_the_fingerprint_of_an_entry_without_auth_is_unchanged(secret_ref):
    """Byte-for-byte for hmac entries: a contract passed before this release still holds after it."""
    entry = _echo(secret_ref, url=TAIL_URL, extra_headers={"X-A": "b"})
    before = {"signature_header": "X-Pond-Signature", "signature_prefix": "sha256=", "extra_headers": {},
              "health_url": None, "reply_public": False, "reply_field": None, "body": webhook.DEFAULT_BODY,
              **entry["webhook"]}
    old = hashlib.sha256(json.dumps(before, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert webhook_config_hash(entry) == old
    assert webhook_config_hash(_echo(secret_ref, url=TAIL_URL, extra_headers={"X-A": "b"}, auth="hmac")) == old
    assert webhook_config_hash(_echo(secret_ref, url=TAIL_URL, extra_headers={"X-A": "b"}, auth="bearer")) != old


async def test_changing_auth_voids_a_passed_connection_test(app, client, signed_in, echo):
    reg = app.state.registry
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set webhook_last_ok_at = now() - interval '1 hour', "
                           "continuity_passed_at = now(), webhook_contract_sha256 = %s where id = %s",
                           (webhook_config_hash(reg.integration(ECHO_ID)), ECHO_ID))
    out = await registry.probe(app.state.pool, reg, app.state.hermes, ECHO_ID)
    assert out["contract_state"] == "ok"
    c = next(a for a in (await client.get("/api/v2/board")).json()["agents"]
             if a["integration_id"] == ECHO_ID)["webhook"]["continuity"]
    assert c["passed"] and not c["config_changed"]
    reg.integration(ECHO_ID)["webhook"]["auth"] = "hmac"  # the test passed with bearer: back to hmac voids it
    try:
        out = await registry.probe(app.state.pool, reg, app.state.hermes, ECHO_ID)
        assert out["contract_state"] == "unknown"
        c = next(a for a in (await client.get("/api/v2/board")).json()["agents"]
                 if a["integration_id"] == ECHO_ID)["webhook"]["continuity"]
        assert c["config_changed"] and not c["passed"]
    finally:
        reg.integration(ECHO_ID)["webhook"]["auth"] = "bearer"
        async with app.state.pool.connection() as conn:
            await conn.execute("update integrations set continuity_passed_at = null where id = %s", (ECHO_ID,))


# --- fix round (review M1): a bearer token goes only to its own host ------------------------------------------------

@pytest.mark.parametrize("health,ok", [
    ("https://hooks.example/health", True),                 # same host and port
    ("https://HOOKS.example:443/health", True),             # the same host, spelled differently
    ("https://other.example/health", False),                # another allowed host
    ("https://hooks.example:8443/health", False),           # the same name on another port
    ("https://echo.corp-tailnet.example/health", False),        # a tailnet host, allowed for url but not this one
])
def test_bearer_health_url_must_be_on_the_url_host(secret_ref, health, ok):
    hosts = ["hooks.example", "other.example", "hooks.example:8443"]
    entry = _echo(secret_ref, url="https://hooks.example/hook", auth="bearer", health_url=health)
    problem = webhook_config_problem(entry, SUFFIX, hosts)
    assert (problem is None) == ok, problem
    if not ok:
        assert problem == "with a bearer token, health_url must be on the same host as url"
    # hmac is unaffected: a signature is no reusable credential, so health_url may sit on any allowed host
    hmac_entry = _echo(secret_ref, url="https://hooks.example/hook", health_url=health)
    assert webhook_config_problem(hmac_entry, SUFFIX, hosts) is None


def test_bearer_health_url_on_another_host_refused_at_load(tmp_path, secret_ref):
    entry = _echo(secret_ref, url=TAIL_URL, auth="bearer", health_url="https://other.corp-tailnet.example/health")
    assert _load(tmp_path, entry) == []
    entry["webhook"]["health_url"] = "https://echo.corp-tailnet.example/health"
    assert [i["id"] for i in _load(tmp_path, entry)] == [ECHO_ID]
