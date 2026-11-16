"""Release 1.1 channel API: list channels with topics, create, rename/archive, and move a conversation. Every route is
scoped to the signed-in person; another person's channel or conversation is a 404."""
import pytest

from uacc import channels

H = {"x-uacc-request": "1"}
API = "/api/v2/orchestrator"


async def _exec(app, sql, *args):
    async with app.state.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        return await cur.fetchone() if cur.description else None


async def _thread(app, user_id, title="Chat", channel_id=None, topic=None, answered=True):
    row = await _exec(app, """insert into orchestrator_threads (user_id, title, channel_id, topic)
                              values (%s, %s, %s, %s) returning id""", user_id, title, channel_id, topic)
    if answered:
        await _exec(app, """insert into orchestrator_turns (user_id, model, question, answer, thread_id)
                            values (%s, 'm', 'q', 'a', %s)""", user_id, row["id"])
    return row["id"]


async def _other_user(app):
    user = (await _exec(app, "insert into users (display_name, role) values ('Other', 'owner') returning id"))["id"]
    async with app.state.pool.connection() as conn:
        await channels.ensure_defaults(conn, user, app.state.registry)
    return user


async def _channel(app, user_id, slug):
    return await _exec(app, "select * from channels where user_id = %s and slug = %s", user_id, slug)


async def _list(client):
    r = await client.get(f"{API}/channels", headers=H)
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def test_list_defaults_general_first_with_topics(app, client, signed_in):
    data = await _list(client)
    slugs = [c["slug"] for c in data]
    assert slugs[0] == "general"
    assert set(slugs) == set(channels.DEFAULTS)
    for c in data:
        assert set(c) >= {"id", "slug", "title", "main_agent", "created_by", "topics"}
        assert c["created_by"] == "seed" and c["topics"] == []
        row = await _channel(app, signed_in["user_id"], c["slug"])
        expected = app.state.registry.display_name(row["integration_id"], row["profile_key"]) \
            if row["integration_id"] else None
        assert c["main_agent"] == expected

    uid = signed_in["user_id"]
    northwind = await _channel(app, uid, "northwind")
    old = await _thread(app, uid, "Old chat", northwind["id"], "Metro tender")
    new = await _thread(app, uid, "New chat", northwind["id"], None)  # no topic: shows the title
    gone = await _thread(app, uid, "Archived", northwind["id"], "Gone")
    await _exec(app, "update orchestrator_threads set archived_at = now() where id = %s", gone)
    await _exec(app, "update orchestrator_threads set updated_at = now() - interval '1 hour' where id = %s", old)
    loose = await _thread(app, uid, "Loose chat")  # no channel: #general
    data = await _list(client)
    assert [c["slug"] for c in data][:2] == ["general", "northwind"]  # northwind has the most recent activity after general
    northwind = next(c for c in data if c["slug"] == "northwind")
    assert [(t["thread_id"], t["topic"]) for t in northwind["topics"]] == [(str(new), "New chat"), (str(old), "Metro tender")]
    assert all("updated_at" in t for t in northwind["topics"])
    gen = data[0]
    assert [t["thread_id"] for t in gen["topics"]] == [str(loose)]


async def test_list_caps_topics_at_20(app, client, signed_in):
    await _list(client)
    orbit = await _channel(app, signed_in["user_id"], "orbit")
    for i in range(25):
        await _thread(app, signed_in["user_id"], f"T{i}", orbit["id"], f"Topic {i}")
    orbit_out = next(c for c in await _list(client) if c["slug"] == "orbit")
    assert len(orbit_out["topics"]) == 20


async def test_list_is_scoped_to_the_person(app, client, signed_in):
    other = await _other_user(app)
    theirs = await _channel(app, other, "northwind")
    await _thread(app, other, "Their chat", theirs["id"], "Secret")
    data = await _list(client)
    ids = {c["id"] for c in data}
    assert str(theirs["id"]) not in ids
    assert all(t["topic"] != "Secret" for c in data for t in c["topics"])


