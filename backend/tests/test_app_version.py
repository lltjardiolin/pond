"""Release 3.6.2 Task 2: GET /api/v2/version, the build the server serves (the hashed main script named in
frontend/dist/index.html), so the running app can say "A new version of Pond is ready."."""
import hashlib
import os
import secrets as pysecrets
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from uacc import main as uacc_main
from uacc import version as app_version
from uacc.main import create_app

TAILNET = "http://localhost:9140"
PUBLIC = "https://pond.example.com"

async def _session_for(app, role: str) -> dict:
    token = pysecrets.token_urlsafe(32)
    async with app.state.pool.connection() as conn:
        user = (await (await conn.execute(
            "insert into users (display_name, role) values (%s, %s) returning id", (role.title(), role))).fetchone())["id"]
        device = (await (await conn.execute(
            "insert into devices (user_id, label, credential_id, public_key) values (%s, 'T', %s, %s) returning id",
            (user, pysecrets.token_bytes(16), b"pk"))).fetchone())["id"]
        await conn.execute(
            """insert into web_sessions (token_hash, user_id, device_id, expires_at, verified_until)
               values (%s, %s, %s, %s, now() + interval '10 minutes')""",
            (hashlib.sha256(token.encode()).digest(), user, device, datetime.now(UTC) + timedelta(hours=1)))
    return {"token": token}


INDEX = """<!doctype html><html><head>
    <script src="/theme-init.js"></script>
    <script type="module" crossorigin src="/assets/index-j3SkuQoE.js"></script>
    <link rel="stylesheet" crossorigin href="/assets/index-Bx1.css">
  </head><body><div id="root"></div></body></html>"""


@pytest.mark.parametrize("html,expected", [
    (INDEX, "index-j3SkuQoE.js"),
    ('<script crossorigin src="/assets/index-A_b-9.js" type="module"></script>', "index-A_b-9.js"),
    ("<script type='module' src='/assets/index-Q.js'></script>", "index-Q.js"),
    ('<script src="/theme-init.js"></script>', None),                       # no module script
    ('<script type="module" src="/src/main.tsx"></script>', None),          # the dev page
    ('<script type="module" src="/assets/x/../../evil.js"></script>', None),  # not a plain asset name
    ('<script type="module" src="https://cdn.example/assets/index-Q.js"></script>', None),
    ("", None),
])
def test_build_from_index(html, expected):
    assert app_version.build_from_index(html) == expected


def test_build_reads_the_file_and_follows_a_rebuild(tmp_path):
    reader = app_version.BuildReader(tmp_path)
    assert reader.build() is None  # no dist: dev and tests
    index = tmp_path / "index.html"
    index.write_text(INDEX)
    assert reader.build() == "index-j3SkuQoE.js"
    # a rebuild without a restart: the server must not keep answering the old id (the bar would come back after
    # every Update: Review Focus 3)
    index.write_text(INDEX.replace("j3SkuQoE", "NEW12345"))
    st = index.stat()
    os.utime(index, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert reader.build() == "index-NEW12345.js"


async def test_version_without_dist_is_null(app, client, signed_in, tmp_path, monkeypatch):
    monkeypatch.setattr(app.state, "build_reader", app_version.BuildReader(tmp_path / "no-dist"))
    r = await client.get("/api/v2/version")
    assert r.status_code == 200 and r.json() == {"build": None}
    assert r.headers["cache-control"] == "no-store"


async def test_version_needs_a_session(client):
    client.cookies.clear()
    assert (await client.get("/api/v2/version")).status_code == 401


async def test_version_names_the_served_build_for_owner_and_member(settings, app, tmp_path, monkeypatch):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(INDEX)
    monkeypatch.setattr(uacc_main, "FRONTEND", tmp_path.resolve())
    application = create_app(settings, start_background=False)
    application.state.pool = app.state.pool  # the session app's database; this app is built, not started
    for role in ("owner", "member"):
        s = await _session_for(app, role)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=TAILNET) as c:
            c.cookies.set("uacc_session", s["token"])
            r = await c.get("/api/v2/version")
        assert r.status_code == 200 and r.json() == {"build": "index-j3SkuQoE.js"}, (role, r.text)
        # the page itself names the same script, so a reload never shows the bar again
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=TAILNET) as c:
            page = (await c.get("/")).text
        assert f'src="/assets/{r.json()["build"]}"' in page


async def test_version_is_not_served_on_the_public_host(settings, app, tmp_path, monkeypatch):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(INDEX)
    monkeypatch.setattr(uacc_main, "FRONTEND", tmp_path.resolve())
    application = create_app(settings.model_copy(update={"connector_enabled": True, "public_url": PUBLIC}),
                             start_background=False)
    application.state.pool = app.state.pool
    s = await _session_for(app, "owner")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=PUBLIC) as c:
        c.cookies.set("uacc_session", s["token"])
        r = await c.get("/api/v2/version")
    assert r.status_code == 404
