"""Release 3.4 Task 3 (spec 18.1, 18.0): the Leads list. A lead's name follows the `{lead}` slot rule, so any saved
name is also a valid draft-request lead; no amount anywhere (no money column, an amount in any text is a 422); a
draft request for a saved lead links the task to it and an unknown plain name still works as before; "last contact"
is VERIFIED from mail dates or AGENT-REPORTED from agent replies; members see only their ventures' leads (never an
untagged or a pending one) and an outside-hosted account none; a pending lead is the only one ever deleted; the
catch-me-up says how many leads have had no contact in 5+ days."""
import hashlib
import secrets as pysecrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from uacc import agent_tools, catchup, leads, policy, scope, worker

from .test_board import ctx, online, temp_master  # noqa: F401
from .test_scope import _as, _denied, _person
from .test_weekly import _one, _venture, isolated_ventures  # noqa: F401

H = {"x-uacc-request": "1"}
S = "/api/v2"


@pytest.fixture(autouse=True)
async def clean_leads(app):
    """Leads are instance-wide: each test starts and ends with none."""
    async def wipe():
        async with app.state.pool.connection() as conn, conn.transaction():
            await conn.execute("update tasks set lead_id = null where lead_id is not null")
            await conn.execute("delete from leads")
    await wipe()
    yield
    await wipe()


@pytest.fixture
async def lead_ventures(app, isolated_ventures):  # noqa: F811
    """Test ventures; the leads and assignments that point at them go first, before the ventures are removed."""
    yield
    async with app.state.pool.connection() as conn, conn.transaction():
        await conn.execute("update tasks set lead_id = null where lead_id is not null")
        await conn.execute("delete from leads")
        await conn.execute("delete from user_ventures")


async def _save(app, actor, fields, *, pending=False, **at):
    async with app.state.pool.connection() as conn:
        lead = await leads.save(conn, actor, fields, pending=pending)
        if at:
            sets = ", ".join(f"{k} = %s" for k in at)
            await conn.execute(f"update leads set {sets} where id = %s", (*at.values(), lead["id"]))
    return lead


async def _no_cap(*_a):
    return None


# --- Review Focus 5: names, companies, next steps, duplicates -----------------------------------------------------

@pytest.mark.parametrize("name", ["Email Mark", "mark@x.example", "PHP 5,000", "PHP 5000", "Call me 0900 000 0001",
                                  "0900 000 0001", "One Two Three Four Five", "M", "Sam\nCarter"])
async def test_bad_lead_names_refused(app, client, signed_in, name):
    r = await client.post(f"{S}/leads", headers=H, json={"name": name})
    assert r.status_code == 422, r.text
    async with app.state.pool.connection() as conn:
        assert (await _one(conn, "select count(*) as n from leads"))["n"] == 0


@pytest.mark.parametrize("company", ["Acme 5,000 pesos", "₱20,000 Corp", "acme.com", "sales@acme.test",
                                     "0900 000 0001", "x" * 81, "Acme\nCorp"])
async def test_bad_companies_refused(client, signed_in, company):
    r = await client.post(f"{S}/leads", headers=H, json={"name": "Sam Carter", "company": company})
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("step", ["x" * 201, "Send the quote for PHP 5,000", "Ask for $300 upfront",
                                  "Card 4111 1111 1111 1111 on file", "Pay to account 1234 5678 9012"])
async def test_bad_next_steps_refused(client, signed_in, step):
    r = await client.post(f"{S}/leads", headers=H, json={"name": "Sam Carter", "next_step": step})
    assert r.status_code == 422, r.text


def test_policy_company_and_next_step_rules():
    assert policy.company_problem("") is None
    assert policy.company_problem("Metro Region 4") is None
    assert policy.company_problem("x" * 80) is None
    assert "amount" in policy.company_problem("PHP 5,000 deal")
    assert policy.company_problem("acme.com") and policy.company_problem("a@b.test")
    assert policy.next_step_problem("") is None
    assert policy.next_step_problem("Call him Monday about the demo") is None
    assert "amount" in policy.next_step_problem("Quote 20,000 pesos")
    assert policy.next_step_problem("4111 1111 1111 1111")
    assert policy.next_step_problem("IBAN GB82 WEST 1234 5698 7654 32")


