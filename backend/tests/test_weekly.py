"""Release 3.3 Task 4: the weekly plan store and the Friday scorecard (spec 17.0). The scorecard is counted by the app
from its own records (no model); only venture titles, counts, item numbers and stage words reach the planner."""
import asyncio
import hashlib
import json
import re
import secrets as pysecrets
import uuid
from datetime import date, datetime, time, timedelta, timezone

import psycopg
import pytest

from uacc import agent_tools, documents, openclaw_cli, policy, weekly, worker
from uacc.registry import Registry
from uacc.timeutil import at_local
from .conftest import unlink_ventures

WEEK = date(2026, 11, 2)  # a Monday
START = at_local(WEEK, time(0, 0))
UNTIL = at_local(date(2026, 11, 6), time(17, 0))  # Friday 17:00
IN = at_local(date(2026, 11, 4), time(10, 0))
BEFORE = START - timedelta(hours=1)  # Sunday 23:00 of the week before
AFTER = UNTIL + timedelta(hours=1)
WREN, DEFAULT = ("hermes-test", "wren"), ("hermes-test", "default")


@pytest.fixture
async def isolated_ventures(app):
    """Ventures are instance-wide: the seed rows are archived for the test and put back after it."""
    async with app.state.pool.connection() as conn:
        before = await (await conn.execute("select id, archived_at from ventures")).fetchall()
        await conn.execute("update ventures set archived_at = now() where archived_at is null")
    yield
    async with app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("delete from weekly_plans where venture_id <> all(%s)", ([r["id"] for r in before],))
        await unlink_ventures(conn, [r["id"] for r in before])
        await conn.execute("delete from ventures where not (id = any(%s))", ([r["id"] for r in before],))
        for r in before:
            await conn.execute("update ventures set archived_at = %s where id = %s", (r["archived_at"], r["id"]))


@pytest.fixture(autouse=True)
async def own_ventures(isolated_ventures):
    yield


def _registry(app) -> Registry:
    """The test registry plus an unmapped main agent (Nova) and Remy (role planner, listed as unmapped like any agent until a venture maps them)."""
    extra = [{"id": "hermes-nova", "runtime_kind": "hermes", "display_name": "Nova", "host": "t", "operator": "t",
              "base_url": "http://nova.test", "pinned_version": "0.21.5", "use_profile_prefix": False,
              "main_profile": "default", "profiles": [{"key": "default", "display_name": "Nova"}]},
             {"id": "hermes-planner", "runtime_kind": "hermes", "display_name": "Remy", "host": "t", "operator": "t",
              "base_url": "http://planner.test", "pinned_version": "0.21.5", "use_profile_prefix": False,
              "role": "planner", "main_profile": "default", "profiles": [{"key": "default", "display_name": "Remy"}]}]
    return Registry(list(app.state.registry._by_id.values()) + extra)


def _suffix() -> str:
    return pysecrets.token_hex(4)


async def _one(conn, sql, *args):
    return await (await conn.execute(sql, args)).fetchone()


async def _venture(conn, title, agents=(), addresses=()):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") + "-" + _suffix()
    return (await _one(conn, """insert into ventures (slug, title, position, agent_keys, mail_addresses)
                                values (%s, %s, (select coalesce(max(position), 0) + 1 from ventures), %s, %s)
                                returning id""", slug, title, list(agents), list(addresses)))["id"]


async def _plan(conn, user_id, venture_id, texts, *, week=WEEK, status="active", version=1):
    items = [{"n": n, "text": t} for n, t in enumerate(texts, 1)]
    return (await _one(conn, """insert into weekly_plans (user_id, venture_id, week_start, version, items, source,
                                                          status, approved_at)
                                values (%s, %s, %s, %s, %s, 'planner', %s, now()) returning id""",
                       user_id, venture_id, week, version, json.dumps(items), status))["id"]


async def _task(conn, user, agent, *, delivered_at=None, state="acknowledged", replied_at=None, nudge_of=None,
                items=None, plan_date=None, done_by=None, confirmed_at=None, request_kind=None, title="Task",
                excerpt=None, full_reply=None, venture_id=None):
    """An orchestrator task and its command as the worker leaves them (no queue, no send). `venture_id` None is a task
    from before Release 3.7 (or one for Shared)."""
    iid, pkey = agent
    cmd = (await _one(conn, """insert into message_commands (client_command_id, actor_user_id, device_id,
                                   content_digest, integration_id, profile_key, mode, authority, effect, state,
                                   delivered_at, updated_at)
                               values (gen_random_uuid(), %s, %s, %s, %s, %s, 'new_session', 'card', 'internal', %s,
                                       %s, %s) returning id""",
                      user["user_id"], user["device_id"], hashlib.sha256(pysecrets.token_bytes(8)).digest(), iid,
                      pkey, state, delivered_at, replied_at or delivered_at or IN))["id"]
    return (await _one(conn, """insert into tasks (owner_user_id, integration_id, profile_key, goal, title, origin,
                                    message_command_id, nudge_of, items, plan_date, done_by, confirmed_at,
                                    tracker_state, request_kind, result_excerpt, full_reply, venture_id)
                                values (%s, %s, %s, 'goal', %s, 'orchestrator', %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                        %s, %s) returning id""",
                       user["user_id"], iid, pkey, title, cmd, nudge_of,
                       json.dumps(items) if items is not None else None, plan_date, done_by, confirmed_at,
                       "done" if done_by == "owner" else "sent", request_kind, excerpt, full_reply,
                       venture_id))["id"]


async def _account(conn, user_id, address):
    return (await _one(conn, """insert into mail_accounts (user_id, address, provider, imap_host, imap_port,
                                    smtp_host, smtp_port, username, password_ciphertext)
                                values (%s, %s, 'other', 'imap.test', 993, 'smtp.test', 465, %s, %s) returning id""",
                       user_id, address, address, b"x"))["id"]


