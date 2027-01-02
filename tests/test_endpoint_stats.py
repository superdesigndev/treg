"""Observed reliability per catalog endpoint — the half of "compare providers" only treg can answer.

These pin the judgement calls, not the arithmetic: which failures count against a provider, when we
refuse to publish a rate at all, and that nothing identifying a caller leaks into an aggregate.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from treg import mcp as mcp_server
from treg.domain.catalog import stats as endpoint_stats
from treg.application import catalog_stats
from treg.api import app
from treg.infra.db import session_maker
from treg.infra.catalog_observations import CachedEndpointObservationReader
from treg.models import CallRecord, Org

EP = "tikhub.tiktok.user.profile"


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _record(endpoint_id: str, status: int, ms: int = 100, *, days_ago: int = 0, org_id: int = 1,
                  refused_by: str | None = None, call_ref: str = "",
                  routed_fallback: bool | None = None):
    async with session_maker() as db:
        db.add(CallRecord(org_id=org_id, user_email="a@b.c", tool_name=endpoint_id, method="GET",
                          path="/x", status_code=status, endpoint_id=endpoint_id,
                          duration_ms=None if refused_by else ms, refused_by=refused_by,
                          call_ref=call_ref, routed_fallback=routed_fallback,
                          created_at=_now() - timedelta(days=days_ago)))
        await db.commit()


async def _observed(ids, **kw):
    async with session_maker() as db:
        return await endpoint_stats.observed(db, ids, **kw)


async def test_a_caller_error_is_not_held_against_the_provider(clients: AsyncClient):
    """A 4xx usually means the caller sent bad parameters. Counting it against the endpoint would let
    one agent's mistake make a healthy provider look broken to everybody, so it is excluded."""
    for _ in range(6):
        await _record(EP, 200)
    for _ in range(6):
        await _record(EP, 422)          # the caller's fault — must not move the rate
    got = (await _observed([EP]))[EP]
    assert got["samples"] == 12         # still counted as traffic…
    assert got["ok_rate"] == 1.0        # …but the rate is decided only by 2xx vs 5xx


async def test_a_treg_refusal_is_not_evidence_about_the_endpoint(clients: AsyncClient):
    """A paywall 402 or a daily-cap 429 never reached the provider — it says the CALLER's account
    ran dry, nothing about the endpoint. Refused rows must not even count as samples: the Hunter
    incident (2026-08-12) put 309 refusals next to 488 real calls, and counting them would have
    made a healthy endpoint look busier and flakier than it was."""
    for _ in range(6):
        await _record(EP, 200)
    for _ in range(9):
        await _record(EP, 402, refused_by="balance")
    got = (await _observed([EP]))[EP]
    assert got["samples"] == 6          # the refusals are not traffic the provider ever saw
    assert got["ok_rate"] == 1.0


async def test_a_provider_failure_does_move_the_rate(clients: AsyncClient):
    for _ in range(6):
        await _record(EP, 200)
    for _ in range(2):
        await _record(EP, 503)
    assert (await _observed([EP]))[EP]["ok_rate"] == 0.75


async def test_latency_percentiles_come_from_successful_calls(clients: AsyncClient):
    for ms in (10, 20, 30, 40, 50, 5000):
        await _record(EP, 200, ms)
    got = (await _observed([EP]))[EP]
    assert got["p50_ms"] in (30, 40)         # nearest-rank, not interpolated
    assert got["p95_ms"] == 5000             # the tail is the point of p95


async def test_caller_errors_cannot_lift_one_decided_result_over_the_floor(clients: AsyncClient):
    """The evidence floor applies to the denominator, not unrelated traffic.

    Four malformed caller requests plus one real result used to publish that one result as either
    0% or 100%. Besides being statistically empty, that exposes the outcome of one quiet tenant's
    call — exactly the privacy leak MIN_SAMPLES exists to prevent.
    """
    for ep_id, decided_status in (("one.failure", 405), ("one.success", 200)):
        for _ in range(endpoint_stats.MIN_SAMPLES - 1):
            await _record(ep_id, 422)
        await _record(ep_id, decided_status, ms=42)
        got = (await _observed([ep_id]))[ep_id]
        assert got["samples"] == endpoint_stats.MIN_SAMPLES
        assert all(got[k] is None for k in ("ok_rate", "p50_ms", "p95_ms", "last_ok_days"))