async def test_save_lead_and_duplicate(app, client, signed_in):
    r = await client.post(f"{S}/leads", headers=H, json={"name": " Sam  Carter ", "company": "Metro Region 4",
                                                          "email": "Sam.Carter@Metro.test", "next_step": "Send deck"})
    assert r.status_code == 200, r.text
    lead = r.json()["lead"]
    assert lead["name"] == "Sam Carter" and lead["company"] == "Metro Region 4" and lead["source"] == "owner"
    assert lead["email"] == "sam.carter@metro.test" and lead["status"] == "active" and lead["pending"] is False
    assert lead["last_contact"] is None and lead["days_since_contact"] == 0 and lead["venture"] is None
    assert policy.lead_problem(lead["name"]) is None  # any saved name is a valid {lead}
    dup = await client.post(f"{S}/leads", headers=H, json={"name": "sam carter", "company": "metro region 4"})
    assert dup.status_code == 409 and dup.json()["detail"] == "already a lead: Sam Carter, Metro Region 4"
    other = await client.post(f"{S}/leads", headers=H, json={"name": "Sam Carter", "company": "Stark"})
    assert other.status_code == 200
    bad_email = await client.post(f"{S}/leads", headers=H, json={"name": "Ana Cruz", "email": "not an email"})
    assert bad_email.status_code == 422
    async with app.state.pool.connection() as conn:
        row = await _one(conn, "select confirmed_by, created_by from leads where id = %s", lead["id"])
        audit = await (await conn.execute("select target, detail from audit_log where action = 'lead.save' "
                                          "and actor_user_id = %s order by id", (signed_in["user_id"],))).fetchall()
    assert row["confirmed_by"] == row["created_by"] == signed_in["user_id"]  # the owner's own words: OWNER-CONFIRMED
    assert [a["target"] for a in audit] == [lead["id"], other.json()["lead"]["id"]]
    assert "Mark" not in str(audit) and "Metro" not in str(audit)


async def test_update_lead(app, client, signed_in, lead_ventures):
    async with app.state.pool.connection() as conn:
        v = await _venture(conn, "ORBIT T")
    lead = (await client.post(f"{S}/leads", headers=H, json={"name": "Sam Carter"})).json()["lead"]
    r = await client.patch(f"{S}/leads/{lead['id']}", headers=H,
                           json={"next_step": "Book a call", "status": "parked", "venture_id": str(v)})
    assert r.status_code == 200, r.text
    out = r.json()["lead"]
    assert out["next_step"] == "Book a call" and out["status"] == "parked"
    assert out["venture"] == {"id": str(v), "title": "ORBIT T"}
    assert (await client.patch(f"{S}/leads/{lead['id']}", headers=H, json={"venture_id": None})).json()[
        "lead"]["venture"] is None
    assert (await client.patch(f"{S}/leads/{lead['id']}", headers=H,
                               json={"next_step": "Offer PHP 9,000"})).status_code == 422
    assert (await client.patch(f"{S}/leads/{lead['id']}", headers=H, json={"status": "deal"})).status_code == 422
    assert (await client.patch(f"{S}/leads/{lead['id']}", headers=H, json={"name": "Email Mark"})).status_code == 422
    assert (await client.patch(f"{S}/leads/{lead['id']}", headers=H,
                               json={"venture_id": str(uuid.uuid4())})).status_code == 422
    assert (await client.patch(f"{S}/leads/{uuid.uuid4()}", headers=H, json={"status": "won"})).status_code == 404
    await client.post(f"{S}/leads", headers=H, json={"name": "Ana Cruz"})
    assert (await client.patch(f"{S}/leads/{lead['id']}", headers=H, json={"name": "ana cruz"})).status_code == 409
    async with app.state.pool.connection() as conn:
        audit = await (await conn.execute("select detail from audit_log where action = 'lead.update' "
                                          "and target = %s order by id", (lead["id"],))).fetchall()
    assert [a["detail"] for a in audit] == [{"fields": ["next_step", "status", "venture_id"]},
                                            {"fields": ["venture_id"]}]


# --- the draft requests take their names from the list ------------------------------------------------------------

