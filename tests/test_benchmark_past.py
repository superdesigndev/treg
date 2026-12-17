"""A vendor the latest round no longer lists keeps its last result: its badge and page still work,
dated with the round the result comes from, and the test boards show only the latest round."""

from __future__ import annotations

import copy

import pytest
from httpx import ASGITransport, AsyncClient

from treg import benchmark_pages as bp
from treg.api import app
from treg.routers import benchmark as routes

GONE = {"v": "gonevendor", "cap": "people.email.find", "test": "Work email", "label": "Name + company domain",
        "month": "Nov 2026", "cases": 900, "ahead": 1, "field": 25,
        "row": {"e": "gonevendor.email", "v": "gonevendor", "s": 50.1, "c": 0.01, "l": 2.0, "n": 900,
                "r": 55.0, "w": 4.9, "rank": "=2"}}


@pytest.fixture
def with_past(monkeypatch):
    d = copy.deepcopy(bp.data())
    d["past"] = [GONE]
    d["names"]["gonevendor"] = "Gone Vendor"
    for fn in (bp._all, bp._past, routes._render):
        fn.cache_clear()
    monkeypatch.setattr(bp, "data", lambda: d)
    yield
    for fn in (bp._all, bp._past, routes._render):
        fn.cache_clear()


def test_past_vendor_keeps_a_dated_badge(with_past):
    assert "gonevendor" in bp.vendors()
    badge = bp.badge_for("gonevendor", "work-email")
    assert badge is not None and badge.month == "Nov 2026"
    assert (badge.kind, badge.headline) == ("rank", "Top 3")
    assert bp.badge_place(badge) == (2, 25)
    assert all(r.vendor != "gonevendor" for b in bp.boards("work-email") for r in b.rows)


def test_current_results_come_before_past_ones(with_past):
    assert bp.vendor_badges("gonevendor")[0].month == "Nov 2026"
    assert all(not b.month for b in bp.vendor_badges("anymailfinder"))


async def test_past_vendor_page_and_badge_serve(with_past):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://treg.to") as c:
        page = await c.get("/benchmark/vendors/gonevendor")
        svg = await c.get("/benchmark/badge/gonevendor/work-email.svg")
    assert page.status_code == 200 and "Nov 2026 round" in page.text
    assert svg.status_code == 200 and "Nov 2026" in svg.text and "Gone Vendor" in svg.text
