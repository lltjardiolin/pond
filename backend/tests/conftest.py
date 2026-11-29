import os
from pathlib import Path

# Before any uacc import: the suite never reads the install's own .env or integrations file (instance settings).
_DATA = Path(__file__).resolve().parent / "data"
os.environ["UACC_ENV_FILE"] = str(_DATA / "test.env")
os.environ["UACC_INTEGRATIONS_FILE"] = str(_DATA / "instance.json")

import hashlib  # noqa: E402
import json
import secrets as pysecrets
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from uacc import dispatch_sig
from uacc.config import ROOT, Settings
from uacc.main import create_app

TEST_INTEGRATIONS = {"integrations": [{
    "id": "hermes-test", "runtime_kind": "hermes", "display_name": "Test", "host": "test", "operator": "test",
    "base_url": "http://hermes.test", "pinned_version": "0.21.5", "use_profile_prefix": True, "send_verified": True, "main_profile": "wren",
    "profiles": [
        {"key": "default", "display_name": "Default", "role": None, "secret_ref": "file:__KEY__"},
        {"key": "wren", "display_name": "Wren", "role": None, "secret_ref": "file:__KEY__"},
        {"key": "nokey", "display_name": "NoKey", "role": None, "secret_ref": None},
    ]}]}

TEST_KEY = "test-key-0123456789abcdef"


@pytest.fixture(autouse=True)
def no_loki_probe_record(tmp_path, monkeypatch):
    """No test reads or writes the real probe records (codex_probe, claude_probe --image): each starts with none."""
    from uacc import claude_code, codex_engine
    monkeypatch.setattr(codex_engine, "PROBE_RECORD", tmp_path / "codex-loki-probe.json")
    monkeypatch.setattr(claude_code, "IMAGE_PROBE_RECORD", tmp_path / "claude-image-probe.json")
    from uacc import probe_records
    probe_records._warned.clear()  # warn_once state: each test starts fresh


@pytest.fixture(autouse=True)
def test_hosts_resolve(monkeypatch):
    """The test agents' `*.test` names (http://hermes.test) resolve to loopback, so the probe's address check, which
    fails closed on a name that does not resolve (Release 3.3 Task 9), lets their respx-mocked calls go ahead. Every
    other name goes to the real lookup (which tests may replace on the event loop)."""
    from uacc import outbound
    real = outbound.resolve

    async def resolve(host, port):
        return ["127.0.0.1"] if host.endswith(".test") else await real(host, port)
    monkeypatch.setattr(outbound, "resolve", resolve)


@pytest.fixture(scope="session")
def settings(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("uacc")
    dispatch_sig.KEY_FILE = tmp / "dispatch.key"  # tests never touch the real key
    dispatch_sig.init_key()
    key = tmp / "key"
    key.write_text(TEST_KEY)
    key.chmod(0o600)
    cfg = tmp / "integrations.json"
    cfg.write_text(json.dumps(TEST_INTEGRATIONS).replace("__KEY__", str(key)))
    return Settings(database_url=os.environ.get("UACC_TEST_DATABASE_URL", "postgresql://uacc@127.0.0.1:5435/uacc_test"),
                    database_password_file=ROOT / ".secrets" / "pg_password", integrations_file=cfg,
                    rp_id="localhost", origin="http://localhost:9140", migrate_on_start=True,
                    vault_dir=tmp / "vault", graph_dir=tmp / "graph",  # no test touches a real vault
                    secrets_dir=tmp / "secrets",  # nor a real connector key
                    tailnet_suffix="test",  # the test agents live at http://hermes.test (the base-URL rule)
                    public_url="https://pond.example.com")  # the connector tests' public host


# The suite's ventures (Release 3.3), made once per run: fictional businesses mapping the test config's main agents.
VENTURE_SEED = [("orbit", "ORBIT", ["hermes-orbit-linux:default"], []),
                ("northwind", "NORTHWIND", ["openclaw-northwind-linux:main"], []),
                ("contoso", "Contoso", ["hermes-contoso-mac:juno"], []),
                ("globex", "Globex", [], ["owner@globex.example"]),
                ("initech", "Initech", ["hermes-planner:default"], ["owner@initech.example"]),
                ("brand-watch", "Brand Watch", [], []),
                ("umbrella", "Umbrella", [], [])]


@pytest.fixture(scope="session")
async def app(settings):
    pool = AsyncConnectionPool(settings.dsn(), open=False, kwargs={"row_factory": dict_row, "autocommit": True})
    await pool.open()
    async with pool.connection() as conn:  # fresh schema per run
        await conn.execute("drop schema public cascade; create schema public;")
    await pool.close()
    application = create_app(settings, start_background=False)
    async with application.router.lifespan_context(application):
        async with application.state.pool.connection() as conn:  # a fresh install has no ventures: the suite's own
            for n, (slug, title, keys, addresses) in enumerate(VENTURE_SEED, 1):
                await conn.execute("insert into ventures (slug, title, position, agent_keys, mail_addresses) "
                                   "values (%s, %s, %s, %s, %s)", (slug, title, n, keys, addresses))
        yield application


@pytest.fixture
async def client(app):
    # Browsers always send Origin on state-changing requests; the app now requires an exact match.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:9140",
                                 headers={"origin": "http://localhost:9140"}) as c:
        yield c