async def test_draft_request_links_the_lead(app, ctx, online, signed_in, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_tools, "_check_cap", _no_cap)  # earlier tests may have spent today's cap
    mark = await _save(app, signed_in["user_id"], {"name": "Sam Carter", "company": "Metro Region 4", "source": "owner"})
    await _save(app, signed_in["user_id"], {"name": "Pia Santos", "source": "mail"}, pending=True)
    out = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_followup", "lead": "sam carter"})
    assert out["sent"], out
    unknown = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_lead_email",
                                                         "lead": "Ana Cruz"})
    assert unknown["sent"], unknown  # a plain name that is not on the list still works as today
    pending = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_followup",
                                                         "lead": "Pia Santos"})
    status = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "status"})
    async with app.state.pool.connection() as conn:
        rows = {r["id"]: r["lead_id"] for r in await (await conn.execute(
            "select id, lead_id from tasks where id = any(%s)",
            ([uuid.UUID(o["instruction_id"]) for o in (out, unknown, pending, status)],))).fetchall()}
    assert rows[uuid.UUID(out["instruction_id"])] == uuid.UUID(mark["id"])
    assert rows[uuid.UUID(unknown["instruction_id"])] is None
    assert rows[uuid.UUID(pending["instruction_id"])] is None  # a pending lead is not on the list yet
    assert rows[uuid.UUID(status["instruction_id"])] is None
    with pytest.raises(agent_tools.ToolError):  # a bad name is still refused before any lookup
        await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_followup", "lead": "Email Mark"})


async def test_draft_request_in_an_apollo_turn_needs_a_saved_lead(app, ctx, online, signed_in, monkeypatch):  # noqa: F811
    """Final review M-1: while Apollo results are shown, a draft request names only a lead on the Leads list (an
    unsaved name may be Apollo-only and would outlive the purge in the task); a saved lead still works, and outside an
    Apollo turn a plain name works as before."""
    monkeypatch.setattr(agent_tools, "_check_cap", _no_cap)
    mark = await _save(app, signed_in["user_id"], {"name": "Sam Carter", "source": "owner"})
    await _save(app, signed_in["user_id"], {"name": "Pia Santos", "source": "apollo"}, pending=True)
    ctx.tainted_by = ["apollo"]
    for lead in ("Odalys Venturini", "Pia Santos"):  # unknown, and pending (not on the list yet)
        with pytest.raises(agent_tools.ToolError) as err:
            await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_lead_email", "lead": lead})
        assert str(err.value) == agent_tools.APOLLO_UNSAVED_LEAD
    saved = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_followup", "lead": "sam carter"})
    assert saved["sent"], saved
    assert (await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "status"}))["sent"]
    async with app.state.pool.connection() as conn:
        assert await (await conn.execute("select 1 from tasks where title ilike '%%Odalys%%' "
                                          "or goal ilike '%%Odalys%%'")).fetchone() is None
        row = await (await conn.execute("select lead_id from tasks where id = %s",
                                        (uuid.UUID(saved["instruction_id"]),))).fetchone()
    assert row["lead_id"] == uuid.UUID(mark["id"])
    ctx.tainted_by = []
    plain = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_lead_email",
                                                       "lead": "Odalys Venturini"})
    assert plain["sent"], plain


async def test_match_name_and_terms(app, signed_in):
    uid = signed_in["user_id"]
    await _save(app, uid, {"name": "Sam Carter", "company": "Metro Region 4"})
    await _save(app, uid, {"name": "Ana Cruz"}, status="lost")
    await _save(app, uid, {"name": "Pia Santos", "company": "Stark"}, pending=True)
    async with app.state.pool.connection() as conn:
        assert (await leads.match_name(conn, "SAM  carter"))["name"] == "Sam Carter"
        assert await leads.match_name(conn, "Ana Cruz") is None  # not active
        assert await leads.match_name(conn, "Pia Santos") is None  # pending
        assert sorted(await leads.lead_terms(conn)) == ["Ana Cruz", "Metro Region 4", "Pia Santos",
                                                        "Sam Carter", "Stark"]
        await leads.save(conn, uid, {"name": "Sam Carter", "company": "Stark"}, pending=False)
        assert await leads.match_name(conn, "Sam Carter") is None  # two active Sam Carter: no guess