async def test_latency_needs_its_own_success_sample_floor(clients: AsyncClient):
    """A publishable reliability denominator does not make one latency a percentile."""
    for _ in range(endpoint_stats.MIN_SAMPLES - 1):
        await _record("one.latency", 503)
    await _record("one.latency", 200, ms=42)
    got = (await _observed(["one.latency"]))["one.latency"]
    assert got["ok_rate"] == round(1 / endpoint_stats.MIN_SAMPLES, 4)
    assert got["p50_ms"] is None and got["p95_ms"] is None


async def test_old_calls_fall_out_of_the_window(clients: AsyncClient):
    for _ in range(6):
        await _record(EP, 200, days_ago=99)
    assert (await _observed([EP], days=30))[EP]["samples"] == 0


async def test_an_uncalled_endpoint_says_so_rather_than_vanishing(clients: AsyncClient):
    """A missing key would read as "no opinion" to a caller looping over siblings; an explicit zero
    reads as "nobody has tried this one", which is the actual fact."""
    got = await _observed(["nobody.has.called.this"])
    assert got["nobody.has.called.this"]["samples"] == 0


async def test_aggregates_pool_across_orgs_but_carry_nothing_identifying(clients: AsyncClient):
    async with session_maker() as db:
        db.add(Org(id=2, name="Other synthetic team", slug="other-synthetic-team"))
        await db.commit()
    for _ in range(3):
        await _record(EP, 200, org_id=1)
    for _ in range(3):
        await _record(EP, 200, org_id=2)
    got = (await _observed([EP]))[EP]
    assert got["samples"] == 6                                   # pooled across tenants
    assert set(got) == {"samples", "decided", "ok_rate", "p50_ms", "p95_ms", "last_ok_days", "hit_rate", "hit_samples"}
    assert not any(k in got for k in ("org_id", "user_email", "params_hash", "client"))


async def test_the_catalog_page_carries_the_numbers_for_every_alternative(clients: AsyncClient):
    """The choice is made on this page, so the evidence has to arrive with it — an agent will not
    make a second round-trip to compare reliability."""
    for _ in range(6):
        await _record(EP, 200)
    await catalog_stats.refresh(session_maker, now=_now() + timedelta(minutes=2))
    r = await clients.get(f"/catalog/endpoints/{EP}")
    assert r.status_code == 200, r.text
    assert r.json()["endpoint"]["observed"] is None, \
        "cold-start requests degrade without waiting for reliability data"
    await app.state.endpoint_observation_reader.wait_for_idle()
    r = await clients.get(f"/catalog/endpoints/{EP}")
    body = r.json()
    assert body["endpoint"]["observed"]["samples"] == 6
    for sib in body["siblings"]:
        assert "observed" in sib          # every alternative is comparable, or the page is useless


async def test_a_failed_refresh_still_answers_200_with_the_stale_value(
    clients: AsyncClient, monkeypatch,
):
    now = [0.0]

    class Source:
        failure = False

        async def get_many(self, endpoint_ids):
            if self.failure:
                raise RuntimeError("postgres unavailable")
            return {
                endpoint_id: {"samples": 9, "ok_rate": 1.0, "p50_ms": 10,
                              "p95_ms": 20, "last_ok_days": 0}
                for endpoint_id in endpoint_ids
            }

    source = Source()
    reader = CachedEndpointObservationReader(source, clock=lambda: now[0])
    monkeypatch.setattr(app.state, "endpoint_observation_reader", reader)

    cold = await clients.get(f"/catalog/endpoints/{EP}")
    assert cold.status_code == 200 and cold.json()["endpoint"]["observed"] is None
    await reader.wait_for_idle()

    now[0] = 301
    source.failure = True
    stale = await clients.get(f"/catalog/endpoints/{EP}")
    assert stale.status_code == 200
    assert stale.json()["endpoint"]["observed"]["samples"] == 9
    await reader.wait_for_idle()
    assert reader.counts.refresh_failure == 1
    await reader.aclose()