async def test_create_channel(app, client, signed_in):
    r = await client.post(f"{API}/channels", headers=H, json={"title": "  Metro Bids "})
    assert r.status_code == 200, r.text
    ch = r.json()["channel"]
    assert ch["slug"] == "metro-bids" and ch["title"] == "Metro Bids" and ch["created_by"] == "owner"
    row = await _channel(app, signed_in["user_id"], "metro-bids")
    assert row["created_by"] == "owner"
    # Same slug again: clash.
    r = await client.post(f"{API}/channels", headers=H, json={"title": "metro bids"})
    assert r.status_code == 409
    # Bad names.
    for bad in ("!", "", "x" * 81):
        r = await client.post(f"{API}/channels", headers=H, json={"title": bad})
        assert r.status_code == 422, bad


async def test_create_channel_limit(app, client, signed_in):
    await _list(client)  # 8 defaults
    for i in range(channels.MAX_ACTIVE - len(channels.DEFAULTS)):
        r = await client.post(f"{API}/channels", headers=H, json={"title": f"extra {i}"})
        assert r.status_code == 200, r.text
    r = await client.post(f"{API}/channels", headers=H, json={"title": "one too many"})
    assert r.status_code == 409
    assert str(channels.MAX_ACTIVE) in r.json()["detail"]


async def test_rename_channel(app, client, signed_in):
    await _list(client)
    umbrella = await _channel(app, signed_in["user_id"], "umbrella")
    r = await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"title": "Accessibility Work"})
    assert r.status_code == 200, r.text
    assert r.json()["channel"]["slug"] == "accessibility-work"
    row = await _exec(app, "select * from channels where id = %s", umbrella["id"])
    assert row["slug"] == "accessibility-work" and row["title"] == "Accessibility Work"
    # Clash with an existing slug of the same person.
    r = await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"title": "Northwind"})
    assert r.status_code == 409
    assert (await _exec(app, "select slug from channels where id = %s", umbrella["id"]))["slug"] == "accessibility-work"
    # Clash with another person's slug is fine (unique per person).
    other = await _other_user(app)
    await _exec(app, "insert into channels (user_id, slug, title, created_by) values (%s, 'shared-name', 'x', 'owner')",
                other)
    r = await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"title": "Shared Name"})
    assert r.status_code == 200
    for bad in ("!!", "", "x" * 81):
        r = await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"title": bad})
        assert r.status_code == 422, bad


async def test_general_cannot_be_renamed_or_archived(app, client, signed_in):
    await _list(client)
    general = await _channel(app, signed_in["user_id"], "general")
    r = await client.patch(f"{API}/channels/{general['id']}", headers=H, json={"title": "Misc"})
    assert r.status_code == 409
    r = await client.patch(f"{API}/channels/{general['id']}", headers=H, json={"archived": True})
    assert r.status_code == 409
    row = await _exec(app, "select * from channels where id = %s", general["id"])
    assert row["slug"] == "general" and row["archived_at"] is None


