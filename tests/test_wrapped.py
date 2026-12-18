"""Treg Wrapped: all-time telemetry aggregation, cited savings math, privacy-sanitized shares,
OG tag rendering, access control, and rate limiting."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import time

from conftest import email_code, verified_signup
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import func, inspect
from sqlmodel import select

from treg.api import app
from treg.application import call_usage_rollup, key_spend_rollup, wrapped as wrapped_app
from treg.domain.governance import teams
from treg.domain.identity import session as sess
from treg.ids import new_id
from treg.infra.db import session_maker
from treg.models import (
    ApiKey,
    ApiKeySpendDay,
    CallRecord,
    CallUsageDay,
    EnterpriseSSO,
    LedgerEntry,
    Membership,
    Org,
    RunRecord,
    User,
    WrappedShare,
)


@pytest.fixture(autouse=True)
def pricing_day(monkeypatch):
    monkeypatch.setattr(wrapped_app, "_pricing_day", lambda: date(2026, 12, 18))


async def _browser_login(client: AsyncClient, email: str) -> None:
    """Authenticate an httpx client with a browser `treg_session` cookie (no API token)."""
    client.headers.pop("X-Treg-Token", None)
    code = await email_code(client, email)
    r = await client.post("/auth/email/verify", json={"email": email, "code": code})
    assert r.status_code == 200, r.text


async def _default_org(client: AsyncClient) -> dict:
    orgs = (await client.get("/orgs")).json()
    non_demo = [o for o in orgs if o.get("slug") != "demo"]
    assert non_demo, orgs
    org = dict(non_demo[0])
    org["id"] = org["org_id"]
    return org


def _collect_keys(obj, prefix: str = "") -> list[str]:
    keys: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.append(k)
            keys.extend(_collect_keys(v, f"{prefix}.{k}"))
    elif isinstance(obj, list):
        for item in obj:
            keys.extend(_collect_keys(item, prefix))
    return keys


async def test_unauthenticated_wrapped_returns_401(clients: AsyncClient):
    org = await _default_org(clients)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        assert (await anon.get(f"/orgs/{org['id']}/wrapped")).status_code == 401
        assert (
            await anon.post("/wrapped/share", json={"org_id": org["id"]})
        ).status_code == 401


async def test_cross_org_access_returns_403(clients: AsyncClient):
    org_a = await _default_org(clients)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as other:
        signup = await verified_signup(other, json={"email": "outsider@example.test"})
        assert signup.status_code == 200, signup.text
        other.headers["X-Treg-Token"] = signup.json()["token"]
        assert (await other.get(f"/orgs/{org_a['id']}/wrapped")).status_code == 403

        await _browser_login(other, "outsider@example.test")
        assert (
            await other.post("/wrapped/share", json={"org_id": org_a["id"]})
        ).status_code == 403


async def test_empty_team_has_activity_false(clients: AsyncClient):
    org = await _default_org(clients)
    r = await clients.get(f"/orgs/{org['id']}/wrapped")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["identity"]["window"] == "all"
    assert body["identity"]["scope"] == "team"
    assert body["identity"]["has_activity"] is False
    assert body["identity"]["first_call_at"] is None
    assert body["identity"]["first_endpoint"] is None
    assert body["totals"]["calls"] == 0
    assert body["totals"]["runs"] == 0
    assert body["totals"]["total_spend_micro"] == 0
    assert body["totals"]["total_spend_usd"] == 0.0
    assert body["rhythm"]["hourly_utc"] == [0] * 24
    assert body["rhythm"]["peak_hour_utc"] is None
    assert body["rhythm"]["weekdays"] == [0] * 7
    assert len(body["rhythm"]["last_28_days"]) == 28
    assert all(
        d["calls"] == 0 and d["active"] is False for d in body["rhythm"]["last_28_days"]
    )
    assert body["rhythm"]["busiest_day"] is None
    assert body["rhythm"]["longest_streak_days"] == 0
    assert body["rhythm"]["active_days"] == 0
    assert body["routing"]["hit_rate"] is None
    assert body["savings"]["subscriptions_avoided_usd_month"] == 0.0
    assert body["savings"]["priced_providers_count"] == 0
    assert body["savings"]["unpriced_providers_count"] == 0
    assert body["archetype"]["title"] == "The Polyglot"
    assert body["journey"] == {
        "first_call": None,
        "day_one_calls": 0,
        "first_week_providers": 0,
        "days_span": 0,
        "first_vs_peak_multiplier": None,
        "milestones": [],
    }


async def test_non_admin_member_forced_to_scope_me(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    org_slug = org["slug"]

    inv = await clients.post(
        f"/orgs/{org_id}/invites",
        json={"email": "member@example.test", "role": "member"},
    )
    assert inv.status_code == 200, inv.text
    inv_code = inv.json()["code"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as member_cli:
        ms = await verified_signup(member_cli, json={"email": "member@example.test"})
        assert ms.status_code == 200, ms.text
        member_cli.headers["X-Treg-Token"] = ms.json()["token"]
        acc = await member_cli.post("/invites/accept", json={"code": inv_code})
        assert acc.status_code == 200, acc.text
        member_token = acc.json()["token"]
        member_cli.headers["X-Treg-Token"] = member_token

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with session_maker() as db:
            db.add_all(
                [
                    CallRecord(
                        org_id=org_id,
                        user_email="tim@superdesign.dev",
                        tool_name="apollo.people.enrich",
                        endpoint_id="apollo.people.enrich",
                        provider="apollo",
                        credential_tier="platform",
                        method="POST",
                        path="/v1/people/match",
                        status_code=200,
                        kind="call",
                        client="claude-code",
                        cost_charged_micro=5000,
                        response_bytes=1200,
                        created_at=now,
                    ),
                    CallRecord(
                        org_id=org_id,
                        user_email="tim@superdesign.dev",
                        tool_name="apollo.people.enrich",
                        endpoint_id="apollo.people.enrich",
                        provider="apollo",
                        credential_tier="platform",
                        method="POST",
                        path="/v1/people/match",
                        status_code=200,
                        kind="call",
                        client="claude-code",
                        cost_charged_micro=5000,
                        response_bytes=1200,
                        created_at=now,
                    ),
                    CallRecord(
                        org_id=org_id,
                        user_email="member@example.test",
                        tool_name="exa.web.search",
                        endpoint_id="exa.web.search",
                        provider="exa",
                        credential_tier="platform",
                        method="POST",
                        path="/search",
                        status_code=200,
                        kind="call",
                        client="cursor",
                        cost_charged_micro=2000,
                        response_bytes=800,
                        created_at=now,
                    ),
                ]
            )
            await db.commit()

        # Non-admin requesting scope=team via X-Treg-Token is strictly forced to scope=me.
        r_tok = await member_cli.get(
            f"/orgs/{org_id}/wrapped", params={"scope": "team"}
        )
        assert r_tok.status_code == 200, r_tok.text
        data = r_tok.json()
        assert data["identity"]["scope"] == "me"
        assert data["totals"]["calls"] == 1
        assert data["totals"]["total_spend_micro"] == 2000
        assert [p["provider"] for p in data["top_providers"]] == ["exa"]

        # Same enforcement via browser session cookie + X-Treg-Org header.
        await _browser_login(member_cli, "member@example.test")
        r_sess = await member_cli.get(
            f"/orgs/{org_id}/wrapped",
            params={"scope": "team"},
            headers={"X-Treg-Org": org_slug},
        )
        assert r_sess.status_code == 200, r_sess.text
        assert r_sess.json()["identity"]["scope"] == "me"
        assert r_sess.json()["totals"]["calls"] == 1

        # Same enforcement on POST /wrapped/share when non-admin sends scope=team.
        sh = await member_cli.post(
            "/wrapped/share",
            json={
                "org_id": org_id,
                "scope": "team",
                "hide_spend": False,
                "anonymous": False,
                "show_on_wall": False,
            },
        )
        assert sh.status_code == 200, sh.text
        snap = sh.json()["snapshot"]
        assert snap["identity"]["scope"] == "me"
        assert snap["totals"]["calls"] == 1

    # Owner/admin can toggle team vs me freely.
    team_view = (
        await clients.get(f"/orgs/{org_id}/wrapped", params={"scope": "team"})
    ).json()
    me_view = (
        await clients.get(f"/orgs/{org_id}/wrapped", params={"scope": "me"})
    ).json()
    assert (
        team_view["identity"]["scope"] == "team" and team_view["totals"]["calls"] == 3
    )
    assert me_view["identity"]["scope"] == "me" and me_view["totals"]["calls"] == 2


async def test_all_time_ledger_sql_aggregation_hourly_and_last_28_days(
    clients: AsyncClient,
):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = now.replace(hour=14, minute=15, second=0, microsecond=0)
    day_m1 = today - timedelta(days=1)
    day_m2 = today - timedelta(days=2)
    old_day = (today - timedelta(days=400)).replace(hour=3, minute=0)

    # 12 distinct providers to test top-10 + other_providers rollup.
    providers_12 = [
        "apollo",
        "exa",
        "firecrawl",
        "lusha",
        "serpapi",
        "apify",
        "hunter",
        "tomba",
        "tavily",
        "diffbot",
        "datagma",
        "prospeo",
    ]
    async with session_maker() as db:
        # Authoritative ledger entries: settle=-750_000 ($0.75) intentionally higher than CallRecord sum
        # to confirm team spend comes from LedgerEntry rather than audit rows.
        db.add_all(
            [
                LedgerEntry(
                    id=new_id(),
                    org_id=org_id,
                    kind="grant",
                    amount_micro=5_000_000,
                    created_at=old_day,
                ),
                LedgerEntry(
                    id=new_id(),
                    org_id=org_id,
                    kind="topup",
                    amount_micro=20_000_000,
                    created_at=day_m2,
                ),
                LedgerEntry(
                    id=new_id(),
                    org_id=org_id,
                    kind="settle",
                    amount_micro=-500_000,
                    created_at=old_day,
                ),
                LedgerEntry(
                    id=new_id(),
                    org_id=org_id,
                    kind="settle",
                    amount_micro=-250_000,
                    created_at=today,
                ),
            ]
        )

        records: list[CallRecord] = [
            # Oldest call (>1 year ago): proves all-time history and first_call_at/first_endpoint.
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/v1/people/match",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=10_000,
                response_bytes=2000,
                cached=True,
                hit=True,
                created_at=old_day,
            ),
            # 3-day streak ending today: day_m2, day_m1, today.
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/v1/people/match",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=20_000,
                response_bytes=1500,
                cached=False,
                hit=False,
                created_at=day_m2.replace(hour=14),
            ),
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="treg.people.email.find",
                endpoint_id="treg.people.email.find",
                provider="treg",
                credential_tier="routed",
                method="POST",
                path="/people.email.find",
                status_code=200,
                kind="call",
                client="codex",
                cost_charged_micro=1_000,
                response_bytes=900,
                cached=False,
                hit=True,
                created_at=day_m1.replace(hour=14),
            ),
            # Cap refusal + own-key call.
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="credential",
                method="POST",
                path="/v1/people/match",
                status_code=429,
                kind="call",
                client="",
                cost_charged_micro=0,
                response_bytes=100,
                refused_by="cap",
                created_at=today.replace(hour=14),
            ),
            # Local run + async_poll (async_poll should not inflate API call count).
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="my-cli",
                method="GRANT",
                path="run",
                status_code=200,
                kind="local_run",
                client="cli",
                created_at=today,
            ),
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="video.poll",
                method="GET",
                path="/poll",
                status_code=200,
                kind="async_poll",
                client="claude-code",
                created_at=today,
            ),
        ]
        # Add 1 call for each of the 12 providers on today at hour 14 so apollo leads and 12 distinct exist.
        for idx, prov in enumerate(providers_12):
            records.append(
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name=f"{prov}.ep",
                    endpoint_id=f"{prov}.ep",
                    provider=prov,
                    credential_tier="platform",
                    method="GET",
                    path=f"/{prov}",
                    status_code=200,
                    kind="call",
                    client="cursor" if idx % 2 == 0 else "claude-code",
                    cost_charged_micro=2_000 + idx * 500,
                    response_bytes=500,
                    created_at=today.replace(hour=14, minute=idx),
                )
            )
        db.add_all(records)
        db.add(
            RunRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                bundle_name="my-cli",
                argv=["run"],
                exit_code=0,
                duration_ms=120,
                client="cli",
                created_at=today,
            )
        )
        await db.commit()

    r = await clients.get(f"/orgs/{org_id}/wrapped", params={"scope": "team"})
    assert r.status_code == 200, r.text
    body = r.json()

    # Identity & totals (16 calls: 4 explicit + 12 providers; excludes local_run & async_poll).
    assert body["identity"]["window"] == "all"
    assert body["identity"]["has_activity"] is True
    assert body["identity"]["first_endpoint"] == "apollo.people.enrich"
    assert body["identity"]["first_call_at"].startswith(old_day.date().isoformat())

    totals = body["totals"]
    assert totals["calls"] == 16
    assert totals["runs"] == 2  # 1 local_run + 1 RunRecord
    assert (
        totals["total_spend_micro"] == 750_000
    )  # authoritative LedgerEntry settle sum
    assert totals["total_spend_usd"] == 0.75
    assert totals["total_topup_micro"] == 20_000_000
    assert (
        totals["total_grant_micro"] == 6_000_000
    )  # 1_000_000 signup promo + 5_000_000 test grant
    assert totals["min_call_usd"] == 0.001
    assert totals["max_call_usd"] == 0.02
    assert totals["distinct_providers"] == 12
    assert totals["total_response_bytes"] == 2000 + 1500 + 900 + 100 + 12 * 500

    # Top 10 providers + 2 other providers (never includes "treg").
    assert len(body["top_providers"]) == 10
    assert all(p["provider"] != "treg" for p in body["top_providers"])
    assert body["top_providers"][0]["provider"] == "apollo"
    assert body["top_providers"][0]["logo"] == "/logos/apollo.svg"
    assert body["other_providers_count"] == 2
    assert body["other_providers_calls"] == 2
    assert body["other_providers_share"] > 0

    # Agents breakdown maps empty client to "direct-api".
    agent_map = {a["client"]: a["calls"] for a in body["agents"]}
    assert agent_map["direct-api"] == 1
    assert agent_map["claude-code"] == 8
    assert agent_map["cursor"] == 6
    assert agent_map["codex"] == 1

    # Rhythm: 24 UTC hours, 7 weekdays, 28 recent days, 3-day streak, peak at 14:00 UTC.
    rhythm = body["rhythm"]
    assert len(rhythm["hourly_utc"]) == 24
    assert sum(rhythm["hourly_utc"]) == 16
    assert rhythm["hourly_utc"][3] == 1
    assert rhythm["hourly_utc"][14] == 15
    assert rhythm["peak_hour_utc"] == 14
    assert len(rhythm["weekdays"]) == 7 and sum(rhythm["weekdays"]) == 16
    assert len(rhythm["last_28_days"]) == 28
    assert rhythm["last_28_days"][-1] == {
        "day": today.date().isoformat(),
        "calls": 13,
        "active": True,
    }
    assert rhythm["last_28_days"][-2] == {
        "day": day_m1.date().isoformat(),
        "calls": 1,
        "active": True,
    }
    assert rhythm["last_28_days"][-3] == {
        "day": day_m2.date().isoformat(),
        "calls": 1,
        "active": True,
    }
    assert rhythm["busiest_day"] == {"day": today.date().isoformat(), "calls": 13}
    assert rhythm["longest_streak_days"] == 3
    assert rhythm["active_days"] == 4

    # Routing: hit_rate is None because evaluable count (3) < 20.
    routing = body["routing"]
    assert routing["routed_calls"] == 1
    assert routing["direct_calls"] == 15
    assert routing["hit_rate"] is None
    assert routing["cached_hits"] == 1
    assert routing["own_key_calls"] == 1
    assert routing["platform_calls"] == 14
    assert routing["caps_triggered"] == 1

    # Verify report cache reuse.
    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="extra.ep",
                endpoint_id="extra.ep",
                provider="apollo",
                credential_tier="platform",
                method="GET",
                path="/extra",
                status_code=200,
                kind="call",
                cost_charged_micro=1000,
                created_at=today,
            )
        )
        await db.commit()
    cached_resp = (
        await clients.get(f"/orgs/{org_id}/wrapped", params={"scope": "team"})
    ).json()
    assert cached_resp["totals"]["calls"] == 16


async def test_hit_rate_threshold_20(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    async with session_maker() as db:
        db.add_all(
            [
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="apollo.people.enrich",
                    endpoint_id="apollo.people.enrich",
                    provider="apollo",
                    credential_tier="platform",
                    method="POST",
                    path="/match",
                    status_code=200,
                    kind="call",
                    hit=(i < 14),
                    cost_charged_micro=1000,
                    created_at=now,
                )
                for i in range(19)
            ]
        )
        await db.commit()

    # 19 evaluable calls -> hit_rate must be None.
    async with session_maker() as db:
        org_row = await db.get(Org, org_id)
        rep19 = await wrapped_app.get_org_wrapped(
            db, org_row, scope="team", use_cache=False
        )
        assert rep19["routing"]["hit_rate"] is None

        # 20th evaluable call (hit=True) -> 15/20 = 0.75.
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/match",
                status_code=200,
                kind="call",
                hit=True,
                cost_charged_micro=1000,
                created_at=now,
            )
        )
        await db.commit()
        rep20 = await wrapped_app.get_org_wrapped(
            db, org_row, scope="team", use_cache=False
        )
        assert rep20["routing"]["hit_rate"] == 0.75


async def test_real_provider_plans_savings_math_including_null_providers(
    clients: AsyncClient,
):
    plans = wrapped_app.load_provider_plans()
    assert len(plans) == 41
    assert sum(1 for p in plans.values() if p["entry_plan_usd_month"] is not None) == 26
    assert sum(1 for p in plans.values() if p["entry_plan_usd_month"] is None) == 15

    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    async with session_maker() as db:
        db.add_all(
            [
                # Priced platform-tier providers: apollo ($49) + lusha ($49.9) + firecrawl ($19) = $117.90/mo.
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="apollo.people.enrich",
                    endpoint_id="apollo.people.enrich",
                    provider="apollo",
                    credential_tier="platform",
                    method="POST",
                    path="/match",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=10_000,
                    created_at=now,
                ),
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="lusha.people.enrich",
                    endpoint_id="lusha.people.enrich",
                    provider="lusha",
                    credential_tier="platform",
                    method="GET",
                    path="/person",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=20_000,
                    created_at=now,
                ),
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="firecrawl.web.scrape",
                    endpoint_id="firecrawl.web.scrape",
                    provider="firecrawl",
                    credential_tier="platform",
                    method="POST",
                    path="/scrape",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=5_000,
                    created_at=now,
                ),
                # Null-priced platform-tier providers: crustdata (null) and exa (null) - must never be guessed.
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="crustdata.people.search",
                    endpoint_id="crustdata.people.search",
                    provider="crustdata",
                    credential_tier="platform",
                    method="POST",
                    path="/search",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=15_000,
                    created_at=now,
                ),
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="exa.web.search",
                    endpoint_id="exa.web.search",
                    provider="exa",
                    credential_tier="platform",
                    method="POST",
                    path="/search",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=4_000,
                    created_at=now,
                ),
                # Own-key call to hunter ($49): must NOT count as an avoided subscription.
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="hunter.email.find",
                    endpoint_id="hunter.email.find",
                    provider="hunter",
                    credential_tier="credential",
                    method="GET",
                    path="/email-finder",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=0,
                    created_at=now,
                ),
                # Routed call to treg.people.email.find settled at $0.001 (below capability median).
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="treg.people.email.find",
                    endpoint_id="treg.people.email.find",
                    provider="treg",
                    credential_tier="routed",
                    method="POST",
                    path="/people.email.find",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=1_000,
                    created_at=now,
                ),
            ]
        )
        await db.commit()

    body = (await clients.get(f"/orgs/{org_id}/wrapped")).json()
    savings = body["savings"]
    assert savings["subscriptions_avoided_usd_month"] == 117.9
    assert savings["priced_providers_count"] == 3
    assert savings["unpriced_providers_count"] == 2
    assert savings["keys_consolidated"] == 5
    assert savings["verified_date"] == "2026-12-08"
    assert savings["routing_cheapest_first_saved_usd"] > 0.0

    by_prov = {row["provider"]: row for row in savings["itemized"]}
    assert "hunter" not in by_prov
    assert by_prov["apollo"]["entry_plan_usd_month"] == 49.0
    assert by_prov["apollo"]["source_url"] == "https://www.apollo.io/pricing"
    assert by_prov["apollo"]["plan_name"] == "Basic"
    assert by_prov["crustdata"]["entry_plan_usd_month"] is None
    assert by_prov["exa"]["entry_plan_usd_month"] is None


async def test_share_hide_spend_anonymous_and_wall_dedupe(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    async with session_maker() as db:
        db.add(
            LedgerEntry(
                id=new_id(),
                org_id=org_id,
                kind="settle",
                amount_micro=-123_456,
                created_at=now,
            )
        )
        db.add_all(
            [
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="apollo.people.enrich",
                    endpoint_id="apollo.people.enrich",
                    provider="apollo",
                    credential_tier="platform",
                    method="POST",
                    path="/match",
                    status_code=200,
                    kind="call",
                    client="claude-code",
                    cost_charged_micro=123_456,
                    created_at=now,
                ),
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="crustdata.people.search",
                    endpoint_id="crustdata.people.search",
                    provider="crustdata",
                    credential_tier="platform",
                    method="POST",
                    path="/search",
                    status_code=200,
                    kind="call",
                    client="claude-code",
                    cost_charged_micro=0,
                    created_at=now,
                ),
            ]
        )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")

    # 1. Private by default (show_on_wall=False) with hide_spend=True + bogus client fields ignored.
    res = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": False,
            "calls": 999_999,
            "display_name": "Forged Name",
            "total_spend_usd": 9999,
        },
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    token = payload["token"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{12}", token)
    assert payload["show_on_wall"] is False

    # Public wall must remain empty when show_on_wall=False.
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        assert (await anon.get("/wrapped/wall.json")).json() == {"rows": []}
        snap_resp = await anon.get(f"/wrapped/share/{token}.json")
        assert snap_resp.status_code == 200
        snap = snap_resp.json()

    # Client-supplied metrics and labels must be ignored.
    assert snap["totals"]["calls"] == 2
    assert snap["display_name"] != "Forged Name"

    # Complete omission of all spend/cost/USD/micro/savings/ratio fields under hide_spend=True.
    all_keys = _collect_keys(snap)
    forbidden_keys = [
        k
        for k in all_keys
        if re.search(
            r"(spend|cost|usd|micro|topup|grant|price|saving|saved|roi|multiplier)",
            k,
            re.I,
        )
        and k
        not in {
            "hide_spend",
            "savings",
            "priced_providers_count",
            "unpriced_providers_count",
            "first_vs_peak_multiplier",
        }
    ]
    assert forbidden_keys == [], forbidden_keys
    raw_json = json.dumps(snap)
    assert "tim@superdesign.dev" not in raw_json
    assert "123456" not in raw_json
    assert snap["hide_spend"] is True
    assert snap["savings"]["keys_consolidated"] == 2
    assert snap["savings"]["priced_providers_count"] == 1
    assert snap["savings"]["unpriced_providers_count"] == 1
    assert "savings_pct" not in snap["savings"]
    assert snap["archetype"]["title"]

    # 2. Rename org to a real team name, then verify anonymous redaction hides it completely.
    async with session_maker() as db:
        org_row = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
        org_row.name = "SuperDesign Labs"
        db.add(org_row)
        await db.commit()

    anon_res = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": False,
            "anonymous": True,
            "show_on_wall": True,
        },
    )
    assert anon_res.status_code == 200, anon_res.text
    anon_token = anon_res.json()["token"]
    anon_snap = (await clients.get(f"/wrapped/share/{anon_token}.json")).json()
    assert anon_snap["display_name"] == "Anonymous Builder"
    assert anon_snap["identity"]["org_name"] == "Anonymous Builder"
    assert "org_slug" not in anon_snap["identity"]
    assert "SuperDesign Labs" not in json.dumps(anon_snap)
    assert "tim@superdesign.dev" not in json.dumps(anon_snap)
    assert anon_snap["totals"]["total_spend_micro"] == 123_456

    # Wall now has 1 opt-in entry.
    wall1 = (await clients.get("/wrapped/wall.json")).json()["rows"]
    assert len(wall1) == 1
    assert anon_token not in json.dumps(wall1)
    assert wall1[0]["display_name"] == "Anonymous Builder"

    # 3. Re-sharing the same (org_id, scope="team") with show_on_wall=True replaces/dedupes the entry.
    res2 = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": True,
        },
    )
    assert res2.status_code == 200
    token2 = res2.json()["token"]
    wall2 = (await clients.get("/wrapped/wall.json")).json()["rows"]
    assert len(wall2) == 1
    assert token2 not in json.dumps(wall2)
    assert wall2[0]["display_name"] == "Anonymous Builder"
    assert "SuperDesign Labs" not in json.dumps(wall2)
    assert res2.json()["snapshot"]["display_name"] == "SuperDesign Labs"
    async with session_maker() as db:
        assert not (await db.get(WrappedShare, anon_token)).show_on_wall
        assert (await db.get(WrappedShare, token2)).show_on_wall
    assert "total_spend_usd" not in wall2[0]
    assert "subscriptions_avoided_usd_month" not in wall2[0]

    # 4. Sharing scope="me" for the same org adds a separate wall entry (deduped per (org_id, scope)).
    res_me = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "me",
            "hide_spend": True,
            "anonymous": True,
            "show_on_wall": True,
        },
    )
    assert res_me.status_code == 200
    wall3 = (await clients.get("/wrapped/wall.json")).json()["rows"]
    assert len(wall3) == 2
    assert all(set(r) == {"display_name", "archetype", "call_band"} for r in wall3)


async def test_wrapped_og_tags_evergreen_3x2_and_xss_safe(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # Give the org an HTML/script-laden name to verify sanitization + HTML escaping in OG tags.
    async with session_maker() as db:
        org_row = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
        org_row.name = 'Acme <script>alert("x")</script> & Labs'
        db.add(org_row)
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/match",
                status_code=200,
                kind="call",
                cost_charged_micro=5000,
                created_at=now,
            )
        )
        await db.commit()

    # OG image asset is served at /media/og/wrapped.jpg as a valid 1200x800 JPEG.
    og_img = await clients.get("/media/og/wrapped.jpg")
    assert og_img.status_code == 200
    assert og_img.headers["content-type"].startswith("image/jpeg")
    with Image.open(io.BytesIO(og_img.content)) as im:
        assert im.format == "JPEG"
        assert im.size == (1200, 800)

    # Default /wrapped page: Light Editorial UI, evergreen title, 1200x800 OG/Twitter image tags,
    # hide_spend defaulting to false, wall defaulting to false, no "2026", no em-dash.
    base_page = (await clients.get("/wrapped")).text
    assert "<title>Treg Wrapped</title>" in base_page
    assert '<meta property="og:title" content="Treg Wrapped"/>' in base_page
    assert '<meta property="og:image:width" content="1200"/>' in base_page
    assert '<meta property="og:image:height" content="800"/>' in base_page
    assert '/media/og/wrapped.jpg"/>' in base_page
    assert (
        '<meta name="twitter:image" content="' in base_page
        and '/media/og/wrapped.jpg"/>' in base_page
    )
    assert "How we count savings" in base_page
    assert "hide_spend: false" in base_page
    assert "var wall = false;" in base_page
    assert "2026" not in base_page
    assert "\u2014" not in base_page

    await _browser_login(clients, "tim@superdesign.dev")
    sh = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert sh.status_code == 200, sh.text
    token = sh.json()["token"]

    shared_page = (await clients.get("/wrapped", params={"s": token})).text
    assert "<script>alert" not in shared_page
    assert "&amp;" in shared_page
    assert "<title>Treg Wrapped</title>" not in shared_page
    assert '<meta property="og:title" content="Treg Wrapped"/>' not in shared_page
    assert (
        '<meta property="og:description" content="Your all-time API usage, agent stack, and subscriptions avoided on treg."/>'
        not in shared_page
    )
    assert (
        '<meta property="og:url" content="' in shared_page
        and f'/wrapped?s={token}"/>' in shared_page
    )
    assert '<meta property="og:image:width" content="1200"/>' in shared_page
    assert '<meta property="og:image:height" content="800"/>' in shared_page
    assert f'/wrapped/og/{token}.png"/>' in shared_page
    assert (
        '<meta property="og:image" content="' in shared_page
        and f'/wrapped/og/{token}.png"/>' in shared_page
    )
    assert (
        '<meta name="twitter:image" content="' in shared_page
        and f'/wrapped/og/{token}.png"/>' in shared_page
    )
    assert "/media/og/wrapped.jpg" not in shared_page
    assert "Treg Wrapped" in shared_page
    assert "2026" not in shared_page
    assert "\u2014" not in shared_page

    # Malicious `?s=` query parameter falls back safely to default OG image with zero raw reflection.
    xss_page = (
        await clients.get("/wrapped", params={"s": "<script>alert(1)</script>"})
    ).text
    assert "<title>Treg Wrapped</title>" in xss_page
    assert '/media/og/wrapped.jpg"/>' in xss_page
    assert "<script>alert(1)</script>" not in xss_page


async def test_share_rate_limiting_and_same_origin(clients: AsyncClient, monkeypatch):
    org = await _default_org(clients)
    org_id = org["id"]
    await _browser_login(clients, "tim@superdesign.dev")

    # Cross-origin POST is rejected with 403.
    cross = await clients.post(
        "/wrapped/share",
        headers={"Origin": "https://evil.example"},
        json={"org_id": org_id, "scope": "team"},
    )
    assert cross.status_code == 403

    # Sliding-window rate limit enforced via ratestore.
    monkeypatch.setattr(wrapped_app, "SHARE_RATE_USER_LIMIT", 2)
    r1 = await clients.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
    r2 = await clients.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
    r3 = await clients.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429


@pytest.mark.parametrize(
    ("kwargs", "expected_title"),
    [
        (
            dict(
                has_activity=True,
                calls=100,
                distinct_providers=10,
                agents=[{"client": "direct-api", "calls": 100}],
                hourly_utc=[0] * 12 + [100] + [0] * 11,
                cached_hits=0,
                routed_calls=0,
                routing_saved_usd=0.0,
                talent_calls=10,
                lead_calls=20,
                signal_calls=20,
                research_calls=20,
            ),
            "The Polyglot",
        ),
        (
            dict(
                has_activity=True,
                calls=50,
                distinct_providers=3,
                agents=[
                    {"client": "claude-code", "calls": 20},
                    {"client": "codex", "calls": 20},
                    {"client": "cursor", "calls": 10},
                ],
                hourly_utc=[0] * 12 + [50] + [0] * 11,
                cached_hits=0,
                routed_calls=0,
                routing_saved_usd=0.0,
                talent_calls=0,
                lead_calls=50,
                signal_calls=0,
                research_calls=0,
            ),
            "The Agent Fleet Commander",
        ),
        (
            dict(
                has_activity=True,
                calls=20,
                distinct_providers=2,
                agents=[{"client": "claude-code", "calls": 20}],
                hourly_utc=[10, 5, 0, 0, 0, 0] + [0] * 16 + [5, 0],
                cached_hits=0,
                routed_calls=0,
                routing_saved_usd=0.0,
                talent_calls=0,
                lead_calls=20,
                signal_calls=0,
                research_calls=0,
            ),
            "The Night Owl Orchestrator",
        ),
        (
            dict(
                has_activity=True,
                calls=20,
                distinct_providers=2,
                agents=[{"client": "claude-code", "calls": 20}],
                hourly_utc=[0] * 12 + [20] + [0] * 11,
                cached_hits=0,
                routed_calls=0,
                routing_saved_usd=0.0,
                talent_calls=12,
                lead_calls=4,
                signal_calls=0,
                research_calls=4,
            ),
            "The Talent Scout",
        ),
        (
            dict(
                has_activity=True,
                calls=20,
                distinct_providers=2,
                agents=[{"client": "claude-code", "calls": 20}],
                hourly_utc=[0] * 12 + [20] + [0] * 11,
                cached_hits=0,
                routed_calls=0,
                routing_saved_usd=0.0,
                talent_calls=0,
                lead_calls=15,
                signal_calls=0,
                research_calls=5,
            ),
            "The Lead Machine",
        ),
        (
            dict(
                has_activity=True,
                calls=20,
                distinct_providers=2,
                agents=[{"client": "claude-code", "calls": 20}],
                hourly_utc=[0] * 12 + [20] + [0] * 11,
                cached_hits=0,
                routed_calls=0,
                routing_saved_usd=0.0,
                talent_calls=0,
                lead_calls=0,
                signal_calls=15,
                research_calls=5,
            ),
            "The Signal Hunter",
        ),
        (
            dict(
                has_activity=True,
                calls=20,
                distinct_providers=2,
                agents=[{"client": "claude-code", "calls": 20}],
                hourly_utc=[0] * 12 + [20] + [0] * 11,
                cached_hits=0,
                routed_calls=0,
                routing_saved_usd=0.0,
                talent_calls=0,
                lead_calls=0,
                signal_calls=0,
                research_calls=15,
            ),
            "The Deep Researcher",
        ),
        (
            dict(
                has_activity=True,
                calls=20,
                distinct_providers=2,
                agents=[{"client": "claude-code", "calls": 20}],
                hourly_utc=[0] * 12 + [20] + [0] * 11,
                cached_hits=10,
                routed_calls=8,
                routing_saved_usd=0.5,
                talent_calls=0,
                lead_calls=0,
                signal_calls=0,
                research_calls=0,
            ),
            "The Penny Pincher",
        ),
    ],
)
def test_all_eight_archetypes_reachable_and_clean(kwargs: dict, expected_title: str):
    out = wrapped_app.classify_archetype(**kwargs)
    assert out["title"] == expected_title
    assert out["id"]
    assert out["tagline"] and "\u2014" not in out["tagline"]
    assert out["proof_stat"] and "\u2014" not in out["proof_stat"]
    assert "$" not in out["proof_stat"]


async def test_share_reserved_meta_keys_not_exposed_and_wall_has_no_org_id(
    clients: AsyncClient,
):
    org = await _default_org(clients)
    org_id = org["id"]
    await _browser_login(clients, "tim@superdesign.dev")

    res = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": True,
            "show_on_wall": True,
        },
    )
    assert res.status_code == 200, res.text
    token = res.json()["token"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        assert (await anon.get(f"/wrapped/share/{token}.json")).status_code == 200
        assert (await anon.get("/wrapped/share/_wall_dedupe.json")).status_code == 404
        assert (await anon.get("/wrapped/share/_wall.json")).status_code == 404
        wall = (await anon.get("/wrapped/wall.json")).json()
        assert len(wall["rows"]) == 1
        assert "org_id" not in _collect_keys(wall)
        assert f"{org_id}:team" not in json.dumps(wall)

    async with session_maker() as db:
        row = await db.get(WrappedShare, token)
        assert row.org_id == org_id and row.created_by_user_id
        row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=1
        )
        await db.commit()
    assert (await clients.get(f"/wrapped/share/{token}.json")).status_code == 404
    assert (await clients.get("/wrapped/wall.json")).json() == {"rows": []}


async def test_share_enforces_sso_public_demo_and_suspension(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]

    # Invite a non-owner member and an admin into the org.
    inv_member = await clients.post(
        f"/orgs/{org_id}/invites",
        json={"email": "sso-member@example.test", "role": "member"},
    )
    inv_admin = await clients.post(
        f"/orgs/{org_id}/invites",
        json={"email": "demo-admin@example.test", "role": "admin"},
    )
    assert inv_member.status_code == 200 and inv_admin.status_code == 200

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as member_cli:
        ms = await verified_signup(
            member_cli, json={"email": "sso-member@example.test"}
        )
        member_cli.headers["X-Treg-Token"] = ms.json()["token"]
        assert (
            await member_cli.post(
                "/invites/accept", json={"code": inv_member.json()["code"]}
            )
        ).status_code == 200

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as admin_cli:
        ad = await verified_signup(admin_cli, json={"email": "demo-admin@example.test"})
        admin_cli.headers["X-Treg-Token"] = ad.json()["token"]
        assert (
            await admin_cli.post(
                "/invites/accept", json={"code": inv_admin.json()["code"]}
            )
        ).status_code == 200

    async with session_maker() as db:
        member_user = (
            await db.execute(
                select(User).where(User.email == "sso-member@example.test")
            )
        ).scalar_one()
        admin_user = (
            await db.execute(
                select(User).where(User.email == "demo-admin@example.test")
            )
        ).scalar_one()
        owner_user = (
            await db.execute(select(User).where(User.email == "tim@superdesign.dev"))
        ).scalar_one()
        db.add(
            EnterpriseSSO(
                org_id=org_id, plan="sso", subscription_status="active", enforced=True
            )
        )
        await db.commit()
        member_id, member_tv = member_user.id, member_user.token_version
        admin_id, admin_tv = admin_user.id, admin_user.token_version
        owner_id, owner_tv = owner_user.id, owner_user.token_version

    # 1. Enforced SSO: non-owner with ordinary session -> 403.
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as cli:
        cli.cookies.set(
            "treg_session", sess.make_session(member_id, token_version=member_tv)
        )
        r = await cli.post("/wrapped/share", json={"org_id": org_id, "scope": "me"})
        assert r.status_code == 403
        assert "SSO" in r.json()["detail"]

        # Matching sso_org_id succeeds (200).
        cli.cookies.set(
            "treg_session",
            sess.make_session(member_id, token_version=member_tv, sso_org_id=org_id),
        )
        assert (
            await cli.post("/wrapped/share", json={"org_id": org_id, "scope": "me"})
        ).status_code == 200

        # Mismatched sso_org_id -> 403.
        cli.cookies.set(
            "treg_session",
            sess.make_session(
                member_id, token_version=member_tv, sso_org_id=org_id + 999
            ),
        )
        r_mismatch = await cli.post(
            "/wrapped/share", json={"org_id": org_id, "scope": "me"}
        )
        assert r_mismatch.status_code == 403
        assert "sign in separately" in r_mismatch.json()["detail"]

        # Owner with ordinary session (no sso_org_id) still succeeds (200).
        cli.cookies.set(
            "treg_session", sess.make_session(owner_id, token_version=owner_tv)
        )
        assert (
            await cli.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
        ).status_code == 200

    # 2. Public-demo lockdown: disable SSO, enable public_demo; non-admin -> 403, admin -> 200.
    async with session_maker() as db:
        ent = await db.get(EnterpriseSSO, org_id)
        ent.enforced = False
        org_row = await db.get(Org, org_id)
        org_row.public_demo = True
        db.add_all([ent, org_row])
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as cli:
        cli.cookies.set(
            "treg_session", sess.make_session(member_id, token_version=member_tv)
        )
        r_demo = await cli.post(
            "/wrapped/share", json={"org_id": org_id, "scope": "me"}
        )
        assert r_demo.status_code == 403
        assert "public demo" in r_demo.json()["detail"]

        cli.cookies.set(
            "treg_session", sess.make_session(admin_id, token_version=admin_tv)
        )
        assert (
            await cli.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
        ).status_code == 200

    # 3. Suspended user -> 403, suspended org -> 403.
    async with session_maker() as db:
        org_row = await db.get(Org, org_id)
        org_row.public_demo = False
        ad_u = await db.get(User, admin_id)
        ad_u.suspended = True
        db.add_all([org_row, ad_u])
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as cli:
        cli.cookies.set(
            "treg_session", sess.make_session(admin_id, token_version=admin_tv)
        )
        r_su = await cli.post(
            "/wrapped/share", json={"org_id": org_id, "scope": "team"}
        )
        assert r_su.status_code == 403
        assert "account suspended" in r_su.json()["detail"]

    async with session_maker() as db:
        org_row = await db.get(Org, org_id)
        org_row.suspended = True
        db.add(org_row)
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as cli:
        cli.cookies.set(
            "treg_session", sess.make_session(owner_id, token_version=owner_tv)
        )
        r_so = await cli.post(
            "/wrapped/share", json={"org_id": org_id, "scope": "team"}
        )
        assert r_so.status_code == 403
        assert "org suspended" in r_so.json()["detail"]


def test_wrapped_html_enforces_https_on_methodology_source_url():
    html = (
        Path(__file__).resolve().parents[1] / "src" / "treg" / "web" / "wrapped.html"
    ).read_text(encoding="utf-8")
    assert "typeof url === 'string' && /^https:\\/\\//i.test(url)" in html
    assert 'rel="noopener noreferrer"' in html
    assert "\u2014" not in html
    assert "\u2013" not in html
    assert "2026" not in html


def test_wrapped_html_quick_polish_bundle():
    html = (
        Path(__file__).resolve().parents[1] / "src" / "treg" / "web" / "wrapped.html"
    ).read_text(encoding="utf-8")
    # 1. Compact cardwrap with internal 1200x800 DOM + 2x export.
    assert 'class="cardwrap"' in html
    assert "width: 1200px; height: 800px;" in html
    assert "pixelRatio: 2" in html
    # 2. Inline sign-in modal + signin-sso.js.
    assert 'id="signin-scrim"' in html
    assert "<h3>Sign in to unwrap yours</h3>" in html
    assert "<p>Your all-time treg activity, built from your own calls</p>" in html
    assert '<script src="/media/signin-sso.js" defer></script>' in html
    assert "/auth/email/start" in html and "/auth/email/verify" in html
    # 3. 600ms reveal + reduced-motion guard + Replay button + all 8 archetype accent tints.
    assert "@media (prefers-reduced-motion: reduce)" in html
    assert 'id="replayReveal"' in html
    for arch_id in (
        "polyglot",
        "lead_machine",
        "night_owl",
        "penny_pincher",
        "agent_fleet",
        "signal_hunter",
        "talent_scout",
        "deep_researcher",
    ):
        assert f'data-arch="{arch_id}"' in html
    # 4. Inline vendor receipt section.
    assert "Subscriptions you skipped" in html
    assert "receiptSec" in html
    # 5. Agent copy-prompt CTA + live X post preview + flagship Event Hero, 6 chapters, viral pack.
    assert 'id="agent"' in html
    assert 'id="copyPrompt"' in html
    assert "set up treg - " in html
    assert "Unwrap yours in 60 seconds (3 calls, ~$0.01)" in html
    assert 'id="xPreview"' in html
    assert 'id="xPreviewText"' in html
    assert 'id="act0"' in html
    assert 'id="chapRail"' in html
    for ch_id in (
        "ch-origin",
        "ch-scale",
        "ch-stack",
        "ch-agents",
        "ch-rhythm",
        "ch-savings",
        "climax",
        "ch-card",
    ):
        assert f'id="{ch_id}"' in html
    assert 'id="toneSeg"' in html
    assert 'data-tone="casual"' in html and 'data-tone="receipt"' in html
    assert 'id="copyLinkedIn"' in html
    assert 'id="tTagVendors"' in html
    assert 'id="wallTabs"' in html
    assert 'data-sort="newest"' in html and 'data-sort="activity"' in html
    for slug, handle in (
        ("apollo", "@useapolloio"),
        ("exa", "@ExaAILabs"),
        ("crustdata", "@crustdata"),
        ("firecrawl", "@firecrawl"),
        ("lusha", "@LushaData"),
    ):
        assert f"'{handle}'" in html or f'"{handle}"' in html, slug
    # Home-v2 typography, Beat 1 routing showcase, & brand assets (Geist + Geist Mono + self-hosted TregPixel, zero Inter).
    assert (
        "family=Geist:wght@300..600&family=Geist+Mono:wght@400;500&display=swap" in html
    )
    assert "font-family: TregPixel" in html
    assert "/media/home-v2/fonts/GeistPixel-400.woff2" in html
    assert "/media/home-v2/logos/treg.svg" in html
    assert (
        "scale-orbit" in html
        and "scale-wires" in html
        and "scale-dock" in html
        and "scale-bar" in html
        and "scaleFocus" in html
    )
    assert (
        "origin-card" in html
        and "origin-arc" in html
        and "01 Start" in html
        and "06 Savings" in html
    )
    assert (
        "bar-track" in html
        and "bar-fill" in html
        and "bar-tip" in html
        and "barSweep" in html
        and "stackStage" in html
    )
    assert "family=Inter" not in html
    assert "'Inter'" not in html and '"Inter"' not in html
    # Zero em-dashes, zero en-dashes, zero "2026", zero "unlock", zero "zsh.".
    assert "\u2014" not in html
    assert "\u2013" not in html
    assert "2026" not in html
    assert "unlock" not in html.lower()
    assert "zsh." not in html.lower()


async def test_dynamic_og_png_endpoint_and_privacy(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    async with session_maker() as db:
        org_row = await db.get(Org, org_id)
        org_row.name = "Northwind Labs"
        db.add(org_row)
        db.add_all(
            [
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="apollo.people.enrich",
                    endpoint_id="apollo.people.enrich",
                    provider="apollo",
                    credential_tier="platform",
                    method="POST",
                    path="/match",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=5000,
                    created_at=now,
                ),
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="diffbot.extract",
                    endpoint_id="diffbot.extract",
                    provider="diffbot",
                    credential_tier="platform",
                    method="GET",
                    path="/extract",
                    status_code=200,
                    kind="call",
                    cost_charged_micro=8000,
                    created_at=now,
                ),
            ]
        )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")

    # 1. Public share with spend visible.
    r_vis = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": False,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert r_vis.status_code == 200, r_vis.text
    tok_vis = r_vis.json()["token"]
    model_vis = wrapped_app.build_og_render_model(r_vis.json()["snapshot"])
    assert model_vis["display_label"] == "Northwind Labs"
    assert any("$" in m["value"] for m in model_vis["metrics"])

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        og_vis = await anon.get(f"/wrapped/og/{tok_vis}.png")
        assert og_vis.status_code == 200
        assert og_vis.headers["content-type"] == "image/png"
        assert og_vis.headers["cache-control"] == "no-store"
        assert "immutable" not in og_vis.headers["cache-control"]
        with Image.open(io.BytesIO(og_vis.content)) as im:
            assert im.format == "PNG"
            assert im.size == (1200, 800)

        # 404 on unknown, malformed, and reserved keys.
        assert (await anon.get("/wrapped/og/NoSuchTok123.png")).status_code == 404
        assert (await anon.get("/wrapped/og/bad!.png")).status_code == 404
        assert (await anon.get("/wrapped/og/_wall_dedupe.png")).status_code == 404
        assert (await anon.get("/wrapped/og/_wall.png")).status_code == 404

    # 2. Private hide_spend=True + anonymous=True share: zero '$' anywhere in OG model + Anonymous Builder.
    r_hid = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": True,
            "show_on_wall": False,
        },
    )
    assert r_hid.status_code == 200, r_hid.text
    tok_hid = r_hid.json()["token"]
    model_hid = wrapped_app.build_og_render_model(r_hid.json()["snapshot"])
    assert model_hid["display_label"] == "Anonymous Builder"
    assert "Northwind Labs" not in json.dumps(model_hid)
    assert "$" not in json.dumps(model_hid)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        og_hid = await anon.get(f"/wrapped/og/{tok_hid}.png")
        assert og_hid.status_code == 200
        with Image.open(io.BytesIO(og_hid.content)) as im:
            assert im.format == "PNG"
            assert im.size == (1200, 800)


async def test_wall_leaderboard_sorts_and_wall_rank_response(clients: AsyncClient):
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    async def _prepare_share(
        email: str, name: str, providers: list[str], *, hide_spend: bool
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://registry"
        ) as cli:
            s = await verified_signup(cli, json={"email": email})
            assert s.status_code == 200, s.text
            cli.headers["X-Treg-Token"] = s.json()["token"]
            org = await _default_org(cli)
            oid = org["id"]
            async with session_maker() as db:
                row = await db.get(Org, oid)
                row.name = name
                db.add(row)
                for p in providers:
                    db.add(
                        CallRecord(
                            org_id=oid,
                            user_email=email,
                            tool_name=f"{p}.ep",
                            endpoint_id=f"{p}.ep",
                            provider=p,
                            credential_tier="platform",
                            method="GET",
                            path="/x",
                            status_code=200,
                            kind="call",
                            cost_charged_micro=1000,
                            created_at=now,
                        )
                    )
                await db.commit()
            await _browser_login(cli, email)
            return cli.cookies.get("treg_session"), {
                "org_id": oid,
                "scope": "team",
                "hide_spend": hide_spend,
                "anonymous": False,
                "show_on_wall": True,
            }

    async def publish(cookie, body):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://registry"
        ) as cli:
            cli.cookies.set("treg_session", cookie)
            response = await cli.post("/wrapped/share", json=body)
            assert response.status_code == 200, response.text
            return response.json()

    requests = [
        await _prepare_share(
            "wall-a@example.test", "Alpha Stack", ["apollo"] * 123, hide_spend=False
        ),
        await _prepare_share(
            "wall-b@example.test", "Beta Stack", ["firecrawl"], hide_spend=False
        ),
        await _prepare_share(
            "wall-c@example.test", "Gamma Stack", ["diffbot"] * 110, hide_spend=True
        ),
    ]
    a, b, c = await asyncio.gather(*(publish(*request) for request in requests))
    assert all("activity_rank" in item["wall_rank"] for item in (a, b, c))
    assert a["snapshot"]["totals"]["calls"] == 123
    assert a["snapshot"]["display_name"] == "Alpha Stack"
    assert a["snapshot"]["savings"]["subscriptions_avoided_usd_month"] == 49
    wrapped_app.reset_caches()
    async with session_maker() as db:
        stored = (
            (
                await db.execute(
                    select(WrappedShare).order_by(
                        WrappedShare.created_at.desc(), WrappedShare.token.desc()
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {r.token for r in stored} == {item["token"] for item in (a, b, c)}
        assert all(r.snapshot["token"] == r.token for r in stored)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        for mode in ("newest", "saved", "invalid_sort", "activity"):
            response = await anon.get("/wrapped/wall.json", params={"sort": mode})
            assert response.headers["cache-control"] == "no-store"
            rows = response.json()["rows"]
            assert len(rows) == 3
            expected = (
                stored
                if mode != "activity"
                else sorted(stored, key=lambda r: -r.activity_band)
            )
            assert rows == [
                {
                    "display_name": "Anonymous Builder",
                    "archetype": {"title": r.archetype_title},
                    "call_band": "100+"
                    if r.snapshot["totals"]["calls"] >= 100
                    else "Under 100",
                }
                for r in expected
            ]
            for private in (
                "$",
                "usd",
                "123",
                "110",
                "Stack",
                "example.test",
                a["token"],
                b["token"],
                c["token"],
            ):
                assert private not in response.text
        assert len((await anon.get("/wrapped/wall.json?limit=1")).json()["rows"]) == 1


async def test_wrapped_shares_have_an_indexed_team_without_a_foreign_key(clients):
    def check_schema(conn):
        schema = inspect(conn)
        assert schema.get_foreign_keys("wrapped_shares") == []
        indexes = {
            i["name"]: i["column_names"] for i in schema.get_indexes("wrapped_shares")
        }
        assert indexes["ix_wrapped_shares_org"] == ["org_id", "scope"]

    async with session_maker() as db:
        await (await db.connection()).run_sync(check_schema)


async def test_team_deletion_clears_five_thousand_shares(clients):
    org_id = (await _default_org(clients))["id"]
    count = (
        select(func.count())
        .select_from(WrappedShare)
        .where(WrappedShare.org_id == org_id)
    )
    async with session_maker() as db:
        owner = (
            await db.execute(
                select(Membership.user_id).where(
                    Membership.org_id == org_id, Membership.role == "owner"
                )
            )
        ).scalar_one()
        expires = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
        await db.execute(
            WrappedShare.__table__.insert(),
            [
                dict(
                    token=f"share-{i}",
                    org_id=org_id,
                    created_by_user_id=owner,
                    scope="team",
                    snapshot={},
                    archetype_title="Builder",
                    activity_band=0,
                    expires_at=expires,
                )
                for i in range(5_000)
            ],
        )
        await db.commit()
        assert (await db.execute(count)).scalar_one() == 5_000
        await teams.cascade_delete_org(await db.get(Org, org_id), db)
        await db.commit()
    async with session_maker() as db:
        assert await db.get(Org, org_id) is None
        assert (await db.execute(count)).scalar_one() == 0


async def test_org_delete_removes_private_revoked_and_listed_shares(
    clients: AsyncClient,
):
    org = await _default_org(clients)
    await _browser_login(clients, "tim@superdesign.dev")
    tokens = []
    for opt_in in (False, "false", True):
        res = await clients.post(
            "/wrapped/share", json={"org_id": org["id"], "show_on_wall": opt_in}
        )
        assert res.status_code == 200
        assert res.json()["show_on_wall"] is (opt_in is True)
        tokens.append(res.json()["token"])
    assert (await clients.delete(f"/wrapped/share/{tokens[0]}")).status_code == 200
    async with session_maker() as db:
        revoked = await db.get(WrappedShare, tokens[0])
        assert revoked.revoked_at and revoked.snapshot == {}
    assert (await clients.get(f"/wrapped/og/{tokens[-1]}.png")).status_code == 200
    assert len((await clients.get("/wrapped/wall.json")).json()["rows"]) == 1
    gone = await clients.request(
        "DELETE",
        f"/orgs/{org['id']}",
        params={"confirm": org["slug"]},
        headers={"X-Treg-Org": org["slug"]},
    )
    assert gone.status_code == 200, gone.text
    assert (await clients.get("/wrapped/wall.json")).json() == {"rows": []}
    for token in tokens:
        assert (await clients.get(f"/wrapped/share/{token}.json")).status_code == 404
        assert (await clients.get(f"/wrapped/og/{token}.png")).status_code == 404
        assert (
            f"/wrapped/og/{token}.png"
            not in (await clients.get(f"/wrapped?s={token}")).text
        )
    async with session_maker() as db:
        assert not (
            await db.execute(
                select(WrappedShare).where(WrappedShare.org_id == org["id"])
            )
        ).all()


async def test_llms_txt_mentions_wrapped_without_year_or_dashes(clients: AsyncClient):
    llms = (await clients.get("/llms.txt")).text
    wrapped_lines = [line for line in llms.splitlines() if "/wrapped" in line]
    assert wrapped_lines, "expected /wrapped mention in /llms.txt"
    for line in wrapped_lines:
        assert "2026" not in line
        assert "\u2014" not in line
        assert "\u2013" not in line


async def test_journey_payload_population_and_hide_spend_privacy(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    day1 = (now - timedelta(days=20)).replace(
        hour=10, minute=15, second=0, microsecond=0
    )
    day3 = day1 + timedelta(days=2)
    day18 = day1 + timedelta(days=17)
    day19 = day1 + timedelta(days=18)
    day20 = day1 + timedelta(days=19)

    async with session_maker() as db:
        rows: list[CallRecord] = [
            # Earliest call: Day 1 at 10:15 UTC on exa via claude-code, 410ms, 200 OK, $0.003.
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="exa.search",
                endpoint_id="exa.search",
                provider="exa",
                credential_tier="platform",
                method="POST",
                path="/search",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=3_000,
                duration_ms=410,
                response_bytes=1200,
                created_at=day1,
            ),
            # Second call on Day 1 (same day -> day_one_calls == 2).
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/match",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=5_000,
                duration_ms=260,
                response_bytes=800,
                created_at=day1 + timedelta(hours=2),
            ),
            # Day 3 (within first 7 days): 3rd distinct provider -> first_week_providers == 3.
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="firecrawl.web.scrape",
                endpoint_id="firecrawl.web.scrape",
                provider="firecrawl",
                credential_tier="platform",
                method="POST",
                path="/scrape",
                status_code=200,
                kind="call",
                client="codex",
                cost_charged_micro=2_000,
                duration_ms=520,
                response_bytes=1500,
                created_at=day3,
            ),
            # 3-day streak ending on day20, with day20 peaking at 6 calls (3.0x Day 1).
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/match",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=5_000,
                created_at=day18,
            ),
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/match",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=5_000,
                created_at=day19,
            ),
        ]
        for i in range(6):
            rows.append(
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="crustdata.people.search",
                    endpoint_id="crustdata.people.search",
                    provider="crustdata",
                    credential_tier="platform",
                    method="POST",
                    path="/search",
                    status_code=200,
                    kind="call",
                    client="claude-code",
                    cost_charged_micro=4_000,
                    created_at=day20 + timedelta(minutes=i),
                )
            )
        db.add_all(rows)
        await db.commit()

    resp = await clients.get(f"/orgs/{org_id}/wrapped")
    assert resp.status_code == 200, resp.text
    journey = resp.json()["journey"]
    fc = journey["first_call"]
    assert fc is not None
    assert fc["timestamp"] == day1.isoformat() + "Z"
    assert fc["endpoint_id"] == "exa.search"
    assert fc["display_name"]
    assert fc["provider"] == "exa"
    assert fc["provider_name"] == "Exa"
    assert fc["logo"] == "/logos/exa.svg"
    assert fc["client"] == "claude-code"
    assert fc["client_display_name"] == "Claude Code"
    assert fc["cost_usd"] == 0.003
    assert fc["latency_ms"] == 410
    assert fc["status"] == 200

    assert journey["day_one_calls"] == 2
    assert journey["first_week_providers"] == 3
    assert journey["days_span"] == 20
    assert journey["first_vs_peak_multiplier"] == 3.0
    milestones = journey["milestones"]
    assert len(milestones) == 4
    assert milestones[0]["kind"] == "first_call"
    assert [m["date_iso"] for m in milestones] == sorted(
        m["date_iso"] for m in milestones
    )

    # Share sanitizer strips cost_usd when hide_spend=True and keeps it when hide_spend=False.
    await _browser_login(clients, "tim@superdesign.dev")
    sh_hidden = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert sh_hidden.status_code == 200, sh_hidden.text
    snap_hidden = sh_hidden.json()["snapshot"]
    assert "cost_usd" not in snap_hidden["journey"]["first_call"]
    assert snap_hidden["journey"]["first_call"]["endpoint_id"] == "exa.search"
    assert snap_hidden["journey"]["day_one_calls"] == 2

    sh_visible = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": False,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert sh_visible.status_code == 200, sh_visible.text
    assert sh_visible.json()["snapshot"]["journey"]["first_call"]["cost_usd"] == 0.003


async def test_journey_sparse_single_call_and_unknown_client(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    ts = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="exa.search",
                endpoint_id="exa.search",
                provider="exa",
                credential_tier="platform",
                method="POST",
                path="/search",
                status_code=200,
                kind="call",
                client="",
                cost_charged_micro=None,
                duration_ms=None,
                response_bytes=400,
                created_at=ts,
            )
        )
        await db.commit()

    resp = await clients.get(f"/orgs/{org_id}/wrapped")
    assert resp.status_code == 200, resp.text
    journey = resp.json()["journey"]
    fc = journey["first_call"]
    assert fc["timestamp"] == ts.isoformat() + "Z"
    assert fc["endpoint_id"] == "exa.search"
    assert fc["client"] is None
    assert fc["client_display_name"] is None
    assert fc["cost_usd"] is None
    assert fc["latency_ms"] is None
    assert fc["status"] == 200
    assert journey["day_one_calls"] == 1
    assert journey["first_week_providers"] == 1
    assert journey["days_span"] == 1
    assert journey["first_vs_peak_multiplier"] == 1.0
    assert len(journey["milestones"]) == 2
    assert journey["milestones"][0]["kind"] == "first_call"
    assert journey["milestones"][0]["detail"] == "1 call on day 1"


async def test_journey_scope_me_strictly_isolates_earliest_call_and_first_week(
    clients: AsyncClient,
):
    org = await _default_org(clients)
    org_id = org["id"]

    inv = await clients.post(
        f"/orgs/{org_id}/invites",
        json={"email": "user-b@example.test", "role": "member"},
    )
    assert inv.status_code == 200, inv.text
    inv_code = inv.json()["code"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as user_b:
        signup = await verified_signup(user_b, json={"email": "user-b@example.test"})
        assert signup.status_code == 200, signup.text
        user_b.headers["X-Treg-Token"] = signup.json()["token"]
        acc = await user_b.post("/invites/accept", json={"code": inv_code})
        assert acc.status_code == 200, acc.text
        user_b.headers["X-Treg-Token"] = acc.json()["token"]

        now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        a_day1 = now - timedelta(days=14)
        b_day1 = now - timedelta(days=3)
        b_day2 = now - timedelta(days=2)

        async with session_maker() as db:
            db.add_all(
                [
                    # User A (owner) made earlier calls on apollo and firecrawl.
                    CallRecord(
                        org_id=org_id,
                        user_email="tim@superdesign.dev",
                        tool_name="apollo.people.enrich",
                        endpoint_id="apollo.people.enrich",
                        provider="apollo",
                        credential_tier="platform",
                        method="POST",
                        path="/match",
                        status_code=200,
                        kind="call",
                        client="claude-code",
                        cost_charged_micro=9_000,
                        duration_ms=180,
                        created_at=a_day1,
                    ),
                    CallRecord(
                        org_id=org_id,
                        user_email="tim@superdesign.dev",
                        tool_name="firecrawl.web.scrape",
                        endpoint_id="firecrawl.web.scrape",
                        provider="firecrawl",
                        credential_tier="platform",
                        method="POST",
                        path="/scrape",
                        status_code=200,
                        kind="call",
                        client="claude-code",
                        cost_charged_micro=4_000,
                        duration_ms=220,
                        created_at=b_day1 + timedelta(hours=1),
                    ),
                    # User B's earliest call is later on exa, plus a second call on hunter within 7 days.
                    CallRecord(
                        org_id=org_id,
                        user_email="user-b@example.test",
                        tool_name="exa.search",
                        endpoint_id="exa.search",
                        provider="exa",
                        credential_tier="platform",
                        method="POST",
                        path="/search",
                        status_code=200,
                        kind="call",
                        client="cursor",
                        cost_charged_micro=2_000,
                        duration_ms=310,
                        created_at=b_day1,
                    ),
                    CallRecord(
                        org_id=org_id,
                        user_email="user-b@example.test",
                        tool_name="hunter.email.find",
                        endpoint_id="hunter.email.find",
                        provider="hunter",
                        credential_tier="platform",
                        method="GET",
                        path="/email-finder",
                        status_code=200,
                        kind="call",
                        client="cursor",
                        cost_charged_micro=1_000,
                        duration_ms=150,
                        created_at=b_day2,
                    ),
                ]
            )
            await db.commit()

        # User B's scope=me must see only User B's earliest call (exa) and 2 first-week providers (exa, hunter),
        # never User A's earlier apollo call or concurrent firecrawl call.
        resp_b = await user_b.get(f"/orgs/{org_id}/wrapped", params={"scope": "me"})
        assert resp_b.status_code == 200, resp_b.text
        jb = resp_b.json()["journey"]
        assert jb["first_call"]["endpoint_id"] == "exa.search"
        assert jb["first_call"]["provider"] == "exa"
        assert jb["first_call"]["client"] == "cursor"
        assert jb["first_call"]["timestamp"] == b_day1.isoformat() + "Z"
        assert jb["first_week_providers"] == 2
        assert jb["day_one_calls"] == 1
        assert jb["days_span"] == 2

    # Owner's scope=team still sees User A's earliest call (apollo) as team Call #1.
    resp_team = await clients.get(f"/orgs/{org_id}/wrapped", params={"scope": "team"})
    assert resp_team.status_code == 200, resp_team.text
    jt = resp_team.json()["journey"]
    assert jt["first_call"]["endpoint_id"] == "apollo.people.enrich"
    assert jt["first_call"]["provider"] == "apollo"
    assert jt["first_call"]["timestamp"] == a_day1.isoformat() + "Z"
    assert jt["first_week_providers"] == 1


# ---------- Security, Privacy, DB Load, and OG Concurrency Hardening Tests ----------


async def test_db_load_cache_reuse_singleflight_and_concurrency_gate(
    clients: AsyncClient, monkeypatch
):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/match",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=5000,
                created_at=now,
            )
        )
        await db.commit()

    calls = 0
    real_fetch = wrapped_app._fetch_wrapped_raw

    async def counting_fetch(db, oid, *, scope, user_email):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await real_fetch(db, oid, scope=scope, user_email=user_email)

    monkeypatch.setattr(wrapped_app, "_fetch_wrapped_raw", counting_fetch)

    # 1. Six concurrent GET /orgs/{org_id}/wrapped coalesce into 1 single DB fetch.
    results = await asyncio.gather(
        *[clients.get(f"/orgs/{org_id}/wrapped") for _ in range(6)]
    )
    assert all(r.status_code == 200 for r in results)
    assert calls == 1

    # 2. Second open and POST /wrapped/share both reuse the cached report (still 1 DB fetch total).
    r2 = await clients.get(f"/orgs/{org_id}/wrapped")
    assert r2.status_code == 200
    orig_token = clients.headers.get("X-Treg-Token")
    await _browser_login(clients, "tim@superdesign.dev")
    sh = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert sh.status_code == 200, sh.text
    assert calls == 1
    if orig_token:
        clients.headers["X-Treg-Token"] = orig_token

    # 3. Concurrency semaphore saturation returns 503 + Retry-After cleanly.
    wrapped_app.reset_caches()
    from treg.infra import kv

    kv._store = None

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fetch(db, oid, *, scope, user_email):
        started.set()
        await release.wait()
        return await real_fetch(db, oid, scope=scope, user_email=user_email)

    monkeypatch.setattr(wrapped_app, "_fetch_wrapped_raw", slow_fetch)
    monkeypatch.setattr(wrapped_app, "WRAPPED_DB_SLOTS", 1)
    monkeypatch.setattr(wrapped_app, "WRAPPED_DB_WAIT_S", 0.05)

    # Hold the 1 slot with scope=team; a concurrent scope=me request must get 503 + Retry-After.
    leader = asyncio.create_task(
        clients.get(f"/orgs/{org_id}/wrapped", params={"scope": "team"})
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    refused = await clients.get(f"/orgs/{org_id}/wrapped", params={"scope": "me"})
    assert refused.status_code == 503
    assert refused.headers.get("retry-after")
    release.set()
    leader_resp = await leader
    assert leader_resp.status_code == 200


async def test_per_org_share_rate_limit(clients: AsyncClient, monkeypatch):
    org = await _default_org(clients)
    org_id = org["id"]
    await _browser_login(clients, "tim@superdesign.dev")

    monkeypatch.setattr(wrapped_app, "SHARE_RATE_USER_LIMIT", 100)
    monkeypatch.setattr(wrapped_app, "SHARE_RATE_ORG_LIMIT", 2)

    assert (
        await clients.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
    ).status_code == 200
    assert (
        await clients.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
    ).status_code == 200
    r3 = await clients.post("/wrapped/share", json={"org_id": org_id, "scope": "team"})
    assert r3.status_code == 429


async def test_private_own_tool_and_agent_names_and_hide_top_endpoints_redacted_server_side(
    clients: AsyncClient,
):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    earlier = now - timedelta(days=3)

    async with session_maker() as db:
        org_row = await db.get(Org, org_id)
        org_row.name = "Stealth Corp"
        db.add(org_row)
        db.add_all(
            [
                # Earliest call: private own_tool with private agent name (must NEVER leak anywhere public!).
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="acme-secret-payroll-host.internal",
                    endpoint_id=None,
                    provider="acme-secret-payroll",
                    credential_tier="tool",
                    method="POST",
                    path="/v1/run-payroll",
                    status_code=200,
                    kind="call",
                    client="acme-internal-hr-bot",
                    cost_charged_micro=0,
                    duration_ms=120,
                    created_at=earlier,
                ),
                # Public catalog call with another private agent name.
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="apollo.people.enrich",
                    endpoint_id="apollo.people.enrich",
                    provider="apollo",
                    credential_tier="platform",
                    method="POST",
                    path="/match",
                    status_code=200,
                    kind="call",
                    client="secret-sales-daemon",
                    cost_charged_micro=5000,
                    duration_ms=200,
                    created_at=now,
                ),
            ]
        )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")

    # 1. Public share with anonymous=False, hide_top_endpoints=False: private own_tool & private agents still redacted!
    sh1 = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": False,
            "hide_top_endpoints": False,
            "anonymous": False,
            "show_on_wall": True,
        },
    )
    assert sh1.status_code == 200, sh1.text
    tok1 = sh1.json()["token"]
    snap1 = (await clients.get(f"/wrapped/share/{tok1}.json")).json()
    raw1 = json.dumps(snap1)
    for secret in (
        "acme-secret-payroll",
        "acme-secret-payroll-host.internal",
        "acme-internal-hr-bot",
        "secret-sales-daemon",
    ):
        assert secret not in raw1, f"leaked {secret}"

    # Own-tool calls bucketed cleanly under "Custom tools"; private agents folded under "Other client".
    prov_labels = {p["provider"]: p["display_name"] for p in snap1["top_providers"]}
    assert prov_labels.get("custom-tools") == "Custom tools"
    assert snap1["agents"][0]["client"] == "other"
    assert snap1["agents"][0]["display_name"] == "Other client"
    assert snap1["journey"]["first_call"]["provider_name"] == "Custom tools"
    assert snap1["journey"]["first_call"]["client"] is None
    assert snap1["journey"]["first_call"]["client_display_name"] is None

    # Check HTML OG meta, OG PNG render model, and Wall for zero leaks.
    og_html1 = (await clients.get("/wrapped", params={"s": tok1})).text
    og_model1 = wrapped_app.build_og_render_model(snap1)
    wall1 = (await clients.get("/wrapped/wall.json")).json()
    for surface in (og_html1, json.dumps(og_model1), json.dumps(wall1)):
        for secret in (
            "acme-secret-payroll",
            "acme-internal-hr-bot",
            "secret-sales-daemon",
        ):
            assert secret not in surface, f"leaked {secret}"

    # 2. Public share with hide_top_endpoints=True: endpoints & first_call endpoint completely absent server-side!
    sh2 = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "hide_top_endpoints": True,
            "anonymous": True,
            "show_on_wall": False,
        },
    )
    assert sh2.status_code == 200, sh2.text
    assert sh2.json()["hide_top_endpoints"] is True
    tok2 = sh2.json()["token"]
    snap2 = (await clients.get(f"/wrapped/share/{tok2}.json")).json()
    assert snap2["hide_top_endpoints"] is True
    assert "top_endpoints" not in snap2
    assert "top_tools" not in snap2
    assert "first_endpoint" not in snap2["identity"]
    assert "endpoint_id" not in snap2["journey"]["first_call"]
    assert "display_name" not in snap2["journey"]["first_call"]
    raw2 = json.dumps(snap2)
    assert "apollo.people.enrich" not in raw2
    assert "Stealth Corp" not in raw2


async def test_hide_spend_non_recoverability_adversarial(clients: AsyncClient):
    """Adversarial check: combining a hide_spend=True share with public provider_plans.json prices
    must yield zero spend dollars, savings dollars, savings %, multipliers, or price-ordered lists."""
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        db.add(
            LedgerEntry(
                id=new_id(),
                org_id=org_id,
                kind="settle",
                amount_micro=-4_200_000,
                created_at=now,
            )
        )
        # Diffbot ($299/mo, 1 call) vs Firecrawl ($19/mo, 5 calls) so price order != call-count order.
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="diffbot.extract",
                endpoint_id="diffbot.extract",
                provider="diffbot",
                credential_tier="platform",
                method="GET",
                path="/extract",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=1_000_000,
                created_at=now - timedelta(days=10),
            )
        )
        for i in range(5):
            db.add(
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name="firecrawl.scrape",
                    endpoint_id="firecrawl.scrape",
                    provider="firecrawl",
                    credential_tier="platform",
                    method="POST",
                    path="/scrape",
                    status_code=200,
                    kind="call",
                    client="claude-code",
                    cost_charged_micro=200_000,
                    created_at=now - timedelta(minutes=i),
                )
            )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")
    sh = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": True,
        },
    )
    assert sh.status_code == 200, sh.text
    tok = sh.json()["token"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        snap = (await anon.get(f"/wrapped/share/{tok}.json")).json()
        wall = (await anon.get("/wrapped/wall.json")).json()
        og_html = (await anon.get("/wrapped", params={"s": tok})).text

    # Zero spend/savings/ratio keys anywhere in snapshot or wall.
    for doc in (snap, wall):
        keys = _collect_keys(doc)
        bad = [
            k
            for k in keys
            if re.search(
                r"(spend|cost|usd|micro|topup|grant|price|saving|saved|roi|multiplier)",
                k,
                re.I,
            )
            and k
            not in {
                "hide_spend",
                "savings",
                "priced_providers_count",
                "unpriced_providers_count",
                "first_vs_peak_multiplier",
            }
        ]
        assert bad == [], bad

    assert "savings_pct" not in snap["savings"]
    assert "savings_pct" not in wall["rows"][0]
    # Itemized provider slugs & plan flags must be completely stripped under hide_spend=True
    # so subscriptions_avoided_usd_month cannot be summed from public provider_plans.json.
    assert snap["savings"]["itemized"] == []
    assert "has_monthly_plan" not in _collect_keys(snap)
    assert snap["savings"]["keys_consolidated"] == 2
    assert snap["savings"]["priced_providers_count"] == 2

    # OG HTML meta and OG PNG model contain zero '$' and zero '% saved'.
    og_model = wrapped_app.build_og_render_model(snap)
    assert "$" not in json.dumps(og_model)
    assert "saved" not in json.dumps(og_model).lower()
    og_title, og_desc = wrapped_app.share_og_meta(snap)
    assert "$" not in og_title and "$" not in og_desc
    assert "%" not in og_desc
    assert "$318" not in og_html and "$4.20" not in og_html

    # Frontend wrapped.html must never show savings_pct when hideSpend is ON.
    html = (
        Path(__file__).resolve().parents[1] / "src" / "treg" / "web" / "wrapped.html"
    ).read_text(encoding="utf-8")
    assert "saved vs subscriptions" not in html
    assert "below monthly plans" not in html
    assert "hide_top_endpoints: !!priv.hide_endpoints" in html


async def test_og_png_40_concurrent_off_loop_etag_and_rate_limit(
    clients: AsyncClient, monkeypatch
):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="apollo.people.enrich",
                endpoint_id="apollo.people.enrich",
                provider="apollo",
                credential_tier="platform",
                method="POST",
                path="/match",
                status_code=200,
                kind="call",
                cost_charged_micro=5000,
                created_at=now,
            )
        )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")
    sh = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert sh.status_code == 200
    tok = sh.json()["token"]

    render_count = 0
    real_render = wrapped_app.render_og_png

    def slow_render(snapshot):
        nonlocal render_count
        render_count += 1
        time.sleep(0.08)  # runs in worker thread via asyncio.to_thread
        return real_render(snapshot)

    monkeypatch.setattr(wrapped_app, "render_og_png", slow_render)
    monkeypatch.setattr(wrapped_app, "OG_RATE_IP_LIMIT", 100)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        # Fire 40 concurrent OG PNG requests alongside concurrent /meta probes.
        async def probe_meta():
            t0 = time.monotonic()
            r = await anon.get("/meta")
            return r.status_code, (time.monotonic() - t0)

        og_tasks = [anon.get(f"/wrapped/og/{tok}.png") for _ in range(40)]
        meta_tasks = [probe_meta() for _ in range(5)]
        all_res = await asyncio.gather(*og_tasks, *meta_tasks)
        og_res = all_res[:40]
        meta_res = all_res[40:]

        assert all(
            r.status_code == 200 and r.headers["content-type"] == "image/png"
            for r in og_res
        )
        # Singleflight + bounded LRU cache means 40 concurrent hits trigger ONLY 1 Pillow render!
        assert render_count == 1
        # Event loop was not stalled: /meta stayed fast while the 80ms Pillow render ran off-loop.
        assert all(code == 200 for code, _ in meta_res)
        assert min(dt for _, dt in meta_res) < 0.06
        etag = og_res[0].headers.get("etag")
        assert etag and etag.startswith('"') and etag.endswith('"')
        assert og_res[0].headers.get("x-content-type-options") == "nosniff"

        # Conditional GET with matching If-None-Match returns 304 Not Modified without re-rendering.
        r304 = await anon.get(f"/wrapped/og/{tok}.png", headers={"If-None-Match": etag})
        assert r304.status_code == 304
        assert r304.headers.get("etag") == etag
        assert render_count == 1

        # Global OG render concurrency semaphore returns 503 + Retry-After when saturated.
        sh_b = await clients.post(
            "/wrapped/share",
            json={
                "org_id": org_id,
                "scope": "team",
                "hide_spend": True,
                "anonymous": True,
                "show_on_wall": False,
            },
        )
        assert sh_b.status_code == 200
        tok_b = sh_b.json()["token"]
        wrapped_app.reset_caches()
        monkeypatch.setattr(wrapped_app, "OG_RENDER_SLOTS", 1)
        monkeypatch.setattr(wrapped_app, "OG_RENDER_WAIT_S", 0.04)
        wrapped_app._og_gate = None

        def very_slow_render(snapshot):
            time.sleep(0.25)
            return real_render(snapshot)

        monkeypatch.setattr(wrapped_app, "render_og_png", very_slow_render)
        t_first = asyncio.create_task(anon.get(f"/wrapped/og/{tok}.png"))
        await asyncio.sleep(0.03)
        r_busy = await anon.get(f"/wrapped/og/{tok_b}.png")
        assert r_busy.status_code == 503
        assert r_busy.headers.get("retry-after")
        assert (await t_first).status_code == 200
        monkeypatch.setattr(wrapped_app, "render_og_png", slow_render)
        monkeypatch.setattr(wrapped_app, "OG_RENDER_SLOTS", 3)
        monkeypatch.setattr(wrapped_app, "OG_RENDER_WAIT_S", 1.5)
        wrapped_app._og_gate = None

        # Per-IP rate limit triggers 429 + Retry-After cleanly.
        from treg.infra import kv

        kv._store = None
        monkeypatch.setattr(wrapped_app, "OG_RATE_IP_LIMIT", 3)
        for _ in range(3):
            assert (await anon.get(f"/wrapped/og/{tok}.png")).status_code == 200
        limited = await anon.get(f"/wrapped/og/{tok}.png")
        assert limited.status_code == 429
        assert limited.headers.get("retry-after")

        # Malformed token still fast-fails with 404 before rate limiting or DB lookup.
        assert (await anon.get("/wrapped/og/bad!.png")).status_code == 404


async def test_wall_limit_rate_limit_and_share_revoke_authz_and_cache_invalidation(
    clients: AsyncClient, monkeypatch
):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="exa.search",
                endpoint_id="exa.search",
                provider="exa",
                credential_tier="platform",
                method="POST",
                path="/search",
                status_code=200,
                kind="call",
                cost_charged_micro=1000,
                created_at=now,
            )
        )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")
    sh = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": True,
        },
    )
    assert sh.status_code == 200
    tok = sh.json()["token"]

    # Read the wall and warm the OG cache.
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        assert (await anon.get(f"/wrapped/og/{tok}.png")).status_code == 200
        w1 = await anon.get("/wrapped/wall.json", params={"limit": 1})
        assert w1.status_code == 200
        assert len(w1.json()["rows"]) == 1
        # Unauthenticated revoke -> 401.
        assert (await anon.delete(f"/wrapped/share/{tok}")).status_code == 401

    # Outsider from another org cannot revoke -> 403.
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as outsider:
        s_out = await verified_signup(
            outsider, json={"email": "outsider-rev@example.test"}
        )
        assert s_out.status_code == 200
        await _browser_login(outsider, "outsider-rev@example.test")
        assert (await outsider.delete(f"/wrapped/share/{tok}")).status_code == 403

    # Cross-origin revoke -> 403.
    assert (
        await clients.delete(
            f"/wrapped/share/{tok}", headers={"Origin": "https://evil.example"}
        )
    ).status_code == 403

    # Owner revokes cleanly -> 200, share + OG PNG 404, removed from Wall, cache invalidated!
    rev = await clients.delete(f"/wrapped/share/{tok}")
    assert rev.status_code == 200, rev.text
    assert rev.json() == {"revoked": True, "token": tok}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        assert (await anon.get(f"/wrapped/share/{tok}.json")).status_code == 404
        assert (await anon.get(f"/wrapped/og/{tok}.png")).status_code == 404
        assert (await anon.get("/wrapped/wall.json")).json() == {"rows": []}

        # Wall per-IP rate limit -> 429 + Retry-After.
        from treg.infra import kv

        kv._store = None
        monkeypatch.setattr(wrapped_app, "WALL_RATE_IP_LIMIT", 2)
        assert (await anon.get("/wrapped/wall.json")).status_code == 200
        assert (await anon.get("/wrapped/wall.json")).status_code == 200
        w_lim = await anon.get("/wrapped/wall.json")
        assert w_lim.status_code == 429
        assert w_lim.headers.get("retry-after")


async def test_xss_control_char_and_header_injection_hardening(clients: AsyncClient):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        org_row = await db.get(Org, org_id)
        org_row.name = "Bad\r\nHeader <img src=x onerror=alert(1)> " + ("X" * 120)
        db.add(org_row)
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="exa.search",
                endpoint_id="exa.search",
                provider="exa",
                credential_tier="platform",
                method="POST",
                path="/search",
                status_code=200,
                kind="call",
                cost_charged_micro=1000,
                created_at=now,
            )
        )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")
    sh = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert sh.status_code == 200
    tok = sh.json()["token"]
    snap = sh.json()["snapshot"]
    assert "\r" not in snap["display_name"] and "\n" not in snap["display_name"]
    assert "<" not in snap["display_name"] and ">" not in snap["display_name"]
    assert len(snap["display_name"]) <= 40

    page = (await clients.get("/wrapped", params={"s": tok})).text
    assert "<img src=x" not in page
    assert "onerror=alert" not in page

    png_resp = await clients.get(f"/wrapped/og/{tok}.png")
    assert png_resp.status_code == 200
    with Image.open(io.BytesIO(png_resp.content)) as im:
        assert im.size == (1200, 800)


async def test_singleflight_leader_cancellation_does_not_cancel_report_and_og_waiters(
    clients: AsyncClient, monkeypatch
):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="exa.search",
                endpoint_id="exa.search",
                provider="exa",
                credential_tier="platform",
                method="POST",
                path="/search",
                status_code=200,
                kind="call",
                client="claude-code",
                cost_charged_micro=1000,
                created_at=now,
            )
        )
        await db.commit()
        org_row = await db.get(Org, org_id)

    # 1. Report singleflight: cancelling leader never cancels coalesced waiters.
    wrapped_app.reset_caches()
    from treg.infra import kv

    kv._store = None

    real_fetch = wrapped_app._fetch_wrapped_raw
    first_entered = asyncio.Event()
    fetch_calls = 0

    async def gated_fetch(db, oid, *, scope, user_email):
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            first_entered.set()
            await asyncio.sleep(5.0)
        return await real_fetch(db, oid, scope=scope, user_email=user_email)

    monkeypatch.setattr(wrapped_app, "_fetch_wrapped_raw", gated_fetch)

    leader = asyncio.create_task(
        wrapped_app.get_org_wrapped(None, org_row, scope="team", use_cache=True)
    )
    await asyncio.wait_for(first_entered.wait(), timeout=2.0)
    waiter1 = asyncio.create_task(
        wrapped_app.get_org_wrapped(None, org_row, scope="team", use_cache=True)
    )
    waiter2 = asyncio.create_task(
        wrapped_app.get_org_wrapped(None, org_row, scope="team", use_cache=True)
    )
    await asyncio.sleep(0.02)

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    # Waiters must NOT receive CancelledError; one retries as the new leader and both succeed.
    res1, res2 = await asyncio.wait_for(asyncio.gather(waiter1, waiter2), timeout=3.0)
    assert res1["totals"]["calls"] == 1
    assert res2["totals"]["calls"] == 1
    assert fetch_calls == 2

    # 2. OG PNG singleflight: cancelling leader never cancels coalesced waiters.
    monkeypatch.setattr(wrapped_app, "_fetch_wrapped_raw", real_fetch)
    snap = wrapped_app.sanitize_share_snapshot(
        res1, token="CancelTest01", hide_spend=True, anonymous=False, show_on_wall=False
    )
    real_render = wrapped_app.render_og_png
    og_entered = asyncio.Event()
    og_calls = 0

    async def slow_to_thread(fn, *args, **kwargs):
        nonlocal og_calls
        og_calls += 1
        if og_calls == 1:
            og_entered.set()
            await asyncio.sleep(5.0)
        return fn(*args, **kwargs)

    monkeypatch.setattr(wrapped_app.asyncio, "to_thread", slow_to_thread)

    og_leader = asyncio.create_task(
        wrapped_app.get_or_render_og_png("CancelTest01", snap)
    )
    await asyncio.wait_for(og_entered.wait(), timeout=2.0)
    og_w1 = asyncio.create_task(wrapped_app.get_or_render_og_png("CancelTest01", snap))
    og_w2 = asyncio.create_task(wrapped_app.get_or_render_og_png("CancelTest01", snap))
    await asyncio.sleep(0.02)

    og_leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await og_leader

    (etag1, png1), (etag2, png2) = await asyncio.wait_for(
        asyncio.gather(og_w1, og_w2), timeout=3.0
    )
    assert etag1 == etag2 and png1 == png2 and len(png1) > 100
    assert og_calls == 2
    monkeypatch.setattr(wrapped_app, "render_og_png", real_render)


async def test_top_providers_and_endpoints_tiebreak_by_slug_not_spend(
    clients: AsyncClient,
):
    """Equal call counts must break ties strictly alphabetically by slug/endpoint_id, never by spend."""
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    # 11 public providers with 1 call each; zebra/zerobounce has much higher spend than apollo.
    # Deterministic alphabetical tiebreak puts apollo first and pushes the alphabetically-last provider out of top 10.
    provs_spend = [
        ("zerobounce", 900_000),
        ("tomba", 800_000),
        ("tavily", 700_000),
        ("serpapi", 600_000),
        ("prospeo", 500_000),
        ("lusha", 400_000),
        ("hunter", 300_000),
        ("firecrawl", 200_000),
        ("exa", 100_000),
        ("diffbot", 50_000),
        ("apollo", 1_000),
    ]
    async with session_maker() as db:
        db.add_all(
            [
                CallRecord(
                    org_id=org_id,
                    user_email="tim@superdesign.dev",
                    tool_name=f"{p}.ep",
                    endpoint_id=f"{p}.ep",
                    provider=p,
                    credential_tier="platform",
                    method="GET",
                    path="/x",
                    status_code=200,
                    kind="call",
                    client="claude-code",
                    cost_charged_micro=spend,
                    created_at=now,
                )
                for p, spend in provs_spend
            ]
        )
        await db.commit()

    body = (await clients.get(f"/orgs/{org_id}/wrapped")).json()
    expected_top10 = sorted(p for p, _ in provs_spend)[:10]
    assert [p["provider"] for p in body["top_providers"]] == expected_top10
    assert [e["endpoint_id"] for e in body["top_endpoints"]] == [
        f"{p}.ep" for p in expected_top10
    ]


async def test_wrapped_page_share_rate_limit_semaphore_and_cache_control(
    clients: AsyncClient, monkeypatch
):
    org = await _default_org(clients)
    org_id = org["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=org_id,
                user_email="tim@superdesign.dev",
                tool_name="exa.search",
                endpoint_id="exa.search",
                provider="exa",
                credential_tier="platform",
                method="POST",
                path="/search",
                status_code=200,
                kind="call",
                cost_charged_micro=1000,
                created_at=now,
            )
        )
        await db.commit()

    await _browser_login(clients, "tim@superdesign.dev")
    sh = await clients.post(
        "/wrapped/share",
        json={
            "org_id": org_id,
            "scope": "team",
            "hide_spend": True,
            "anonymous": False,
            "show_on_wall": False,
        },
    )
    assert sh.status_code == 200
    tok = sh.json()["token"]

    # Every read checks the primary, including a warm OG render.
    db_reads = 0
    real_get_share = wrapped_app.get_share

    async def counting_get_share(db, token):
        nonlocal db_reads
        db_reads += 1
        return await real_get_share(db, token)

    monkeypatch.setattr(wrapped_app, "get_share", counting_get_share)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as anon:
        r1 = await anon.get("/wrapped", params={"s": tok})
        r2 = await anon.get("/wrapped", params={"s": tok})
        assert r1.status_code == 200 and r2.status_code == 200
        assert f"/wrapped/og/{tok}.png" in r1.text
        assert db_reads == 2

        # 2. OG PNG Cache-Control uses no-store on 200 and 304.
        og_200 = await anon.get(f"/wrapped/og/{tok}.png")
        assert og_200.status_code == 200
        assert og_200.headers.get("cache-control") == "no-store"
        og_304 = await anon.get(
            f"/wrapped/og/{tok}.png", headers={"If-None-Match": og_200.headers["etag"]}
        )
        assert og_304.status_code == 304
        assert og_304.headers.get("cache-control") == "no-store"

        # 3. Rate limit on GET /wrapped?s=<token> returns 429 + Retry-After with ZERO DB calls.
        from treg.infra import kv

        kv._store = None
        monkeypatch.setattr(wrapped_app, "PAGE_SHARE_RATE_IP_LIMIT", 2)
        db_reads = 0
        assert (await anon.get("/wrapped", params={"s": tok})).status_code == 200
        assert (await anon.get("/wrapped", params={"s": tok})).status_code == 200
        reads_before_429 = db_reads
        r_lim = await anon.get("/wrapped", params={"s": tok})
        assert r_lim.status_code == 429
        assert r_lim.headers.get("retry-after")
        assert db_reads == reads_before_429  # zero DB calls on rate-limited request

        # 4. DB semaphore saturation on get_share_readonly returns 503 + Retry-After.
        kv._store = None
        monkeypatch.setattr(wrapped_app, "PAGE_SHARE_RATE_IP_LIMIT", 60)
        monkeypatch.setattr(wrapped_app, "PUBLIC_READ_DB_SLOTS", 1)
        monkeypatch.setattr(wrapped_app, "PUBLIC_READ_DB_WAIT_S", 0.04)
        wrapped_app._public_read_gate = None

        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_get_share(db, token):
            entered.set()
            await release.wait()
            return await real_get_share(db, token)

        monkeypatch.setattr(wrapped_app, "get_share", slow_get_share)
        t_hold = asyncio.create_task(anon.get("/wrapped", params={"s": tok}))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        r_503 = await anon.get("/wrapped", params={"s": "OtherTok1234"})
        assert r_503.status_code == 503
        assert r_503.headers.get("retry-after")
        release.set()
        assert (await t_hold).status_code == 200

        # 5. A revoked token is immediately unreadable.
        monkeypatch.setattr(wrapped_app, "get_share", real_get_share)
        assert (await clients.delete(f"/wrapped/share/{tok}")).status_code == 200
        assert await wrapped_app.get_share_readonly(tok) is None


async def test_rollup_matches_live_before_history_during_backfill_and_after_cursor(
    clients,
):
    oid = (await _default_org(clients))["id"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    email = "tim@superdesign.dev"
    async with session_maker() as db:
        org = await db.get(Org, oid)
        membership = (
            await db.execute(
                select(Membership)
                .join(User)
                .where(Membership.org_id == oid, User.email == email)
            )
        ).scalar_one()
        personal = ApiKey(
            org_id=oid,
            membership_id=membership.id,
            name="Personal",
            kind="additional_human",
        )
        shared = ApiKey(
            org_id=oid, membership_id=None, name="Agent", kind="agent", created_by=email
        )
        db.add_all([personal, shared])
        await db.flush()
        for i, (age, who, key, kind) in enumerate(
            [
                (40, email, None, "call"),
                (4, email, personal.id, "call"),
                (3, "old@example.test", personal.id, "call"),
                (2, "scoped@agents.treg.local", shared.id, "call"),
                (1, email, None, "local_run"),
                (0, email, personal.id, "call"),
            ]
        ):
            at = now - timedelta(days=age)
            db.add(
                CallRecord(
                    org_id=oid,
                    created_at=at,
                    user_email=who,
                    api_key_id=key,
                    kind=kind,
                    tool_name="exa.search",
                    endpoint_id="exa.search",
                    provider="exa",
                    client="codex",
                    method="GET",
                    path="/",
                    status_code=200,
                    cost_charged_micro=100 + i,
                )
            )
            if kind == "call":
                db.add(
                    LedgerEntry(
                        id=new_id(),
                        org_id=oid,
                        kind="settle",
                        amount_micro=-(100 + i),
                        created_at=at,
                    )
                )
        await db.commit()

    async def reports():
        return [
            await wrapped_app.get_org_wrapped(
                None, org, scope=scope, user_email=email, use_cache=False
            )
            for scope in ("team", "me")
        ]

    team, me = await reports()
    assert team["totals"]["calls"] == 5 and team["totals"]["total_spend_micro"] == 511
    assert me["totals"]["calls"] == 4 and me["totals"]["total_spend_micro"] == 408
    assert me["identity"]["attribution"] == "login_and_personal_keys"
    assert me["totals"]["runs"] == 1 and sum(me["rhythm"]["hourly_utc"]) == 4
    assert me["top_endpoints"][0]["calls"] == 4

    for worker in (call_usage_rollup, key_spend_rollup):
        assert not (await worker.refresh(now=now, max_rows=1))["caught_up"]
    assert await reports() == [team, me]
    for worker in (call_usage_rollup, key_spend_rollup):
        assert (await worker.refresh(now=now))["caught_up"]
    assert await reports() == [team, me]

    async with session_maker() as db:
        day = (now - timedelta(days=4)).date().isoformat()
        usage = (
            await db.execute(
                select(CallUsageDay).where(
                    CallUsageDay.org_id == oid, CallUsageDay.day == day
                )
            )
        ).scalar_one()
        spend = (
            await db.execute(
                select(ApiKeySpendDay).where(
                    ApiKeySpendDay.org_id == oid, ApiKeySpendDay.day == day
                )
            )
        ).scalar_one()
        usage.calls += 7
        spend.spent_micro += 37
        await db.commit()
    folded_team, folded_me = await reports()
    assert folded_team["totals"]["total_spend_micro"] == 548
    assert folded_me["totals"]["total_spend_micro"] == 408
    for report, calls in ((folded_team, 12), (folded_me, 11)):
        assert report["totals"]["calls"] == calls
        assert report["agents"][0]["calls"] == calls
        assert report["rhythm"]["busiest_day"] == {"day": day, "calls": 8}


@pytest.mark.parametrize("age", [90, 91, -1, None])
async def test_pricing_freshness_in_private_and_frozen_reports(
    clients, monkeypatch, age
):
    oid = (await _default_org(clients))["id"]
    plan = dict(wrapped_app.load_provider_plans()["apollo"])
    plan["verified_date"] = (
        (wrapped_app._pricing_day() - timedelta(days=age)).isoformat() if age else None
    )
    plan["billing_note"] = "Old price $49"
    monkeypatch.setattr(wrapped_app, "load_provider_plans", lambda: {"apollo": plan})
    async with session_maker() as db:
        db.add(
            CallRecord(
                org_id=oid,
                user_email="tim@superdesign.dev",
                tool_name="apollo.test",
                endpoint_id="apollo.test",
                provider="apollo",
                credential_tier="platform",
                method="GET",
                path="/",
                status_code=200,
            )
        )
        await db.commit()
    private = (await clients.get(f"/orgs/{oid}/wrapped")).json()
    await _browser_login(clients, "tim@superdesign.dev")
    shared = (
        await clients.post("/wrapped/share", json={"org_id": oid, "hide_spend": False})
    ).json()
    frozen = (await clients.get(shared["share_json_url"])).json()
    for report in (private, frozen):
        savings = report["savings"]
        fresh = age == 90
        assert savings["pricing_verified_at"] == (
            plan["verified_date"] if fresh else None
        )
        assert savings["stale_plan_count"] == (0 if fresh else 1)
        assert savings["subscriptions_avoided_usd_month"] == (49 if fresh else 0)
        assert savings["itemized"][0]["entry_plan_usd_month"] == (49 if fresh else None)
        if not fresh:
            assert "$49" not in json.dumps(savings)
            assert savings["savings_pct"] is None


async def test_independent_personal_wall_shares_and_replacement(clients):
    org_id = (await _default_org(clients))["id"]
    email = "wall-member@example.test"
    invite = await clients.post(
        f"/orgs/{org_id}/invites", json={"email": email, "role": "member"}
    )
    await _browser_login(clients, "tim@superdesign.dev")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry"
    ) as member:
        signup = await verified_signup(member, json={"email": email})
        member.headers["X-Treg-Token"] = signup.json()["token"]
        joined = await member.post(
            "/invites/accept", json={"code": invite.json()["code"]}
        )
        assert joined.status_code == 200
        await _browser_login(member, email)
        body = {"org_id": org_id, "scope": "me", "show_on_wall": True}
        first, second = await asyncio.gather(
            clients.post("/wrapped/share", json=body),
            member.post("/wrapped/share", json=body),
        )
        assert first.status_code == second.status_code == 200
        assert len((await clients.get("/wrapped/wall.json")).json()["rows"]) == 2
        assert (
            await member.delete(f"/wrapped/share/{first.json()['token']}")
        ).status_code == 403
        other = await member.post("/wrapped/share", json=body)
        assert other.status_code == 200
        assert len((await clients.get("/wrapped/wall.json")).json()["rows"]) == 2
        assert (await member.get(second.json()["share_json_url"])).status_code == 200
        assert (
            await member.delete(f"/wrapped/share/{other.json()['token']}")
        ).status_code == 200
        assert len((await clients.get("/wrapped/wall.json")).json()["rows"]) == 1


async def test_report_refuses_partial_results_over_group_bound(clients, monkeypatch):
    oid = (await _default_org(clients))["id"]
    async with session_maker() as db:
        for client in ("codex", "cursor"):
            db.add(
                CallRecord(
                    org_id=oid,
                    user_email="tim@superdesign.dev",
                    tool_name="exa.search",
                    client=client,
                    method="GET",
                    path="/",
                    status_code=200,
                )
            )
        await db.commit()
    monkeypatch.setattr(wrapped_app, "MAX_REPORT_GROUPS", 1)
    busy = await clients.get(f"/orgs/{oid}/wrapped")
    assert busy.status_code == 503 and busy.headers["retry-after"]
    monkeypatch.setattr(wrapped_app, "MAX_REPORT_GROUPS", 2)
    assert (await clients.get(f"/orgs/{oid}/wrapped")).json()["totals"]["calls"] == 2