async def test_last_ok_means_the_last_SUCCESS_not_the_last_attempt(clients: AsyncClient):
    """An endpoint whose metadata is wrong fails every call, and `max(created_at)` over ALL rows
    then dated it as freshly working. `tikhub.tiktok-ads-search-ads` read `WORKS — (7)` next to
    `LAST OK: today` while every one of those seven calls had been refused 405 by the provider —
    which reads as "fine, just new" and is the opposite of the truth."""
    await _record(EP, 200, days_ago=9)                # the last time it really answered
    for _ in range(7):
        await _record(EP, 500, days_ago=0)            # today's failures must not date it
    got = (await _observed([EP]))[EP]
    assert got["last_ok_days"] == 9


async def test_below_the_floor_NOTHING_about_the_outcome_is_published(clients: AsyncClient):
    """The floor publishes volume, never outcome — not even a yes/no.

    A first cut of the 2026-08-17 fix published `any_ok` here, reasoning that "has it EVER
    answered?" survives any sample size. It broke both of this module's rules at once. On a quiet
    endpoint it exposed the OUTCOME of a single tenant's single call, which is the leak the floor
    exists to prevent. And since `samples` counts 4xx while successes do not, one caller's malformed
    422 published `any_ok: false` — making a healthy endpoint look broken to every other tenant,
    the exact failure `test_a_caller_error_is_not_held_against_the_provider` guards."""
    for _ in range(3):
        await _record(EP, 500)
    thin = (await _observed([EP]))[EP]
    assert thin["samples"] == 3
    assert all(thin[k] is None for k in ("ok_rate", "p50_ms", "p95_ms", "last_ok_days"))
    assert "any_ok" not in thin

    await _record("caller.error.only", 422)
    one_bad_call = (await _observed(["caller.error.only"]))["caller.error.only"]
    assert one_bad_call["ok_rate"] is None, "one agent's bad parameters say nothing about the endpoint"


async def test_never_worked_is_read_off_DECIDED_samples_only(clients: AsyncClient):
    """"Never worked" has to mean the provider failed the calls that were ITS to answer. Above the
    floor `ok_rate == 0` says exactly that — 4xx is already excluded from the rate — so ranking can
    demote a genuinely broken endpoint without a single caller error being able to trigger it."""
    from treg.domain.catalog import store as cs
    for _ in range(6):
        await _record(EP, 503)                       # the provider failing, decisively
    assert (await _observed([EP]))[EP]["ok_rate"] == 0.0

    for _ in range(6):
        await _record("all.caller.errors", 422)      # six bad requests from callers
    caller_fault = (await _observed(["all.caller.errors"]))["all.caller.errors"]
    assert caller_fault["samples"] == 6 and caller_fault["ok_rate"] is None

    # and ranking follows: decisively-failing sinks below never-measured, caller-errors-only does not
    rows = [({"id": i, "tier": "extended", "verified": None, "cost": None}, 6)
            for i in ("broken", "untried", "caller-fault")]
    order = [ep["id"] for ep, _ in cs.rerank(rows, {
        "broken": {"samples": 6, "ok_rate": 0.0},          # the provider failed every decided call
        "untried": {"samples": 0, "ok_rate": None},        # nobody has called it
        "caller-fault": {"samples": 6, "ok_rate": None},   # six 422s and nothing decided
    })]
    assert order[-1] == "broken"
    assert order.index("caller-fault") < order.index("broken"), \
        "caller errors must not sink an endpoint the way a real failure does"


