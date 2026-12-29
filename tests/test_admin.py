"""Super-admin (cross-tenant) — auth via the env token only; read dashboards; mutations (flag,
suspend, delete, credit). Suspension is enforced at the org-scoped gate."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from conftest import delete_account, make_upstream, seed_teams, verified_signup

from treg.api import app
from treg.config import get_settings
from treg.infra.db import reset_db, session_maker
from treg.models import CreditBlock, LedgerEntry, Org

ADMIN = "ENV-ADMIN-SECRET"


def _h(t: str) -> dict:
    return {"X-Treg-Token": t}


def _a() -> dict:
    return {"X-Treg-Token": ADMIN}


@pytest.fixture
async def c(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    get_settings.cache_clear()
    await reset_db()
    app.state.http = AsyncClient(transport=ASGITransport(app=make_upstream()), base_url="http://upstream")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client
    await app.state.http.aclose()
    get_settings.cache_clear()


async def _seed(c: AsyncClient):
    """Two orgs owned by two users; Org One has a tool. Returns (user1, org1, user2, org2) responses."""
    u1 = (await verified_signup(c, json={"email": "a@x.dev"})).json()
    o1 = (await c.post("/orgs", headers=_h(u1["token"]), json={"name": "Org One"})).json()
    sid = (await c.post("/secrets", headers=_h(o1["token"]), json={"name": "k", "value": "V"})).json()["id"]
    await c.post("/tools", headers=_h(o1["token"]), json={"name": "echo", "base_url": "http://upstream", "secret_id": sid})
    u2 = (await verified_signup(c, json={"email": "b@x.dev"})).json()
    o2 = (await c.post("/orgs", headers=_h(u2["token"]), json={"name": "Org Two"})).json()
    return u1, o1, u2, o2


async def _uid(c, email):
    return next(u["id"] for u in (await c.get("/admin/users", headers=_a())).json() if u["email"] == email)


async def test_env_token_authorizes_and_sees_across_orgs(c):
    await _seed(c)
    r = await c.get("/admin/stats", headers=_a())
    assert r.status_code == 200
    body = r.json()
    assert body["totals"]["orgs"] >= 4  # 2 personal + 2 team orgs
    assert "env" in body["tools_by_injector"]  # the echo tool's binding


async def test_non_admin_denied(c):
    u1, *_ = await _seed(c)
    assert (await c.get("/admin/stats", headers=_h(u1["token"]))).status_code == 403
    assert (await c.get("/admin/stats")).status_code == 401


async def test_admin_lists_all_orgs_users_tools(c):
    await _seed(c)
    slugs = {o["slug"] for o in (await c.get("/admin/orgs", headers=_a())).json()}
    assert {"org-one", "org-two"} <= slugs
    assert len({u["email"] for u in (await c.get("/admin/users", headers=_a())).json()}) >= 2
    assert any(t["name"] == "echo" for t in (await c.get("/admin/tools", headers=_a())).json())


async def test_the_superadmin_flag_is_set_but_never_opens_admin(c):
    u1, o1, *_ = await _seed(c)
    uid = await _uid(c, "a@x.dev")
    r = await c.post(f"/admin/users/{uid}/superadmin", headers=_a(), json={"value": True})
    assert r.json() == {"user_id": uid, "is_superadmin": True}
    assert next(u for u in (await c.get("/admin/users", headers=_a())).json() if u["id"] == uid)["is_superadmin"]
    for token in (u1["token"], o1["token"]):
        assert (await c.get("/admin/orgs", headers=_h(token))).status_code == 403
        assert (await c.post(f"/admin/orgs/{o1['org_id']}/credit", headers=_h(token), json={
            "amount_usd": "5", "ref": "self", "reason": "r"})).status_code == 403
    r = await c.post(f"/admin/users/{uid}/superadmin", headers=_a(), json={"value": False})
    assert r.json() == {"user_id": uid, "is_superadmin": False}


async def test_suspend_org_locks_members_out(c):
    _, o1, *_ = await _seed(c)
    assert (await c.get("/tools", headers=_h(o1["token"]))).status_code == 200
    await c.post(f"/admin/orgs/{o1['org_id']}/suspend", headers=_a(), json={"value": True})
    assert (await c.get("/tools", headers=_h(o1["token"]))).status_code == 403
    await c.post(f"/admin/orgs/{o1['org_id']}/suspend", headers=_a(), json={"value": False})
    assert (await c.get("/tools", headers=_h(o1["token"]))).status_code == 200


async def test_suspend_user_locks_out(c):
    _, o1, *_ = await _seed(c)
    uid = await _uid(c, "a@x.dev")
    await c.post(f"/admin/users/{uid}/suspend", headers=_a(), json={"value": True})
    assert (await c.get("/tools", headers=_h(o1["token"]))).status_code == 403
    await c.post(f"/admin/users/{uid}/suspend", headers=_a(), json={"value": False})
    assert (await c.get("/tools", headers=_h(o1["token"]))).status_code == 200


async def test_force_delete_org(c):
    _, o1, *_ = await _seed(c)
    assert (await c.delete(f"/admin/orgs/{o1['org_id']}", headers=_a())).status_code == 200
    assert (await c.get("/tools", headers=_h(o1["token"]))).status_code == 401  # membership gone


async def test_delete_user_cascades_empty_orgs(c):
    u1, o1, *_ = await _seed(c)
    uid = await _uid(c, "a@x.dev")
    r = (await delete_account(c, uid, _a())).json()
    assert o1["org_id"] in r["deleted_empty_orgs"]  # a@x.dev solely owned Org One
    assert (await c.get("/tools", headers=_h(o1["token"]))).status_code == 401


# ---- admin credit org: the HTTP equivalent of scripts/manual_grant.py ----

async def test_admin_credit_org_happy_path(c):
    """The admin token credits an org, and the money goes through money.grant()."""
    u1, o1, *_ = await _seed(c)
    org_id = o1["org_id"]

    r = await c.post(f"/admin/orgs/{org_id}/credit", headers=_a(), json={
        "amount_usd": "50",
        "ref": "hs-1234",
        "reason": "goodwill comp for issue",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["org_id"] == org_id
    assert body["amount_micro"] == 50_000_000
    assert body["amount_usd"] == 50.0
    assert body["ref"] == "hs-1234"
    assert body["block_id"]
    assert body["balance_micro"] == 50_000_000  # unverified seed starts with no signup credit

    async with session_maker() as db:
        block = (await db.execute(
            select(CreditBlock).where(CreditBlock.id == body["block_id"])
        )).scalars().first()
        assert block is not None
        assert block.kind == "promotional"
        assert block.amount_micro == 50_000_000
        assert block.remaining_micro == 50_000_000

        entries = (await db.execute(
            select(LedgerEntry).where(LedgerEntry.org_id == org_id, LedgerEntry.kind == "grant")
        )).scalars().all()
        admin_grant = [e for e in entries if (e.meta or {}).get("ref") == "hs-1234"]
        assert len(admin_grant) == 1
        assert admin_grant[0].amount_micro == 50_000_000
        assert admin_grant[0].meta["reason"] == "goodwill comp for issue"
        assert admin_grant[0].meta["source"] == "admin_credit_org"
        assert admin_grant[0].meta["principal"] == "env-admin"


@pytest.mark.parametrize(("actor", "recorded"), [
    ("tim-grok-bot", "admin:tim-grok-bot"),
    ("ops@superdesign.dev", "admin:ops@superdesign.dev"),
    ("not a name", "admin"),
])
async def test_admin_credit_org_records_the_operator_the_console_names(c, actor, recorded):
    """The operator console names who granted (a person or an agent); the ledger keeps it."""
    _, o1, *_ = await _seed(c)
    r = await c.post(f"/admin/orgs/{o1['org_id']}/credit", headers=_a(), json={
        "amount_usd": "5", "ref": f"named-{recorded}", "reason": "agent goodwill", "actor": actor})
    assert r.status_code == 200, r.text
    async with session_maker() as db:
        entry = (await db.execute(select(LedgerEntry).where(
            LedgerEntry.org_id == o1["org_id"], LedgerEntry.kind == "grant"))).scalars().all()
    assert [e.meta["principal"] for e in entry if e.meta.get("ref") == f"named-{recorded}"] == [recorded]


async def test_admin_credit_org_duplicate_ref_is_409(c):
    """A repeated ref for the same org refuses (409) — no double-crediting."""
    _, o1, *_ = await _seed(c)
    org_id = o1["org_id"]

    first = await c.post(f"/admin/orgs/{org_id}/credit", headers=_a(), json={
        "amount_usd": "25",
        "ref": "dup-ticket-99",
        "reason": "first grant",
    })
    assert first.status_code == 200, first.text

    second = await c.post(f"/admin/orgs/{org_id}/credit", headers=_a(), json={
        "amount_usd": "25",
        "ref": "dup-ticket-99",
        "reason": "second attempt with same ref",
    })
    assert second.status_code == 409
    assert "dup-ticket-99" in second.json()["detail"]

    async with session_maker() as db:
        entries = (await db.execute(
            select(LedgerEntry).where(LedgerEntry.org_id == org_id, LedgerEntry.kind == "grant")
        )).scalars().all()
        refs = [(e.meta or {}).get("ref") for e in entries]
        assert refs.count("dup-ticket-99") == 1


async def test_admin_credit_org_non_superadmin_is_403(c):
    """A regular user cannot use the credit endpoint."""
    u1, o1, *_ = await _seed(c)
    r = await c.post(f"/admin/orgs/{o1['org_id']}/credit", headers=_h(u1["token"]), json={
        "amount_usd": "10",
        "ref": "test",
        "reason": "test",
    })
    assert r.status_code == 403


async def test_admin_credit_org_unknown_org_is_404(c):
    """Crediting a non-existent org returns 404."""
    r = await c.post("/admin/orgs/999999/credit", headers=_a(), json={
        "amount_usd": "10",
        "ref": "test",
        "reason": "test",
    })
    assert r.status_code == 404


async def test_admin_credit_org_invalid_amount_is_400(c):
    """Various invalid amounts are rejected."""
    _, o1, *_ = await _seed(c)
    org_id = o1["org_id"]

    for bad in ["-10", "0", "abc", "10.0000001"]:
        r = await c.post(f"/admin/orgs/{org_id}/credit", headers=_a(), json={
            "amount_usd": bad,
            "ref": f"test-{bad}",
            "reason": "test",
        })
        assert r.status_code == 400, f"expected 400 for {bad!r}, got {r.status_code}: {r.text}"


async def test_admin_credit_org_missing_ref_or_reason_is_400(c):
    """ref and reason are both required."""
    _, o1, *_ = await _seed(c)
    org_id = o1["org_id"]

    r = await c.post(f"/admin/orgs/{org_id}/credit", headers=_a(), json={
        "amount_usd": "10",
        "ref": "",
        "reason": "has reason",
    })
    assert r.status_code == 400
    assert "ref" in r.json()["detail"]

    r = await c.post(f"/admin/orgs/{org_id}/credit", headers=_a(), json={
        "amount_usd": "10",
        "ref": "has-ref",
        "reason": "",
    })
    assert r.status_code == 400
    assert "reason" in r.json()["detail"]


async def test_manual_grant_uses_configured_database_without_cloud_credentials(c, monkeypatch):
    """The standalone tool still grants once after removing hosted connection helpers."""
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    path = Path(__file__).parents[1] / "scripts/manual_grant.py"
    spec = importlib.util.spec_from_file_location("manual_grant_test", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.delenv("RENDER_API_KEY", raising=False)
    _, org, *_ = await _seed(c)
    args = SimpleNamespace(email="a@x.dev", org_id=org["org_id"], amount_usd="1.25",
                           ref="maintenance-test", reason="test", by="test", confirm=False)
    assert await script.run(args) == 0
    args.confirm = True
    assert await script.run(args) == 0
    assert await script.run(args) == 1
    async with session_maker() as db:
        entries = (await db.execute(select(LedgerEntry).where(
            LedgerEntry.org_id == org["org_id"], LedgerEntry.kind == "grant",
        ))).scalars().all()
        credits = [entry for entry in entries if entry.meta.get("ref") == "maintenance-test"]
        assert len(credits) == 1
        assert credits[0].amount_micro == 1_250_000


async def test_stats_count_calls_from_the_day_table_not_the_call_table(c):
    """It loaded every call row to count them, which timed out at production size and answered
    502. Windowed call numbers now come from `endpointdaystat`."""
    from datetime import datetime, timedelta, timezone
    from treg.infra.db import session_maker
    from treg.models import EndpointDayStat

    await _seed(c)
    today = datetime.now(timezone.utc).date()
    async with session_maker() as db:
        for days_ago, n, ok in ((1, 100, 90), (10, 50, 40), (45, 1000, 0)):  # the last is outside 30 d
            db.add(EndpointDayStat(endpoint_id="e.x", day=(today - timedelta(days=days_ago)).isoformat(),
                                   n=n, ok=ok))
        await db.commit()
    calls = (await c.get("/admin/stats", headers=_a())).json()["calls"]
    assert calls["last_7d"] == 100 and calls["last_30d"] == 150
    assert calls["success_rate"] == round(130 / 150, 3)


async def test_admin_daily_splits_one_providers_calls_and_answers_per_job(c):
    """Per UTC day, newest first: all provider calls (routed parents left out), one provider's calls,
    and per job the answered calls of every provider and of that provider."""
    from datetime import datetime, timedelta, timezone
    from treg.infra.db import session_maker
    from treg.models import EndpointDayStat

    await _seed(c)
    today = datetime.now(timezone.utc).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    async with session_maker() as db:
        for ep, n, ok in (("crawl4ai.web.scrape", 10, 8), ("tinyfish.web.fetch", 30, 24), ("treg.web.extract", 40, 32)):
            db.add(EndpointDayStat(endpoint_id=ep, day=yesterday, n=n, ok=ok))
        db.add(EndpointDayStat(endpoint_id="crawl4ai.web.scrape", day=(today - timedelta(days=20)).isoformat(), n=5, ok=5))
        await db.commit()
    body = (await c.get("/admin/daily?days=7&provider=crawl4ai&jobs=web.extract", headers=_a())).json()
    assert [d["day"] for d in body["days"]] == [yesterday]      # the 20-day-old row is outside the window
    day = body["days"][0]
    assert day["calls"] == 40 and day["provider_calls"] == 10    # treg.* parents are not provider calls
    assert day["jobs"]["web.extract"] == {"answered": 32, "provider_answered": 8}


async def test_admin_calls_reads_new_rows_after_a_cursor_by_provider(c):
    """A live poller reads only what is new: `since_id` returns rows after it oldest first, with
    the provider, charge and timing; `provider` alone is refused so the read stays a key range."""
    from treg.models import CallRecord
    await seed_teams(1, 2)
    async with session_maker() as s:
        for i, (prov, ok) in enumerate((("crawl4ai", 200), ("firecrawl", 200), ("crawl4ai", 502), ("crawl4ai", 200))):
            s.add(CallRecord(org_id=1, user_email="u@example.com", tool_name=f"{prov}.web.scrape", method="POST",
                             path="/call/x", status_code=ok, endpoint_id=f"{prov}.web.scrape", provider=prov,
                             credential_tier="platform", cost_charged_micro=250 * (i + 1), duration_ms=100 + i,
                             upstream_ms=90 + i, call_ref=f"ref{i}:r0",
                             error_response='[502] {"ok": false, "reason": "no-answer:dns-failed"}' if ok == 502 else None))
        await s.commit()
    first = (await c.get("/admin/calls?limit=1", headers=_a())).json()
    assert len(first) == 1 and first[0]["provider"] == "crawl4ai" and first[0]["charged_micro"] == 1000
    cursor = first[0]["id"] - 4
    rows = (await c.get(f"/admin/calls?since_id={cursor}&provider=crawl4ai", headers=_a())).json()
    assert [r["status"] for r in rows] == [200, 502, 200]
    assert [r["id"] for r in rows] == sorted(r["id"] for r in rows)
    assert rows[0]["duration_ms"] == 100 and rows[0]["upstream_ms"] == 90 and rows[0]["tier"] == "platform"
    assert [r["error_reason"] for r in rows] == [None, "no-answer:dns-failed", None]
    assert (await c.get("/admin/calls?provider=crawl4ai", headers=_a())).status_code == 422


async def test_admin_calls_hides_an_error_reason_past_its_retention(c):
    """`/admin/errors` hides expired evidence before the purge blanks it; so does this view."""
    from datetime import timedelta

    from treg.application import evidence_retention
    from treg.models import CallRecord
    await seed_teams(1)
    async with session_maker() as s:
        for ref, age in (("aged", -timedelta(minutes=1)), ("kept", timedelta(minutes=1))):
            s.add(CallRecord(org_id=1, user_email="u@example.com", tool_name="echo", method="GET", path="/",
                             status_code=502, call_ref=ref, error_response="[502] upstream said no",
                             created_at=evidence_retention.cutoff() + age))
        await s.commit()
    rows = (await c.get("/admin/calls", headers=_a())).json()
    assert {r["call_ref"]: r["error_reason"] for r in rows} == {"aged": None, "kept": "upstream said no"}


async def test_admin_share_counts_requests_per_job_and_answers_per_provider(c):
    """A routed call counts once as a request, and its successful attempt credits the provider that
    answered; a direct call credits its own provider; a failed attempt, a 200 its adapter judged
    empty, an attempt the job moved on from, and any attempt of a failed job credit nobody."""
    from treg.models import CallRecord
    await seed_teams(1, 2)
    async with session_maker() as s:
        def add(ep, prov, status, ref):
            s.add(CallRecord(org_id=1, user_email="u@example.com", tool_name=ep, method="POST", path="/call/x",
                             status_code=status, endpoint_id=ep, provider=prov, call_ref=ref))
        add("treg.web.extract", "treg", 200, "p1")
        add("crawl4ai.web.scrape", "crawl4ai", 502, "p1:r0")
        add("tinyfish.web.fetch", "tinyfish", 200, "p1:r1")
        add("treg.web.extract", "treg", 200, "p2")
        add("crawl4ai.web.scrape", "crawl4ai", 200, "p2:r0")
        add("crawl4ai.web.scrape", "crawl4ai", 200, "d1")
        add("treg.web.extract", "treg", 200, "p3")
        s.add(CallRecord(org_id=1, user_email="u@example.com", tool_name="tinyfish.web.fetch", method="POST",
                         path="/call/x", status_code=200, endpoint_id="tinyfish.web.fetch", provider="tinyfish",
                         call_ref="p3:r0", hit=False))   # a 200 its adapter judged empty: not an answer
        add("crawl4ai.web.scrape", "crawl4ai", 200, "p3:r1")
        add("treg.web.extract", "treg", 502, "p4")
        add("tinyfish.web.fetch", "tinyfish", 200, "p4:r0")     # no verdict, but the job failed: not served
        add("treg.web.extract", "treg", 200, "p5")
        add("tinyfish.web.fetch", "tinyfish", 200, "p5:r0")     # no verdict, and the job moved on from it
        add("crawl4ai.web.scrape", "crawl4ai", 200, "p5:r1")
        await s.commit()
    body = (await c.get("/admin/share?minutes=60", headers=_a())).json()
    job = next(j for j in body["jobs"] if j["capability"] == "web.extract")
    assert job["requests"] == 6 and job["answered"] == 5
    assert job["by_provider"] == {"crawl4ai": 4, "tinyfish": 1}


async def test_admin_share_counts_teams_so_one_heavy_team_is_one_vote(c):
    """`teams`: one team with nine direct crawl4ai answers and one team with one routed tinyfish
    answer are one vote each: team-weighted 50/50, while volume says 90/10."""
    from treg.models import CallRecord
    await seed_teams(1, 2)
    async with session_maker() as s:
        for i in range(9):
            s.add(CallRecord(org_id=1, user_email="u@example.com", tool_name="crawl4ai.web.scrape", method="POST",
                             path="/call/x", status_code=200, endpoint_id="crawl4ai.web.scrape",
                             provider="crawl4ai", call_ref=f"h{i}"))
        s.add(CallRecord(org_id=2, user_email="v@example.com", tool_name="treg.web.extract", method="POST",
                         path="/call/x", status_code=200, endpoint_id="treg.web.extract", provider="treg", call_ref="q1"))
        s.add(CallRecord(org_id=2, user_email="v@example.com", tool_name="tinyfish.web.fetch", method="POST",
                         path="/call/x", status_code=200, endpoint_id="tinyfish.web.fetch", provider="tinyfish",
                         call_ref="q1:r0"))
        await s.commit()
    body = (await c.get("/admin/share?minutes=60", headers=_a())).json()
    teams = next(j for j in body["jobs"] if j["capability"] == "web.extract")["teams"]
    assert teams["total"] == 2 and teams["by_provider"] == {"crawl4ai": 1, "tinyfish": 1}
    assert teams["weighted"] == {"crawl4ai": 0.5, "tinyfish": 0.5}
    assert teams["direct"] == {"total": 1, "by_provider": {"crawl4ai": 1}}
    assert teams["routed"] == {"total": 1, "by_provider": {"tinyfish": 1}}


async def test_two_erasures_in_one_team_take_turns_and_leave_an_owner(c):
    """Two account erasures in a team that survives both. Each takes the team's hold guard
    before it touches a membership, so the second waits holding nothing; the other way round,
    one held a membership row the other needed to hand ownership to, and they deadlocked."""
    import asyncio
    from uuid import uuid4

    from treg.models import Membership, Org, User

    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("team guards: Postgres only")
    async with session_maker() as db:
        org = Org(name="erasures", slug=f"erasures-{uuid4().hex}")
        users = [User(email=f"{name}-{uuid4().hex}@x.dev") for name in ("owner", "admin", "stays")]
        db.add(org)
        db.add_all(users)
        await db.flush()
        for user, role in zip(users, ("owner", "member", "member")):
            db.add(Membership(user_id=user.id, org_id=org.id, role=role,
                              token_hash=uuid4().hex))
        await db.commit()
        org_id, ids = org.id, [user.id for user in users]

    prints = []
    for uid in ids[:2]:
        prints.append((await c.get(f"/admin/users/{uid}/deletion-plan", headers=_a())).json()["fingerprint"])
        await c.post(f"/admin/users/{uid}/suspend", headers=_a(), json={"value": True})
    answers = await asyncio.gather(*(
        c.delete(f"/admin/users/{uid}", headers=_a(), params={"fingerprint": fingerprint})
        for uid, fingerprint in zip(ids[:2], prints)))
    # The first one changes who the team's next owner is, so the other's plan no longer holds.
    assert sorted(answer.status_code for answer in answers) == [200, 409], [a.text for a in answers]
    left_out = ids[[answer.status_code for answer in answers].index(409)]
    assert (await delete_account(c, left_out, _a())).status_code == 200
    async with session_maker() as db:
        left = (await db.execute(select(Membership.user_id, Membership.role)
                                 .where(Membership.org_id == org_id))).all()
    assert [tuple(row) for row in left] == [(ids[2], "owner")]


async def test_new_team_starts_with_managed_auth_on_and_an_admin_can_turn_it_off(c, monkeypatch):
    await _seed(c)
    async with session_maker() as db:
        org = (await db.execute(select(Org).where(Org.name == "Org One"))).scalar_one()
    assert org.end_users_enabled is True
    assert org.end_user_providers == [
        "google-analytics", "google-business-profile", "google-search-console", "google-tag-manager"]
    off = await c.post(f"/admin/orgs/{org.id}/end-users", headers=_a(), json={"value": False})
    assert off.json()["end_users_enabled"] is False
    narrowed = await c.post(f"/admin/orgs/{org.id}/end-users", headers=_a(),
                            json={"value": True, "providers": ["google-search-console"]})
    assert narrowed.json()["end_user_providers"] == ["google-search-console"]

    monkeypatch.setenv("TREG_END_USER_DEFAULT_PROVIDERS", "")
    get_settings.cache_clear()
    u3 = (await verified_signup(c, json={"email": "c@x.dev"})).json()
    await c.post("/orgs", headers=_h(u3["token"]), json={"name": "Org Three"})
    async with session_maker() as db:
        org3 = (await db.execute(select(Org).where(Org.name == "Org Three"))).scalar_one()
    assert org3.end_users_enabled is False and org3.end_user_providers is None