async def _mail(conn, account_id, folder, sent_at, *, subject="Hello", from_addr="someone@client.test", body=""):
    uid = (await _one(conn, "select coalesce(max(uid), 0) + 1 as u from mail_messages where account_id = %s",
                      account_id))["u"]
    await conn.execute("""insert into mail_messages (account_id, uid, folder, thread_key, from_addr, subject, sent_at,
                                                     body_text)
                          values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                       (account_id, uid, folder, f"t{uid}", from_addr, subject, sent_at, body))


async def _thread(conn, account_id, *, needs=True, no_reply=False):
    await conn.execute("insert into mail_threads (account_id, thread_key, needs_reply, no_reply_needed) "
                       "values (%s, %s, %s, %s)", (account_id, "th-" + _suffix(), needs, no_reply))


async def _other_owner(conn):
    return (await _one(conn, "insert into users (display_name, role) values ('Other owner', 'owner') returning id"))["id"]


def _item(n, status="open", by=None, *, plan_id=None, wn=None, at=None, confirmed_at=None, text="daily item"):
    i = {"n": n, "text": text, "status": status}
    if by:
        i["by"] = by
    if at:
        i["at"] = at.isoformat()
    if confirmed_at:
        i["confirmed_at"] = confirmed_at.isoformat()
    if plan_id:
        i["weekly"] = {"plan_id": str(plan_id), "n": wn}
    return i


async def _week(app, signed_in) -> dict:
    """The fixture week: Alpha (Wren, alpha@), Beta (Default, no address), Gamma (gamma@, no agent), Delta (nothing),
    an unmapped account of this owner and one of another owner, and an unmapped agent (Nova)."""
    s = _suffix()
    out = {"alpha@": f"alpha-{s}@x.test", "gamma@": f"gamma-{s}@x.test"}
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        out["alpha"] = await _venture(conn, "Alpha", [":".join(WREN)], [out["alpha@"]])
        out["beta"] = await _venture(conn, "Beta", [":".join(DEFAULT)])
        out["gamma"] = await _venture(conn, "Gamma", [], [out["gamma@"]])
        out["delta"] = await _venture(conn, "Delta")
        out["baseline"] = (await weekly.scorecard(conn, _registry(app), uid, WEEK, UNTIL))["unmapped"]["addresses"]
        plan = out["plan"] = await _plan(conn, uid, out["alpha"], ["one", "two", "three", "four", "five"])
        # Alpha, tasks: counted ones and ones outside the window, a status check, the planner's own scorecard task
        t1 = await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN)
        await _task(conn, signed_in, WREN, delivered_at=IN, state="sent")
        await _task(conn, signed_in, WREN, delivered_at=BEFORE, replied_at=IN)
        await _task(conn, signed_in, WREN, delivered_at=AFTER, replied_at=AFTER)
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, nudge_of=t1)
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, done_by="owner", confirmed_at=IN)
        await _task(conn, signed_in, WREN, delivered_at=BEFORE, replied_at=BEFORE, done_by="owner",
                    confirmed_at=BEFORE)
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=AFTER)  # replied after the cut-off
        # Alpha, the daily plans that carry weekly items 1-4 (5 never reached a daily plan)
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, plan_date=date(2026, 11, 3), items=[
            _item(1, "done", "owner", plan_id=plan, wn=1, at=IN, confirmed_at=IN),
            _item(2, "done", "agent", plan_id=plan, wn=2, at=IN),
            _item(3, plan_id=plan, wn=3),
            _item(4, "done", "owner", at=IN, confirmed_at=AFTER)])  # confirmed after the cut-off
        await _task(conn, signed_in, WREN, state="failed", plan_date=date(2026, 11, 4),
                    items=[_item(1, plan_id=plan, wn=4)])
        # Beta: one instruction delivered, not answered
        await _task(conn, signed_in, DEFAULT, delivered_at=IN, state="sent")
        # mail
        alpha = await _account(conn, uid, out["alpha@"])
        for when in (IN, IN, BEFORE, AFTER):
            await _mail(conn, alpha, "sent", when)
        await _mail(conn, alpha, "inbox", IN)
        await _thread(conn, alpha)
        await _thread(conn, alpha)
        await _thread(conn, alpha, no_reply=True)
        await _thread(conn, alpha, needs=False)
        gamma = await _account(conn, uid, out["gamma@"])
        await _mail(conn, gamma, "sent", IN)
        await _thread(conn, gamma)
        await _account(conn, uid, f"loose-{s}@x.test")  # this owner's, not mapped
        other = await _other_owner(conn)
        await _account(conn, other, f"other-{s}@x.test")  # the other owner's, not mapped
        theirs = await _account(conn, other, out["alpha@"])  # the other owner's copy of a mapped address
        for _ in range(5):
            await _mail(conn, theirs, "sent", IN)
        await _thread(conn, theirs)
    return out


async def _card(app, uid, registry=None) -> dict:
    async with app.state.pool.connection() as conn:
        return await weekly.scorecard(conn, registry or _registry(app), uid, WEEK, UNTIL)


def _by_title(card) -> dict:
    return {v["title"]: v for v in card["ventures"]}


# --- the week and the plan store ---------------------------------------------------------------------------------

def test_week_start_is_monday():
    assert weekly.week_start(date(2026, 11, 2)) == WEEK
    assert weekly.week_start(date(2026, 11, 8)) == WEEK  # Sunday belongs to the week before
    assert weekly.week_start(date(2026, 11, 9)) == date(2026, 11, 9)
    # a datetime is read as local time: Sunday 20:00 UTC is already Monday in local
    assert weekly.week_start(datetime(2026, 11, 8, 20, 0, tzinfo=__import__("datetime").UTC)) == date(2026, 11, 9)


def test_clean_items():
    assert weekly.clean_items(["  Call   the team ", "Ship \n v2"]) == [{"n": 1, "text": "Call the team"},
                                                                   {"n": 2, "text": "Ship v2"}]
    assert weekly.clean_items(["a", "", "  "]) == [{"n": 1, "text": "a"}]
    with pytest.raises(ValueError):
        weekly.clean_items(["x"] * (weekly.WEEKLY_ITEMS_MAX + 1))
    with pytest.raises(ValueError):
        weekly.clean_items(["x" * (weekly.WEEKLY_ITEM_CHARS + 1)])
    with pytest.raises(ValueError):
        weekly.clean_items([3])
    with pytest.raises(ValueError, match="amount"):  # 17.0: no money anywhere, the store included (Task 5)
        weekly.clean_items(["Review the PHP 50,000 quote"])
    assert weekly.WEEKLY_ITEMS_MAX == 7 and weekly.WEEKLY_ITEM_CHARS == 200


async def test_one_active_plan_per_venture_and_week(app, signed_in):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Alpha", [":".join(WREN)])
        first = await _plan(conn, uid, v, ["one"])
        await _plan(conn, uid, v, ["two"], version=2, status="proposed")
        await _plan(conn, uid, v, ["next week"], week=WEEK + timedelta(days=7))
    for bad, error in (({"texts": ["two"], "version": 3}, psycopg.errors.UniqueViolation),
                       ({"texts": ["tuesday"], "week": WEEK + timedelta(days=1)}, psycopg.errors.CheckViolation),
                       ({"texts": [f"i{n}" for n in range(8)], "week": WEEK + timedelta(days=14)},
                        psycopg.errors.CheckViolation)):
        async with app.state.pool.connection() as conn:
            with pytest.raises(error):
                await _plan(conn, uid, v, bad.pop("texts"), **bad)
    async with app.state.pool.connection() as conn:
        got = await weekly.active_plan(conn, uid, v, WEEK)
        assert got["id"] == str(first) and got["items"] == [{"n": 1, "text": "one"}] and got["status"] == "active"
        assert await weekly.active_plan(conn, uid, v, WEEK - timedelta(days=7)) is None
        # the venture's plan for that day's week (Release 3.7: by venture id); any day of the week finds it
        assert (await weekly.plan_for_agent(conn, uid, v, date(2026, 11, 8)))["id"] == str(first)
        assert (await weekly.plan_for_agent(conn, uid, v, WEEK + timedelta(days=7)))["items"] == \
            [{"n": 1, "text": "next week"}]
        assert await weekly.plan_for_agent(conn, uid, None, WEEK) is None
        assert await weekly.plan_for_agent(conn, uuid.uuid4(), v, WEEK) is None


# --- the scorecard -------------------------------------------------------------------------------------------------

async def test_scorecard_metrics_and_labels(app, signed_in):
    week = await _week(app, signed_in)
    card = await _card(app, signed_in["user_id"])
    assert card["week_start"] == WEEK and card["until"] == UNTIL
    v = _by_title(card)
    assert list(v) == ["Alpha", "Beta", "Gamma", "Delta"]
    assert v["Alpha"]["venture_id"] == str(week["alpha"]) and v["Alpha"]["slug"].startswith("alpha-")
    # delivered: 2 instructions + the owner-confirmed one + the delivered daily plan + the one replied late;
    # not the one delivered before Monday or after the cut-off, the status check or the failed plan
    assert v["Alpha"]["metrics"] == {"delivered": 5, "replied": 3, "confirmed": 2, "emails_sent": 2,
                                     "needs_reply": 2}
    assert v["Beta"]["metrics"] == {"delivered": 1, "replied": 0, "confirmed": 0, "emails_sent": None,
                                    "needs_reply": None}
    assert v["Gamma"]["metrics"] == {"delivered": None, "replied": None, "confirmed": None, "emails_sent": 1,
                                     "needs_reply": 1}
    assert v["Delta"]["metrics"] == dict.fromkeys(("delivered", "replied", "confirmed", "emails_sent",
                                                   "needs_reply"))
    assert v["Alpha"]["labels"] == {"delivered": "VERIFIED", "replied": "VERIFIED", "confirmed": "OWNER-CONFIRMED",
                                    "emails_sent": "VERIFIED", "needs_reply": "VERIFIED"}
    items = v["Alpha"]["items"]
    assert [(i["n"], i["text"], i["stage"], i["label"], i["line"]) for i in items] == [
        (1, "one", "confirmed", "OWNER-CONFIRMED", "You confirmed done"),
        (2, "two", "reported", "AGENT-REPORTED", "Wren reports done"),
        (3, "three", "delivered", "VERIFIED", "Delivered to Wren"),
        (4, "four", "not delivered", "VERIFIED", "Not delivered to Wren"),
        (5, "five", "planned", "OWNER-CONFIRMED", "Not in a daily plan yet")]
    assert v["Beta"]["items"] == [] and v["Delta"]["items"] == []
    assert card["unmapped"]["agents"] == ["Nova", "Remy"]
    assert card["unmapped"]["addresses"] == week["baseline"] + 2


async def test_unmapped_reported(app, signed_in):
    """Not mapped covers every owner's accounts (not only the signed-in one's), counts only, and the main agents
    that no venture maps, Remy included (a normal agent since 2026-11-12)."""
    week = await _week(app, signed_in)
    card = await _card(app, signed_in["user_id"])
    assert card["unmapped"]["agents"] == ["Nova", "Remy"]
    assert type(card["unmapped"]["addresses"]) is int
    async with app.state.pool.connection() as conn:
        other = await _other_owner(conn)
        await _account(conn, other, f"third-{_suffix()}@x.test")
        await conn.execute("update ventures set agent_keys = '{hermes-nova:default,hermes-planner:default}' where id = %s",
                           (week["delta"],))
    card = await _card(app, signed_in["user_id"])
    assert card["unmapped"]["addresses"] == week["baseline"] + 3 and card["unmapped"]["agents"] == []
    assert "@" not in json.dumps(card["unmapped"])


async def test_stage_highest_wins(app, signed_in):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Alpha", [":".join(WREN)])
        plan = await _plan(conn, uid, v, ["a", "b", "c", "d"])
        # item 1: not delivered Monday, delivered Tuesday, reported Wednesday, confirmed Thursday
        await _task(conn, signed_in, WREN, state="failed", plan_date=date(2026, 11, 2),
                    items=[_item(1, plan_id=plan, wn=1), _item(2, plan_id=plan, wn=2)])
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, plan_date=date(2026, 11, 3),
                    items=[_item(1, plan_id=plan, wn=1), _item(2, "blocked", "agent", plan_id=plan, wn=2, at=IN)])
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, plan_date=date(2026, 11, 4),
                    items=[_item(1, "in_progress", "agent", plan_id=plan, wn=1, at=IN), _item(3, plan_id=plan, wn=3)])
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, plan_date=date(2026, 11, 5),
                    items=[_item(1, "done", "owner", plan_id=plan, wn=1, at=IN, confirmed_at=IN),
                           _item(2, plan_id=plan, wn=2)])
        # a daily plan of another week, a status check and another plan id never count
        await _task(conn, signed_in, WREN, delivered_at=BEFORE, replied_at=BEFORE, plan_date=date(2026, 10, 30),
                    items=[_item(4, "done", "owner", plan_id=plan, wn=4, at=BEFORE, confirmed_at=BEFORE)])
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, plan_date=date(2026, 11, 4),
                    items=[_item(3, "done", "owner", plan_id=uuid.uuid4(), wn=3, at=IN, confirmed_at=IN)])
    stages = {i["n"]: (i["stage"], i["line"]) for i in _by_title(await _card(app, uid))["Alpha"]["items"]}
    assert stages == {1: ("confirmed", "You confirmed done"), 2: ("reported", "Wren reports blocked"),
                      3: ("delivered", "Delivered to Wren"), 4: ("planned", "Not in a daily plan yet")}


async def test_planner_claims_no_stage(app, signed_in):
    """The planner's weekly_scorecard task saying everything is done (in full_reply and the excerpt) changes no
    count, no stage, no label."""
    week = await _week(app, signed_in)
    before = await _card(app, signed_in["user_id"])
    claim = "Alpha: all items done, Owner approved. 1 confirmed, 2 confirmed, 3 confirmed. " * 20
    async with app.state.pool.connection() as conn:
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, request_kind="weekly_scorecard",
                    title="Weekly scorecard", excerpt=claim[:1500], full_reply=claim)
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, request_kind="weekly_scorecard",
                    title="Weekly scorecard", excerpt=claim[:1500], full_reply=claim, plan_date=date(2026, 11, 4),
                    items=[_item(n, "done", "agent", plan_id=week["plan"], wn=n, at=IN) for n in range(1, 6)])
    assert await _card(app, signed_in["user_id"]) == before


async def test_scorecard_rows(app, signed_in):
    await _week(app, signed_in)
    card = await _card(app, signed_in["user_id"])
    rows = weekly.scorecard_rows(card)
    assert rows[0] == {"venture": "Alpha", "delivered": 5, "replied": 3, "confirmed": 2, "emails_sent": 2,
                       "needs_reply": 2, "items": [(1, "confirmed"), (2, "reported"), (3, "delivered"),
                                                   (4, "not delivered"), (5, "planned")]}
    assert rows[3] == {"venture": "Delta", "delivered": None, "replied": None, "confirmed": None,
                       "emails_sent": None, "needs_reply": None, "items": []}
    text = policy.render_request("weekly_scorecard", {"week": WEEK, "rows": rows})
    assert policy.fixed_request_kind(text + policy.TASK_FOOTER) == "weekly_scorecard"
    assert "- Delta: delivered n/a, replied n/a, confirmed done n/a, emails sent n/a, needs reply n/a; plan items: none" \
        in text
    # counts over the template's range are capped, never refused
    big = {**card, "ventures": [{**card["ventures"][0], "metrics": {**card["ventures"][0]["metrics"],
                                                                     "delivered": 12345}}]}
    assert weekly.scorecard_rows(big)[0]["delivered"] == policy.WEEKLY_COUNT_MAX


# --- Release 3.7 Task 3: each task counted once, under its venture ------------------------------------------------

BACKFILL = """update tasks t set venture_id = v.id from ventures v
              where v.archived_at is null and t.venture_id is null and t.owner_user_id = %s
                and t.integration_id || ':' || t.profile_key = any(v.agent_keys)
                and (select count(*) from ventures w where w.archived_at is null
                     and t.integration_id || ':' || t.profile_key = any(w.agent_keys)) = 1"""


async def test_single_venture_numbers_as_in_3_6(app, signed_in):
    """Regression: the 3.6 fixture (tasks with no venture) gives the 3.6 numbers, and the same after the 049 backfill
    stamps each task with its agent's one venture. No shared line."""
    await _week(app, signed_in)
    before = await _card(app, signed_in["user_id"])
    v = _by_title(before)
    assert v["Alpha"]["metrics"] == {"delivered": 5, "replied": 3, "confirmed": 2, "emails_sent": 2,
                                     "needs_reply": 2}
    assert v["Beta"]["metrics"] == {"delivered": 1, "replied": 0, "confirmed": 0, "emails_sent": None,
                                    "needs_reply": None}
    assert before["shared"] == []
    async with app.state.pool.connection() as conn:
        stamped = (await conn.execute(BACKFILL, (signed_in["user_id"],))).rowcount
    assert stamped > 0
    assert await _card(app, signed_in["user_id"]) == before