@pytest.fixture
async def signed_in(app, client):
    """Insert an owner + device + session directly (the WebAuthn ceremony needs a real authenticator)."""
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role) values ('Owner', 'owner') returning id")).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'Test', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1)))
    client.cookies.set("uacc_session", token)
    yield {"user_id": user, "device_id": device, "token": token}
    client.cookies.clear()


@pytest.fixture(autouse=True)
def _pond_registry(request, monkeypatch):
    """Release 3.9: pond_agents.REGISTRY/POOL and pond_turns.STATE (the worker's task turns) are the app's (another
    test that starts its own app's lifespan points them at that app's)."""
    if "app" in request.fixturenames:
        from uacc import pond_agents, pond_turns
        app = request.getfixturevalue("app")
        monkeypatch.setattr(pond_agents, "REGISTRY", app.state.registry)
        monkeypatch.setattr(pond_agents, "POOL", app.state.pool)
        monkeypatch.setattr(pond_turns, "STATE", app.state)


@pytest.fixture(autouse=True)
async def _forget_private_terms(request):
    """Each test has its own vault master key, so private terms saved by one test are unreadable in the next; the
    worker checks everyone's terms before a send and fails closed. Clear them after every test that used the app."""
    yield
    if "app" in request.fixturenames:
        app = request.getfixturevalue("app")
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set personal_terms_ciphertext = null "
                               "where personal_terms_ciphertext is not null")


async def unlink_ventures(conn, keep_ids) -> None:
    """Release 3.7: tasks, cards and Chat conversations carry a venture (a foreign key). Before a test deletes the
    ventures it made, the rows pointing at them go back to Shared, so the delete is not refused."""
    keep = [str(k) for k in keep_ids]
    for table in ("tasks", "proposals", "chat_conversations"):
        await conn.execute(f"update {table} set venture_id = null where venture_id <> all(%s::uuid[])", (keep,))


# --- Release 3.8 (Calendar): fixtures shared by every calendar test file ---------------------------------------------

async def insert_person(app, role: str, name: str, *, outside: bool = False) -> dict:
    """A user + device + verified web session, inserted as `signed_in` does. The caller sets the cookie."""
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role, outside_hosted) values (%s, %s, %s) returning id",
            (name, role, outside))).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'Test', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1)))
    return {"user_id": user, "device_id": device, "token": token}


def sign_in_as(client, person: dict) -> None:
    client.cookies.set("uacc_session", person["token"])