# --- last contact --------------------------------------------------------------------------------------------------

async def _mail_at(conn, user_id, sent_at, *, from_addr, to_addrs):
    account = (await _one(conn, """insert into mail_accounts (user_id, address, provider, imap_host, imap_port,
                                       smtp_host, smtp_port, username, password_ciphertext)
                                   values (%s, %s, 'other', 'imap.test', 993, 'smtp.test', 465, %s, %s) returning id""",
                          user_id, f"me-{uuid.uuid4().hex[:8]}@own.test", "u", b"x"))["id"]
    await conn.execute("""insert into mail_messages (account_id, uid, folder, thread_key, from_addr, to_addrs, sent_at)
                          values (%s, 1, 'inbox', 'k', %s, %s, %s)""", (account, from_addr, to_addrs, sent_at))
    return account


async def test_last_contact_from_one_pass_over_mail(app, signed_in):
    """Final review M-9: the hourly refresh reads mail_messages once for all leads; it still matches a sender in any
    case and a recipient, takes the latest of either, and the one-lead form touches that lead only."""
    uid = signed_in["user_id"]
    now = datetime.now(UTC)
    ana = await _save(app, uid, {"name": "Ana Cruz", "email": "ana@stark.test"})
    ben = await _save(app, uid, {"name": "Ben Lim", "email": "ben@stark.test"})
    accounts = []
    async with app.state.pool.connection() as conn:
        accounts.append(await _mail_at(conn, uid, now - timedelta(days=5), from_addr="Ana@Stark.test", to_addrs=[]))
        accounts.append(await _mail_at(conn, uid, now - timedelta(days=1), from_addr="me@own.test",
                                       to_addrs=["x@y.test", "ana@stark.test"]))
        accounts.append(await _mail_at(conn, uid, now - timedelta(days=3), from_addr="BEN@stark.test", to_addrs=[]))
        assert await leads.refresh_contact(conn, uuid.UUID(ana["id"])) == 1  # Ana only
        got = {r["id"]: r["last_mail_at"] for r in await (await conn.execute(
            "select id::text, last_mail_at from leads where id = any(%s::uuid[])", ([ana["id"], ben["id"]],))).fetchall()}
        assert got[ana["id"]] == now - timedelta(days=1) and got[ben["id"]] is None
        assert await leads.refresh_contact(conn) == 1  # Ben now
        ben_at = (await _one(conn, "select last_mail_at from leads where id = %s", ben["id"]))["last_mail_at"]
        assert ben_at == now - timedelta(days=3)
        await conn.execute("delete from mail_accounts where id = any(%s)", (accounts,))


async def test_last_contact_labels(app, signed_in, ctx, online, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_tools, "_check_cap", _no_cap)
    uid = signed_in["user_id"]
    now = datetime.now(UTC)
    quiet = await _save(app, uid, {"name": "Quiet Lead"}, created_at=now - timedelta(days=3))
    mark = await _save(app, uid, {"name": "Sam Carter", "email": "mark@metro.test"},
                       created_at=now - timedelta(days=20))
    accounts = []
    async with app.state.pool.connection() as conn:
        accounts.append(await _mail_at(conn, uid, now - timedelta(days=2), from_addr="mark@metro.test", to_addrs=[]))
        accounts.append(await _mail_at(conn, uid, now - timedelta(days=4), from_addr="me@own.test",
                                       to_addrs=["mark@metro.test"]))
        assert await leads.refresh_contact(conn) == 1
        assert await leads.refresh_contact(conn) == 0  # nothing new
        rows = {r["id"]: r for r in await leads.listing(conn, scope.owner_viewer(uid))}
    assert rows[quiet["id"]]["last_contact"] is None and rows[quiet["id"]]["days_since_contact"] == 3
    lc = rows[mark["id"]]["last_contact"]
    assert lc["by"] == "mail" and lc["label"] == "VERIFIED" and rows[mark["id"]]["days_since_contact"] == 2

    # an agent's reply to a draft request for Mark is newer: AGENT-REPORTED
    out = await agent_tools.request_from_agent(ctx, {"agent": "Wren", "kind": "draft_followup", "lead": "Sam Carter"})
    async with app.state.pool.connection() as conn:
        cmd = await _one(conn, """select t.id as task_id, t.origin as task_origin, t.request_kind as task_request_kind,
                                         t.integration_id, t.profile_key
                                  from tasks t where t.id = %s""", uuid.UUID(out["instruction_id"]))
        await worker._track(conn, cmd, "replied")
        rows = {r["id"]: r for r in await leads.listing(conn, scope.owner_viewer(uid))}
        for a in accounts:
            await conn.execute("delete from mail_accounts where id = %s", (a,))
    lc = rows[mark["id"]]["last_contact"]
    assert lc["by"] == "agent" and lc["label"] == "AGENT-REPORTED" and rows[mark["id"]]["days_since_contact"] == 0