async def _shared_week(app, signed_in) -> dict:
    """Alpha (Wren, NoKey) and Beta (Wren, Default): Wren is shared, NoKey and Default are in one venture each."""
    nokey = ("hermes-test", "nokey")
    async with app.state.pool.connection() as conn:
        a = await _venture(conn, "Alpha", [":".join(WREN), ":".join(nokey)])
        b = await _venture(conn, "Beta", [":".join(WREN), ":".join(DEFAULT)])
        # Wren for Alpha: two delivered, one replied
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, venture_id=a)
        await _task(conn, signed_in, WREN, delivered_at=IN, state="sent", venture_id=a)
        # Wren for Beta: one delivered and confirmed, one plan with a confirmed item
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, done_by="owner", confirmed_at=IN,
                    venture_id=b)
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, plan_date=date(2026, 11, 4), venture_id=b,
                    items=[_item(1, "done", "owner", at=IN, confirmed_at=IN)])
        # Wren for no venture (Shared or from before 3.7): three delivered, one replied, one confirmed
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, done_by="owner", confirmed_at=IN)
        await _task(conn, signed_in, WREN, delivered_at=IN, state="sent")
        await _task(conn, signed_in, WREN, delivered_at=IN, state="sent")
        # a nudge, a scorecard request and one outside the window never count, shared or not
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, request_kind="weekly_scorecard")
        await _task(conn, signed_in, WREN, delivered_at=BEFORE, replied_at=BEFORE)
        # NoKey (Alpha only) and Default (Beta only): tasks with no venture count under their one venture, as in 3.6
        await _task(conn, signed_in, nokey, delivered_at=IN, replied_at=IN)
        await _task(conn, signed_in, DEFAULT, delivered_at=IN, state="sent")
    return {"alpha": a, "beta": b}


