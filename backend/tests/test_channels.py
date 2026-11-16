"""Channels (release 1.1): slug rules, the default set per person, upsert under concurrency and the 30-channel cap."""
import asyncio

import pytest

from uacc import channels


async def _user(conn, name="Channel owner"):
    return (await (await conn.execute(
        "insert into users (display_name, role) values (%s, 'owner') returning id", (name,))).fetchone())["id"]


@pytest.mark.parametrize("raw, slug", [
    ("#Northwind ", "northwind"), ("Brand Watch", "brand-watch"), ("northwind!", "northwind"),
    ("umbrella", "umbrella"), ("big__deal  now", "big-deal-now"), ("-edge-", "edge"), ("x" * 30, "x" * 30), ("ab", "ab"),
])
def test_normalise_slug(raw, slug):
    assert channels.normalise_slug(raw) == slug


@pytest.mark.parametrize("raw", ["", "   ", "#", "!!!", "x" * 31])
def test_normalise_slug_rejects(raw):
    with pytest.raises(ValueError):
        channels.normalise_slug(raw)


def test_main_agent_mapping_is_by_integration_id():
    assert channels.MAIN_AGENT_INTEGRATIONS == {
        "orbit": "hermes-orbit-linux", "northwind": "openclaw-northwind-linux", "contoso": "hermes-contoso-mac"}


async def test_ensure_defaults_creates_eight_and_is_idempotent(app, monkeypatch):
    monkeypatch.setitem(channels.MAIN_AGENT_INTEGRATIONS, "orbit", "hermes-test")
    async with app.state.pool.connection() as conn:
        user = await _user(conn)
        await channels.ensure_defaults(conn, user, app.state.registry)
        await channels.ensure_defaults(conn, user, app.state.registry)
        rows = await (await conn.execute(
            "select slug, title, integration_id, profile_key, created_by from channels where user_id = %s",
            (user,))).fetchall()
    by_slug = {r["slug"]: r for r in rows}
    assert set(by_slug) == {"orbit", "northwind", "contoso", "globex", "initech", "brand-watch", "umbrella",
                            "general"}
    assert len(rows) == 8
    assert (by_slug["orbit"]["integration_id"], by_slug["orbit"]["profile_key"]) == ("hermes-test", "wren")
    for slug in ("northwind", "contoso", "general", "umbrella"):  # not registered in tests -> no main agent
        assert by_slug[slug]["integration_id"] is None and by_slug[slug]["profile_key"] is None
    assert {r["created_by"] for r in rows} == {"seed"}
    assert by_slug["brand-watch"]["title"] == "Brand Watch"


async def test_general_id(app):
    async with app.state.pool.connection() as conn:
        user = await _user(conn)
        gid = await channels.general_id(conn, user)
        assert gid == await channels.general_id(conn, user)
        row = await (await conn.execute("select slug, user_id from channels where id = %s", (gid,))).fetchone()
    assert row == {"slug": "general", "user_id": user}


async def test_get_or_create_concurrent_makes_one_row(app):
    async with app.state.pool.connection() as conn:
        user = await _user(conn)

    async def create():
        async with app.state.pool.connection() as conn:
            return await channels.get_or_create(conn, user, "#Metro Tender", created_by="loki")

    a, b = await asyncio.gather(create(), create())
    assert a["id"] == b["id"] and a["slug"] == "metro-tender" and a["title"] == "metro-tender"
    async with app.state.pool.connection() as conn:
        n = (await (await conn.execute(
            "select count(*) as n from channels where user_id = %s and slug = 'metro-tender'", (user,))).fetchone())["n"]
    assert n == 1


async def test_get_or_create_keeps_existing_and_validates(app):
    async with app.state.pool.connection() as conn:
        user = await _user(conn)
        first = await channels.get_or_create(conn, user, "ops", title="Operations", created_by="owner")
        again = await channels.get_or_create(conn, user, "OPS", title="Other", created_by="loki")
        assert again["id"] == first["id"] and again["title"] == "Operations" and again["created_by"] == "owner"
        with pytest.raises(ValueError):
            await channels.get_or_create(conn, user, "!!", created_by="loki")


async def test_thirty_first_channel_is_refused(app):
    async with app.state.pool.connection() as conn:
        user = await _user(conn)
        for n in range(30):
            await channels.get_or_create(conn, user, f"c{n}", created_by="loki")
        with pytest.raises(channels.ChannelLimit):
            await channels.get_or_create(conn, user, "c30", created_by="loki")
        assert (await channels.get_or_create(conn, user, "c5", created_by="loki"))["slug"] == "c5"  # existing is fine
        await conn.execute("update channels set archived_at = now() where user_id = %s and slug = 'c0'", (user,))
        assert (await channels.get_or_create(conn, user, "c30", created_by="loki"))["slug"] == "c30"


async def test_threads_have_channel_and_topic(app):
    async with app.state.pool.connection() as conn:
        cols = {r["column_name"] for r in await (await conn.execute(
            "select column_name from information_schema.columns where table_name = 'orchestrator_threads'")).fetchall()}
    assert {"channel_id", "topic"} <= cols


@pytest.mark.parametrize("raw", ["x", "#7", None, 42])
def test_normalise_slug_rejects_single_char_and_non_str(raw):
    with pytest.raises(ValueError):
        channels.normalise_slug(raw)


async def test_get_or_create_unarchives_and_counts_toward_cap(app):
    async with app.state.pool.connection() as conn:
        user = await _user(conn)
        old = await channels.get_or_create(conn, user, "ops", created_by="owner")
        await conn.execute("update channels set archived_at = now() where id = %s", (old["id"],))
        back = await channels.get_or_create(conn, user, "ops", created_by="loki")
        assert back["id"] == old["id"] and back["archived_at"] is None
        await conn.execute("update channels set archived_at = now() where id = %s", (old["id"],))
        for n in range(30):
            await channels.get_or_create(conn, user, f"c{n}", created_by="loki")
        with pytest.raises(channels.ChannelLimit):
            await channels.get_or_create(conn, user, "ops", created_by="loki")
        row = await (await conn.execute("select archived_at from channels where id = %s", (old["id"],))).fetchone()
        assert row["archived_at"] is not None


async def test_general_id_unarchives_general(app):
    async with app.state.pool.connection() as conn:
        user = await _user(conn)
        gid = await channels.general_id(conn, user)
        await conn.execute("update channels set archived_at = now() where id = %s", (gid,))
        assert await channels.general_id(conn, user) == gid
        row = await (await conn.execute("select archived_at from channels where id = %s", (gid,))).fetchone()
    assert row["archived_at"] is None
