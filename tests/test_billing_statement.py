"""`GET /billing/statement.pdf`: the file a team hands to an agent that has no treg access, so what
it says must be complete, exact and only theirs."""

from __future__ import annotations

import io
import re
from datetime import datetime, timedelta

from pypdf import PdfReader

from treg import crypto
from treg.application import billing_statement, key_spend_rollup
from treg.domain import money as ledger
from treg.infra.db import session_maker
from treg.models import LedgerEntry, Membership, Org, User
from treg.timeutil import utcnow_naive

URL = "/billing/statement.pdf"
ROW = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d (\S+) (\S+) (\$[\d,.]+)$", re.M)


def _h(token: str) -> dict[str, str]:
    return {"X-Treg-Token": token}


async def _org_id(clients) -> int:
    return (await clients.get("/auth/me")).json()["org_id"]


async def _add(*rows) -> None:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


def _entry(org_id: int, ref: str, micro: int, at: datetime, kind: str = "settle", **meta) -> LedgerEntry:
    return LedgerEntry(id=ref, org_id=org_id, kind=kind, amount_micro=micro, call_id=ref,
                       endpoint_id="exa.search", meta=meta, created_at=at)


async def _member(org_id: int, email: str, role: str) -> str:
    token = crypto.new_token()
    async with session_maker() as db:
        user = User(email=email)
        db.add(user)
        await db.flush()
        db.add(Membership(user_id=user.id, org_id=org_id, role=role, token_hash=crypto.hash_token(token)))
        await db.commit()
    return token


async def _text(clients, first, last, **kwargs) -> str:
    r = await clients.get(URL, params={"from": str(first), "to": str(last)}, **kwargs)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(r.content)).pages)


async def test_every_charge_across_pages_is_listed_and_the_total_is_the_usage_pages(clients):
    org_id = await _org_id(clients)
    day = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
    charges = {f"call{i:04d}": 1 + i * 37 for i in range(230)}
    await _add(*(_entry(org_id, ref, -micro, day + timedelta(minutes=i))
                 for i, (ref, micro) in enumerate(charges.items())))
    await key_spend_rollup.refresh()
    spend = (await clients.get(f"/orgs/{org_id}/usage/spend",
                               params={"from": str(day.date()), "to": str(day.date())})).json()

    text = await _text(clients, day.date(), day.date())

    rows = ROW.findall(text)
    assert {ref: amount for _, ref, amount in rows} == {
        ref: f"${micro / 1e6:.6f}" for ref, micro in charges.items()}
    assert len(rows) == 230 and {tool for tool, _, _ in rows} == {"exa.search"}
    assert spend["spent_micro"] == sum(charges.values()) and spend["charges"] == 230
    assert f"Total charged: ${spend['spent_micro'] / 1e6:.6f} USD in 230 charges" in text
    assert "Page 4" in text and "incomplete" not in text


async def test_a_charge_far_under_a_cent_keeps_its_amount(clients):
    org_id = await _org_id(clients)
    at = datetime(2026, 3, 10)
    await _add(_entry(org_id, "tiny", -1, at), _entry(org_id, "large", -1_234_567_890, at))
    text = await _text(clients, at.date(), at.date())
    assert {ref: amount for _, ref, amount in ROW.findall(text)} == {
        "tiny": "$0.000001", "large": "$1,234.567890"}
    assert "Total charged: $1,234.567891 USD in 2 charges" in text


async def test_the_period_is_whole_utc_days_and_only_settled_money_is_a_charge(clients):
    org_id = await _org_id(clients)
    await _add(
        _entry(org_id, "before", -10, datetime(2026, 3, 9, 23, 59, 59, 999999)),
        _entry(org_id, "first", -20, datetime(2026, 3, 10)),
        _entry(org_id, "last", -30, datetime(2026, 3, 11, 23, 59, 59, 999999)),
        _entry(org_id, "after", -40, datetime(2026, 3, 12)),
        _entry(org_id, "reserved", -500, datetime(2026, 3, 10, 5), kind="reserve"),
        _entry(org_id, "released", 500, datetime(2026, 3, 10, 6), kind="release"),
        _entry(org_id, "freecall", 0, datetime(2026, 3, 10, 7)))
    text = await _text(clients, "2026-03-10", "2026-03-11")
    assert [ref for _, ref, _ in ROW.findall(text)] == ["last", "first"]
    assert "Total charged: $0.000050 USD in 2 charges" in text
    assert "Period: 2026-03-10 to 2026-03-11, both days included (UTC)" in text