async def test_save_refreshes_contact_from_mail(app, signed_in):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        account = await _mail_at(conn, uid, datetime.now(UTC) - timedelta(days=1), from_addr="ana@x.test",
                                 to_addrs=[])
        lead = await leads.save(conn, uid, {"name": "Ana Cruz", "email": "ANA@x.test"}, pending=False)
        await conn.execute("delete from mail_accounts where id = %s", (account,))
    assert lead["last_contact"]["label"] == "VERIFIED"


# --- Review Focus 2 for leads --------------------------------------------------------------------------------------

async def test_member_lead_scope(app, client, signed_in, lead_ventures):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        orbit, kestrel = await _venture(conn, "ORBIT T"), await _venture(conn, "KESTREL T")
    ours = await _save(app, uid, {"name": "Sam Carter", "email": "mark@metro.test", "venture_id": orbit})
    theirs = await _save(app, uid, {"name": "Kestrel Lead", "venture_id": kestrel})
    untagged = await _save(app, uid, {"name": "Nobody Tagged"})
    pending = await _save(app, uid, {"name": "Pia Santos", "venture_id": orbit, "source": "mail"}, pending=True)

    owner_list = (await client.get(f"{S}/leads")).json()["leads"]
    assert {r["id"] for r in owner_list} == {ours["id"], theirs["id"], untagged["id"], pending["id"]}
    # Task 9 fix 1: owners see who saved (confirmed, else created) each lead; members never do
    by = {r["id"]: r["saved_by"] for r in owner_list}
    assert by[ours["id"]] == "Owner" and by[pending["id"]] == "Owner"
    assert (await client.get(f"{S}/leads/{ours['id']}")).json()["lead"]["saved_by"] == "Owner"

    member = await _person(app, "member", "Ora Staff", [orbit])
    _as(client, member)
    got = (await client.get(f"{S}/leads")).json()["leads"]
    assert [r["id"] for r in got] == [ours["id"]]
    assert "email" not in got[0] and "mark@metro.test" not in str(got)
    assert "saved_by" not in got[0]
    assert (await client.get(f"{S}/leads?venture={kestrel}")).json()["leads"] == []
    one = await client.get(f"{S}/leads/{ours['id']}")
    assert one.status_code == 200 and "email" not in one.json()["lead"] and "saved_by" not in one.json()["lead"]
    for lead in (theirs, untagged, pending):
        r = await client.get(f"{S}/leads/{lead['id']}")
        assert r.status_code == 403 and r.json()["detail"] == scope.DENIED
    assert await _denied(app, member["user_id"]) == [{"target": x["id"], "detail": {"what": "lead"}}
                                                     for x in (theirs, untagged, pending)]
    assert (await client.get(f"{S}/leads/{uuid.uuid4()}")).status_code == 404
    for method, path in [("POST", f"{S}/leads"), ("PATCH", f"{S}/leads/{ours['id']}"),
                         ("POST", f"{S}/leads/{pending['id']}/confirm"), ("DELETE", f"{S}/leads/{pending['id']}")]:
        r = await client.request(method, path, headers=H, json={"name": "X Y"})
        assert r.status_code == 403 and r.json()["detail"] == "not allowed for your role", path

    echo = await _person(app, "member", "Echo", [orbit], outside=True)
    _as(client, echo)
    assert (await client.get(f"{S}/leads")).status_code == 403
    assert (await client.get(f"{S}/leads/{ours['id']}")).status_code == 403
    assert await _denied(app, echo["user_id"]) == [{"target": "leads", "detail": {"what": "lead"}},
                                                  {"target": ours["id"], "detail": {"what": "lead"}}]