@pytest.fixture
async def stepped_up(app, signed_in):
    """The owner's session inside the passkey window (signed_in already is; this makes the intent explicit)."""
    async with app.state.pool.connection() as conn:
        await conn.execute("update web_sessions set verified_until = now() + interval '10 minutes' where token_hash = %s",
                           (hashlib.sha256(signed_in["token"].encode()).digest(),))
    return signed_in


@pytest.fixture
async def member_signed_in(app, client):
    """A member (not outside-hosted); the client's cookie is theirs."""
    person = await insert_person(app, "member", "Member")
    sign_in_as(client, person)
    yield person
    client.cookies.clear()


@pytest.fixture
async def outside_member_signed_in(app, client):
    """The outside-hosted member (the webhook agent's own sign-in); the client's cookie is theirs."""
    person = await insert_person(app, "member", "Echo", outside=True)
    sign_in_as(client, person)
    yield person
    client.cookies.clear()


@pytest.fixture
async def second_owner(app):
    """Another owner with a session; the client's cookie is not changed (use sign_in_as)."""
    return await insert_person(app, "owner", "Owner Two")


@pytest.fixture
async def google(app, monkeypatch, tmp_path):
    """FakeGoogle installed as calendar_google.HTTP. Each test has its own vault master key, so the sealed calendar
    rows an earlier test left are unreadable: every calendar table starts empty, and the access-token cache too."""
    from uacc import calendar_google, vault
    from .fake_google import FakeGoogle
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()
    async with app.state.pool.connection() as conn:
        for table in ("calendar_agent_access", "calendar_events", "calendar_oauth_states", "calendar_connections",
                      "google_oauth_client"):
            await conn.execute(f"delete from {table}")
    calendar_google.clear_cache()
    from uacc import calendar
    calendar.forget_live()
    fake = FakeGoogle()
    monkeypatch.setattr(calendar_google, "HTTP", fake.client())
    yield fake
    calendar_google.clear_cache()


TEST_CLIENT_ID = "1234567890-pondtest.apps.googleusercontent.com"
TEST_CLIENT_SECRET = "pond-test-client-secret-0123"


async def connect_user(app, google, user_id, *, email: str | None = None) -> dict:
    """Pond's Google app (if not set yet) plus a calendar connection for `user_id` with the fake's refresh token."""
    from uacc import calendar_google, vault
    async with app.state.pool.connection() as conn:
        if await calendar_google.get_app(conn) is None:
            await calendar_google.set_app(conn, TEST_CLIENT_ID, TEST_CLIENT_SECRET, None)
        await conn.execute(
            """insert into calendar_connections (user_id, google_email, refresh_ciphertext) values (%s, %s, %s)
               on conflict (user_id) do update set google_email = excluded.google_email,
                   refresh_ciphertext = excluded.refresh_ciphertext, status = 'ok'""",
            (user_id, email or google.email, vault.encrypt(google.refresh_token)))
    return {"user_id": user_id, "google_email": email or google.email}


@pytest.fixture
async def connected(app, signed_in, google):
    """Pond's app plus the signed-in owner's connection."""
    return {**signed_in, **await connect_user(app, google, signed_in["user_id"])}


@pytest.fixture
async def member_connected(app, member_signed_in, google):
    """Pond's app plus the member's connection (the client's cookie is the member's)."""
    return {**member_signed_in, **await connect_user(app, google, member_signed_in["user_id"],
                                                     email="member@example.com")}


# --- Release 3.9 (Pond agents): fixtures shared by every 3.9 test file ------------------------------------------------

async def drop_pond_agents(app) -> None:
    """No Pond agent left by an earlier test (the schema lives for the whole run), and the registry told so."""
    from uacc import pond_agents
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from calendar_agent_access where integration_id = 'pond'")
        # Task 6: their conversations stay (other rows point at the turns), archived and no longer the agent's
        await conn.execute("update orchestrator_turns set pond_agent_id = null where pond_agent_id is not null")
        await conn.execute("""update orchestrator_threads set pond_agent_id = null, pond_session_key = null,
                                  archived_at = coalesce(archived_at, now()) where pond_agent_id is not null""")
        await conn.execute("delete from pond_agent_versions")
        await conn.execute("delete from pond_agents")
    await pond_agents.refresh(app.state.pool)