async def test_a_relayed_405_is_the_CATALOGS_failure_not_the_callers(clients: AsyncClient):
    """The one 4xx the caller cannot have caused.

    On a catalog call the method is not the caller's to choose: `_resolve_marketplace_call` refuses
    a mismatch with a 400 before anything is relayed. So a 405 coming back from the provider means
    the method THIS CATALOG RECORDED was rejected upstream — a stale contract, which is the single
    thing these numbers exist to surface. Counting it as "the caller sent bad parameters" is what
    let `tikhub.tiktok-ads-search-ads` show `WORKS — (7)` while being uncallable by anyone."""
    from treg.routers.views import catalog as catalog_views
    for _ in range(7):
        await _record(EP, 405)
    got = (await _observed([EP]))[EP]
    assert got["samples"] == 7
    assert got["ok_rate"] == 0.0, "seven straight 405s are decided evidence, not unknown"
    assert got["last_ok_days"] is None
    assert catalog_views.pct(got["ok_rate"]) == "0%"

    # …and an ordinary caller error is still excluded, or this trades one wrong reading for another
    for _ in range(7):
        await _record("other.endpoint", 422)
    caller_fault = (await _observed(["other.endpoint"]))["other.endpoint"]
    assert caller_fault["ok_rate"] is None


async def test_HTTP_search_orders_equal_matches_on_observed_evidence(clients: AsyncClient):
    """Pin the HTTP wiring with an order the catalog's default order gets wrong.

    The stale row starts earlier in file order. With 405 classified correctly it must fall behind a
    merely-poor endpoint; removing either the 405 classification or the route's rerank call puts it
    first again.
    """
    stale = "apify.tiktok-ads.library.search"
    poor = "tikhub.tiktok-ads-search-ads"
    for _ in range(endpoint_stats.MIN_SAMPLES):
        await _record(stale, 405)
    for status in (200, 200, 200, 200, 503):
        await _record(poor, status)
    await catalog_stats.refresh(session_maker, now=_now() + timedelta(minutes=2))

    cold = await clients.get("/catalog/search", params={"q": "ad library", "limit": 100})
    assert cold.status_code == 200
    await app.state.endpoint_observation_reader.wait_for_idle()
    rows = (await clients.get(
        "/catalog/search", params={"q": "ad library", "limit": 100})).json()["results"]
    ids = [row["id"] for row in rows]
    assert ids.index(poor) < ids.index(stale), ids


async def test_a_platform_shelf_carries_each_endpoints_calls(clients: AsyncClient):
    """The platform page leads with what agents use, so the shelf ships each endpoint's calls."""
    cold = (await clients.get("/catalog/platforms/tiktok")).json()
    used = cold["domains"][0]["rows"][0]["endpoints"][-1]["id"]
    for _ in range(3):
        await _record(used, 200)
    await catalog_stats.refresh(session_maker, now=_now() + timedelta(minutes=2))
    await app.state.endpoint_observation_reader.reset()
    await clients.get("/catalog/platforms/tiktok")
    await app.state.endpoint_observation_reader.wait_for_idle()
    body = (await clients.get("/catalog/platforms/tiktok")).json()
    eps = {e["id"]: e for d in body["domains"] for r in d["rows"] for e in r["endpoints"]}
    assert eps[used]["observed"]["samples"] == 3
    assert all("observed" in e for e in eps.values())