async def test_archive_channel_threads_show_under_general(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    initech = await _channel(app, uid, "initech")
    t = await _thread(app, uid, "Books", initech["id"], "Tax filing")
    r = await client.patch(f"{API}/channels/{initech['id']}", headers=H, json={"archived": True})
    assert r.status_code == 200, r.text
    # Nothing moves in the database.
    assert (await _exec(app, "select channel_id from orchestrator_threads where id = %s", t))["channel_id"] == initech["id"]
    data = await _list(client)
    assert "initech" not in [c["slug"] for c in data]
    assert str(t) in [x["thread_id"] for x in data[0]["topics"]]
    # The conversation itself reports #general while its channel is archived.
    r = await client.get(f"{API}/threads/{t}", headers=H)
    assert r.json()["channel"]["slug"] == "general" and r.json()["topic"] == "Tax filing"
    # Moving into the archived channel is refused.
    r = await client.post(f"{API}/threads/{t}/move", headers=H, json={"channel_id": str(initech["id"])})
    assert r.status_code == 409
    # Restoring brings it back with its conversation.
    r = await client.patch(f"{API}/channels/{initech['id']}", headers=H, json={"archived": False})
    assert r.status_code == 200
    initech_out = next(c for c in await _list(client) if c["slug"] == "initech")
    assert [x["thread_id"] for x in initech_out["topics"]] == [str(t)]


async def test_patch_foreign_channel_404(app, client, signed_in):
    other = await _other_user(app)
    theirs = await _channel(app, other, "northwind")
    r = await client.patch(f"{API}/channels/{theirs['id']}", headers=H, json={"title": "Mine now"})
    assert r.status_code == 404
    r = await client.patch(f"{API}/channels/{theirs['id']}", headers=H, json={"archived": True})
    assert r.status_code == 404
    assert (await _exec(app, "select * from channels where id = %s", theirs["id"]))["archived_at"] is None


async def test_move_thread(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    t = await _thread(app, uid, "Bid chat", None, "Old topic")
    northwind = await _channel(app, uid, "northwind")
    # Topic absent: kept.
    r = await client.post(f"{API}/threads/{t}/move", headers=H, json={"channel_id": str(northwind["id"])})
    assert r.status_code == 200, r.text
    assert r.json()["channel"]["slug"] == "northwind" and r.json()["topic"] == "Old topic"
    # Topic given: cleaned.
    r = await client.post(f"{API}/threads/{t}/move", headers=H,
                          json={"channel_id": str(northwind["id"]), "topic": "  Metro\n tender​ "})
    assert r.status_code == 200
    row = await _exec(app, "select * from orchestrator_threads where id = %s", t)
    assert row["channel_id"] == northwind["id"] and row["topic"] == "Metro tender"
    for bad in ("   ", "x" * 81):
        r = await client.post(f"{API}/threads/{t}/move", headers=H,
                              json={"channel_id": str(northwind["id"]), "topic": bad})
        assert r.status_code == 422, bad
    audit = await _exec(app, "select * from audit_log where action = 'orchestrator.move' order by id desc limit 1")
    assert audit and audit["target"] == str(t) and audit["outcome"] == "ok"
    # Thread routes now carry channel and topic.
    r = await client.get(f"{API}/threads/{t}", headers=H)
    assert r.json()["channel"] == {"id": str(northwind["id"]), "slug": "northwind", "title": "NORTHWIND"}
    assert r.json()["topic"] == "Metro tender"
    item = next(x for x in (await client.get(f"{API}/threads", headers=H)).json()["data"] if x["id"] == str(t))
    assert item["channel"]["slug"] == "northwind" and item["topic"] == "Metro tender"


async def test_threads_without_channel_report_general(app, client, signed_in):
    t = await _thread(app, signed_in["user_id"], "Loose")
    r = await client.get(f"{API}/threads/{t}", headers=H)
    assert r.json()["channel"]["slug"] == "general" and r.json()["topic"] is None
    item = next(x for x in (await client.get(f"{API}/threads", headers=H)).json()["data"] if x["id"] == str(t))
    assert item["channel"]["slug"] == "general" and item["topic"] is None


async def test_move_foreign_ids_404(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    other = await _other_user(app)
    mine = await _thread(app, uid, "Mine")
    theirs = await _thread(app, other, "Theirs")
    my_channel = await _channel(app, uid, "orbit")
    their_channel = await _channel(app, other, "orbit")
    r = await client.post(f"{API}/threads/{theirs}/move", headers=H, json={"channel_id": str(my_channel["id"])})
    assert r.status_code == 404
    r = await client.post(f"{API}/threads/{mine}/move", headers=H, json={"channel_id": str(their_channel["id"])})
    assert r.status_code == 404
    assert (await _exec(app, "select channel_id from orchestrator_threads where id = %s", mine))["channel_id"] is None
    assert (await _exec(app, "select channel_id from orchestrator_threads where id = %s", theirs))["channel_id"] is None


@pytest.mark.parametrize("method,path", [("get", "/channels"), ("post", "/channels")])
async def test_requires_sign_in(client, method, path):
    r = await getattr(client, method)(f"{API}{path}", headers=H, **({"json": {"title": "x"}} if method == "post" else {}))
    assert r.status_code in (401, 403)


async def test_conversation_block_says_general_after_archive(app, client, signed_in):
    from uacc.api.orchestrator_routes import _conversation_block, _filing
    await _list(client)
    uid = signed_in["user_id"]
    initech = await _channel(app, uid, "initech")
    t = await _thread(app, uid, "Books", initech["id"], None)
    async with app.state.pool.connection() as conn:
        assert 'channel="#initech"' in _conversation_block(await _filing(conn, uid, t), app.state.registry)
    r = await client.patch(f"{API}/channels/{initech['id']}", headers=H, json={"archived": True})
    assert r.status_code == 200
    async with app.state.pool.connection() as conn:
        block = _conversation_block(await _filing(conn, uid, t), app.state.registry)
    assert 'channel="#general"' in block and 'filed="no"' in block


async def test_create_with_archived_slug_is_409(app, client, signed_in):
    await _list(client)
    umbrella = await _channel(app, signed_in["user_id"], "umbrella")
    await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"archived": True})
    r = await client.post(f"{API}/channels", headers=H, json={"title": "Umbrella"})
    assert r.status_code == 409 and "archived" in r.json()["detail"]
    assert (await _channel(app, signed_in["user_id"], "umbrella"))["archived_at"] is not None


async def test_rename_clash_with_archived_slug_is_409(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    umbrella = await _channel(app, uid, "umbrella")
    initech = await _channel(app, uid, "initech")
    await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"archived": True})
    r = await client.patch(f"{API}/channels/{initech['id']}", headers=H, json={"title": "Umbrella"})
    assert r.status_code == 409
    assert (await _exec(app, "select slug from channels where id = %s", initech["id"]))["slug"] == "initech"