async def test_topups_credits_and_refunds_are_listed_without_internal_details(clients):
    org_id = await _org_id(clients)
    today = utcnow_naive().date()
    before = await _text(clients, today, today)
    async with session_maker() as db:
        block = await ledger.topup(db, org_id, 25_000_000, "pi_secret_ref", meta={"auto": True})
        await ledger.grant(db, org_id, amount_micro=220_000, kind="promotional", once=False,
                           meta={"reason": "internal words", "principal": "staff@example.dev",
                                 "customer_note": "Charged by mistake"})
        await ledger.revoke_in_transaction(db, org_id, [ledger.RevokeTarget(block.id, 5_000_000)],
                                           meta={"payment_intent": "pi_secret_ref"})
        await db.commit()
    text = await _text(clients, today, today)

    def net(page: str) -> float:
        return float(re.search(r"Net top-ups and credits: \$([\d.]+) USD", page)[1])
    assert round(net(text) - net(before), 6) == 20.22
    assert "Auto top-up $25.000000" in text
    assert "Credit from treg: Charged by mistake $0.220000" in text
    assert "Credit removed after a refund -$5.000000" in text
    for private in ("pi_secret_ref", "internal words", "staff@example.dev"):
        assert private not in text


async def test_an_empty_period_is_still_a_statement(clients):
    text = await _text(clients, "2024-02-01", "2024-02-29")
    assert "Total charged: $0.000000 USD in 0 charges" in text
    assert "No charges in this period." in text and "No top-ups or credits in this period." in text


async def test_past_the_row_limit_the_file_says_so_and_the_total_still_covers_everything(clients, monkeypatch):
    monkeypatch.setattr(billing_statement, "MAX_ROWS", 3)
    org_id = await _org_id(clients)
    await _add(*(_entry(org_id, f"c{i}", -100, datetime(2026, 3, 10, i)) for i in range(5)))
    text = " ".join((await _text(clients, "2026-03-10", "2026-03-10")).split())
    assert "Total charged: $0.000500 USD in 5 charges" in text
    assert "This list is incomplete: it holds the newest 3 of 5 rows, adding up to $0.000300." in text
    assert "c4" in text and "c1 $" not in text


async def test_only_this_teams_admins_can_export_and_only_this_team(clients):
    org_id = await _org_id(clients)
    now = utcnow_naive()
    async with session_maker() as db:
        other = Org(name="数据 Other", slug="other-statement")
        db.add(other)
        await db.commit()
        other_id = other.id
    await _add(_entry(org_id, "ours", -11, now), _entry(other_id, "theirs", -22, now))
    params = {"from": str(now.date()), "to": str(now.date())}
    member = await _member(org_id, "member@example.dev", "member")
    outsider = await _member(other_id, "outsider@example.dev", "owner")

    assert (await clients.get(URL, params=params, headers=_h(member))).status_code == 403
    assert (await clients.get(URL, params=params, headers=_h("not-a-token"))).status_code == 401
    text = await _text(clients, now.date(), now.date())
    assert "ours" in text and "theirs" not in text
    # Naming our team does not move an outsider's request onto it.
    slug = re.search(r"Team: .* \((.+)\)", text)[1]
    text = await _text(clients, now.date(), now.date(), headers={**_h(outsider), "X-Treg-Org": slug})
    assert "Team: 数据 Other (other-statement)" in text and "theirs" in text and "ours" not in text


async def test_a_range_that_is_not_one_is_refused(clients):
    for first, last in (("2026-03-11", "2026-03-10"), ("2024-01-01", "2026-01-01"), ("yesterday", "2026-01-01")):
        assert (await clients.get(URL, params={"from": first, "to": last})).status_code == 422