async def test_ok_rate_excludes_router_fallbacks_and_counts_first_choice_only(clients: AsyncClient):
    """Fallback attempts (:r1+) receive requests earlier providers failed on, so pooling them
    with direct and first-choice (:r0) calls makes fallback providers look broken."""
    for i in range(4):
        await _record(EP, 200, call_ref=f"d{i}")
    await _record(EP, 200, call_ref="p0:r0")
    await _record(EP, 500, call_ref="p1:r0")
    # Ten fallback failures (both explicit routed_fallback and legacy :r<n> call_ref) + a poll.
    for i in range(5):
        await _record(EP, 502, call_ref=f"fb{i}:r1")
        await _record(EP, 502, call_ref=f"fbx{i}:r4", routed_fallback=True)
    # Quality-reordered / skip-recovered first choice (:r2 with routed_fallback=False) counts.
    await _record(EP, 200, call_ref="q1:r2", routed_fallback=False)
    # An async poll under a fallback (:r1:p1) is a direct poll, not a waterfall fallback.
    await _record(EP, 200, call_ref="p2:r1:p1")
    # A fallback-only endpoint with no first-choice floor stays unmeasured (ok_rate None).
    for i in range(8):
        await _record("fallback.only", 500, call_ref=f"only{i}:r2")

    got = (await _observed([EP, "fallback.only"]))
    ep = got[EP]
    assert ep["samples"] == 18
    assert ep["decided"] == 8
    assert ep["ok_rate"] == round(7 / 8, 4)
    assert got["fallback.only"]["samples"] == 8
    assert got["fallback.only"]["decided"] == 0
    assert got["fallback.only"]["ok_rate"] is None


def _published_counts(node) -> list[int]:
    if isinstance(node, dict):
        own = [node[key] for key in ("samples", "decided", "hit_samples") if isinstance(node.get(key), int)]
        return own + [n for value in node.values() for n in _published_counts(value)]
    return [n for value in node for n in _published_counts(value)] if isinstance(node, list) else []


async def test_open_answers_carry_call_bands_and_a_rank_never_the_exact_counts(clients: AsyncClient, monkeypatch):
    """Exact counts, summed over the open catalog, are the registry's whole traffic."""
    calls: dict[str, int] = {}

    class Reader:
        async def get_many(self, endpoint_ids):
            for endpoint_id in endpoint_ids:
                calls.setdefault(endpoint_id, 1_234_567 + len(calls))
            return {i: {"samples": calls[i], "decided": 45_678, "ok_rate": 0.98, "p50_ms": 40, "p95_ms": 90,
                        "last_ok_days": 0, "hit_rate": 0.9, "hit_samples": 6_789} for i in endpoint_ids}

        def pending(self, endpoint_ids):
            return False

    monkeypatch.setattr(app.state, "endpoint_observation_reader", Reader())
    monkeypatch.setattr(mcp_server, "_endpoint_observation_reader", Reader())
    shelf = (await clients.get("/catalog/platforms/tiktok")).json()
    rows = [e for d in shelf["domains"] for r in d["rows"] for e in r["endpoints"]]
    assert sorted(rows, key=lambda e: e["usage_rank"]) == sorted(rows, key=lambda e: -calls[e["id"]])
    assert {e["usage_rank"] for e in rows} == set(range(1, len(rows) + 1))

    for path in ("/catalog/platforms/tiktok?include_hidden=1", "/catalog/search?q=tiktok+comments",
                 "/catalog/search?q=tiktok+comments&engine=agent", "/catalog/search?q=tiktok&sort=newest",
                 f"/catalog/endpoints/{EP}"):
        answer = await clients.get(path)
        assert answer.status_code == 200, (path, answer.text[:300])
        counts = _published_counts(answer.json())
        assert counts and set(counts) <= {100_000, 10_000, 1_000}, (path, sorted(set(counts)))

    found = await mcp_server._catalog_search_impl("tiktok comments")
    assert found["results"] and {r["samples"] for r in found["results"]} == {100_000}

    provider = await clients.get("/tools/tikhub")
    assert "100k+ calls measured" in provider.text


@pytest.mark.parametrize("calls, band, label", [
    (0, 0, "0"), (19, 19, "19"), (20, 20, "20+"), (99, 50, "50+"), (999, 100, "100+"),
    (1_000, 1_000, "1k+"), (99_999, 10_000, "10k+"), (5_000_000, 100_000, "100k+")])
def test_a_call_count_is_published_as_the_band_it_reaches(calls, band, label):
    assert endpoint_stats.call_band(calls) == band
    assert endpoint_stats.calls_label(calls) == label