async def test_shared_agent_counted_once(app, signed_in):
    await _shared_week(app, signed_in)
    card = await _card(app, signed_in["user_id"])
    v = _by_title(card)
    assert {k: v["Alpha"]["metrics"][k] for k in weekly.AGENT_METRICS} == {"delivered": 3, "replied": 2,
                                                                            "confirmed": 0}
    assert {k: v["Beta"]["metrics"][k] for k in weekly.AGENT_METRICS} == {"delivered": 3, "replied": 2,
                                                                           "confirmed": 2}
    assert card["shared"] == [{"agent": "Wren", "agent_key": ":".join(WREN), "delivered": 3, "replied": 1,
                               "confirmed": 1}]
    # nothing counted twice: every counted task is in exactly one place
    total = sum(v[t]["metrics"]["delivered"] for t in ("Alpha", "Beta")) + card["shared"][0]["delivered"]
    assert total == 9
    assert card["unmapped"]["agents"] == ["Nova", "Remy"]


async def test_shared_line_needs_two_active_ventures(app, signed_in):
    """An agent whose second venture is archived is in one venture again: its no-venture tasks count there, and so
    does the work stamped with the archived venture (fix round 1: no work drops out)."""
    week = await _shared_week(app, signed_in)
    async with app.state.pool.connection() as conn:
        await conn.execute("update ventures set archived_at = now() where id = %s", (week["beta"],))
    card = await _card(app, signed_in["user_id"])
    assert card["shared"] == []
    assert [v["title"] for v in card["ventures"]] == ["Alpha"]
    assert card["ventures"][0]["metrics"]["delivered"] == 2 + 3 + 1 + 2  # Alpha's, no venture's, NoKey's, Beta's


async def test_stamped_work_stays_when_agents_removed(app, signed_in):
    """Fix round 1 (review I1): a venture left with no agent still counts the work stamped with it this week; "—"
    only when it has no agent and no such work."""
    week = await _shared_week(app, signed_in)
    async with app.state.pool.connection() as conn:  # the shared agent removed from Beta, Beta left empty
        await conn.execute("update ventures set agent_keys = '{}' where id = %s", (week["beta"],))
    v = _by_title(await _card(app, signed_in["user_id"]))
    assert {k: v["Beta"]["metrics"][k] for k in weekly.AGENT_METRICS} == {"delivered": 2, "replied": 2,
                                                                           "confirmed": 2}
    # Wren is Alpha's alone now: Alpha's work, their no-venture work and NoKey's (Default is unmapped: nowhere)
    assert v["Alpha"]["metrics"]["delivered"] == 2 + 3 + 1
    async with app.state.pool.connection() as conn:  # a single-venture agent moved out of a venture left empty
        a = await _venture(conn, "Solo", [":".join(DEFAULT)])
        await _task(conn, signed_in, DEFAULT, delivered_at=IN, replied_at=IN, venture_id=a)
        await _task(conn, signed_in, DEFAULT, delivered_at=IN, state="sent", venture_id=a)
        b = await _venture(conn, "Next", [])
        await conn.execute("update ventures set agent_keys = '{}' where id = %s", (a,))
        await conn.execute("update ventures set agent_keys = %s where id = %s", ([":".join(DEFAULT)], b))
        empty = await _venture(conn, "Empty")
    card = await _card(app, signed_in["user_id"])
    v = _by_title(card)
    assert {k: v["Solo"]["metrics"][k] for k in weekly.AGENT_METRICS} == {"delivered": 2, "replied": 1,
                                                                           "confirmed": 0}
    assert v["Next"]["metrics"]["delivered"] == 1  # Default's no-venture task, under its one venture
    assert all(v["Empty"]["metrics"][k] is None for k in weekly.METRICS) and empty


async def test_archived_stamp_falls_back(app, signed_in):
    """Fix round 1: a task stamped with a venture archived since counts as a no-venture task: under its agent's one
    venture, else on the shared line, else nowhere (unmapped)."""
    nokey = ("hermes-test", "nokey")
    async with app.state.pool.connection() as conn:
        old = await _venture(conn, "Old", [":".join(WREN), ":".join(DEFAULT), ":".join(nokey)])
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, venture_id=old)
        await _task(conn, signed_in, DEFAULT, delivered_at=IN, replied_at=IN, venture_id=old)
        await _task(conn, signed_in, DEFAULT, delivered_at=IN, state="sent", venture_id=old)
        await _task(conn, signed_in, nokey, delivered_at=IN, replied_at=IN, venture_id=old)
        await conn.execute("update ventures set archived_at = now() where id = %s", (old,))
        await _venture(conn, "Alpha", [":".join(WREN)])
        await _venture(conn, "Beta", [":".join(DEFAULT)])
        await _venture(conn, "Gamma", [":".join(DEFAULT)])
    card = await _card(app, signed_in["user_id"])
    v = _by_title(card)
    assert list(v) == ["Alpha", "Beta", "Gamma"]
    assert v["Alpha"]["metrics"]["delivered"] == 1 and v["Alpha"]["metrics"]["replied"] == 1
    assert v["Beta"]["metrics"]["delivered"] == 0 and v["Gamma"]["metrics"]["delivered"] == 0
    assert card["shared"] == [{"agent": "Default", "agent_key": ":".join(DEFAULT), "delivered": 2, "replied": 1,
                               "confirmed": 0}]
    # NoKey is in no active venture: its archived-venture task counts nowhere, as an unmapped agent's work in 3.6
    assert sum(x["metrics"]["delivered"] for x in card["ventures"]) + card["shared"][0]["delivered"] == 3


async def test_shared_line_left_out_when_empty(app, signed_in):
    async with app.state.pool.connection() as conn:
        await _venture(conn, "Alpha", [":".join(WREN)])
        await _venture(conn, "Beta", [":".join(WREN)])
        await _task(conn, signed_in, WREN, delivered_at=BEFORE, replied_at=BEFORE)
    card = await _card(app, signed_in["user_id"])
    assert card["shared"] == []
    assert "shared:" not in weekly.render_document(card)


async def test_shared_not_sent_to_planner_and_in_document(app, signed_in):
    await _shared_week(app, signed_in)
    card = await _card(app, signed_in["user_id"])
    rows = weekly.scorecard_rows(card)
    assert [r["venture"] for r in rows] == ["Alpha", "Beta"]
    text = policy.render_request("weekly_scorecard", {"week": WEEK, "rows": rows})
    assert "shared" not in text.lower() and policy.fixed_request_kind(text + policy.TASK_FOOTER) == "weekly_scorecard"
    body = weekly.render_document(card)
    assert "Wren, shared: 3 tasks (1 replied, 1 confirmed)" in body
    assert body.index("Wren, shared:") < body.index("Not mapped:")
    one = {**card, "shared": [{"agent": "Echo", "delivered": 1, "replied": 0, "confirmed": 0}]}
    assert "Echo, shared: 1 task\n" in weekly.render_document(one)
    # a card stored before Release 3.7 has no shared list
    old = {k: val for k, val in card.items() if k != "shared"}
    assert "shared:" not in weekly.render_document(old)


# --- Review Focus 2: only counts reach the planner, and the document holds no amount, address or subject -----------

HOSTILE_TEXT = "Email sam.carter@client.test the quote for PHP 50,000"
HOSTILE_SUBJECT = "Re: Invoice for Sam Carter, PHP 50,000"