async def test_owner_mine_filter_and_stale(app, client, signed_in, lead_ventures):
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        orbit, kestrel = await _venture(conn, "ORBIT T"), await _venture(conn, "KESTREL T")
        await conn.execute("insert into user_ventures (user_id, venture_id) values (%s, %s)", (uid, orbit))
    now = datetime.now(UTC)
    a = await _save(app, uid, {"name": "Old Lead", "venture_id": orbit}, created_at=now - timedelta(days=9))
    b = await _save(app, uid, {"name": "New Lead", "venture_id": kestrel})
    await _save(app, uid, {"name": "Won Lead", "venture_id": orbit}, status="won", created_at=now - timedelta(days=30))
    try:
        mine = (await client.get(f"{S}/leads?mine=1")).json()["leads"]
        assert {r["name"] for r in mine} == {"Old Lead", "Won Lead"}
        assert [r["id"] for r in (await client.get(f"{S}/leads?stale_days=5")).json()["leads"]] == [a["id"]]
        assert [r["id"] for r in (await client.get(f"{S}/leads?venture={kestrel}")).json()["leads"]] == [b["id"]]
        assert {r["name"] for r in (await client.get(f"{S}/leads?status=won")).json()["leads"]} == {"Won Lead"}
        assert (await client.get(f"{S}/leads?status=deal")).status_code == 422
    finally:
        async with app.state.pool.connection() as conn:
            await conn.execute("delete from user_ventures where user_id = %s", (uid,))


# --- pending leads: discard, confirm, purge -----------------------------------------------------------------------