@pytest.fixture
async def chaser(app, signed_in):
    """A Pond agent "Chaser" with the default tool groups, created through the store and refreshed into the
    registry. Removed again afterwards."""
    from uacc import pond_agents
    await drop_pond_agents(app)
    fields = pond_agents.check_fields({"name": "Chaser", "description": "Chases leads after a call",
                                       "instructions": "Chase leads three days after a call."}, taken_names=set())
    async with app.state.pool.connection() as conn:
        agent = await pond_agents.create(conn, signed_in["user_id"], fields, via="screen")
    await pond_agents.refresh(app.state.pool)
    yield agent
    await drop_pond_agents(app)


# The fake pond-sandbox helper (Release 3.9 Task 4): the `sandbox` fixture for every test that needs a sandbox.
from tests.fake_sandbox import sandbox  # noqa: E402,F401


@pytest.fixture
async def pond_ctx(app, signed_in, chaser):
    """Release 3.9 Task 5: a turn of the Pond agent Chaser with the sandbox tools (its sandbox is the `sandbox`
    fixture's fake helper when the test uses it)."""
    from uacc import agent_tools
    from uacc.orchestrator import Evidence
    pond = agent_tools.PondTurn(agent_id=chaser["id"], name=chaser["name"], version=chaser["version"],
                                tools=agent_tools.SANDBOX_TOOLS, skills=[], via="pond")
    return agent_tools.TurnContext(pool=app.state.pool, registry=app.state.registry, hermes=None,
                                   user_id=signed_in["user_id"], device_id=signed_in["device_id"],
                                   thread_id=uuid.uuid4(), turn_id=uuid.uuid4(), evidence=Evidence(), pond=pond)


@pytest.fixture
async def fake_claude(app, signed_in, monkeypatch):
    """Release 3.9 Task 6: the signed-in owner's Claude subscription (no token: the server login) and
    claude_code.run_agent replaced by a script. Each run records what it got (model, system_prompt, history, prompt,
    toolset, allowed, tool_names, live), calls `calls` [(name, args)] through agent_tools.call_tool in order, waits
    for `hold` (an asyncio.Event) when set, then raises `error` (a ClaudeCodeError's text) or answers `text`."""
    from uacc import agent_tools, claude_code
    from uacc.agent_loop import TurnResult

    class FakeClaude:
        def __init__(self):
            self.calls: list[tuple[str, dict]] = []
            self.text = "Done."
            self.hold = None
            self.error = None
            self.runs: list[dict] = []

    fake = FakeClaude()

    async def run_agent(model, system_prompt, history, prompt, ctx, *, oauth_token, toolset="agent", allowed=None,
                        timeout_s=None, images=(), live=False, tool_names=None):
        fake.runs.append({"model": model, "system_prompt": system_prompt, "history": history, "prompt": prompt,
                          "ctx": ctx, "toolset": toolset, "allowed": allowed, "tool_names": tool_names,
                          "live": live})
        for name, args in fake.calls:
            await agent_tools.call_tool(ctx, name, args)
        if fake.hold is not None:
            await fake.hold.wait()
        if fake.error:
            raise claude_code.ClaudeCodeError(fake.error)
        return TurnResult(fake.text, "end_turn", {"input_tokens": 1, "output_tokens": 1, "billing": "subscription",
                                                  "cost_usd": None}, ctx.steps)

    monkeypatch.setattr(claude_code, "run_agent", run_agent)
    async with app.state.pool.connection() as conn:
        await conn.execute(
            """insert into llm_providers (user_id, kind, label, model, is_default)
               values (%s, 'claude_subscription', 'Claude', 'claude-sonnet-5-5', true)""", (signed_in["user_id"],))
    return fake