async def test_restore_at_cap_is_409(app, client, signed_in):
    await _list(client)
    umbrella = await _channel(app, signed_in["user_id"], "umbrella")
    await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"archived": True})
    for i in range(channels.MAX_ACTIVE - len(channels.DEFAULTS) + 1):
        r = await client.post(f"{API}/channels", headers=H, json={"title": f"extra {i}"})
        assert r.status_code == 200, r.text
    r = await client.patch(f"{API}/channels/{umbrella['id']}", headers=H, json={"archived": False})
    assert r.status_code == 409
    assert (await _channel(app, signed_in["user_id"], "umbrella"))["archived_at"] is not None


async def test_audit_rows_for_create_and_update(app, client, signed_in):
    r = await client.post(f"{API}/channels", headers=H, json={"title": "Audit Me"})
    cid = r.json()["channel"]["id"]
    row = await _exec(app, "select * from audit_log where action = 'orchestrator.channel_create' order by id desc limit 1")
    assert row and row["target"] == cid and row["outcome"] == "ok" and row["actor_user_id"] == signed_in["user_id"]
    await client.patch(f"{API}/channels/{cid}", headers=H, json={"title": "Audit Me Too"})
    row = await _exec(app, "select * from audit_log where action = 'orchestrator.channel_update' order by id desc limit 1")
    assert row and row["target"] == cid and row["detail"]["renamed"] is True


async def test_concurrent_same_title_creates(app, client, signed_in):
    import asyncio
    await _list(client)
    rs = await asyncio.gather(*[client.post(f"{API}/channels", headers=H, json={"title": t})
                                for t in ("Race Me", "race me")])
    assert sorted(r.status_code for r in rs) == [200, 409]
    winner = next(r for r in rs if r.status_code == 200).json()["channel"]["title"]
    assert (await _channel(app, signed_in["user_id"], "race-me"))["title"] == winner