async def test_discard_only_pending(app, client, signed_in):
    uid = signed_in["user_id"]
    active = await _save(app, uid, {"name": "Sam Carter"})
    pending = await _save(app, uid, {"name": "Pia Santos", "source": "mail"}, pending=True)
    other = await _save(app, uid, {"name": "Ana Cruz", "source": "mail"}, pending=True)
    r = await client.delete(f"{S}/leads/{active['id']}", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "set it to lost or parked"
    assert (await client.patch(f"{S}/leads/{pending['id']}", headers=H, json={"status": "won"})).status_code == 409
    assert (await client.delete(f"{S}/leads/{pending['id']}", headers=H)).status_code == 200
    assert (await client.delete(f"{S}/leads/{pending['id']}", headers=H)).status_code == 404
    c = await client.post(f"{S}/leads/{other['id']}/confirm", headers=H)
    assert c.status_code == 200 and c.json()["lead"]["pending"] is False
    assert (await client.post(f"{S}/leads/{other['id']}/confirm", headers=H)).status_code == 409
    assert (await client.delete(f"{S}/leads/{other['id']}", headers=H)).status_code == 409
    async with app.state.pool.connection() as conn:
        ids = {r["id"] for r in await (await conn.execute("select id from leads")).fetchall()}
        conf = await _one(conn, "select confirmed_by from leads where id = %s", other["id"])
        audit = await (await conn.execute(
            "select action, target, detail from audit_log where action in ('lead.discard', 'lead.confirm') "
            "and actor_user_id = %s order by id", (uid,))).fetchall()
    assert ids == {uuid.UUID(active["id"]), uuid.UUID(other["id"])}
    assert conf["confirmed_by"] == uid
    assert [(a["action"], a["target"]) for a in audit] == [("lead.discard", pending["id"]),
                                                           ("lead.confirm", other["id"])]
    assert "Pia" not in str(audit) and "Ana" not in str(audit)


async def test_purge_pending_after_7_days(app, signed_in):
    uid = signed_in["user_id"]
    now = datetime.now(UTC)
    old = await _save(app, uid, {"name": "Old Pending", "source": "mail"}, pending=True,
                      created_at=now - timedelta(days=8))
    fresh = await _save(app, uid, {"name": "Fresh Pending", "source": "mail"}, pending=True,
                        created_at=now - timedelta(days=6))
    kept = await _save(app, uid, {"name": "Old Active"}, created_at=now - timedelta(days=60))
    async with app.state.pool.connection() as conn:
        assert await leads.purge_pending(conn, now) == 1
        ids = {str(r["id"]) for r in await (await conn.execute("select id from leads")).fetchall()}
    assert ids == {fresh["id"], kept["id"]} and old["id"] not in ids
    await leads.refresh(app.state.pool, now + timedelta(days=2))  # the hourly job: refresh, then purge
    async with app.state.pool.connection() as conn:
        ids = {str(r["id"]) for r in await (await conn.execute("select id from leads")).fetchall()}
    assert ids == {kept["id"]}


# --- catch me up --------------------------------------------------------------------------------------------------

async def test_catchup_stale_line(app, signed_in):
    uid = signed_in["user_id"]
    now = datetime.now(UTC)

    async def line():
        async with app.state.pool.connection() as conn:
            out = await catchup.build(conn, uid, now, app.state.registry)
        return [i for i in out["waiting"] if i["kind"] == "stale_leads"]

    assert await line() == []
    await _save(app, uid, {"name": "Old One"}, created_at=now - timedelta(days=6))
    one = await line()
    assert [i["title"] for i in one] == ["1 lead, no contact in 5+ days"]
    assert one[0]["link"] == {"tab": "leads", "stale": 5}
    await _save(app, uid, {"name": "Old Two"}, created_at=now - timedelta(days=10), last_agent_at=now - timedelta(days=7))
    await _save(app, uid, {"name": "Fresh"}, created_at=now - timedelta(days=10), last_mail_at=now - timedelta(days=1))
    await _save(app, uid, {"name": "Old Pending", "source": "mail"}, pending=True, created_at=now - timedelta(days=6))
    await _save(app, uid, {"name": "Old Lost"}, status="lost", created_at=now - timedelta(days=60))
    assert [i["title"] for i in await line()] == ["2 leads, no contact in 5+ days"]
    async with app.state.pool.connection() as conn:
        assert await leads.stale_count(conn, now) == 2
        assert await leads.stale_count(conn, now, days=7) == 1
        # a member never gets the line (the route is owner-only too)
        token = pysecrets.token_urlsafe(8)
        member = (await _one(conn, "insert into users (display_name, role) values (%s, 'member') returning id",
                             f"M {hashlib.sha256(token.encode()).hexdigest()[:6]}"))["id"]
        w = catchup.Window(conn, member, now - timedelta(days=1), now, app.state.registry)
        assert await catchup.stale_leads(w) == []


# --- no money ------------------------------------------------------------------------------------------------------

async def test_no_money_fields(app):
    async with app.state.pool.connection() as conn:
        cols = [r["column_name"] for r in await (await conn.execute(
            "select column_name from information_schema.columns where table_name = 'leads'")).fetchall()]
    assert "name" in cols and "next_step" in cols
    bad = [c for c in cols if any(w in c.lower() for w in ("amount", "value", "price", "currency", "php"))]
    assert bad == []


async def test_saved_by_prefers_the_confirmer(app, client, signed_in):
    """Task 9 fix 1: a pending lead found from mail shows its creator; once another owner confirms it, theirs; with no
    confirmer recorded, the creator again (created_by is never null)."""
    uid = signed_in["user_id"]
    async with app.state.pool.connection() as conn:
        other = (await (await conn.execute(
            "insert into users (display_name, role) values ('Kim T', 'owner') returning id")).fetchone())["id"]
    lead = await _save(app, uid, {"name": "Pia Santos", "source": "mail"}, pending=True)
    assert lead["saved_by"] == "Owner"
    async with app.state.pool.connection() as conn:
        confirmed = await leads.confirm(conn, other, lead["id"])
        assert confirmed["saved_by"] == "Kim T"
        await conn.execute("update leads set confirmed_by = null where id = %s", (lead["id"],))
    got = (await client.get(f"{S}/leads/{lead['id']}")).json()["lead"]
    assert got["saved_by"] == "Owner"  # no confirmer recorded: the one who saved it
    async with app.state.pool.connection() as conn:
        await conn.execute("delete from leads where id = %s", (lead["id"],))
        await conn.execute("delete from users where id = %s", (other,))
