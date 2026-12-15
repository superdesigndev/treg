"""A spend limit that cannot be read refuses the call as treg's own 503, never as the caller's cap."""

from __future__ import annotations

import logging

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from treg import audit
from treg.application.call import reserve as call_reserve
from treg.domain import money as ledger
from treg.domain.governance import budgets as budget_policy
from treg.domain.money import allowance as money_allowance
from treg.infra.db import session_maker
from treg.models import Org

from test_member_spend_cap import EP, platform_on  # noqa: F401 - real call fixture
from test_money_admission_application import (  # noqa: F401 - real call fixture
    FREE_BODY, FREE_EP, _allow_holdless, icypeas_platform_on)

_POOL = "QueuePool limit of size 4 overflow 8 reached, connection timed out, timeout 5.00"


async def _boom(*_args, **_kwargs):
    raise PoolTimeoutError(_POOL)


async def _org_id(clients: AsyncClient) -> int:
    return (await clients.get("/auth/me")).json()["org_id"]


async def _cap_the_team(org_id: int) -> None:
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.daily_cap_micro = 1_000_000
        await db.commit()


async def _tag_budget(clients: AsyncClient, org_id: int, budget: dict) -> None:
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.budget_dims = ["customer"]
        await db.commit()
    r = await clients.put(f"/orgs/{org_id}/budgets/customer/cust_A",
                          json=budget)
    assert r.status_code == 200, r.text


async def _member_cap(clients: AsyncClient, org_id: int) -> str:
    await clients.patch(f"/orgs/{org_id}/settings", json={"member_daily_spend_cap_micro": 1_000_000})
    r = await clients.post(f"/orgs/{org_id}/agents", json={"name": "rep"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.mark.parametrize("check, kind", [
    ("platform_daily_cap", "platform_cap_unavailable"),
    ("member_spend_cap", "member_spend_cap_unavailable"),
    ("tag_budget", "tag_budget_unavailable"),
    ("tag_spend_read", "tag_budget_unavailable"),
    ("tag_calls_read", "tag_budget_unavailable"),
])
async def test_a_pool_timeout_in_a_limit_check_is_a_503_not_a_cap(
        clients, platform_on, monkeypatch, caplog, check, kind):
    org_id = await _org_id(clients)
    headers: dict[str, str] = {}
    if check == "platform_daily_cap":
        await _cap_the_team(org_id)
        monkeypatch.setattr(money_allowance, "committed_today", _boom)
    elif check == "member_spend_cap":
        headers["X-Treg-Token"] = await _member_cap(clients, org_id)
        monkeypatch.setattr(ledger, "member_spent_since", _boom)
    else:
        budget = ({"calls_per_day": 5} if check == "tag_calls_read"
                  else {"daily_cap_micro": 1_000_000})
        await _tag_budget(clients, org_id, budget)
        headers["X-Treg-Meta"] = "customer=cust_A"
        if check == "tag_budget":
            monkeypatch.setattr(call_reserve, "_resolve_tag_budget", _boom)
        elif check == "tag_spend_read":
            monkeypatch.setattr(ledger, "tag_spent_since", _boom)
        else:
            monkeypatch.setattr(ledger, "tag_calls_since", _boom)
    async with session_maker() as db:
        before = await ledger.balance_of(db, org_id)

    with caplog.at_level(logging.WARNING, logger="treg.limit_check"):
        r = await clients.get(f"/call/{EP}?aweme_id=1", headers=headers)

    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert (detail["error"] if isinstance(detail, dict) else kind) == kind
    assert int(r.headers["Retry-After"]) >= 1
    lines = [rec.getMessage() for rec in caplog.records
             if rec.getMessage().startswith("limit_check_unavailable ")]
    assert len(lines) == 1
    logged = "tag_budget" if check.startswith("tag_") else check
    assert f"check={logged} org_id={org_id}" in lines[0] and "cause=db_busy" in lines[0]
    async with session_maker() as db:
        assert await ledger.balance_of(db, org_id) == before, "nothing was reserved"
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    assert row["status_code"] == 503 and row["refused_by"] == "capacity"


async def test_a_free_holdless_call_is_admitted_when_its_limits_cannot_be_read(
        clients, icypeas_platform_on, monkeypatch, caplog):
    await _allow_holdless(clients, monkeypatch)
    monkeypatch.setattr(budget_policy, "_effective_daily_cap", lambda _org: 100)
    monkeypatch.setattr(money_allowance, "committed_today", _boom)
    with caplog.at_level(logging.INFO, logger="treg.limit_check"):
        r = await clients.post(f"/call/{FREE_EP}", json=FREE_BODY)
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == "0"
    assert any(rec.getMessage().startswith("limit_check_unavailable_admitted ")
               for rec in caplog.records)