async def test_read_only_gets_403(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    orbit = await _channel(app, uid, "orbit")
    t = await _thread(app, uid)
    await _exec(app, "update users set role = 'member' where id = %s", uid)
    calls = [client.get(f"{API}/channels", headers=H),
             client.post(f"{API}/channels", headers=H, json={"title": "Nope"}),
             client.patch(f"{API}/channels/{orbit['id']}", headers=H, json={"title": "Nope"}),
             client.post(f"{API}/threads/{t}/move", headers=H, json={"channel_id": str(orbit["id"])})]
    for call in calls:
        assert (await call).status_code == 403


async def test_thread_reads_do_not_rewrite_general(app, client, signed_in):
    await _list(client)
    t = await _thread(app, signed_in["user_id"], "Loose")
    before = await _exec(app, "select xmin::text as x from channels where user_id = %s and slug = 'general'",
                         signed_in["user_id"])
    await client.get(f"{API}/threads", headers=H)
    await client.get(f"{API}/threads/{t}", headers=H)
    after = await _exec(app, "select xmin::text as x from channels where user_id = %s and slug = 'general'",
                        signed_in["user_id"])
    assert before["x"] == after["x"]


async def test_threads_filtered_by_channel(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    orbit = await _channel(app, uid, "orbit")
    general = await _channel(app, uid, "general")
    globex = await _channel(app, uid, "globex")
    in_orbit = [await _thread(app, uid, f"S{i}", orbit["id"], f"Topic {i}") for i in range(25)]
    loose = await _thread(app, uid, "Loose")  # no channel: #general
    in_general = await _thread(app, uid, "In general", general["id"])
    archived_ch = await _thread(app, uid, "Was globex", globex["id"])
    await _exec(app, "update channels set archived_at = now() where id = %s", globex["id"])
    await _thread(app, uid, "Unanswered", orbit["id"], answered=False)  # not visible
    other = await _other_user(app)
    await _thread(app, other, "Foreign", (await _channel(app, other, "orbit"))["id"])

    r = await client.get(f"{API}/threads", params={"channel_id": str(orbit["id"])}, headers=H)
    assert r.status_code == 200, r.text
    assert {t["id"] for t in r.json()["data"]} == {str(i) for i in in_orbit}
    assert all(t["channel"]["slug"] == "orbit" for t in r.json()["data"])

    r = await client.get(f"{API}/threads", params={"channel_id": str(general["id"])}, headers=H)
    assert {t["id"] for t in r.json()["data"]} == {str(loose), str(in_general), str(archived_ch)}

    foreign = await _channel(app, other, "orbit")
    r = await client.get(f"{API}/threads", params={"channel_id": str(foreign["id"])}, headers=H)
    assert r.status_code == 200 and r.json()["data"] == []

    r = await client.get(f"{API}/threads", params={"channel_id": "not-a-uuid"}, headers=H)
    assert r.status_code == 422


async def test_threads_channel_filter_limit_200(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    orbit = await _channel(app, uid, "orbit")
    async with app.state.pool.connection() as conn:
        await conn.execute(
            """with t as (insert into orchestrator_threads (user_id, title, channel_id)
                          select %s, 'T' || g, %s from generate_series(1, 205) g returning id)
               insert into orchestrator_turns (user_id, model, question, answer, thread_id)
               select %s, 'm', 'q', 'a', id from t""", (uid, orbit["id"], uid))
    r = await client.get(f"{API}/threads", params={"channel_id": str(orbit["id"])}, headers=H)
    assert len(r.json()["data"]) == 200


async def test_list_archived_channels(app, client, signed_in):
    await _list(client)
    uid = signed_in["user_id"]
    r = await client.get(f"{API}/channels", params={"archived": "1"}, headers=H)
    assert r.status_code == 200 and r.json()["data"] == []
    for slug in ("initech", "umbrella"):
        ch = await _channel(app, uid, slug)
        assert (await client.patch(f"{API}/channels/{ch['id']}", json={"archived": True}, headers=H)).status_code == 200
    other = await _other_user(app)
    await _exec(app, "update channels set archived_at = now() where user_id = %s and slug = 'orbit'", other)
    data = (await client.get(f"{API}/channels", params={"archived": "1"}, headers=H)).json()["data"]
    assert [c["slug"] for c in data] == ["umbrella", "initech"]  # most recently archived first, own only
    assert all(c["archived"] and c["topics"] == [] for c in data)
    assert set(data[0]) >= {"id", "slug", "title", "main_agent", "created_by", "archived", "topics"}
    active = [c["slug"] for c in await _list(client)]
    assert "initech" not in active and "umbrella" not in active
    r = await client.patch(f"{API}/channels/{data[0]['id']}", json={"archived": False}, headers=H)
    assert r.status_code == 200
    assert [c["slug"] for c in (await client.get(f"{API}/channels", params={"archived": "1"}, headers=H)).json()["data"]] == ["initech"]
