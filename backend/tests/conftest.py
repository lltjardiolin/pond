import os
from pathlib import Path

# Before any uacc import: the suite never reads the install's own .env or integrations file (instance settings).
_DATA = Path(__file__).resolve().parent / "data"
os.environ["UACC_ENV_FILE"] = str(_DATA / "test.env")
os.environ["UACC_INTEGRATIONS_FILE"] = str(_DATA / "instance.json")

import hashlib  # noqa: E402
import json
import secrets as pysecrets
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
                    vault_dir=tmp / "vault", graph_dir=tmp / "graph")  # no test touches a real vault


@pytest.fixture(scope="session")
async def app(settings):
    pool = AsyncConnectionPool(settings.dsn(), open=False, kwargs={"row_factory": dict_row, "autocommit": True})
    await pool.open()
    async with pool.connection() as conn:  # fresh schema per run
        await conn.execute("drop schema public cascade; create schema public;")
    await pool.close()
    application = create_app(settings, start_background=False)
    async with application.router.lifespan_context(application):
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
            "insert into users (display_name) values ('Owner') returning id")).fetchone())["id"]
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
async def _forget_private_terms(request):
    """Each test has its own vault master key, so private terms saved by one test are unreadable in the next; the
    worker checks everyone's terms before a send and fails closed. Clear them after every test that used the app."""
    yield
    if "app" in request.fixturenames:
        app = request.getfixturevalue("app")
        async with app.state.pool.connection() as conn:
            await conn.execute("update users set personal_terms_ciphertext = null "
                               "where personal_terms_ciphertext is not null")