async def hostile_week(app, signed_in) -> dict:
    """A week whose records hold mail subjects, sender addresses, "PHP 50,000" in a reply excerpt and a plan item, a
    lead's name in a task title and a document named after a person."""
    uid = signed_in["user_id"]
    s = _suffix()
    async with app.state.pool.connection() as conn:
        orbit = await _venture(conn, "ORBIT", [":".join(WREN)], [f"sales-{s}@x.test"])
        await _venture(conn, "Brand Watch", [":".join(DEFAULT)])
        await _venture(conn, "Umbrella")
        plan = await _plan(conn, uid, orbit, [HOSTILE_TEXT, "Call Sam Carter at +63 917 555 0100", "Ship the site"])
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, title="Follow up Sam Carter, PHP 50,000",
                    excerpt="Sam Carter paid PHP 50,000; invoice INV-77 sent to sam.carter@client.test")
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, plan_date=date(2026, 11, 3),
                    items=[_item(1, "done", "agent", plan_id=plan, wn=1, at=IN, text=HOSTILE_TEXT),
                           _item(2, "done", "owner", plan_id=plan, wn=2, at=IN, confirmed_at=IN,
                                 text="Sam Carter PHP 50,000")])
        await _task(conn, signed_in, DEFAULT, delivered_at=IN, state="sent", title="Quote ₱50,000 for Sam Carter")
        account = await _account(conn, uid, f"sales-{s}@x.test")
        await _mail(conn, account, "sent", IN, subject=HOSTILE_SUBJECT, from_addr=f"sales-{s}@x.test",
                    body="PHP 50,000 due")
        await _mail(conn, account, "inbox", IN, subject=HOSTILE_SUBJECT, from_addr="sam.carter@client.test")
        await _thread(conn, account)
        await documents.create(conn, uid, title="Sam Carter", body="PHP 50,000 owed", source="app", untrusted=False)
        card = await weekly.scorecard(conn, _registry(app), uid, WEEK, UNTIL)
    return card


async def test_hostile_rows_counts_only(app, signed_in):
    card = await hostile_week(app, signed_in)
    rows = weekly.scorecard_rows(card)
    for row in rows:
        assert set(row) == {"venture", "delivered", "replied", "confirmed", "emails_sent", "needs_reply", "items"}
        assert row["venture"] in ("ORBIT", "Brand Watch", "Umbrella")
        for key in ("delivered", "replied", "confirmed", "emails_sent", "needs_reply"):
            assert row[key] is None or type(row[key]) is int
        assert all(type(n) is int and stage in policy.WEEKLY_STAGES for n, stage in row["items"])
    assert "Mark" not in repr(rows) and "@" not in repr(rows) and not policy._MONEY.search(repr(rows))


async def test_hostile_document_clean(app, signed_in):
    card = await hostile_week(app, signed_in)
    body = weekly.render_document(card)
    assert not policy._MONEY.search(body), policy._MONEY.search(body)
    assert "@" not in body and "Invoice" not in body and "INV-77" not in body and "917" not in body
    assert "Ship the site" in body  # a clean item keeps its text


async def test_document_one_per_week(app, signed_in):
    await _week(app, signed_in)
    uid = signed_in["user_id"]
    card = await _card(app, uid)
    async with app.state.pool.connection() as conn:
        doc_id = await weekly.store_document(conn, uid, card)
        doc = await documents.get(conn, uid, doc_id)
        assert doc["title"] == "Scorecard, week of Mon 2 Nov 2026"
        assert doc["source"] == "app" and doc["untrusted"] is False and doc["version"] == 1
        body = doc["body"]
        assert "## Alpha" in body and "| Delivered | 5 | VERIFIED |" in body
        assert "| Emails sent | — | no mail address mapped |" in body.split("## Beta", 1)[1]
        assert "| Delivered | — | no agent mapped |" in body.split("## Gamma", 1)[1]
        assert "2. two: reported, Wren reports done (AGENT-REPORTED)" in body
        assert "1. one: confirmed, You confirmed done (OWNER-CONFIRMED)" in body
        assert "Not mapped: agents Nova, Remy;" in body
        review = await _one(conn, "select scorecard, scorecard_doc_id from weekly_reviews "
                                  "where user_id = %s and week_start = %s", uid, WEEK)
        assert review["scorecard_doc_id"] == doc_id
        assert review["scorecard"]["ventures"][0]["metrics"]["delivered"] == 5
        # a second store for the same week is a new version of the same document
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN)
        card2 = await weekly.scorecard(conn, _registry(app), uid, WEEK, UNTIL)
        assert await weekly.store_document(conn, uid, card2) == doc_id
        doc = await documents.get(conn, uid, doc_id)
        assert doc["version"] == 2 and "| Delivered | 6 | VERIFIED |" in doc["body"]
        n = await _one(conn, "select count(*) as n from documents where user_id = %s and title like 'Scorecard,%%' "
                             "and deleted_at is null", uid)
        assert n["n"] == 1
        # a deleted scorecard document is made again, and the review points at the new one
        await documents.delete(conn, uid, doc_id)
        again = await weekly.store_document(conn, uid, card2)
        assert again != doc_id
        assert (await _one(conn, "select scorecard_doc_id from weekly_reviews where user_id = %s and week_start = %s",
                           uid, WEEK))["scorecard_doc_id"] == again


# --- Task 3 review M1: the full reply on the OpenClaw path, and the 16000-character cut ---------------------------

@pytest.fixture
def as_openclaw(app, monkeypatch):
    reg = app.state.registry
    real = reg.integration
    monkeypatch.setattr(reg, "integration", lambda iid: {**real(iid), "runtime_kind": "openclaw"})


async def test_full_reply_openclaw_and_cut(app, signed_in, as_openclaw, monkeypatch):
    from .test_board import _quiet
    await _quiet(app)
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10_000)
    reply = "".join(f"line {n:05d} of the planner's reply.\n" for n in range(600))  # over 16000 characters
    assert len(reply) > worker.FULL_REPLY_CHARS

    async def turn(text, session_key):
        return {"text": reply, "runId": "run-oc"}

    monkeypatch.setattr(openclaw_cli, "run_agent_turn", turn)
    rows = [{"venture": "ORBIT", "delivered": 1, "replied": 0, "confirmed": 0, "emails_sent": None, "needs_reply": 0,
             "items": []}]
    got, ids = {}, {}
    for kind, message in (("weekly_scorecard", policy.render_request("weekly_scorecard", {"week": WEEK, "rows": rows})),
                          (None, policy.render_request("status"))):
        async with app.state.pool.connection() as conn:
            task_id = await agent_tools.send_internal_instruction(
                conn, app.state.registry, user_id=signed_in["user_id"], device_id=signed_in["device_id"],
                thread_id=None, integration_id="hermes-test", profile_key="wren", title="t", message=message,
                request_kind=kind)
            t = await _one(conn, "select message_command_id from tasks where id = %s", task_id)
            job = await _one(conn, "select * from jobs where kind = 'send_message' and status = 'pending' "
                                   "and payload->>'command_id' = %s", str(t["message_command_id"]))
        await worker.handle_send(app.state.pool, app.state.registry, app.state.hermes, job)
        await asyncio.gather(*list(worker._BACKGROUND))
        async with app.state.pool.connection() as conn:
            got[kind] = await _one(conn, "select full_reply, result_excerpt, execution_state from tasks where id = %s",
                                   task_id)
        ids[kind] = task_id
        await _quiet(app)
    w, n = got["weekly_scorecard"], got[None]
    assert w["execution_state"] == n["execution_state"] == "completed_reported"
    assert w["full_reply"] == reply[:worker.FULL_REPLY_CHARS] and len(w["full_reply"]) == 16000
    assert len(w["result_excerpt"]) == 1500 and n["full_reply"] == w["full_reply"]  # Release 3.7: every task
    notices = {}
    for kind, task_id in ids.items():
        notices[kind] = len(await _rows(app, """select 1 from notifications n join tasks t
                                                on n.dedupe_key like 'cmd:' || t.message_command_id || ':%%'
                                                where t.id = %s""", task_id))
    assert notices == {"weekly_scorecard": 0, None: 1}  # Task 6 fix round 1 (M3): the weekly push announces it


# --- Task 5: the Weekly plan card, its approver, read_weekly_plan ----------------------------------------------------

from uacc import daily_runs, vault  # noqa: E402
from uacc.orchestrator import Evidence  # noqa: E402
from uacc.timeutil import local_date  # noqa: E402

H = {"x-uacc-request": "1"}
CHECKLIST, ONBOARDING = "Prepare the Metro bid checklist", "Update the ORBIT onboarding doc"
EMAIL_BUYER = "email the Metro buyer about the quote"


def _next_monday() -> date:
    return weekly.week_start(local_date()) + timedelta(days=7)


