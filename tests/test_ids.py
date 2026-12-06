"""Ids for ledger entries and calls (treg.ids): the version 7 shape, and the switch at each site
that mints one."""

from __future__ import annotations

import threading
import time
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from conftest import make_upstream, verified_signup

from treg import ids
from treg.api import app
from treg.application.call.service import create_call_context
from treg.application.call.types import CallInput
from treg.config import get_settings
from treg.domain import money as ledger
from treg.infra.db import reset_db, session_maker
from treg.models import Hold, LedgerEntry


def _version(value: str) -> int:
    assert len(value) == 32 and value == value.lower()
    parsed = uuid.UUID(hex=value)
    assert parsed.variant == uuid.RFC_4122
    return parsed.version


@pytest.fixture
async def c():
    await reset_db()
    app.state.http = AsyncClient(transport=ASGITransport(app=make_upstream()), base_url="http://upstream")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client
    await app.state.http.aclose()


def _call_input() -> CallInput:
    return CallInput(method="GET", raw_rest="x", raw_headers=(), query_items=(), raw_query="",
                     body=None, caller=None, client_ip="127.0.0.1")


def test_uuid7_hex_is_an_rfc_9562_version_7_uuid():
    before = time.time_ns() // 1_000_000
    value = ids.uuid7_hex()
    after = time.time_ns() // 1_000_000
    assert _version(value) == 7
    assert all(ch in "0123456789abcdef" for ch in value)
    assert before <= int(value[:12], 16) <= after


def test_uuid7_hex_sorts_by_millisecond(monkeypatch):
    clock = iter(range(1_700_000_000_000, 1_700_000_000_200))
    monkeypatch.setattr(ids.time, "time_ns", lambda: next(clock) * 1_000_000)
    minted = [ids.uuid7_hex() for _ in range(200)]
    assert minted == sorted(minted) and len(set(minted)) == 200


def test_uuid7_hex_has_no_duplicate_across_threads():
    buckets: list[list[str]] = [[] for _ in range(8)]

    def mint(bucket: list[str]) -> None:
        bucket.extend(ids.uuid7_hex() for _ in range(12_500))

    threads = [threading.Thread(target=mint, args=(bucket,)) for bucket in buckets]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    minted = [value for bucket in buckets for value in bucket]
    assert len(minted) == 100_000 and len(set(minted)) == 100_000


@pytest.mark.parametrize(("switch", "version"), [(False, 4), (True, 7)])
def test_the_switch_picks_the_version(monkeypatch, switch, version):
    monkeypatch.setattr(get_settings(), "time_ordered_ids", switch)
    assert _version(ids.new_id()) == version
    assert _version(ledger._id()) == version
    assert _version(create_call_context(_call_input()).call_ref) == version


def test_the_switch_defaults_to_off(monkeypatch):
    monkeypatch.delenv("TREG_TIME_ORDERED_IDS", raising=False)
    assert type(get_settings())().time_ordered_ids is False


@pytest.mark.parametrize(("switch", "version"), [(False, 4), (True, 7)])
async def test_an_early_refusal_carries_an_id_of_the_switch_version(c, monkeypatch, switch, version):
    monkeypatch.setattr(get_settings(), "time_ordered_ids", switch)
    refused = await c.get("/call/no.such.tool/x")
    assert refused.status_code == 401, refused.text
    assert _version(refused.headers["X-Treg-Call-Id"]) == version


@pytest.mark.parametrize("first", [False, True])
async def test_a_hold_settles_exactly_once_when_the_switch_flips_mid_call(c, monkeypatch, first):
    signup = await verified_signup(c, json={"email": "ids@superdesign.dev"})
    assert signup.status_code == 200, signup.text
    org_id = signup.json()["org_id"]
    promo = get_settings().promo_grant_micro

    monkeypatch.setattr(get_settings(), "time_ordered_ids", first)
    async with session_maker() as db:
        call_id = await ledger.reserve(db, org_id, "e.1", 10_000)
    assert _version(call_id) == (7 if first else 4)

    monkeypatch.setattr(get_settings(), "time_ordered_ids", not first)
    async with session_maker() as db:
        assert await ledger.settle(db, call_id, 2_500) == 2_500
        assert await ledger.settle(db, call_id, 2_500) == 0
        assert await ledger.release(db, call_id) == 0

    async with session_maker() as db:
        assert await ledger.balance_of(db, org_id) == promo - 2_500
        assert sum(b.remaining_micro for b in await ledger.blocks_of(db, org_id)) == promo - 2_500
        assert await ledger.open_holds_of(db, org_id) == []
        assert (await db.execute(select(Hold).where(Hold.id == call_id))).scalars().all() == []
        entries = (await db.execute(select(LedgerEntry).where(
            LedgerEntry.call_id == call_id))).scalars().all()
    assert sorted(e.kind for e in entries) == ["reserve", "settle"]
    by_kind = {e.kind: e for e in entries}
    assert _version(by_kind["reserve"].id) == (7 if first else 4)
    assert _version(by_kind["settle"].id) == (4 if first else 7)