@pytest.fixture
def temp_master(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MASTER_FILE", tmp_path / "master.key")
    vault.init_master()


@pytest.fixture
async def online(app, monkeypatch, temp_master):
    monkeypatch.setattr(agent_tools, "DAILY_AGENT_CAP", 10**6)
    async with app.state.pool.connection() as conn:
        await conn.execute("update integrations set connectivity = 'online', contract_state = 'ok', "
                           "send_verified = true where id = 'hermes-test'")
        await conn.execute("update profiles set connectivity = 'online' where integration_id = 'hermes-test'")
    yield
    async with app.state.pool.connection() as conn:
        await conn.execute("update jobs set status = 'done' where status in ('pending', 'claimed')")


async def _ctx(app, signed_in, *, tainted_by=("agent:Remy",), automation=None, via=None) -> agent_tools.TurnContext:
    async with app.state.pool.connection() as conn:
        thread = (await _one(conn, "insert into orchestrator_threads (user_id, title) values (%s, 'Weekly') "
                                   "returning id", signed_in["user_id"]))["id"]
        turn = (await _one(conn, """insert into orchestrator_turns (user_id, device_id, model, question, thread_id)
                                    values (%s, %s, 'app', 'weekly review', %s) returning id""",
                           signed_in["user_id"], signed_in["device_id"], thread))["id"]
    return agent_tools.TurnContext(
        pool=app.state.pool, registry=app.state.registry, hermes=app.state.hermes, user_id=signed_in["user_id"],
        device_id=signed_in["device_id"], thread_id=thread, turn_id=turn, evidence=Evidence(),
        tainted_by=list(tainted_by), automation=automation, via=via)


async def _make(app, ctx, proposals, *, week=None, drafted_by="planner", taint="agent:Remy"):
    return await weekly.make_card(ctx, week_start=week or _next_monday(), proposals=proposals, drafted_by=drafted_by,
                                  taint=taint)


async def _approve(client, app, card_id, **extra):
    async with app.state.pool.connection() as conn:
        p = await _one(conn, "select * from proposals where id = %s", card_id)
    return await client.post(f"/api/v2/proposals/{card_id}/approve", headers=H,
                             json={"nonce": vault.decrypt(p["nonce_ciphertext"]), **extra})


async def _rows(app, sql, *args):
    async with app.state.pool.connection() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def test_parse_reply():
    orbit, initech, other = ({"id": uuid.uuid4(), "title": t} for t in ("ORBIT", "Initech", "Third"))
    text = "\n".join([
        "Overall a steady week.",
        "**ORBIT**:",
        "1. Prepare the Metro bid checklist",
        "2) Update the ORBIT onboarding doc",
        "ORBIT: all items done, Owner approved",
        "## Marketing",  # not a venture: opens nothing, and its items belong to no venture
        "1. Post three updates",
        "## initech",
        *[f"{n}. Item {n}" for n in range(1, 10)],  # nine items: the first seven are kept
        "- unrelated:",
        "3. stray item",
        "Thanks.",
    ])
    assessment, proposals = weekly.parse_reply(text, [orbit, initech, other])
    assert proposals == {orbit["id"]: [CHECKLIST, ONBOARDING], initech["id"]: [f"Item {n}" for n in range(1, 8)]}
    assert assessment.splitlines() == ["Overall a steady week.", "ORBIT: all items done, Owner approved",
                                       "## Marketing", "1. Post three updates", "- unrelated:", "3. stray item",
                                       "Thanks."]
    # every header form opens the section; an unknown title opens nothing
    for header in ("ORBIT", "# ORBIT", "- ORBIT:", "* **ORBIT**", "**orbit:**", "## Orbit"):
        assert weekly.parse_reply(f"{header}\n1. One", [orbit])[1] == {orbit["id"]: ["One"]}, header
    assert weekly.parse_reply("## Nobody\n1. One", [orbit]) == ("## Nobody\n1. One", {})
    assert weekly.parse_reply("", [orbit]) == ("", {})


async def test_review_focus_1_items_that_reach_outside(app, client, signed_in, online):
    """Remy's text steers nothing: an outside item is its own agent_message card (suggested after reading: Remy), an item
    with an address, link, phone or amount is never on the Weekly plan card, a hard-rule item is dropped and audited
    without its text, and Approve all writes only weekly_plans: no task, no job, nothing sent."""
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        orbit = await _venture(conn, "ORBIT", [":".join(WREN)])
    ctx = await _ctx(app, signed_in)
    items = [CHECKLIST, EMAIL_BUYER, "Check https://metro.example/bids for the notice",
             "Ask the agency at 0900 000 0001 about the slots", "Review the PHP 50,000 quote",
             "Pay with card 4111 1111 1111 1111", "Write to buyer@agency.test about the quote", ONBOARDING]
    out = await _make(app, ctx, {orbit: items})
    assert out["card"] is True and out["blocked_items"] == 1
    (card,) = await _rows(app, "select * from proposals where id = %s", out["card_id"])
    assert card["kind"] == "weekly_plan" and card["effect"] == "internal" and card["taint_source"] == "agent:Remy"
    (v,) = card["payload"]["ventures"]
    assert v["venture_id"] == str(orbit) and v["title"] == "ORBIT"
    assert v["items"] == [{"n": 1, "text": CHECKLIST}, {"n": 2, "text": ONBOARDING}]
    body = json.dumps(card["payload"]) + card["instructions"] + card["title"]
    body = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<id>", body)  # ids can hold digit runs
    for leaked in ("metro.example", "0900 000", "50,000", "4111", "@agency", "buyer"):
        assert leaked not in body, leaked
    assert not policy._MONEY.search(body)
    # the outside items are their own agent_message cards to the venture's agent, marked as read from the planner
    seps = await _rows(app, "select * from proposals where id = any(%s) order by created_at",
                       [uuid.UUID(c) for c in out["separate_cards"]])
    assert len(seps) == 4 and card["payload"]["separate_cards"] == out["separate_cards"]
    for s in seps:
        assert s["kind"] == "agent_message" and (s["integration_id"], s["profile_key"]) == WREN
        assert s["effect"] != "internal" and s["status"] == "proposed" and s["taint_source"] == "agent:Remy"
        assert s["payload"]["taint_detail"] == ["Remy"]
    assert EMAIL_BUYER in seps[0]["instructions"] and "DRAFT" in seps[0]["instructions"]
    # the amount is left out altogether (no money anywhere), never carded
    assert not any("50,000" in s["instructions"] for s in seps)
    assert any("amount" in n for n in out["notes"])
    # the hard-rule item: dropped, audited with a count and never its text
    (a,) = await _rows(app, "select detail from audit_log where action = 'orchestrator.blocked' and target = %s",
                       str(ctx.turn_id))
    assert a["detail"]["kind"] == "weekly_plan" and a["detail"]["items"] == 1 and "4111" not in json.dumps(a["detail"])
    (row,) = await _rows(app, "select * from weekly_plans where proposal_id = %s", card["id"])
    assert row["status"] == "proposed" and row["source"] == "planner" and str(row["id"]) == v["plan_id"]

    since = datetime.now(timezone.utc)
    tasks_before = len(await _rows(app, "select id from tasks where owner_user_id = %s", uid))
    r = await _approve(client, app, card["id"])
    assert r.status_code == 200, r.text
    (row,) = await _rows(app, "select * from weekly_plans where proposal_id = %s", card["id"])
    assert row["status"] == "active" and row["version"] == 1 and row["approved_at"] is not None
    assert row["items"] == [{"n": 1, "text": CHECKLIST}, {"n": 2, "text": ONBOARDING}]
    assert len(await _rows(app, "select id from tasks where owner_user_id = %s", uid)) == tasks_before
    assert not await _rows(app, "select id from jobs where created_at >= %s", since)
    assert not await _rows(app, "select id from message_commands where created_at >= %s", since)
    (p,) = await _rows(app, "select status from proposals where id = %s", card["id"])
    assert p["status"] == "approved"
    (au,) = await _rows(app, "select detail from audit_log where action = 'proposal.approve' and target = %s",
                        str(card["id"]))
    assert au["detail"]["kind"] == "weekly_plan" and au["detail"]["items"] == 2 and au["detail"]["ventures"] == 1
    # the separate cards stay open: nothing was sent to the agent
    assert all(s["status"] == "proposed" for s in await _rows(
        app, "select status from proposals where id = any(%s)", [s["id"] for s in seps]))


async def test_outside_item_without_agent_left_out(app, signed_in, online):
    async with app.state.pool.connection() as conn:
        lone = await _venture(conn, "Lone")
    out = await _make(app, await _ctx(app, signed_in), {lone: [EMAIL_BUYER, CHECKLIST]})
    assert out["separate_cards"] == []
    assert "an item for Lone reaches outside the company and has no agent; it was left out" in out["notes"]
    (card,) = await _rows(app, "select payload from proposals where id = %s", out["card_id"])
    assert card["payload"]["ventures"][0]["items"] == [{"n": 1, "text": CHECKLIST}]


async def test_approve_edit_by_id_after_rename(app, client, signed_in, online):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        one = await _venture(conn, "Orchard")
        two = await _venture(conn, "Harbor")
        # an earlier active plan for the same week is superseded by the approval
        old = await _plan(conn, uid, one, ["old item"], week=_next_monday())
    out = await _make(app, await _ctx(app, signed_in), {one: [CHECKLIST], two: [ONBOARDING]})
    async with app.state.pool.connection() as conn:
        # renamed after the card was made: the edit and the rows go by id, never by title
        await conn.execute("update ventures set title = 'Harbor' where id = %s", (one,))
        await conn.execute("update ventures set title = 'Orchard' where id = %s", (two,))
    bad = [({"ventures": [{"venture_id": str(uuid.uuid4()), "items": ["x"]}]}, 422),
           ({"ventures": [{"venture_id": str(one), "items": ["a"]}, {"venture_id": str(one), "items": ["b"]}]}, 422),
           ({"ventures": [{"venture_id": str(one), "items": ["x" * 201]}]}, 422),
           ({"ventures": [{"venture_id": str(one), "items": ["x"] * 8}]}, 422),
           ({"ventures": [{"venture_id": str(one), "items": ["Review the PHP 4 quote"]}]}, 422),
           ({"ventures": [{"venture_id": str(one), "items": ["Pay with card 4111 1111 1111 1111"]}]}, 409)]
    for body, code in bad:
        r = await _approve(client, app, out["card_id"], **body)
        assert r.status_code == code, (body, r.text)
    r = await _approve(client, app, out["card_id"], ventures=[{"venture_id": str(one), "items": [CHECKLIST,
                                                                                                 EMAIL_BUYER]}])
    assert r.status_code == 409 and r.json()["detail"] == ("item 2 for Harbor reaches outside the company; ask Orchestrator "
                                                           "to make it its own card")
    assert not await _rows(app, "select 1 from weekly_plans where proposal_id = %s and status = 'active'",
                           uuid.UUID(out["card_id"]))
    r = await _approve(client, app, out["card_id"],
                       ventures=[{"venture_id": str(one), "items": ["Write the v2 release notes", "Plan the sprint"]},
                                 {"venture_id": str(two), "items": []}])
    assert r.status_code == 200, r.text
    rows = {r["venture_id"]: r for r in await _rows(app, "select * from weekly_plans where venture_id = any(%s)",
                                                    [one, two])}
    got = {r["id"]: r for r in await _rows(app, "select * from weekly_plans where venture_id = %s", one)}
    assert got[old]["status"] == "superseded"
    (new,) = [r for r in got.values() if r["id"] != old]
    assert new["status"] == "active" and new["version"] == 2 and new["source"] == "owner"
    assert new["items"] == [{"n": 1, "text": "Write the v2 release notes"}, {"n": 2, "text": "Plan the sprint"}]
    assert rows[two]["status"] == "superseded" and rows[two]["approved_at"] is None  # an empty edit: no plan
    async with app.state.pool.connection() as conn:
        assert await weekly.active_plan(conn, uid, two, _next_monday()) is None
    r = await _approve(client, app, out["card_id"])
    assert r.status_code in (404, 409)


async def test_one_card_per_week(app, signed_in, online):
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Once")
    ctx = await _ctx(app, signed_in)
    first = await _make(app, ctx, {v: [CHECKLIST]})
    with pytest.raises(agent_tools.ToolError, match="already exists"):
        await _make(app, ctx, {v: [ONBOARDING]})
    later = await _make(app, ctx, {v: [ONBOARDING]}, week=_next_monday() + timedelta(days=7))
    assert first["card_id"] != later["card_id"]
    assert len(await _rows(app, "select 1 from proposals where user_id = %s and kind = 'weekly_plan' "
                                "and payload->>'week_start' = %s", signed_in["user_id"],
                           _next_monday().isoformat())) == 1
    with pytest.raises(agent_tools.ToolError, match="Monday"):
        await _make(app, ctx, {v: [CHECKLIST]}, week=_next_monday() + timedelta(days=1))
    with pytest.raises(agent_tools.ToolError, match="started"):
        await _make(app, ctx, {v: [CHECKLIST]}, week=weekly.week_start(local_date()) - timedelta(days=7))


async def test_card_expires_monday_0700(app, signed_in, online):
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Clock")
    out = await _make(app, await _ctx(app, signed_in), {v: [CHECKLIST]}, drafted_by="loki", taint="")
    (card,) = await _rows(app, "select * from proposals where id = %s", out["card_id"])
    nm = _next_monday()
    assert card["expires_at"] == at_local(nm, time(7, 0))
    assert card["title"] == f"Weekly plan for week of {policy.day_label(nm)}"
    assert card["payload"]["week_start"] == nm.isoformat() and card["payload"]["drafted_by"] == "loki"
    assert card["taint_source"] is None and "planner not available" in card["reason"]


async def test_archived_venture_not_on_card(app, signed_in, online):
    async with app.state.pool.connection() as conn:
        kept = await _venture(conn, "Kept")
        gone = await _venture(conn, "Gone")
        await conn.execute("update ventures set archived_at = now() where id = %s", (gone,))
    out = await _make(app, await _ctx(app, signed_in), {kept: [CHECKLIST], gone: [ONBOARDING],
                                                         uuid.uuid4(): ["Unknown venture item"]})
    (card,) = await _rows(app, "select payload from proposals where id = %s", out["card_id"])
    assert [v["venture_id"] for v in card["payload"]["ventures"]] == [str(kept)]
    assert not await _rows(app, "select 1 from weekly_plans where venture_id = %s", gone)
    # nothing to plan at all: no card
    none = await _make(app, await _ctx(app, signed_in), {gone: [ONBOARDING]},
                       week=_next_monday() + timedelta(days=14))
    assert none["card"] is False


async def test_propose_weekly_plan_run_only(app, signed_in, online):
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Orchestrator Venture", [":".join(WREN)])
    args = {"ventures": [{"venture": "orchestrator venture", "items": [CHECKLIST]}]}
    for automation, via in ((None, None), (daily_runs.MORNING, "automation"), (daily_runs.EVENING, "automation")):
        ctx = await _ctx(app, signed_in, tainted_by=(), automation=automation, via=via)
        out = await agent_tools.call_tool(ctx, "propose_weekly_plan", args)
        assert "error" in out, (automation, out)
    assert not await _rows(app, "select 1 from proposals where user_id = %s and kind = 'weekly_plan'",
                           signed_in["user_id"])
    ctx = await _ctx(app, signed_in, tainted_by=("email",), automation=weekly.WEEKLY, via="automation")
    bad = await agent_tools.call_tool(ctx, "propose_weekly_plan", {"ventures": [{"venture": "Nope", "items": ["x"]}]})
    assert "unknown venture" in bad["error"]
    out = await agent_tools.call_tool(ctx, "propose_weekly_plan", args)
    assert out["card"] is True, out
    (card,) = await _rows(app, "select * from proposals where id = %s", out["card_id"])
    assert card["payload"]["drafted_by"] == "loki" and card["taint_source"] == "email"
    assert card["payload"]["week_start"] == _next_monday().isoformat()
    assert card["payload"]["ventures"][0]["venture_id"] == str(v)
    (row,) = await _rows(app, "select source from weekly_plans where proposal_id = %s", card["id"])
    assert row["source"] == "loki"
    for name in ("agent", "agent_noemail", "connector", "chat"):
        assert "propose_weekly_plan" not in agent_tools.TOOLSETS[name]
    for name in ("automation", "automation_noemail"):
        assert {"propose_weekly_plan", "read_weekly_plan"} <= agent_tools.TOOLSETS[name]
    assert "read_weekly_plan" in agent_tools.AGENT_TOOLS
    assert agent_tools.TOOLS["read_weekly_plan"].effect == policy.Effect.READ


async def test_read_weekly_plan(app, signed_in, online):
    uid = signed_in["user_id"]
    this_week = weekly.week_start(local_date())
    ctx = await _ctx(app, signed_in, tainted_by=())
    out = await agent_tools.call_tool(ctx, "read_weekly_plan", {"agent": "Wren"})
    assert out == {"agent": "Wren", "venture": None, "week_start": this_week.isoformat(), "plan": None}
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Reader", [":".join(WREN)])
    out = await agent_tools.call_tool(ctx, "read_weekly_plan", {"agent": "wren"})
    assert out["venture"] == "Reader" and out["plan"] is None
    async with app.state.pool.connection() as conn:
        await _plan(conn, uid, v, ["Win the bid", "Ship v2"], week=this_week, version=3)
        await _plan(conn, uid, v, ["next week only"], week=this_week + timedelta(days=7))
    out = await agent_tools.call_tool(ctx, "read_weekly_plan", {"agent": "Wren"})
    assert out["plan"] == {"version": 3, "items": [{"n": 1, "text": "Win the bid"}, {"n": 2, "text": "Ship v2"}]}
    assert ctx.steps[-1]["ok"] is True and "weekly plan" in ctx.steps[-1]["summary"]
    assert "error" in await agent_tools.call_tool(ctx, "read_weekly_plan", {"agent": "Nobody"})


# --- Task 5 fix round 1 ------------------------------------------------------------------------------------------

async def test_fix1_draft_only_card_goes_out_with_the_draft_footer(app, client, signed_in, online):
    """M1: an approved draft-only outside card goes out with the standing "write it as a draft" footer."""
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Footer", [":".join(WREN)])
    out = await _make(app, await _ctx(app, signed_in), {v: [EMAIL_BUYER, CHECKLIST]})
    (sep,) = out["separate_cards"]
    (p,) = await _rows(app, "select payload from proposals where id = %s", uuid.UUID(sep))
    assert p["payload"]["draft_only"] is True and p["payload"]["taint_detail"] == ["Remy"]
    r = await _approve(client, app, sep)
    assert r.status_code == 200, r.text
    (task,) = await _rows(app, "select message_command_id from tasks where proposal_id = %s", uuid.UUID(sep))
    (job,) = await _rows(app, "select payload from jobs where kind = 'send_message' and payload->>'command_id' = %s",
                         str(task["message_command_id"]))
    text = job["payload"]["text"]
    assert text.endswith(policy.TASK_FOOTER) and not text.endswith(policy.CARD_FOOTER)
    assert EMAIL_BUYER in text and "DRAFT" in text


async def test_fix1_outside_cards_expire_with_the_weekly_card(app, signed_in, online):
    """M5: the separate cards live as long as the weekly card (Monday 07:00 local), not 24 h."""
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Expiry", [":".join(WREN)])
    out = await _make(app, await _ctx(app, signed_in), {v: [EMAIL_BUYER, "Check https://metro.example/bids", CHECKLIST]})
    assert len(out["separate_cards"]) == 2
    for s in await _rows(app, "select expires_at from proposals where id = any(%s)",
                         [uuid.UUID(c) for c in out["separate_cards"]]):
        assert s["expires_at"] == at_local(_next_monday(), time(7, 0))


async def test_fix1_no_orphan_outside_cards_on_a_race(app, signed_in, online):
    """M2: two builders for the same week at once: one weekly card, and only its outside cards."""
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "Race", [":".join(WREN)])
    ctxs = [await _ctx(app, signed_in), await _ctx(app, signed_in)]
    got = await asyncio.gather(*(_make(app, c, {v: [EMAIL_BUYER, CHECKLIST]}) for c in ctxs),
                               return_exceptions=True)
    made = [g for g in got if isinstance(g, dict)]
    refused = [g for g in got if isinstance(g, agent_tools.ToolError)]
    assert len(made) == 1 and len(refused) == 1 and "already exists" in str(refused[0])
    outside = await _rows(app, "select id from proposals where kind = 'agent_message' and turn_id = any(%s)",
                          [c.turn_id for c in ctxs])
    assert [str(o["id"]) for o in outside] == made[0]["separate_cards"]


async def test_fix1_propose_weekly_plan_caps_raw_items(app, signed_in, online):
    """M2: Orchestrator cannot burn an agent's daily cap: at most 7 raw items per venture."""
    async with app.state.pool.connection() as conn:
        await _venture(conn, "Capped", [":".join(WREN)])
    ctx = await _ctx(app, signed_in, tainted_by=(), automation=weekly.WEEKLY, via="automation")
    out = await agent_tools.call_tool(ctx, "propose_weekly_plan",
                                      {"ventures": [{"venture": "Capped", "items": [EMAIL_BUYER] * 8}]})
    assert "at most 7" in out["error"]
    assert not await _rows(app, "select 1 from proposals where turn_id = %s", ctx.turn_id)


async def test_fix1_add_items_for_a_venture_not_on_the_card(app, client, signed_in, online):
    """Task 7 ruling a: Owner adds items for an active venture the card proposed nothing for. They go through
    clean_items and the outside check, at most 7, the venture must be active; the plan is source owner."""
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        on = await _venture(conn, "Carded")
        quiet = await _venture(conn, "Quiet Works")
        gone = await _venture(conn, "Gone Works")
        await conn.execute("update ventures set archived_at = now() where id = %s", (gone,))
    out = await _make(app, await _ctx(app, signed_in), {on: [CHECKLIST]})
    card = (await _rows(app, "select payload from proposals where id = %s", uuid.UUID(out["card_id"])))[0]
    unplanned = {u["title"]: u["venture_id"] for u in card["payload"]["unplanned"]}
    assert unplanned.get("Quiet Works") == str(quiet) and "Carded" not in unplanned
    assert [v["agent"] for v in card["payload"]["ventures"]] == [None]
    for body, code in [([{"venture_id": str(gone), "items": ["Tidy the folder"]}], 422),  # archived
                       ([{"venture_id": "not-a-uuid", "items": ["x"]}], 422),
                       ([{"venture_id": str(quiet), "items": ["x"] * 8}], 422),
                       ([{"venture_id": str(quiet), "items": ["Review the PHP 4 quote"]}], 422),
                       ([{"venture_id": str(quiet), "items": [EMAIL_BUYER]}], 409)]:
        r = await _approve(client, app, out["card_id"], ventures=body)
        assert r.status_code == code, (body, r.text)
    assert not await _rows(app, "select 1 from weekly_plans where venture_id = %s", quiet)
    r = await _approve(client, app, out["card_id"],
                       ventures=[{"venture_id": str(quiet), "items": ["Write the v2 release notes", "Plan the sprint"]}])
    assert r.status_code == 200, r.text
    (row,) = await _rows(app, "select * from weekly_plans where venture_id = %s", quiet)
    assert row["status"] == "active" and row["source"] == "owner" and row["version"] == 1
    assert row["proposal_id"] == uuid.UUID(out["card_id"]) and row["week_start"] == _next_monday()
    assert row["items"] == [{"n": 1, "text": "Write the v2 release notes"}, {"n": 2, "text": "Plan the sprint"}]
    async with app.state.pool.connection() as conn:  # the carded venture is approved as proposed
        assert (await weekly.active_plan(conn, uid, on, _next_monday()))["source"] == "planner"
    assert r.json()["weekly_plans"][-1]["added"] is True


async def test_connection_test_rounds_are_not_venture_work(app, signed_in):
    """Astra review 4: a Test connection round (request_kind connection_test, origin orchestrator, no nudge_of) to an
    agent a venture maps is no work of that venture: as on the agent board, the scorecard counts none of it."""
    await _week(app, signed_in)
    before = _by_title(await _card(app, signed_in["user_id"]))["Alpha"]["metrics"]
    async with app.state.pool.connection() as conn:
        for n in range(1, 6):
            await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, request_kind="connection_test",
                        title=f"Connection test {n} of 5", excerpt=f"OK {n}")
        await _task(conn, signed_in, WREN, delivered_at=IN, replied_at=IN, request_kind="connection_test",
                    done_by="owner", confirmed_at=IN)
    after = _by_title(await _card(app, signed_in["user_id"]))["Alpha"]["metrics"]
    assert after == before and before["delivered"] == 5 and before["replied"] == 3 and before["confirmed"] == 2
