"""The archive: mode gate, eligibility policy, cache key, recorder, serve path and learner.

This file runs in the sqlite suite and in CI's serial Postgres job, so every recorder test also
round-trips the archive tables on both engines.
"""

from __future__ import annotations

import json
import re

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from treg import archive, audit
from treg.application.call import service as call_service
from treg.archive import cache_key, policy, storable
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import ArchiveKey, ArchiveSnapshot


# ---------------------------------------------------------------------------------------------
# Mode: a typo must disable, never enable

@pytest.mark.parametrize("raw,expected", [
    ("SERVE", "serve"), ("  shadow ", "shadow"),          # env-var hygiene
    ("on", "off"), ("", "off"),                            # typos degrade to off
])
def test_mode_parses_and_degrades(monkeypatch, raw, expected):
    from treg.config import get_settings
    monkeypatch.setattr(get_settings(), "archive_mode", raw)
    assert archive.mode() == expected


# ---------------------------------------------------------------------------------------------
# Policy: forbidden on every uncertain branch

def test_policy_defaults():
    # An UNJUDGED entry defaults to transient.
    assert policy(None) == "forbidden"                              # no entry: never
    assert policy({}) == "forbidden"                                # empty ≈ no entry: never
    assert policy({"kind": "data"}) == "transient"                  # unjudged license
    assert policy({"cache": "everything"}) == "transient"           # unknown value (kind: data)
    assert policy({"cache": {"mode": "keep"}}) == "transient"       # unknown value, dict form
    # Only a DATA read is ever cached: a poll's "running" or an account's balance must not be.
    for kind in ("action", "utility", "account", "ACCOUNT ", "anything-else"):
        assert policy({"kind": kind}) == "forbidden", kind
        assert policy({"kind": kind, "cache": "archive"}) == "forbidden", kind


def test_sharing_is_whose_question_not_whether_bytes_are_kept():
    """Storage (the licence) and sharing (who asked) are separate dimensions."""
    judged = {"scope": "any_account", "cache": {"mode": "transient", "license_quote": "q"}}
    # treg's platform key: public, whatever the entry says.
    assert archive.sharing(judged, own_credential=False) == "public"
    assert archive.sharing({"scope": "own_account"}, own_credential=False) == "public"
    # The org's own credential: the org's question by default - a judged licence does NOT
    # make it public - and the connection's on an own_account endpoint.
    assert archive.sharing(judged, own_credential=True) == "org"
    assert archive.sharing({"scope": "any_account"}, own_credential=True) == "org"
    assert archive.sharing({"scope": "own_account"}, own_credential=True) == "connection"
    assert archive.sharing({"scope": "own_account", "cache": {"sharing": "public"}},
                           own_credential=True) == "connection"   # scope wins (the store refuses it anyway)
    # Only the endpoint's own declaration opens an own-credential answer to other teams.
    assert archive.sharing({"scope": "any_account", "cache": {"sharing": "public"}},
                           own_credential=True) == "public"
    assert archive.sharing({"cache": {"sharing": "org"}}, own_credential=True) == "org"
    assert archive.sharing(None, own_credential=True) == "org"


def test_scope_tags_are_most_specific_first_and_key_apart():
    assert archive.scope_tags("public", 7, [3]) == [""]
    assert archive.scope_tags("org", 7, [3]) == ["org:7", ""]
    assert archive.scope_tags("connection", 7, [9, 3]) == ["conn:7:3+9"]
    assert archive.scope_tags("connection", 7, []) == ["conn:7:"]
    public = cache_key("GET", "p.e", "https://api.x/q?a=1")
    org = cache_key("GET", "p.e", "https://api.x/q?a=1", scope="org:7")
    conn = cache_key("GET", "p.e", "https://api.x/q?a=1", scope="conn:7:3")
    assert len({public, org, conn}) == 3
    assert public == cache_key("GET", "p.e", "https://api.x/q?a=1", scope="")   # legacy hash
    assert org != cache_key("GET", "p.e", "https://api.x/q?a=1", scope="org:8")
    # A judged forbidden is always respected, whatever the default says.
    assert policy({"cache": "forbidden"}) == "forbidden"
    assert policy({"cache": {"mode": "forbidden", "license_quote": "q"}}) == "forbidden"


def test_keep_all_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_default_policy", "forbidden")
    assert policy({"kind": "data"}) == "forbidden"
    assert policy({"cache": "transient"}) == "transient"            # judged stays judged


def test_policy_accepts_judged_entries():
    assert policy({"cache": "transient"}) == "transient"
    assert policy({"cache": "archive"}) == "archive"
    # Provenance form — the catalog carries the license quote alongside, policy reads only mode.
    entry = {"cache": {"mode": "archive", "license_quote": "CC0", "source_url": "https://x"}}
    assert policy(entry) == "archive"
    assert storable(entry)
    assert not storable({"kind": "action", "cache": "archive"})


# ---------------------------------------------------------------------------------------------
# Cache key: canonical, deterministic, and blind to transport noise

def test_key_is_deterministic_and_canonical():
    a = cache_key("POST", "prov.x", "https://api.x/v1/q?b=2&a=1", b'{"z": 1, "a": 2}')
    b = cache_key("post", "prov.x", "https://api.x/v1/q?a=1&b=2", b'{"a": 2, "z": 1}')
    assert a == b and len(a) == 64


def test_key_separates_real_differences():
    base = cache_key("GET", "prov.x", "https://api.x/v1/q?a=1")
    assert base != cache_key("POST", "prov.x", "https://api.x/v1/q?a=1")      # method
    assert base != cache_key("GET", "prov.y", "https://api.x/v1/q?a=1")       # endpoint id
    assert base != cache_key("GET", "prov.x", "https://api.x/v1/q?a=2")       # param value
    assert base != cache_key("GET", "prov.x", "https://api.x/v1/q?a=1&b=1")   # extra param


def test_key_ignores_caller_noise_headers():
    quiet = cache_key("GET", "p.e", "https://api.x/q?a=1")
    noisy = cache_key("GET", "p.e", "https://api.x/q?a=1", headers={
        "Authorization": "Bearer zzz", "Cookie": "s=1", "User-Agent": "curl",
        "X-Treg-Token": "t", "Accept-Encoding": "gzip", "traceparent": "00-x",
    })
    assert quiet == noisy
    # …but Accept genuinely changes some vendors' answers, so it keys.
    assert quiet != cache_key("GET", "p.e", "https://api.x/q?a=1",
                              headers={"Accept": "text/csv"})


def test_key_non_json_body_hashes_raw():
    a = cache_key("POST", "p.e", "https://api.x/q", b"plain text body")
    b = cache_key("POST", "p.e", "https://api.x/q", b"plain text body")
    c = cache_key("POST", "p.e", "https://api.x/q", b"other text body")
    assert a == b != c


# ---------------------------------------------------------------------------------------------
# The recorder (PR 2): observe metered platform answers, never touch the call

EP = "tikhub.tiktok.video.comments"   # tier-4 eligible in the test allow-list, GET, $0.001/call


@pytest.fixture
def platform_on(monkeypatch):
    """Tier 4 the way a deploy turns it on (mirrors test_marketplace_call)."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATFORM-TIKHUB-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def shadow(platform_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_mode", "shadow")


async def _rows():
    await archive.drain()
    async with session_maker() as s:
        keys = (await s.execute(select(ArchiveKey))).scalars().all()
        snaps = (await s.execute(
            select(ArchiveSnapshot).order_by(ArchiveSnapshot.version))).scalars().all()
        return keys, snaps


async def test_recorder_observes_a_metered_call(clients: AsyncClient, shadow):
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r.status_code == 200, r.text
    keys, snaps = await _rows()
    assert len(keys) == 1 and len(snaps) == 1
    assert keys[0].endpoint_id == EP and keys[0].provider == "tikhub"
    # No cache field on this entry → the keep-all default applies: bytes are stored.
    assert keys[0].policy == "transient"
    assert snaps[0].body is not None and snaps[0].body_of is None
    assert snaps[0].size_bytes > 0 and len(snaps[0].content_hash) == 64
    assert snaps[0].origin == "caller"


async def test_recorder_off_by_default(clients: AsyncClient, platform_on):
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200
    keys, snaps = await _rows()
    assert keys == [] and snaps == []


async def test_storable_policy_keeps_bytes_and_dedups(clients: AsyncClient, shadow, monkeypatch):
    entry = catalog_store.load().by_id[EP]
    monkeypatch.setitem(entry, "cache", "transient")
    r1 = await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()                              # land the recording before the repeat
    r2 = await clients.get(f"/call/{EP}?aweme_id=7")   # same key, identical echo answer
    assert r1.status_code == r2.status_code == 200
    keys, snaps = await _rows()
    assert len(keys) == 1 and [s.version for s in snaps] == [1, 2]
    assert keys[0].policy == "transient"
    assert snaps[0].body is not None                    # bytes kept once…
    assert snaps[1].body is None and snaps[1].body_of == snaps[0].id  # …then referenced
    assert keys[0].stable_seen == 1 and keys[0].change_seen == 0


async def test_different_answer_counts_as_change(clients: AsyncClient, shadow, monkeypatch):
    monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "transient")
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"n": 1}'))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()                              # land v1 before the differing answer
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"n": 2}'))
    await clients.get(f"/call/{EP}?aweme_id=7")
    keys, snaps = await _rows()
    assert len(keys) == 1 and len(snaps) == 2
    assert keys[0].change_seen == 1 and keys[0].stable_seen == 0
    assert keys[0].last_changed_at is not None
    assert snaps[0].body == b'{"n": 1}' and snaps[1].body == b'{"n": 2}'


async def test_oversized_body_is_counted_not_kept(clients: AsyncClient, shadow, monkeypatch):
    monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "transient")
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", 4)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200
    _, snaps = await _rows()
    assert len(snaps) == 1 and snaps[0].body is None and snaps[0].size_bytes > 4


async def test_error_responses_are_not_recorded(clients: AsyncClient, shadow, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(500, b"boom"))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 500
    keys, snaps = await _rows()
    assert keys == [] and snaps == []


async def test_a_recorder_crash_never_fails_the_call(clients: AsyncClient, shadow, monkeypatch):
    async def _boom(**kwargs):
        raise RuntimeError("recorder exploded")
    monkeypatch.setattr(archive, "_store", _boom)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200, r.text
    await archive.drain()


# ---------------------------------------------------------------------------------------------
# The catalog cache field (PR 3): one judgment at the file header covers the provider

def test_every_declared_cache_field_in_the_catalog_is_valid():
    """A judged entry must be complete: a known mode, and provenance when declared as a dict.
    Absent is always legal (⇒ forbidden). This is the validator for the whole shipped catalog."""
    for ep in catalog_store.load().by_id.values():
        declared = ep.get("cache")
        if declared is None:
            continue
        if isinstance(declared, dict):
            if "mode" not in declared:
                # Comparison / sharing declarations do not claim a license or override the
                # default policy.
                assert set(declared) <= {"ignore_paths", "sharing"}, ep["id"]
                assert archive.policy(ep) == archive.policy({**ep, "cache": None})
                continue
            assert declared.get("mode") in ("forbidden", "transient", "archive"), ep["id"]
            assert declared.get("license_quote"), f"{ep['id']}: judged cache needs its quote"
            assert declared.get("source_url"), f"{ep['id']}: judged cache needs its source"
            assert declared.get("checked"), f"{ep['id']}: judged cache needs its check date"
        else:
            assert declared in ("forbidden", "transient", "archive"), ep["id"]


# ---------------------------------------------------------------------------------------------
# The phase-0 report (PR 3): GET /admin/archive

async def test_admin_archive_report(clients: AsyncClient, shadow, monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", "ADM-TOKEN")
    get_settings.cache_clear()
    try:
        monkeypatch.setattr(get_settings(), "archive_mode", "shadow")
        monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "transient")
        await clients.get(f"/call/{EP}?aweme_id=7")
        await clients.get(f"/call/{EP}?aweme_id=7")   # refetch, identical ⇒ stable
        await clients.get(f"/call/{EP}?aweme_id=9")   # second key
        await archive.drain()

        assert (await clients.get("/admin/archive")).status_code == 403  # org token is not admin
        r = await clients.get("/admin/archive", headers={"X-Treg-Token": "ADM-TOKEN"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["mode"] == "shadow" and d["keys"] == 2 and d["snapshots"] == 3
        assert d["bodies_kept"] == 3 and d["kept_bytes"] > 0   # counts readable versions, including dedup
        row = next(x for x in d["endpoints"] if x["endpoint_id"] == EP)
        assert row == {"endpoint_id": EP, "provider": "tikhub", "policy": "transient",
                       "keys": 2, "refetches": 1, "stable": 1, "changed": 0,
                       "change_ratio": 0.0, "newest_fetch": row["newest_fetch"],
                       "hits": row["hits"], "kept_bytes": row["kept_bytes"]}
        assert row["newest_fetch"] is not None and row["kept_bytes"] > 0
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------------------------
# Serving (PR 4): the cache answers instead of the vendor; money is IDENTICAL to a live call

def test_ttl_fixed_guesses_and_vendor_ceiling():
    assert archive.ttl_for({"capability": "crypto.price.current"}) == 300
    assert archive.ttl_for({"capability": "ads.library.search"}) == 3600      # table default
    assert archive.ttl_for({"capability": "people.email.verify"}) == 7 * 86400
    # The vendor's declared ceiling CAPS, never widens.
    assert archive.ttl_for({"capability": "people.email.verify",
                            "cache": {"mode": "transient", "max_age_s": 60}}) == 60
    assert archive.ttl_for({"capability": "crypto.price.current",
                            "cache": {"mode": "transient", "max_age_s": 86400}}) == 300


def test_volatile_capabilities_cap_the_window_hard():
    # A segment naming moving data caps the default whatever the family says.
    assert archive.ttl_for({"capability": "stocks.quote.live"}) == 60
    assert archive.ttl_for({"capability": "tiktok.live.status"}) == 60
    assert archive.ttl_for({"capability": "weibo.trending.hot_search"}) == 300
    assert archive.ttl_for({"capability": "x.trends.by_woeid"}) == 300
    assert archive.ttl_for({"capability": "people.headcount_trend"}) == 7 * 86400  # not a segment
    assert archive.ttl_for({"capability": "crypto.price.current"}) == 300           # unchanged
    assert archive.volatile_max_age_s({"capability": "people.email.find"}) is None
    assert archive.volatile_max_age_s({"capability": "stocks.quote.live"}) == 60
    assert archive.volatile_max_age_s(None) is None


async def test_a_learned_timer_never_outlives_a_volatile_capability(clients, serve, monkeypatch):
    """The learner cannot tell "flat over the weekend" from "stable": a live quote key that
    learned a long timer is still capped at the volatile ceiling when served."""
    from datetime import timedelta
    monkeypatch.setitem(catalog_store.load().by_id[EP], "capability", "tiktok.live.status")
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    async with session_maker() as session:
        key = (await session.execute(select(ArchiveKey))).scalars().one()
        snap = (await session.execute(select(ArchiveSnapshot))).scalars().one()
        key.ttl_s = 86400
        snap.fetched_at -= timedelta(seconds=120)
        session.add(key)
        session.add(snap)
        await session.commit()
    events = []
    monkeypatch.setattr(call_service.analytics, "capture",
                        lambda who, event, props, **kw: events.append((event, props)))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and "x-treg-cache" not in r.headers
    props = [p for e, p in events if e == "tool_called"][-1]
    assert props["cache_outcome"] == "stale" and props["cache_window_s"] == 60


@pytest.fixture
def serve(platform_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_mode", "serve")
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", EP)
    monkeypatch.setattr(get_settings(), "archive_serve_percent", 100)
    monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "transient")


async def _spend_entries(clients):
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    return (await clients.get(f"/orgs/{org_id}/balance")).json()["entries"]["items"]


async def test_a_repeat_hit_serves_stored_bytes_at_the_repeat_price(clients: AsyncClient, serve):
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r1.status_code == 200 and "x-treg-cache" not in r1.headers
    await archive.drain()
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r2.status_code == 200, r2.text
    assert r2.headers["X-Treg-Cache"] == "hit"
    assert int(r2.headers["X-Treg-Age"]) >= 0 and r2.headers["X-Treg-Fetched-At"]
    assert r2.content == r1.content                      # verbatim stored bytes
    # The team paid full price for this question once (the live call); its second call is a
    # REPEAT and settles at archive_hit_repeat_price_percent (10) of the live price. Same
    # reserve/settle shape - the settle just closes the hold for less and refunds the rest.
    live, hit = int(r1.headers["X-Treg-Cost-Micro"]), int(r2.headers["X-Treg-Cost-Micro"])
    assert live > 0 and hit == live * 10 // 100
    entries = await _spend_entries(clients)
    assert [e["kind"] for e in entries[:4]] == ["settle", "reserve", "settle", "reserve"]
    assert entries[0]["meta"]["cached"] is True and entries[0]["meta"]["cache_price_percent"] == 10
    assert "cached" not in entries[2]["meta"]
    # The audit rows disagree on the tag and on the charge.
    await audit.drain()
    rows = (await clients.get("/calls")).json()
    assert [row.get("cached") for row in rows[:2]] == [True, False]


async def test_each_team_pays_full_price_once_per_question(clients: AsyncClient, serve):
    """"Second call per TEAM": another team's first call on a question already in the archive is
    a hit at FULL price (the archive saved treg a vendor call, not the team its first price);
    only that team's own second call is a repeat."""
    from conftest import verified_signup
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await archive.drain()
    live = int(r1.headers["X-Treg-Cost-Micro"])
    other = await verified_signup(clients, json={"email": "second-team@example.com"})
    headers = {"X-Treg-Token": other.json()["token"]}
    b1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=headers)
    assert b1.status_code == 200 and b1.headers["X-Treg-Cache"] == "hit"
    assert int(b1.headers["X-Treg-Cost-Micro"]) == live          # B's first: full price
    b2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=headers)
    assert b2.headers["X-Treg-Cache"] == "hit"
    assert int(b2.headers["X-Treg-Cost-Micro"]) == live * 10 // 100   # B's second: repeat
    a2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert int(a2.headers["X-Treg-Cost-Micro"]) == live * 10 // 100   # A's second: repeat
    # A different question starts A over at full price, hit or not.
    await clients.get(f"/call/{EP}?aweme_id=8")
    await archive.drain()
    other_q = await clients.get(f"/call/{EP}?aweme_id=8", headers=headers)
    assert other_q.headers["X-Treg-Cache"] == "hit"
    assert int(other_q.headers["X-Treg-Cost-Micro"]) == live
    from treg.models import ArchiveKeyOrg
    async with session_maker() as s:
        rows = (await s.execute(select(ArchiveKeyOrg))).scalars().all()
    assert len(rows) == 4 and sorted(r.calls for r in rows) == [1, 1, 2, 2]


async def test_a_paid_call_marks_its_question_only_where_the_archive_serves(
        clients: AsyncClient, serve, monkeypatch):
    """A mark only prices a hit, so an endpoint off the serving allowlist is recorded but never
    marked; once the endpoint serves, the next paid call marks it."""
    from treg.models import ArchiveKeyOrg
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", "some.other.endpoint")
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and int(r.headers["X-Treg-Cost-Micro"]) > 0
    await archive.drain()
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveKey))).scalars().all() != []
        assert (await s.execute(select(ArchiveKeyOrg))).scalars().all() == []
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", EP)
    hit = await clients.get(f"/call/{EP}?aweme_id=7")
    assert hit.headers["X-Treg-Cache"] == "hit"
    assert hit.headers["X-Treg-Cost-Micro"] == r.headers["X-Treg-Cost-Micro"]   # first mark: full
    async with session_maker() as s:
        assert [m.calls for m in (await s.execute(select(ArchiveKeyOrg))).scalars()] == [1]


async def test_repeat_price_at_100_percent_bills_like_live(clients: AsyncClient, serve, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_hit_repeat_price_percent", 100)
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await archive.drain()
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r2.headers["X-Treg-Cache"] == "hit"
    assert r2.headers["X-Treg-Cost-Micro"] == r1.headers["X-Treg-Cost-Micro"]
    entries = await _spend_entries(clients)
    assert entries[0]["meta"]["cache_price_percent"] == 100


async def test_a_metered_repeat_hit_after_a_forced_live_call_is_still_a_repeat(clients, serve):
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    live = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Cache-Control": "no-cache"})
    await archive.drain()
    hit = await clients.get(f"/call/{EP}?aweme_id=7")
    assert hit.headers["X-Treg-Cache"] == "hit"
    assert int(hit.headers["X-Treg-Cost-Micro"]) == int(live.headers["X-Treg-Cost-Micro"]) * 10 // 100


# ---------------------------------------------------------------------------------------------
# Own-key calls: recorded for the team, served back free, crossing teams only where judged

@pytest.fixture
def own_key_serve(serve, monkeypatch):
    """Serving on, EP storable by the UNJUDGED default (no `cache:` declaration on the entry) -
    the case where an own-key answer must stay with its team."""
    monkeypatch.delitem(catalog_store.load().by_id[EP], "cache")


OWN = b'{"answer": "fetched on the team\'s own key", "n": 7}'
PLAT = b'{"answer": "fetched on treg\'s platform key", "n": 7}'


def _vendor_says(monkeypatch, body: bytes) -> None:
    """The echo upstream quotes the Authorization header back, which is exactly what the archive
    must refuse to store for an own key (see the echo test below) - so own-key recording tests
    stand in a vendor that answers without echoing."""
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, body))


async def _own_key(clients, headers=None):
    r = await clients.post("/secrets", json={"name": "tikhub", "value": "MKKEY"}, headers=headers or {})
    assert r.status_code == 200, r.text


async def test_an_own_key_answer_is_recorded_and_served_back_free(
        clients: AsyncClient, own_key_serve, monkeypatch):
    _vendor_says(monkeypatch, OWN)
    await _own_key(clients)
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r1.status_code == 200 and r1.content == OWN
    assert "X-Treg-Cost-Micro" not in r1.headers               # own key: never metered
    keys, snaps = await _rows()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    assert len(snaps) == 1 and snaps[0].origin_org_id == org_id and snaps[0].body
    _vendor_says(monkeypatch, b'{"changed": true}')            # must not be asked
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r2.status_code == 200 and r2.headers["X-Treg-Cache"] == "hit"
    assert r2.content == OWN
    assert "X-Treg-Cost-Micro" not in r2.headers               # a hit on an own key is free
    assert [e["kind"] for e in await _spend_entries(clients)] == ["grant"]  # no money moved
    await audit.drain()
    rows = (await clients.get("/calls")).json()
    assert [row.get("cached") for row in rows[:2]] == [True, False]
    assert all(row["has_result"] for row in rows[:2])
    result = (await clients.get(f"/calls/{rows[1]['id']}/result")).json()
    assert result["stored"] and result["response"]["body_text"] == OWN.decode()


async def test_an_own_key_answer_is_the_orgs_question_and_never_another_teams(
        clients: AsyncClient, own_key_serve, monkeypatch):
    from conftest import verified_signup
    _vendor_says(monkeypatch, OWN)
    await _own_key(clients)
    await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await archive.drain()
    keys, _ = await _rows()
    assert [k.scope for k in keys] == ["org"]                  # keyed to the org, not public
    events = []
    monkeypatch.setattr(call_service.analytics, "capture",
                        lambda who, event, props, **kw: events.append((event, props)))
    other = await verified_signup(clients, json={"email": "stranger@example.com"})
    headers = {"X-Treg-Token": other.json()["token"]}
    _vendor_says(monkeypatch, PLAT)
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=headers)  # metered, tier 4
    assert r.status_code == 200 and "x-treg-cache" not in r.headers
    assert r.content == PLAT                                   # the vendor answered, on treg's key
    props = [p for e, p in events if e == "tool_called"][-1]
    assert props["cache_outcome"] == "key_missing"             # the public key had nothing
    assert props["cache_sharing"] == "public"
    # Now a public answer exists: the stranger's next call is a hit - a REPEAT for them (their
    # live call above was their first paid call on the question). The own-key team still reads
    # its OWN answer first: the org key wins over the public one.
    await archive.drain()
    _vendor_says(monkeypatch, b'{"changed": true}')
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=headers)
    assert r2.headers["X-Treg-Cache"] == "hit" and r2.content == PLAT
    assert int(r2.headers["X-Treg-Cost-Micro"]) == int(r.headers["X-Treg-Cost-Micro"]) * 10 // 100
    mine = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert mine.headers["X-Treg-Cache"] == "hit" and mine.content == OWN
    assert "X-Treg-Cost-Micro" not in mine.headers
    mine_props = [p for e, p in events if e == "tool_called"][-1]
    assert mine_props["cache_price"] == "free" and mine_props["cache_outcome"] == "hit"
    assert mine_props["cache_sharing"] == "org" and mine_props["cache_scope"] == "org"
    keys, _ = await _rows()
    assert sorted(k.scope or "public" for k in keys) == ["org", "public"]


async def test_a_judged_licence_does_not_share_an_own_key_answer_but_an_endpoint_declaration_does(
        clients: AsyncClient, own_key_serve, monkeypatch):
    from conftest import verified_signup
    entry = catalog_store.load().by_id[EP]
    monkeypatch.setitem(entry, "cache", {"mode": "transient", "license_quote": "q",
                                         "source_url": "u", "checked": "2026-09-14"})
    _vendor_says(monkeypatch, OWN)
    await _own_key(clients)
    await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await archive.drain()
    other = await verified_signup(clients, json={"email": "stranger@example.com"})
    headers = {"X-Treg-Token": other.json()["token"]}
    _vendor_says(monkeypatch, PLAT)
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=headers)
    assert "x-treg-cache" not in r.headers and r.content == PLAT   # licence says nothing about who asked
    # The endpoint itself declares the answer independent of who asked: the own-key answer is
    # recorded under the public key and serves the stranger (a metered caller: first = full).
    monkeypatch.setitem(entry, "cache", {"sharing": "public"})
    _vendor_says(monkeypatch, OWN)
    await clients.get(f"/call/{EP}?aweme_id=8")
    await archive.drain()
    keys, _ = await _rows()
    assert sorted(k.scope or "public" for k in keys) == ["org", "public", "public"]
    _vendor_says(monkeypatch, PLAT)
    shared = await clients.get(f"/call/{EP}?aweme_id=8", headers=headers)
    assert shared.headers["X-Treg-Cache"] == "hit" and shared.content == OWN
    assert int(shared.headers["X-Treg-Cost-Micro"]) > 0


async def test_an_own_account_answer_is_the_connections_and_a_reconnect_starts_over(
        clients: AsyncClient, own_key_serve, monkeypatch):
    """`scope: own_account`: the answer is about the credential's account. It is keyed to the
    connection (org + bound secrets); a public answer for the same URL is never consulted, and a
    new connection (a new secret) never sees the old one's history."""
    from conftest import verified_signup
    entry = catalog_store.load().by_id[EP]
    # A legacy/public answer for the same URL, recorded before the scope flips.
    other = await verified_signup(clients, json={"email": "stranger@example.com"})
    headers = {"X-Treg-Token": other.json()["token"]}
    _vendor_says(monkeypatch, PLAT)
    await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=headers)
    await archive.drain()
    monkeypatch.setitem(entry, "scope", "own_account")
    events = []
    monkeypatch.setattr(call_service.analytics, "capture",
                        lambda who, event, props, **kw: events.append((event, props)))
    _vendor_says(monkeypatch, OWN)
    await _own_key(clients)
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert "x-treg-cache" not in r1.headers and r1.content == OWN   # the public answer is not mine
    props = [p for e, p in events if e == "tool_called"][-1]
    assert props["cache_outcome"] == "key_missing" and props["cache_sharing"] == "connection"
    await archive.drain()
    keys, _ = await _rows()
    assert sorted(k.scope or "public" for k in keys) == ["conn", "public"]
    _vendor_says(monkeypatch, b'{"changed": true}')
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r2.headers["X-Treg-Cache"] == "hit" and r2.content == OWN
    assert [p for e, p in events if e == "tool_called"][-1]["cache_scope"] == "conn"
    # Reconnect: a new secret is a new connection, and the old answer is not its answer. (The
    # filler row keeps sqlite from handing the recreated secret the deleted row's id back.)
    secret = next(x for x in (await clients.get("/secrets")).json() if x["name"] == "tikhub")
    assert (await clients.delete(f"/secrets/{secret['id']}")).status_code in (200, 204)
    assert (await clients.post("/secrets", json={"name": "filler", "value": "F"})).status_code == 200
    await _own_key(clients)
    renewed = next(x for x in (await clients.get("/secrets")).json() if x["name"] == "tikhub")
    assert renewed["id"] != secret["id"]
    r3 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert "x-treg-cache" not in r3.headers and r3.content == b'{"changed": true}'


async def test_a_platform_answer_serves_an_own_key_caller_free(
        clients: AsyncClient, own_key_serve, monkeypatch):
    from conftest import verified_signup
    other = await verified_signup(clients, json={"email": "stranger@example.com"})
    headers = {"X-Treg-Token": other.json()["token"]}
    _vendor_says(monkeypatch, PLAT)
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=headers)   # tier 4, recorded
    assert int(r1.headers["X-Treg-Cost-Micro"]) > 0
    await archive.drain()
    await _own_key(clients)
    _vendor_says(monkeypatch, OWN)                             # must not be asked
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r2.headers["X-Treg-Cache"] == "hit" and r2.content == PLAT
    assert "X-Treg-Cost-Micro" not in r2.headers


async def test_an_own_key_answer_echoing_the_key_is_never_recorded(
        clients: AsyncClient, own_key_serve):
    """The echo upstream quotes `Authorization: Bearer MKKEY` back in the body. A team's own key
    must never enter the archive - a judged provider would serve it to another team."""
    await _own_key(clients)
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r1.status_code == 200 and r1.json()["auth"] == "Bearer MKKEY"
    keys, snaps = await _rows()
    assert keys == [] and snaps == []
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r2.status_code == 200 and "x-treg-cache" not in r2.headers
    await audit.drain()
    assert (await clients.get("/calls")).json()[0]["has_result"] is False


async def test_an_own_key_answer_over_the_cap_streams_and_is_not_recorded(
        clients: AsyncClient, own_key_serve, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", 4)
    _vendor_says(monkeypatch, OWN)
    await _own_key(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r.status_code == 200 and r.content == OWN            # whole body, untouched
    keys, snaps = await _rows()
    assert keys == [] and snaps == []
    await audit.drain()
    assert (await clients.get("/calls")).json()[0]["has_result"] is False


async def test_an_own_key_call_with_an_unread_body_never_touches_the_archive(
        clients: AsyncClient, own_key_serve, monkeypatch):
    """A streamed caller body (no Content-Length) is never read on the own-key path, so the
    question cannot be keyed: no lookup, no recording - a wrong key would serve a wrong answer."""
    _vendor_says(monkeypatch, OWN)
    await _own_key(clients)
    async def chunks():
        yield b'{"a":'
        yield b'1}'
    r = await clients.request("GET", f"/call/{EP}?aweme_id=7", content=chunks(),
                              headers={"content-type": "application/json"})
    assert r.status_code == 200, r.text
    keys, snaps = await _rows()
    assert keys == [] and snaps == []
    again = await clients.request("GET", f"/call/{EP}?aweme_id=7", content=chunks(),
                                  headers={"content-type": "application/json"})
    assert again.status_code == 200 and "x-treg-cache" not in again.headers


async def test_own_key_recording_asks_for_identity_encoding(clients: AsyncClient, own_key_serve, monkeypatch):
    seen = {}
    original = call_service.relay
    async def spy(*args, **kwargs):
        seen["force_identity"] = kwargs.get("force_identity")
        return await original(*args, **kwargs)
    monkeypatch.setattr(call_service, "relay", spy)
    await _own_key(clients)
    await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert seen["force_identity"] is True
    monkeypatch.setattr(get_settings(), "archive_mode", "off")
    await clients.get(f"/call/{EP}?aweme_id=9")
    assert seen["force_identity"] is False                      # nothing to record: untouched


@pytest.mark.parametrize("cache_header", [True, False])
async def test_archive_hit_never_invites_review(clients: AsyncClient, serve, monkeypatch, cache_header):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    monkeypatch.setattr(get_settings(), "review_sample_rate", 1)
    original = call_service._served_response

    def stored_response(served, body):
        response = original(served, body)
        if not cache_header:
            response.raw_headers = tuple((name, value) for name, value in response.raw_headers
                                         if name.lower() != b"x-treg-cache")
        return response

    monkeypatch.setattr(call_service, "_served_response", stored_response)
    live = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert live.headers["X-Treg-Hint"] == "review"
    assert live.headers["X-Treg-Review"] == "requested"
    await archive.drain()
    hit = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert hit.status_code == 200 and hit.content == live.content
    assert "X-Treg-Hint" not in hit.headers and "X-Treg-Review" not in hit.headers
    await audit.drain()
    assert (await clients.get("/calls")).json()[0]["cached"] is True


async def test_a_burst_of_hits_on_one_question_writes_its_demand_once(monkeypatch):
    """Every hit on one key writes the same row. One write per interval is the demand signal;
    one per hit is a queue on that row's lock."""
    written: list[str] = []

    async def write(key_hash: str) -> None:
        written.append(key_hash)

    clock = [1_000.0]
    monkeypatch.setattr(archive, "_touch_write", write)
    monkeypatch.setattr(archive, "_touched", {})
    monkeypatch.setattr(archive, "_clock", lambda: clock[0])
    for _ in range(50):
        archive._touch("one-question")
    archive._touch("another")
    clock[0] += archive._TOUCH_EVERY_S - 0.001
    archive._touch("one-question")
    await archive.drain()
    assert written == ["one-question", "another"], "still inside the interval"
    clock[0] += 0.001
    archive._touch("one-question")
    await archive.drain()
    assert written == ["one-question", "another", "one-question"], "and again once it is over"


async def test_a_touch_that_timed_out_is_tried_again_by_the_next_hit(monkeypatch):
    """The write is bounded by a timeout, which cancels it. Its key must not stay marked as
    written, or its demand goes unrecorded for the rest of the interval."""
    import asyncio
    from contextlib import asynccontextmanager

    from treg.infra import db as infra_db

    attempts: list[str] = []

    class Stuck:
        async def execute(self, *args, **kwargs):
            attempts.append("write")
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def stuck_session():
        yield Stuck()

    monkeypatch.setattr(archive, "_touched", {})
    monkeypatch.setattr(archive, "_STORE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(infra_db, "background_session_maker", stuck_session)
    for tries in (1, 2):
        archive._touch("slow")
        await asyncio.gather(*list(archive._pending), return_exceptions=True)
        assert attempts == ["write"] * tries and "slow" not in archive._touched


async def test_a_touch_whose_slot_frees_after_the_waits_share_of_the_budget_opens_no_session(
        monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from treg.infra import db as infra_db

    opened: list[str] = []

    @asynccontextmanager
    async def session():
        opened.append("session")
        yield None

    monkeypatch.setattr(archive, "_touched", {})
    monkeypatch.setattr(archive, "_STORE_TIMEOUT_S", 1.2)
    monkeypatch.setattr(infra_db, "background_session_maker", session)
    sem = archive._get_sem()
    for _ in range(archive._MAX_CONCURRENT_WRITES):
        await sem.acquire()
    loop = asyncio.get_running_loop()
    for _ in range(archive._MAX_CONCURRENT_WRITES):
        loop.call_later(1.0, sem.release)
    archive._touch("late")
    await asyncio.gather(*list(archive._pending), return_exceptions=True)
    assert opened == [] and "late" not in archive._touched


async def test_a_touch_admitted_at_once_may_use_the_whole_budget(
        clients: AsyncClient, shadow, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from treg.infra import db as infra_db

    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    async with session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalars().one()
        key.last_requested_at = None
        s.add(key)
        await s.commit()
        key_hash = key.key_hash

    real_session = infra_db.background_session_maker

    @asynccontextmanager
    async def slow_session():
        await asyncio.sleep(0.6)
        async with real_session() as s:
            yield s

    monkeypatch.setattr(archive, "_touched", {})
    monkeypatch.setattr(archive, "_STORE_TIMEOUT_S", 1.2)
    monkeypatch.setattr(infra_db, "background_session_maker", slow_session)
    archive._touch(key_hash)
    await asyncio.gather(*list(archive._pending), return_exceptions=True)
    keys, _ = await _rows()
    assert keys[0].last_requested_at is not None


async def test_forced_touches_of_one_key_keep_one_in_flight(monkeypatch):
    """Failed recordings of one key each force a touch; while one waits on the key's row the
    rest are dropped, so they cannot take every write slot. One that finished lets the next in."""
    import asyncio

    started: list[str] = []
    release = asyncio.Event()

    async def blocked(key_hash):
        started.append(key_hash)
        await release.wait()

    monkeypatch.setattr(archive, "_touched", {})
    monkeypatch.setattr(archive, "_forced_touches", set())
    monkeypatch.setattr(archive, "_touch_write", blocked)
    for _ in range(3):
        archive._touch("k", force=True)
    archive._touch("other", force=True)
    await asyncio.sleep(0)
    assert sorted(started) == ["k", "other"]
    release.set()
    await asyncio.gather(*list(archive._pending), return_exceptions=True)
    archive._touch("k", force=True)
    await asyncio.gather(*list(archive._pending), return_exceptions=True)
    assert sorted(started) == ["k", "k", "other"]


async def test_a_full_set_of_marks_gives_up_one_key_not_all_of_them(monkeypatch):
    """More keys than marks: the marks of keys still inside their interval are kept, so their
    hits go on writing nothing."""
    written: list[str] = []

    async def write(key_hash: str) -> None:
        written.append(key_hash)

    clock = [1_000.0]
    monkeypatch.setattr(archive, "_touch_write", write)
    monkeypatch.setattr(archive, "_touched", {})
    monkeypatch.setattr(archive, "_clock", lambda: clock[0])
    monkeypatch.setattr(archive, "_MAX_TOUCHED", 3)
    for key in ("a", "b", "c"):
        archive._touch(key)
        clock[0] += 1
    archive._touch("d")
    assert list(archive._touched) == ["b", "c", "d"], "the oldest mark made room"
    for key in ("b", "c", "d"):
        archive._touch(key)
    await archive.drain()
    assert written == ["a", "b", "c", "d"]
    clock[0] += archive._TOUCH_EVERY_S
    archive._touch("e")
    assert list(archive._touched) == ["e"], "marks whose interval is over are dropped first"
    await archive.drain()


async def test_a_hit_is_not_a_new_observation(clients: AsyncClient, serve):
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    await clients.get(f"/call/{EP}?aweme_id=7")          # hit
    keys, snaps = await _rows()
    assert len(snaps) == 1                                # no snapshot added by the hit
    assert keys[0].stable_seen == 0 and keys[0].change_seen == 0
    assert keys[0].last_requested_at is not None          # …but demand was noted


@pytest.mark.parametrize("bypass", [{"Cache-Control": "no-cache"}, {"X-Treg-Max-Age": "0"}])
async def test_a_bypass_header_forces_live(clients: AsyncClient, serve, bypass):
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers=bypass)
    assert r.status_code == 200 and "x-treg-cache" not in r.headers
    _, snaps = await _rows()
    assert len(snaps) == 2                                # the forced live call was recorded


async def test_default_forbidden_never_serves(clients: AsyncClient, platform_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_mode", "serve")
    monkeypatch.setattr(get_settings(), "archive_default_policy", "forbidden")
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", EP)
    monkeypatch.setattr(get_settings(), "archive_serve_percent", 100)
    # With keep-all switched off, an unjudged entry is recorded hash-only and never served.
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and "x-treg-cache" not in r.headers


async def test_shadow_mode_never_serves(clients: AsyncClient, shadow, monkeypatch):
    monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "transient")
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and "x-treg-cache" not in r.headers


# ---------------------------------------------------------------------------------------------
# The learner (PR 5): timers that adjust, noise that stops counting, keys that opt out

async def test_repeated_business_change_is_strict_by_default(clients: AsyncClient, shadow, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    for revenue in (100, 200, 300):
        body = json.dumps({"company": "A", "country": "US", "currency": "USD",
                           "year": 2026, "revenue": revenue}).encode()
        monkeypatch.setattr(call_service, "relay", _fake_relay(200, body))
        response = await clients.get(f"/call/{EP}?aweme_id=7")
        assert response.status_code == 200 and response.content == body
        await archive.drain()
    keys, snaps = await _rows()
    assert keys[0].change_seen == 2 and keys[0].stable_seen == 0
    assert keys[0].ttl_s == 900
    assert len(snaps) == 3 and all(s.body is not None for s in snaps)


async def test_always_changing_key_marks_itself_never_cache(clients: AsyncClient, serve, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    for i in range(5):   # tiny 1-leaf body: the noise guard must NEVER rescue a moving price
        monkeypatch.setattr(call_service, "relay", _fake_relay(200, json.dumps({"price": i}).encode()))
        r = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Cache-Control": "no-cache"})
        assert r.status_code == 200
        await archive.drain()
    keys, _ = await _rows()
    assert keys[0].ttl_s == archive.TTL_NEVER and keys[0].stable_seen == 0
    # …and a fresh call is NOT served from the store, however young the newest snapshot is.
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"price": 99}'))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert "x-treg-cache" not in r.headers


# ---------------------------------------------------------------------------------------------
# The panel (PR 6): the keys endpoint, the extended report, and the page shell

async def test_admin_archive_keys_endpoint(clients: AsyncClient, serve, monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", "ADM-TOKEN")
    get_settings.cache_clear()
    try:
        monkeypatch.setattr(get_settings(), "archive_mode", "serve")
        monkeypatch.setattr(get_settings(), "archive_serve_endpoints", EP)
        monkeypatch.setattr(get_settings(), "archive_serve_percent", 100)
        monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "transient")
        await clients.get(f"/call/{EP}?aweme_id=7")   # live, recorded
        await archive.drain()
        await clients.get(f"/call/{EP}?aweme_id=7")   # hit
        await archive.drain()
        await audit.drain()

        assert (await clients.get(f"/admin/archive/keys?endpoint_id={EP}")).status_code == 403
        r = await clients.get(f"/admin/archive/keys?endpoint_id={EP}",
                              headers={"X-Treg-Token": "ADM-TOKEN"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["endpoint_id"] == EP and len(d["keys"]) == 1
        k = d["keys"][0]
        assert k["ttl_s"] > 0 and k["question"].startswith("GET http")
        assert [v["stored"] for v in k["versions"]] == ["body"]
        # events carry the hit/live distinction the panel's feed shows
        assert [e["cached"] for e in d["events"]] == [True, False]

        rep = (await clients.get("/admin/archive", headers={"X-Treg-Token": "ADM-TOKEN"})).json()
        assert rep["hits_today"] == 1 and rep["refreshes_today"] == 0
        assert rep["change_outcomes"] == dict(archive.change_outcomes)
        assert rep["body_outcomes"] == dict(archive.archive_bodies.outcomes)
        monkeypatch.setitem(archive.change_outcomes, "observation_failed", 123)
        cached = (await clients.get("/admin/archive", headers={"X-Treg-Token": "ADM-TOKEN"})).json()
        assert cached["change_outcomes"]["observation_failed"] == 123
        row = next(x for x in rep["endpoints"] if x["endpoint_id"] == EP)
        assert row["hits"] == 1 and row["kept_bytes"] > 0
    finally:
        get_settings.cache_clear()


async def test_admin_archive_body_viewer(clients: AsyncClient, serve, monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", "ADM-TOKEN")
    get_settings.cache_clear()
    try:
        monkeypatch.setattr(get_settings(), "archive_mode", "serve")
        monkeypatch.setattr(get_settings(), "archive_serve_endpoints", EP)
        monkeypatch.setattr(get_settings(), "archive_serve_percent", 100)
        monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "transient")
        await clients.get(f"/call/{EP}?aweme_id=7", headers={"Cache-Control": "no-cache"})
        await clients.get(f"/call/{EP}?aweme_id=7", headers={"Cache-Control": "no-cache"})
        await archive.drain()
        keys, snaps = await _rows()
        kh = keys[0].key_hash
        assert (await clients.get(f"/admin/archive/body?key_hash={kh}&version=1")).status_code == 403
        adm = {"X-Treg-Token": "ADM-TOKEN"}
        v1 = (await clients.get(f"/admin/archive/body?key_hash={kh}&version=1", headers=adm)).json()
        assert v1["stored"] is True and v1["body_text"] and v1["carried_by_version"] is None
        # v2 was identical ⇒ stored by reference; the viewer follows to the carrier
        v2 = (await clients.get(f"/admin/archive/body?key_hash={kh}&version=2", headers=adm)).json()
        assert v2["stored"] is True and v2["body_text"] == v1["body_text"]
        assert v2["carried_by_version"] == 1
        r = await clients.get(f"/admin/archive/body?key_hash={kh}&version=99", headers=adm)
        assert r.status_code == 404
    finally:
        get_settings.cache_clear()


# ---- the call→archive link: `has_result` on /calls and GET /calls/{id}/result -------------------
# The team-facing read of a stored answer. Only metered platform 2xx calls have one (the archive's
# gate 3); every other row answers `stored: false` with a note saying which case it is.

async def _make_org_and_token(name: str, email: str) -> str:
    from treg import crypto
    from treg.models import Membership, Org, User
    async with session_maker() as db:
        org = Org(name=name, slug=name)
        db.add(org)
        await db.flush()
        user = User(email=email)
        db.add(user)
        await db.flush()
        token = crypto.new_token()
        db.add(Membership(user_id=user.id, org_id=org.id, role="admin",
                          token_hash=crypto.hash_token(token)))
        await db.commit()
    return token


def _as_stored(caller_text: str) -> str:
    """The caller's answer as every reader of the stored copy shows it: treg's own key masked.
    The echo upstream quotes the key it received, and TikHub's row, not marked
    `echoes_credential`, is relayed as it comes."""
    return caller_text.replace("Bearer PLATFORM-TIKHUB-KEY", "***")


async def test_a_recorded_call_links_to_its_stored_answer(clients: AsyncClient, shadow):
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r1.status_code == 200, r1.text
    await archive.drain()
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    assert row["has_result"] is True
    got = await clients.get(f"/calls/{row['id']}/result")
    assert got.status_code == 200, got.text
    d = got.json()
    assert d["stored"] is True and d["note"] is None and d["cached"] is False
    assert d["endpoint_id"] == EP
    assert d["response"]["body_text"] == _as_stored(r1.text)  # the bytes the caller got
    # The X-Treg-Call-Id the call returned reaches the same record as the audit row id.
    by_ref = await clients.get(f"/calls/{r1.headers['X-Treg-Call-Id']}/result")
    assert by_ref.status_code == 200 and by_ref.json()["id"] == row["id"]
    assert d["response"]["status_code"] == 200 and d["response"]["origin"] == "caller"
    assert d["request"]["method"] == "GET"
    assert "aweme_id=7" in d["request"]["url"] and "count=5" in d["request"]["url"]
    assert "PLATFORM-TIKHUB-KEY" not in d["request"]["url"]  # pre-injection shape, no secret


async def test_an_mcp_agent_recovers_a_paid_answer_it_never_received(clients: AsyncClient, shadow):
    """The answer an agent's client gave up on is found by listing recent calls, then read by its
    call_id, without calling the provider again."""
    from test_mcp import _call_tool, mcp_session

    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r1.status_code == 200, r1.text
    await archive.drain()
    await audit.drain()
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        listed = await _call_tool(c, "call_result", {}, token=token)
        [latest] = [row for row in listed["calls"] if row["call_id"] == r1.headers["X-Treg-Call-Id"]]
        got = await _call_tool(c, "call_result", {"call_id": latest["call_id"]}, token=token)
        refused = await _call_tool(c, "call_result", {"call_id": "../orgs"}, token=token)
    assert latest["endpoint_id"] == EP and latest["has_result"] is True
    assert latest["cost_charged_micro"] == int(r1.headers["X-Treg-Cost-Micro"])
    assert got["result"]["response"]["body_text"] == _as_stored(r1.text)
    assert got["page"]["next_offset"] is None and "last page" in got["page"]["note"]
    assert "error" in refused


_LARGE = json.dumps({"rows": [{"n": i, "text": "é" + "x" * 90} for i in range(1000)]}).encode()


async def _large_call(clients: AsyncClient, monkeypatch) -> dict:
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, _LARGE))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and r.content == _LARGE
    await archive.drain()
    await audit.drain()
    return (await clients.get("/calls")).json()[0]


async def test_a_large_stored_answer_comes_back_whole_or_in_pages_that_join(
        clients: AsyncClient, shadow, monkeypatch):
    assert len(_LARGE) > 100_000
    row = await _large_call(clients, monkeypatch)
    whole = (await clients.get(f"/calls/{row['id']}/result")).json()
    assert whole["response"]["body_text"] == _LARGE.decode()
    assert "total_chars" not in whole["response"] and whole["request"]["method"] == "GET"
    pages, offset = [], 0
    while offset is not None:
        got = (await clients.get(f"/calls/{row['id']}/result",
                                 params={"offset": offset, "limit": 30_000})).json()
        assert got["response"]["offset"] == offset
        assert got["response"]["total_chars"] == len(_LARGE.decode())
        assert (got["request"] is None) == (offset > 0)
        pages.append(got["response"]["body_text"])
        offset = got["response"]["next_offset"]
    assert len(pages) == 4 and "".join(pages) == _LARGE.decode()
    past = (await clients.get(f"/calls/{row['id']}/result", params={"offset": 10**7})).json()
    assert past["response"]["body_text"] == "" and past["response"]["next_offset"] is None
    assert (await clients.get(f"/calls/{row['id']}/result", params={"limit": 0})).status_code == 422


async def test_an_mcp_agent_reads_a_large_answer_page_by_page(clients: AsyncClient, shadow, monkeypatch):
    """MCP clients cut long tool replies, so `call_result` returns pages, and says first how long
    the answer is and which offset reads the rest."""
    from test_mcp import _call_tool, mcp_session

    row = await _large_call(clients, monkeypatch)
    token = clients.headers["X-Treg-Token"]
    pages, offset = [], 0
    async with mcp_session(clients) as c:
        while offset is not None:
            got = await _call_tool(c, "call_result", {"call_id": row["call_ref"], "offset": offset},
                                   token=token)
            assert list(got)[:2] == ["team", "page"]
            assert got["page"]["total_chars"] == len(_LARGE.decode())
            pages.append(got["result"]["response"]["body_text"])
            offset = got["page"]["next_offset"]
        small = await _call_tool(c, "call_result", {"call_id": row["call_ref"], "max_chars": 6000},
                                 token=token)
    assert [len(p) for p in pages[:-1]] == [40_000, 40_000] and "".join(pages) == _LARGE.decode()
    assert len(small["result"]["response"]["body_text"]) == 6000
    assert "offset=6000" in small["page"]["note"]


@pytest.mark.parametrize("ua", ["openai-mcp/1.0.0", "Claude-User", "Claude-User/1.0"])
async def test_hosted_chat_call_result_fits_escaped_pages_losslessly(
        clients: AsyncClient, shadow, monkeypatch, ua):
    from test_mcp import _rpc, mcp_session
    from tests.test_marketplace_call import _fake_relay
    from treg.mcp import _CHAT_RESULT_ENVELOPE_BYTES, MCP_RESULT_PAGE_CHARS

    source = ("\x01" * 79 + "漢") * 525
    assert len(json.dumps(source[:MCP_RESULT_PAGE_CHARS], ensure_ascii=False).encode()) > _CHAT_RESULT_ENVELOPE_BYTES
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, source.encode()))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200
    call_id = r.headers["X-Treg-Call-Id"]
    await archive.drain()
    await audit.drain()

    token = clients.headers["X-Treg-Token"]
    parts = []
    offset = 0
    async with mcp_session(clients) as c:
        c.headers["User-Agent"] = ua
        while offset is not None:
            reply = await _rpc(c, "tools/call", {"name": "call_result", "arguments": {
                "call_id": call_id, "offset": offset,
            }}, token)
            result = reply.json()["result"]
            assert len(json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode()) <= _CHAT_RESULT_ENVELOPE_BYTES
            out = json.loads(result["content"][0]["text"])
            assert list(out)[:2] == ["team", "page"]
            response = out["result"]["response"]
            part = response["body_text"]
            assert 0 < len(part) < MCP_RESULT_PAGE_CHARS or offset + len(part) == len(source)
            end = offset + len(part)
            next_offset = end if end < len(source) else None
            assert {k: response[k] for k in ("offset", "total_chars", "next_offset")} == {
                "offset": offset, "total_chars": len(source), "next_offset": next_offset,
            }
            assert {k: out["page"][k] for k in ("offset", "total_chars", "next_offset")} == {
                k: response[k] for k in ("offset", "total_chars", "next_offset")
            }
            parts.append(part)
            offset = next_offset
    assert len(parts) > 1 and "".join(parts) == source


async def test_hosted_chat_call_result_truncates_large_saved_request_within_budget(
        clients: AsyncClient, shadow, monkeypatch):
    from test_mcp import _rpc, mcp_session
    from tests.test_marketplace_call import _fake_relay
    from treg.mcp import _CHAT_RESULT_ENVELOPE_BYTES

    source = ("\x01" * 79 + "漢") * 525
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, source.encode()))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200
    call_id = r.headers["X-Treg-Call-Id"]
    await archive.drain()
    await audit.drain()
    async with session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalars().one()
        key.req_body = json.dumps({"q": "r" * 20_000}).encode()
        key.req_url = "https://example.test/search?q=" + ("u" * 3000)
        await s.commit()

    token = clients.headers["X-Treg-Token"]
    parts = []
    offset = 0
    async with mcp_session(clients) as c:
        c.headers["User-Agent"] = "Claude-User"
        while offset is not None:
            reply = await _rpc(c, "tools/call", {"name": "call_result", "arguments": {
                "call_id": call_id, "offset": offset,
            }}, token)
            result = reply.json()["result"]
            assert len(json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode()) <= _CHAT_RESULT_ENVELOPE_BYTES
            out = json.loads(result["content"][0]["text"])
            if offset == 0:
                req = out["result"]["request"]
                assert req["truncated"] is True
                assert len(req["body_text"]) == 4096 and len(req["url"]) == 2048
            response = out["result"]["response"]
            assert len(response["body_text"]) > 0
            assert out["page"]["next_offset"] == response["next_offset"]
            parts.append(response["body_text"])
            offset = response["next_offset"]
    assert "".join(parts) == source


async def test_an_mcp_page_shows_the_answer_before_a_large_saved_request(
        clients: AsyncClient, shadow, monkeypatch):
    from test_mcp import _rpc, mcp_session

    row = await _large_call(clients, monkeypatch)
    async with session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalars().one()
        key.req_body = json.dumps({"q": "r" * 20_000}).encode()
        await s.commit()
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        await _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "1"}}, token)
        r = await _rpc(c, "tools/call", {"name": "call_result",
                                         "arguments": {"call_id": row["call_ref"]}}, token)
    text = r.json()["result"]["content"][0]["text"]
    assert text.count("r" * 20_000) == 1
    outline_at = text.index('"outline":')
    response_at = text.index('{\\"rows\\"')
    assert text.index('"page":') < outline_at < 1024
    assert outline_at < response_at < 8_192 < text.index("r" * 100)


async def test_the_smaller_page_hint_fits_8_kb_for_non_latin_text(clients: AsyncClient, shadow, monkeypatch):
    from test_mcp import _call_tool, _rpc, mcp_session
    from tests.test_marketplace_call import _fake_relay

    wide = json.dumps({"t": "漢字😀" * 5000}, ensure_ascii=False).encode()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, wide))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200
    await archive.drain()
    await audit.drain()
    ref = (await clients.get("/calls")).json()[0]["call_ref"]
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        first = await _call_tool(c, "call_result", {"call_id": ref, "max_chars": 4000}, token=token)
        fits = int(re.search(r"max_chars=(\d+)", first["page"]["note"])[1])
        reply = await _rpc(c, "tools/call", {"name": "call_result", "arguments": {
            "call_id": ref, "max_chars": fits,
        }}, token)
    assert fits < 4000
    text = reply.json()["result"]["content"][0]["text"]
    body_start = text.index('"body_text": ') + len('"body_text": ')
    body, body_end = json.JSONDecoder().raw_decode(text, body_start)
    assert body == wide.decode()[:fits] and len(text[:body_end].encode()) <= 8_192


async def test_the_smaller_page_hint_keeps_the_body_after_a_large_outline(clients: AsyncClient, shadow, monkeypatch):
    from test_mcp import _record_mcp_result, _rpc, mcp_session

    source = json.dumps({f"report_field_{i:02d}_" + "x" * 20: '漢"\\' * 750 for i in range(40)}, ensure_ascii=False)
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        arguments = {"call_id": call_id}
        first = await _rpc(client, "tools/call", {"name": "call_result", "arguments": arguments}, token)
        first_text = first.json()["result"]["content"][0]["text"]
        first_out = json.loads(first_text)
        assert 2_800 <= len(json.dumps(first_out["outline"], separators=(",", ":")).encode()) <= 3_072
        assert first_text.index('"outline":') < first_text.index('"body_text":') < 8_192
        fits = int(re.search(r"max_chars=(\d+)", first_out["page"]["note"])[1])
        retry = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {
            **arguments, "max_chars": fits,
        }}, token)
    text = retry.json()["result"]["content"][0]["text"]
    assert '\n  "page": {' in text and "outline" not in json.loads(text)
    body_start = text.index('"body_text": ') + len('"body_text": ')
    body, body_end = json.JSONDecoder().raw_decode(text, body_start)
    assert body == source[:fits] and len(text[:body_end].encode()) <= 8_192


@pytest.mark.parametrize("emoji_count", [30_000, 28_375])
async def test_hosted_chat_outlines_json_paged_only_by_the_byte_budget(
        clients: AsyncClient, shadow, monkeypatch, emoji_count):
    from test_mcp import _record_mcp_result, _rpc, mcp_session
    from treg.application import call_history
    from treg.mcp import _CHAT_RESULT_ENVELOPE_BYTES, MCP_RESULT_PAGE_CHARS

    source = '{"text":"' + "😀" * emoji_count + '"}'
    assert len(source) < MCP_RESULT_PAGE_CHARS
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    result_limits: list[int] = []
    real_result = call_history.result

    async def recording_result(*args, limit=None, **kwargs):
        result_limits.append(limit)
        return await real_result(*args, limit=limit, **kwargs)

    monkeypatch.setattr(call_history, "result", recording_result)
    async with mcp_session(clients) as client:
        client.headers["User-Agent"] = "Claude-User"
        rpc = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {"call_id": call_id}}, token)
    rendered = rpc.json()["result"]
    assert result_limits == [MCP_RESULT_PAGE_CHARS]
    assert len(json.dumps(rendered, ensure_ascii=False, separators=(",", ":")).encode()) <= _CHAT_RESULT_ENVELOPE_BYTES
    out = json.loads(rendered["content"][0]["text"])
    assert out["outline"]["entries"] == [{"path": "text", "type": "string", "bytes": emoji_count * 4 + 2}]
    first = out["result"]["response"]
    assert first["total_chars"] == len(source) and 0 < first["next_offset"] < len(source)
    assert first["body_text"] == source[:first["next_offset"]]


async def test_optional_outline_refetch_failure_keeps_first_page(clients: AsyncClient, shadow, monkeypatch):
    from test_mcp import _record_mcp_result, _rpc, mcp_session
    from treg.application import call_history
    from treg.mcp import MCP_RESULT_PAGE_CHARS

    source = json.dumps({"items": [{"title": f"row-{i}", "body": "x" * 200} for i in range(250)]}, separators=(",", ":"))
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    real_result = call_history.result
    calls = 0

    async def failing_second_read(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("transient archive failure")
        return await real_result(*args, **kwargs)

    monkeypatch.setattr(call_history, "result", failing_second_read)
    async with mcp_session(clients) as client:
        rpc = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {"call_id": call_id}}, token)
    rendered = rpc.json()["result"]
    assert rendered.get("isError") is not True
    out = json.loads(rendered["content"][0]["text"])
    assert calls == 2 and "outline" not in out
    assert out["result"]["response"]["body_text"] == source[:MCP_RESULT_PAGE_CHARS]
    assert out["page"]["next_offset"] == MCP_RESULT_PAGE_CHARS


async def test_toml_starting_with_bracket_skips_full_outline_read(clients: AsyncClient, shadow, monkeypatch):
    from test_mcp import _record_mcp_result, _rpc, mcp_session
    from treg.application import call_history

    source = '[project]\nname = "treg"\ndescription = "' + ("x" * 12_000) + '"\n'
    call_id = await _record_mcp_result(clients, monkeypatch, source, media_type=b"application/toml")
    token = clients.headers["X-Treg-Token"]
    result_limits: list[int] = []
    real_result = call_history.result

    async def recording_result(*args, limit=None, **kwargs):
        result_limits.append(limit)
        return await real_result(*args, limit=limit, **kwargs)

    monkeypatch.setattr(call_history, "result", recording_result)
    async with mcp_session(clients) as client:
        rpc = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {
            "call_id": call_id, "max_chars": 8_000,
        }}, token)
    out = json.loads(rpc.json()["result"]["content"][0]["text"])
    assert result_limits == [8_000]
    assert "outline" not in out
    assert out["result"]["response"]["body_text"] == source[:8_000]


async def test_projection_metadata_budget_keeps_body_within_small_client_window(
        clients: AsyncClient, shadow, monkeypatch):
    from test_mcp import _record_mcp_result, _rpc, mcp_session

    parent = "中" * 104
    source = json.dumps({parent: {f"a{i}": [1, 2] for i in range(20)}}, ensure_ascii=False, separators=(",", ":"))
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        rpc = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {
            "call_id": call_id, "max_items": 1,
        }}, token)
    text = rpc.json()["result"]["content"][0]["text"]
    out = json.loads(text)
    assert out["page"]["truncated_arrays_omitted"] > 0
    assert len(out["page"]["truncated_arrays"]) + out["page"]["truncated_arrays_omitted"] == 20
    body_start = text.index('"body_text": ') + len('"body_text": ')
    _, body_end = json.JSONDecoder().raw_decode(text, body_start)
    assert len(text[:body_end].encode()) <= 8_192


async def test_projecting_a_stored_png_reports_the_media_type(clients: AsyncClient, shadow, monkeypatch):
    from test_images import picture
    from test_mcp import _call_tool, _record_mcp_result, mcp_session

    call_id = await _record_mcp_result(clients, monkeypatch, picture(10, 10), media_type=b"image/png")
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        raw = await _call_tool(client, "call_result", {"call_id": call_id}, token)
        projected = await _call_tool(client, "call_result", {"call_id": call_id, "max_items": 1}, token)
    assert raw["result"]["stored"] and raw["result"]["response"]["body_text"] is None
    assert raw["page"] is None and "outline" not in raw
    assert projected == {
        "error": "fields_need_json",
        "detail": "Stored response is not UTF-8 JSON (image/png); omit fields and max_items.",
    }


async def test_a_call_with_no_stored_answer_reads_as_before_when_paged(
        clients: AsyncClient, shadow, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(500, b"boom"))
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 500
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    plain = (await clients.get(f"/calls/{row['id']}/result")).json()
    paged = (await clients.get(f"/calls/{row['id']}/result", params={"offset": 5, "limit": 10})).json()
    assert plain == paged and plain["stored"] is False and plain["response"] is None


async def test_a_served_hit_links_to_the_same_answer(clients: AsyncClient, serve):
    r1 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await archive.drain()
    r2 = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r2.headers["X-Treg-Cache"] == "hit"
    await audit.drain()
    rows = (await clients.get("/calls")).json()
    hit, live = rows[0], rows[1]
    assert hit["cached"] is True and hit["has_result"] is True
    a = (await clients.get(f"/calls/{hit['id']}/result")).json()
    b = (await clients.get(f"/calls/{live['id']}/result")).json()
    assert a["stored"] and b["stored"] and a["cached"] is True
    assert a["response"]["body_text"] == b["response"]["body_text"] == _as_stored(r1.text)
    assert a["response"]["version"] == b["response"]["version"]   # a hit is not a new version


async def test_an_own_tool_call_has_no_stored_result(clients: AsyncClient, shadow):
    await clients.post("/tools", json={"name": "echo", "base_url": "http://upstream",
                                       "auth": {"kind": "bearer", "secret_name": "echo"}})
    await clients.post("/secrets", json={"name": "echo", "value": "S"})
    r = await clients.get("/call/echo/anything")
    assert r.status_code == 200, r.text
    await archive.drain()
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    assert row["has_result"] is False
    d = (await clients.get(f"/calls/{row['id']}/result")).json()
    assert d["stored"] is False and d["request"] is None and d["response"] is None
    assert d["note"].startswith("not stored: calls on your own tools")


async def test_a_platform_call_made_while_recording_was_off(clients: AsyncClient, platform_on,
                                                            monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_mode", "off")
    assert (await clients.get(f"/call/{EP}?aweme_id=7&count=5")).status_code == 200
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    assert row["has_result"] is False
    d = (await clients.get(f"/calls/{row['id']}/result")).json()
    assert d["stored"] is False and d["note"] == "not stored: recording was off when this call was made"


async def test_a_hash_only_answer_says_so(clients: AsyncClient, shadow, monkeypatch):
    # A judged `forbidden` licence: counted, hashed, bytes never kept.
    monkeypatch.setitem(catalog_store.load().by_id[EP], "cache", "forbidden")
    assert (await clients.get(f"/call/{EP}?aweme_id=7&count=5")).status_code == 200
    await archive.drain()
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    assert row["has_result"] is True                  # the link exists; the bytes do not
    d = (await clients.get(f"/calls/{row['id']}/result")).json()
    assert d["stored"] is False and d["note"].startswith("hash-only")
    assert d["response"]["body_text"] is None and d["response"]["size_bytes"] > 0
    assert d["request"]["method"] == "GET"            # the question is still on file


async def test_a_result_is_scoped_to_the_team(clients: AsyncClient, shadow):
    assert (await clients.get(f"/call/{EP}?aweme_id=7&count=5")).status_code == 200
    await archive.drain()
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    assert (await clients.get(f"/calls/{row['id']}/result")).status_code == 200
    outsider = await _make_org_and_token("other-team", "outsider@example.com")
    denied = await clients.get(f"/calls/{row['id']}/result", headers={"X-Treg-Token": outsider})
    assert denied.status_code == 404


async def test_the_result_never_carries_failure_evidence(clients: AsyncClient, shadow):
    # The redacted error columns stay admin-only: a failed call answers with a note, nothing more.
    from treg.models import CallRecord
    assert (await clients.get(f"/call/{EP}?aweme_id=7&count=5")).status_code == 200
    await archive.drain()
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    async with session_maker() as s:
        rec = await s.get(CallRecord, row["id"])
        rec.status_code, rec.archive_key_hash, rec.archive_content_hash = 502, None, None
        rec.error_response = "SECRET-EVIDENCE"
        s.add(rec)
        await s.commit()
    got = await clients.get(f"/calls/{row['id']}/result")
    assert got.status_code == 200
    assert "SECRET-EVIDENCE" not in got.text
    assert got.json()["note"] == "not stored: the call failed, so there is no answer on file"


async def test_recordings_reach_the_endpoint_totals_in_one_batched_flush(
        clients: AsyncClient, shadow, monkeypatch):
    """The per-endpoint row is shared by every team: recordings never update it themselves. The
    first creates it zeroed, and their counts land together when the pending deltas are flushed
    (a timer, or drain())."""
    import asyncio

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from tests.test_marketplace_call import _fake_relay
    from treg.models import ArchiveEndpointStat

    statements = []
    def seen(conn, cursor, statement, *args):
        if "archiveendpointstat" in statement.lower() and not statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement.lstrip().split()[0].upper())
    event.listen(Engine, "before_cursor_execute", seen)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"n": 1}'))
    try:
        for n in range(3):
            await clients.get(f"/call/{EP}?aweme_id={n}")
        await asyncio.gather(*list(archive._pending))
        assert "UPDATE" not in statements and statements.count("INSERT") <= 1
        statements.clear()
        await archive.flush_stats()
    finally:
        event.remove(Engine, "before_cursor_execute", seen)
    assert statements == ["UPDATE"]
    async with session_maker() as s:
        st = (await s.execute(select(ArchiveEndpointStat)
                              .where(ArchiveEndpointStat.endpoint_id == EP))).scalars().one()
    assert (st.keys, st.snapshots) == (3, 3)


@pytest.mark.parametrize("rolled_back_before", [False, True])
async def test_a_subtraction_before_the_first_flush_is_not_lost(
        clients: AsyncClient, shadow, monkeypatch, rolled_back_before):
    """Team deletion subtracts from the row directly. The first recording creates the row in its
    own transaction, so an erase that lands before the flush still has a row to subtract from. A
    recording that rolled back after creating the row must not mark the endpoint as having one."""
    import asyncio

    from sqlalchemy import update

    from tests.test_marketplace_call import _fake_relay
    from treg.infra.db import background_session_maker
    from treg.models import ArchiveEndpointStat

    if rolled_back_before:
        async with background_session_maker() as s:
            await archive._ensure_stat_row(s, endpoint_id=EP, provider="tikhub", pol="forbidden")
            await s.rollback()
        assert EP not in archive._stat_rows

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"n": 1}'))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await asyncio.gather(*list(archive._pending))
    assert EP in archive._stat_rows
    async with session_maker() as s:
        await s.execute(update(ArchiveEndpointStat).where(ArchiveEndpointStat.endpoint_id == EP)
                        .values(keys=ArchiveEndpointStat.keys - 1,
                                snapshots=ArchiveEndpointStat.snapshots - 1))
        await s.commit()
    await archive.flush_stats()
    async with session_maker() as s:
        st = (await s.execute(select(ArchiveEndpointStat)
                              .where(ArchiveEndpointStat.endpoint_id == EP))).scalars().one()
    assert (st.keys, st.snapshots) == (0, 0)


async def test_drain_lands_the_deltas_of_a_flush_it_interrupts(clients: AsyncClient, monkeypatch):
    """The flush takes one of the archive's two write slots, and drain() waits for an interrupted
    flush to put its deltas back before landing them itself."""
    import asyncio
    from datetime import datetime

    from treg.models import ArchiveEndpointStat

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 0)
    sem = archive._get_sem()
    for _ in range(archive._MAX_CONCURRENT_WRITES):
        await sem.acquire()
    archive._count_stats(endpoint_id=EP, provider="tikhub", pol="forbidden", new_key=True,
                         stable_d=0, changed_d=0, kept=True, size=123, now=datetime(2026, 1, 1))
    await asyncio.sleep(0.05)
    assert archive._stat_deltas == {}                    # taken by a flush waiting for a slot
    draining = asyncio.create_task(archive.drain())
    await asyncio.sleep(0.05)
    for _ in range(archive._MAX_CONCURRENT_WRITES):
        sem.release()
    await draining
    async with session_maker() as s:
        st = (await s.execute(select(ArchiveEndpointStat)
                              .where(ArchiveEndpointStat.endpoint_id == EP))).scalars().one()
    assert (st.snapshots, st.kept_bytes) == (1, 123)


def _pending_stat(endpoint_id: str, *, snapshots: int = 1, size: int = 10, day: int = 1,
                  pol: str = "forbidden") -> None:
    from datetime import datetime

    for _ in range(snapshots):
        archive._count_stats(endpoint_id=endpoint_id, provider="p", pol=pol, new_key=False,
                             stable_d=0, changed_d=0, kept=True, size=size,
                             now=datetime(2026, 1, day))


async def _stat_snapshots() -> dict[str, tuple[int, int]]:
    from treg.models import ArchiveEndpointStat

    async with session_maker() as s:
        rows = (await s.execute(select(ArchiveEndpointStat))).scalars().all()
    return {r.endpoint_id: (r.snapshots, r.kept_bytes) for r in rows}


def _lock_timeout_on(*endpoint_ids: str, wait_s: float = 0.0):
    """A `before_cursor_execute` hook failing the stats write of these endpoints the way Postgres
    fails a statement whose `lock_timeout` elapsed, after `wait_s` spent waiting."""
    import time

    from sqlalchemy.exc import OperationalError

    class LockNotAvailableError(Exception):
        sqlstate = "55P03"

    def hook(conn, cursor, statement, params, *args):
        text = statement.lower()
        values = params if isinstance(params, (tuple, list)) else tuple((params or {}).values())
        if "archiveendpointstat" in text and not text.lstrip().startswith("select") \
                and any(ep in values for ep in endpoint_ids):
            time.sleep(wait_s)
            raise OperationalError(statement, params, LockNotAvailableError(
                "canceling statement due to lock timeout"))
    return hook


async def test_the_flush_commits_each_endpoint_on_its_own(clients: AsyncClient, monkeypatch):
    """One short transaction per endpoint: a flush never holds one endpoint's row while it
    updates the next."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep)
    await archive.flush_stats()                         # rows exist, so the next flush updates
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep, size=0)
    log = []
    def seen(conn, cursor, statement, *args):
        if "archiveendpointstat" in statement.lower():
            log.append("UPDATE")
    def committed(conn):
        log.append("COMMIT")
    event.listen(Engine, "before_cursor_execute", seen)
    event.listen(Engine, "commit", committed)
    try:
        await archive.flush_stats()
    finally:
        event.remove(Engine, "before_cursor_execute", seen)
        event.remove(Engine, "commit", committed)
    assert log == ["UPDATE", "COMMIT"] * 3
    got = await _stat_snapshots()
    assert {ep: got[ep] for ep in ("stats.a", "stats.b", "stats.c")} == {
        "stats.a": (2, 10), "stats.b": (2, 10), "stats.c": (2, 10)}
    assert archive._stat_deltas == {}


async def test_a_locked_endpoint_keeps_its_delta_and_lands_it_once_later(
        clients: AsyncClient, monkeypatch):
    """A row busy past the lock timeout costs only that endpoint: its delta waits for the next
    flush, merged with what arrived meanwhile, the others land now, and nothing counts twice."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep, snapshots=2)
    await archive.flush_stats()                         # rows exist, so the next flush updates
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep)

    hook = _lock_timeout_on("stats.b")
    event.listen(Engine, "before_cursor_execute", hook)
    try:
        await archive.flush_stats()                     # does not raise
    finally:
        event.remove(Engine, "before_cursor_execute", hook)
    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"], got["stats.c"]) == ((3, 30), (2, 20), (3, 30))
    assert set(archive._stat_deltas) == {"stats.b"}

    _pending_stat("stats.b")                            # a newer recording merges with it
    assert archive._stat_deltas["stats.b"]["snapshots"] == 2
    await archive.flush_stats()
    await archive.flush_stats()
    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"], got["stats.c"]) == ((3, 30), (4, 40), (3, 30))
    assert archive._stat_deltas == {}


async def test_a_row_held_by_another_transaction_is_skipped_not_waited_for(
        clients: AsyncClient, monkeypatch):
    """On PostgreSQL the flush gives a held row its lock timeout, then moves on: the other
    endpoints land while the holder still has the row, and the held delta lands after it lets go."""
    import asyncio

    from sqlalchemy import text

    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep)
    await archive.flush_stats()
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep)

    got = None
    async with session_maker() as holder:
        await holder.execute(text(
            "SELECT 1 FROM archiveendpointstat WHERE endpoint_id = 'stats.b' FOR UPDATE"))
        flushing = asyncio.create_task(archive.flush_stats())
        try:
            # Without the lock timeout the flush waits for the holder, which waits for this.
            done, _ = await asyncio.wait({flushing}, timeout=2)
            if done:
                got = await _stat_snapshots()
        finally:
            await holder.rollback()
            await asyncio.gather(flushing, return_exceptions=True)
    assert done, "the flush waited for the held row instead of moving on"
    flushing.result()
    assert (got["stats.a"], got["stats.b"], got["stats.c"]) == ((2, 20), (1, 10), (2, 20))
    assert set(archive._stat_deltas) == {"stats.b"}
    await archive.flush_stats()
    got = await _stat_snapshots()
    assert got["stats.b"] == (2, 20) and archive._stat_deltas == {}


async def test_a_late_delta_adds_its_counts_but_not_its_older_fetch(
        clients: AsyncClient, monkeypatch):
    """A delta kept back by a busy row can land after a newer one: it still counts, but the
    newest fetch and the policy and provider seen with it never move backwards. A row with no
    fetch yet takes the delta's."""
    from datetime import datetime

    from sqlalchemy import update

    from treg.models import ArchiveEndpointStat

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    async with session_maker() as s:
        s.add(ArchiveEndpointStat(endpoint_id="stats.a", provider="p", policy="forbidden"))
        await s.commit()
    _pending_stat("stats.a", day=2, pol="forbidden")
    await archive.flush_stats()
    async with session_maker() as s:
        st = await s.get(ArchiveEndpointStat, "stats.a")
        assert (st.snapshots, st.newest_fetch, st.policy) == (1, datetime(2026, 1, 2), "forbidden")

    _pending_stat("stats.a", day=3, pol="transient")
    await archive.flush_stats()
    _pending_stat("stats.a", day=2, pol="forbidden")       # the late one
    await archive.flush_stats()
    async with session_maker() as s:
        st = await s.get(ArchiveEndpointStat, "stats.a", populate_existing=True)
        assert (st.snapshots, st.newest_fetch, st.policy) == (3, datetime(2026, 1, 3), "transient")
        await s.execute(update(ArchiveEndpointStat).values(newest_fetch=None))
        await s.commit()
    _pending_stat("stats.a", day=1, pol="forbidden")
    await archive.flush_stats()
    async with session_maker() as s:
        st = await s.get(ArchiveEndpointStat, "stats.a", populate_existing=True)
        assert (st.snapshots, st.newest_fetch, st.policy) == (4, datetime(2026, 1, 1), "forbidden")


async def test_drain_stops_inside_its_budget_however_many_rows_are_busy(
        clients: AsyncClient, monkeypatch):
    """drain()'s budget bounds the whole pass, not each attempt: with every endpoint's lock wait
    adding up to well over it, drain() returns about on time, keeps the deltas it did not land,
    and re-arms the timer; once the rows are free each lands exactly once."""
    import time

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    eps = [f"stats.{n:02d}" for n in range(10)]
    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    monkeypatch.setattr(archive, "_STATS_DRAIN_S", 0.3)
    monkeypatch.setattr(archive, "_STATS_DRAIN_RETRY_S", 0.05)
    for ep in eps:
        _pending_stat(ep)
    await archive.flush_stats()
    for ep in eps:
        _pending_stat(ep)

    hook = _lock_timeout_on(*eps, wait_s=0.1)           # one pass would take 1 s
    event.listen(Engine, "before_cursor_execute", hook)
    try:
        started = time.monotonic()
        await archive.drain()
        took = time.monotonic() - started
    finally:
        event.remove(Engine, "before_cursor_execute", hook)
    assert took < 0.3 + 0.1 + 0.2
    assert set(archive._stat_deltas) == set(eps)
    assert archive._stat_flush_task is not None and not archive._stat_flush_task.done()
    await archive.flush_stats()
    got = await _stat_snapshots()
    assert {ep: got[ep] for ep in eps} == {ep: (2, 20) for ep in eps}
    assert archive._stat_deltas == {}


async def test_drain_counts_the_flush_it_takes_over_against_its_budget(
        clients: AsyncClient, monkeypatch):
    """drain() waits out the timer's endpoint in flight only inside its own budget: when that
    wait uses it up drain() returns, the in-flight endpoint still commits exactly once, the rest
    go back pending with the timer re-armed, and the later flush lands them exactly once."""
    import asyncio
    import time

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    monkeypatch.setattr(archive, "_STATS_DRAIN_S", 0.3)
    for ep in ("stats.a", "stats.b"):
        _pending_stat(ep)
    await archive.flush_stats()
    for ep in ("stats.a", "stats.b"):
        _pending_stat(ep)

    real_land = archive._land_stat
    started = asyncio.Event()
    async def slow_a(s, endpoint_id, d, **kw):
        if endpoint_id == "stats.a" and not started.is_set():
            started.set()
            await asyncio.sleep(0.5)                    # longer than drain's whole budget
        await real_land(s, endpoint_id, d, **kw)
    monkeypatch.setattr(archive, "_land_stat", slow_a)

    if archive._stat_flush_task is not None:
        archive._stat_flush_task.cancel()
    taken_over = asyncio.create_task(archive.flush_stats())
    archive._stat_flush_task = taken_over
    await started.wait()
    began = time.monotonic()
    await archive.drain()
    assert time.monotonic() - began < 0.3 + 0.15
    await asyncio.gather(taken_over, return_exceptions=True)
    await asyncio.sleep(0)                              # its done-callback re-arms the timer

    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"]) == ((2, 20), (1, 10))
    assert set(archive._stat_deltas) == {"stats.b"}
    assert archive._stat_flush_task is not None and not archive._stat_flush_task.done()
    await archive.flush_stats()
    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"]) == ((2, 20), (2, 20))
    assert archive._stat_deltas == {}


async def test_a_cancelled_flush_does_not_wait_forever_on_a_stalled_transaction(
        clients: AsyncClient, monkeypatch):
    """lock_timeout bounds only lock waits. A transaction stalled on the connection is given
    `_STATS_CANCEL_WAIT_S` after cancellation, then abandoned: its delta is dropped (counted at
    most once), the endpoints not started go back pending, and the cancellation goes through."""
    import asyncio
    import time

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    monkeypatch.setattr(archive, "_STATS_CANCEL_WAIT_S", 0.1)
    for ep in ("stats.a", "stats.b"):
        _pending_stat(ep)
    await archive.flush_stats()
    for ep in ("stats.a", "stats.b"):
        _pending_stat(ep)

    real_land = archive._land_stat
    started = asyncio.Event()
    async def stalled_a(s, endpoint_id, d, **kw):
        if endpoint_id == "stats.a":
            started.set()
            await asyncio.sleep(3600)                   # a connection that never answers
        await real_land(s, endpoint_id, d, **kw)
    monkeypatch.setattr(archive, "_land_stat", stalled_a)

    flushing = asyncio.create_task(archive.flush_stats())
    await started.wait()
    began = time.monotonic()
    flushing.cancel()
    flushing.cancel()                                   # a second cancellation is absorbed too
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(2):
            await flushing
    assert time.monotonic() - began < 1.0
    assert set(archive._stat_deltas) == {"stats.b"}

    monkeypatch.setattr(archive, "_land_stat", real_land)
    await archive.flush_stats()
    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"]) == ((1, 10), (2, 20))


async def test_drain_budget_holds_against_real_row_locks(clients: AsyncClient, monkeypatch):
    """The same bound against PostgreSQL row locks: one pass over the held rows would wait far
    longer than the budget, yet drain() returns while they are still held, and every delta lands
    exactly once after they are let go."""
    import asyncio

    from sqlalchemy import text

    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    eps = [f"stats.{n:02d}" for n in range(12)]          # one pass: 12 x 200 ms lock waits
    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    monkeypatch.setattr(archive, "_STATS_DRAIN_S", 0.5)
    for ep in eps:
        _pending_stat(ep)
    await archive.flush_stats()
    for ep in eps:
        _pending_stat(ep)

    async with session_maker() as holder:
        await holder.execute(text(
            "SELECT 1 FROM archiveendpointstat WHERE endpoint_id LIKE 'stats.%' FOR UPDATE"))
        draining = asyncio.create_task(archive.drain())
        try:
            done, _ = await asyncio.wait({draining}, timeout=1.5)
        finally:
            await holder.rollback()
            await asyncio.gather(draining, return_exceptions=True)
    assert done, "drain() outlived its budget while the rows were held"
    draining.result()
    assert set(archive._stat_deltas) == set(eps)
    await archive.flush_stats()
    got = await _stat_snapshots()
    assert {ep: got[ep] for ep in eps} == {ep: (2, 20) for ep in eps}
    assert archive._stat_deltas == {}


async def test_a_flush_cancelled_after_its_commit_does_not_count_it_again(
        clients: AsyncClient, monkeypatch):
    """A cancellation landing while an endpoint's transaction commits waits for that commit, so
    the delta it wrote is not put back and counted a second time by the next flush."""
    import asyncio

    from sqlalchemy import event
    from sqlalchemy.orm import Session

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    _pending_stat("stats.a")
    await archive.flush_stats()
    _pending_stat("stats.a")

    flushing: list[asyncio.Task] = []
    def cancel_the_flush(session):
        if flushing and not flushing[0].done():
            flushing[0].cancel()
    event.listen(Session, "after_commit", cancel_the_flush)
    try:
        flushing.append(asyncio.create_task(archive.flush_stats()))
        with pytest.raises(asyncio.CancelledError):
            await flushing[0]
    finally:
        event.remove(Session, "after_commit", cancel_the_flush)
    assert (await _stat_snapshots())["stats.a"] == (2, 20)
    assert archive._stat_deltas == {}
    await archive.drain()
    assert (await _stat_snapshots())["stats.a"] == (2, 20)


async def test_drain_retries_a_row_released_after_its_first_lock_timeout(
        clients: AsyncClient, monkeypatch):
    """Shutdown does not give up on a held row at the first lock timeout: drain() retries it
    within its bound, so a row let go meanwhile still lands, exactly once."""
    import asyncio

    from sqlalchemy import text

    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    _pending_stat("stats.b")
    await archive.flush_stats()
    _pending_stat("stats.b")

    async with session_maker() as holder:
        await holder.execute(text(
            "SELECT 1 FROM archiveendpointstat WHERE endpoint_id = 'stats.b' FOR UPDATE"))
        draining = asyncio.create_task(archive.drain())
        await asyncio.sleep(archive._STATS_LOCK_TIMEOUT_MS / 1000 * 2)
        assert not draining.done()
        await holder.rollback()
    async with asyncio.timeout(archive._STATS_DRAIN_S):
        await draining
    assert (await _stat_snapshots())["stats.b"] == (2, 20)
    assert archive._stat_deltas == {}


async def test_a_drain_that_runs_out_of_time_leaves_the_timer_to_retry(
        clients: AsyncClient, monkeypatch):
    """A row still busy when drain()'s bound runs out keeps its delta and re-arms the timer, so a
    drain in a running process does not strand it; the later flush lands it once."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    monkeypatch.setattr(archive, "_STATS_DRAIN_S", 0.3)
    monkeypatch.setattr(archive, "_STATS_DRAIN_RETRY_S", 0.05)
    for ep in ("stats.a", "stats.b"):
        _pending_stat(ep)
    await archive.flush_stats()
    for ep in ("stats.a", "stats.b"):
        _pending_stat(ep)

    hook = _lock_timeout_on("stats.b")
    event.listen(Engine, "before_cursor_execute", hook)
    try:
        await archive.drain()
    finally:
        event.remove(Engine, "before_cursor_execute", hook)
    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"]) == ((2, 20), (1, 10))
    assert set(archive._stat_deltas) == {"stats.b"}
    assert archive._stat_flush_task is not None and not archive._stat_flush_task.done()

    await archive.flush_stats()
    assert (await _stat_snapshots())["stats.b"] == (2, 20)
    assert archive._stat_deltas == {}


async def test_any_other_flush_failure_keeps_only_what_did_not_land(
        clients: AsyncClient, monkeypatch):
    """A failure that is not a lock timeout still raises, and puts back only the deltas whose
    transaction never committed: the ones already landed are not counted again."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr(archive, "_STATS_FLUSH_S", 3600)
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep)
    await archive.flush_stats()
    for ep in ("stats.a", "stats.b", "stats.c"):
        _pending_stat(ep)

    def hook(conn, cursor, statement, params, *args):
        values = params if isinstance(params, (tuple, list)) else tuple((params or {}).values())
        if "archiveendpointstat" in statement.lower() and "stats.b" in values:
            raise OperationalError(statement, params, Exception("server closed the connection"))
    event.listen(Engine, "before_cursor_execute", hook)
    try:
        with pytest.raises(OperationalError):
            await archive.flush_stats()
    finally:
        event.remove(Engine, "before_cursor_execute", hook)
    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"], got["stats.c"]) == ((2, 20), (1, 10), (1, 10))
    assert set(archive._stat_deltas) == {"stats.b", "stats.c"}

    await archive.flush_stats()
    got = await _stat_snapshots()
    assert (got["stats.a"], got["stats.b"], got["stats.c"]) == ((2, 20), (2, 20), (2, 20))


async def test_endpoint_stats_match_direct_aggregation(clients: AsyncClient, shadow, monkeypatch):
    """The rollup IS the report now, so it must equal what walking the tables would say — after
    new keys, dedup references, a changed answer, and a policy-forbidden recording."""
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"n": 1}'))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    await clients.get(f"/call/{EP}?aweme_id=7")            # identical → dedup ref, stable+1
    await archive.drain()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"n": 2}'))
    await clients.get(f"/call/{EP}?aweme_id=7")            # changed+1
    await clients.get(f"/call/{EP}?aweme_id=8")            # second key
    await archive.drain()

    from treg.models import ArchiveEndpointStat
    async with session_maker() as s:
        st = (await s.execute(select(ArchiveEndpointStat)
                              .where(ArchiveEndpointStat.endpoint_id == EP))).scalars().one()
        keys, snaps = await _rows()
        assert st.keys == len(keys) == 2
        assert st.snapshots == len(snaps) == 4
        assert st.stable == sum(k.stable_seen for k in keys) == 1
        assert st.changed == sum(k.change_seen for k in keys) == 1
        assert st.bodies_kept == sum(1 for x in snaps if x.body_storage is not None)
        assert st.kept_bytes == sum(x.size_bytes for x in snaps if x.body_storage is not None)
        assert st.newest_fetch is not None


async def test_big_bodies_compress_and_serve_back_identical(clients: AsyncClient, serve, monkeypatch):
    """A compressible body is stored smaller (enc='zlib') and the serve path returns the exact
    original bytes; a tiny body stays raw (enc NULL). size_bytes always reports the RAW size."""
    from tests.test_marketplace_call import _fake_relay
    big = ('{"rows": [' + ",".join('{"name": "creator-%d", "followers": 1000}' % i
                                   for i in range(200)) + "]}").encode()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, big))
    r1 = await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    _, snaps = await _rows()
    assert snaps[0].enc == "zlib" and len(snaps[0].body) < len(big)
    assert snaps[0].size_bytes == len(big)
    r2 = await clients.get(f"/call/{EP}?aweme_id=7")     # a hit, decompressed on the way out
    assert r2.headers.get("x-treg-cache") == "hit" and r2.content == big == r1.content

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"n": 1}'))
    await clients.get(f"/call/{EP}?aweme_id=8")
    await archive.drain()
    _, snaps = await _rows()
    tiny = [s for s in snaps if s.size_bytes == len(b'{"n": 1}')]
    assert tiny and tiny[0].enc is None                  # below the 256-byte floor: raw


async def test_compressed_change_detection_still_compares_raw(clients: AsyncClient, shadow, monkeypatch):
    """The noise/change compare must unpack the previous body first — a compressed v1 against a
    raw-diffed v2 still counts stable/changed correctly."""
    from tests.test_marketplace_call import _fake_relay
    a = ('{"data": "' + "x" * 400 + '", "n": 1}').encode()
    b = ('{"data": "' + "x" * 400 + '", "n": 2}').encode()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, a))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    keys, _ = await _rows()
    assert keys[0].change_seen == 1 and keys[0].stable_seen == 0


# ---------------------------------------------------------------------------------------------
# The pruner (profit-shaped): strip bytes that cannot earn, never rows, never the newest body

async def _age_versions(days: int):
    from datetime import timedelta
    async with session_maker() as s:
        for v in (await s.execute(select(ArchiveSnapshot))).scalars().all():
            v.fetched_at = v.fetched_at - timedelta(days=days)
            s.add(v)
        for k in (await s.execute(select(ArchiveKey))).scalars().all():
            if k.last_requested_at is not None:
                k.last_requested_at = k.last_requested_at - timedelta(days=days)
            s.add(k)
        await s.commit()


async def test_pruner_strips_old_undemanded_bodies_keeps_rows(clients: AsyncClient, shadow, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    for n in range(4):                                   # 4 distinct answers → 4 stored bodies
        monkeypatch.setattr(call_service, "relay",
                            _fake_relay(200, b'{"v": %d, "pad": "%s"}' % (n, b"x" * 300)))
        await clients.get(f"/call/{EP}?aweme_id=7")
        await archive.drain()
    await _age_versions(days=30)                         # old AND undemanded
    assert await archive.prune_once() == 2               # newest 2 bodies kept, 2 stripped
    keys, snaps = await _rows()
    assert len(snaps) == 4                               # rows never deleted
    bodies = [s for s in snaps if s.body is not None]
    assert len(bodies) == 2
    assert max(s.version for s in bodies) == 4           # the newest survives whole
    from treg.models import ArchiveEndpointStat
    async with session_maker() as s:
        st = (await s.execute(select(ArchiveEndpointStat)
                              .where(ArchiveEndpointStat.endpoint_id == EP))).scalars().one()
        assert st.bodies_kept == 2                       # totals moved with the strip
    assert await archive.prune_once() == 0               # idempotent — nothing left to strip


async def test_pruner_never_cache_keeps_only_newest(clients: AsyncClient, shadow, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    for n in range(3):
        monkeypatch.setattr(call_service, "relay",
                            _fake_relay(200, b'{"v": %d, "pad": "%s"}' % (n, b"y" * 300)))
        await clients.get(f"/call/{EP}?aweme_id=7")
        await archive.drain()
    async with session_maker() as s:                     # the learner's verdict, set directly
        k = (await s.execute(select(ArchiveKey))).scalars().one()
        k.ttl_s = archive.TTL_NEVER
        s.add(k)
        await s.commit()
    assert await archive.prune_once() == 2               # young age is no defense for never-cache
    _, snaps = await _rows()
    assert sum(1 for x in snaps if x.body_storage is not None) == 1
    assert next(x.version for x in snaps if x.body is not None) == 3


async def test_pruner_spares_demanded_and_carriers(clients: AsyncClient, shadow, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"stable": "%s"}' % (b"z" * 300)))
    for _ in range(4):                                   # identical → v1 carries, v2-4 reference
        await clients.get(f"/call/{EP}?aweme_id=7")
        await archive.drain()
    await _age_versions(days=30)
    async with session_maker() as s:                     # but the key was demanded YESTERDAY
        from datetime import timedelta
        k = (await s.execute(select(ArchiveKey))).scalars().one()
        k.last_requested_at = archive._utcnow() - timedelta(days=1)
        s.add(k)
        await s.commit()
    assert await archive.prune_once() == 0               # demanded recently: full budget kept
    _, snaps = await _rows()
    assert snaps[0].body is not None                     # v1 the carrier untouched


async def test_recorder_concurrency_is_throttled(clients: AsyncClient, shadow, monkeypatch):
    """A burst of recordings may QUEUE, but at most _MAX_CONCURRENT_WRITES touch the database at
    once — the pool-pressure guarantee. Measured by instrumenting the locked store."""
    import asyncio as aio
    peak = 0
    active = 0
    real = archive._store_locked

    async def counting(**kw):
        nonlocal peak, active
        active += 1
        peak = max(peak, active)
        try:
            await aio.sleep(0.01)          # hold the slot long enough for overlap to show
            return await real(**kw)
        finally:
            active -= 1

    monkeypatch.setattr(archive, "_store_locked", counting)
    for i in range(12):                    # 12 concurrent recordings, one per key
        archive.record(method="GET", endpoint_id=EP, provider="tikhub",
                       url=f"https://api.example/x?aweme_id={i}", caller_body=b"",
                       headers={}, status_code=200, media_type="application/json",
                       body=b'{"n": %d}' % i)
    await archive.drain()
    assert peak <= archive._MAX_CONCURRENT_WRITES
    keys, _ = await _rows()
    assert len(keys) == 12                 # throttled, not shed: every recording landed


async def test_same_key_waiters_do_not_consume_slots_needed_by_other_keys(monkeypatch):
    """Duplicate work queues at its key lock before entering the global database-write bound."""
    import asyncio as aio

    first_same_entered = aio.Event()
    unrelated_entered = aio.Event()
    release_same = aio.Event()
    same_entries = 0

    async def blocked_store(**kw):
        nonlocal same_entries
        if kw["url"].endswith("same"):
            same_entries += 1
            first_same_entered.set()
            await release_same.wait()
        else:
            unrelated_entered.set()

    monkeypatch.setattr(archive, "_store_locked", blocked_store)
    monkeypatch.setattr(archive, "_sem", None)
    monkeypatch.setattr(archive, "_key_locks", None)
    common = dict(method="GET", endpoint_id=EP, provider="tikhub", caller_body=b"",
                  headers={}, status_code=200, media_type="application/json", body=b"{}")
    duplicates = [aio.create_task(archive._store(url="https://api.example/same", **common))
                  for _ in range(archive._MAX_CONCURRENT_WRITES)]
    await aio.wait_for(first_same_entered.wait(), timeout=1)
    await aio.sleep(0.05)  # let every duplicate reach the key lock

    unrelated = aio.create_task(archive._store(url="https://api.example/other", **common))
    try:
        await aio.wait_for(unrelated_entered.wait(), timeout=1)
        assert same_entries == 1
    finally:
        release_same.set()
        await aio.gather(*duplicates, unrelated, return_exceptions=True)


async def test_store_retries_integrity_conflicts(monkeypatch):
    """A version collision retries the complete transaction instead of dropping the snapshot."""
    from sqlalchemy.exc import IntegrityError

    attempts = 0

    async def colliding_store(**kw):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise IntegrityError("snapshot version collision", {}, Exception("duplicate"))

    monkeypatch.setattr(archive, "_store_locked", colliding_store)
    await archive._store(
        method="GET", endpoint_id=EP, provider="tikhub",
        url="https://api.example/retry", caller_body=b"", headers={},
        status_code=200, media_type="application/json", body=b"{}",
    )
    assert attempts == 3


async def test_locked_key_refreshes_identity_map_state(clients: AsyncClient, shadow):
    """The locking read observes changes committed after the session's initial unlocked lookup."""
    from sqlalchemy import update as sa_update

    from treg.infra.db import background_session_maker

    await archive._store(
        method="GET", endpoint_id=EP, provider="tikhub",
        url="https://api.example/stale", caller_body=b"", headers={},
        status_code=200, media_type="application/json", body=b'{"v": 1}',
    )
    async with background_session_maker() as first:
        cached = (await first.execute(select(ArchiveKey))).scalars().one()
        assert cached.stable_seen == 0
        async with background_session_maker() as second:
            await second.execute(sa_update(ArchiveKey).where(ArchiveKey.id == cached.id)
                                 .values(stable_seen=6))
            await second.commit()

        locked = await archive._lock_archive_key(first, cached.id)
        assert locked is cached
        assert locked.stable_seen == 6


async def test_same_key_recordings_allocate_distinct_versions(clients: AsyncClient, shadow):
    """Concurrent writers serialize on the key before choosing the next snapshot version."""
    import asyncio as aio

    await aio.gather(*(archive._store(
        method="GET", endpoint_id=EP, provider="tikhub",
        url="https://api.example/same?aweme_id=7", caller_body=b"", headers={},
        status_code=200, media_type="application/json",
        body=b'{"writer": %d}' % i,
    ) for i in range(12)))

    keys, snaps = await _rows()
    assert len(keys) == 1
    assert [snap.version for snap in snaps] == list(range(1, 13))


async def test_a_first_answer_is_one_read_and_one_transaction(clients: AsyncClient, shadow,
                                                               monkeypatch):
    """Where `_store_first` cannot write it (tests/test_archive_first_answer.py)."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    async def declines(**_):
        return False

    monkeypatch.setattr(archive, "_store_first", declines)
    seen = []

    def statement(conn, cursor, sql, *_):
        seen.append(" ".join(sql.split()[:3]).lower())

    def commit(conn):
        seen.append("commit")

    archive._stat_rows.add(EP)   # an endpoint's very first answer also makes its stat row
    event.listen(Engine, "before_cursor_execute", statement)
    event.listen(Engine, "commit", commit)
    try:
        await archive._store(method="GET", endpoint_id=EP, provider="tikhub",
                             url="https://api.example/first", caller_body=b"", headers={},
                             status_code=200, media_type="application/json", body=b'{"v": 1}')
    finally:
        event.remove(Engine, "before_cursor_execute", statement)
        event.remove(Engine, "commit", commit)
        archive._stat_rows.discard(EP)
    assert [s for s in seen if s.startswith("select")] == ["select archivekey.id, archivekey.key_hash,"]
    writes = [s for s in seen if s.startswith(("insert", "update"))]
    assert writes[:2] == ["insert into archivekey", "insert into archivesnapshot"]
    assert writes[2:] in ([], ["update archivekey set"])
    assert seen.count("commit") == 1


@pytest.mark.parametrize("believed_absent", [False, True])
async def test_processes_racing_for_a_first_answer_keep_every_version(clients: AsyncClient, shadow,
                                                                      monkeypatch, believed_absent):
    """Each has its own key lock, as processes do, and all may have found no key."""
    import asyncio as aio

    monkeypatch.setattr(archive, "_get_key_lock", lambda key: aio.Lock())
    if believed_absent:
        async def absent(*_):
            return None
        monkeypatch.setattr(archive, "_ignored_matches", absent)
    await aio.gather(*(archive._store(
        method="GET", endpoint_id=EP, provider="tikhub",
        url="https://api.example/race", caller_body=b"", headers={}, status_code=200,
        media_type="application/json", body=b'{"writer": %d}' % i) for i in range(6)))
    keys, snaps = await _rows()
    assert len(keys) == 1
    assert [snap.version for snap in snaps] == list(range(1, 7))


async def test_a_first_answer_that_fails_leaves_no_key(clients: AsyncClient, shadow, monkeypatch):
    async def fails(*_, **__):
        raise RuntimeError("no stat row")
    monkeypatch.setattr(archive, "_ensure_stat_row", fails)
    await archive._store(method="GET", endpoint_id=EP, provider="tikhub",
                         url="https://api.example/fails", caller_body=b"", headers={},
                         status_code=200, media_type="application/json", body=b"{}")
    keys, snaps = await _rows()
    assert not keys and not snaps


# ---- memory-bounded pending work ----------------------------------------------------------------
# _MAX_PENDING_BYTES caps total body bytes held by pending tasks. Without it, 512 pending tasks ×
# 8 MB bodies = 4 GB worst case.


async def test_pending_body_bytes_are_bounded_and_excess_is_shed(monkeypatch):
    """The bytes bound sheds recordings before the count bound would.

    With _MAX_CONCURRENT_WRITES=2 and heavy traffic, pending tasks holding large bodies can
    accumulate faster than they drain. The bytes cap ensures total memory held by pending work
    never exceeds a threshold, regardless of how many tasks fit under _MAX_PENDING.
    """
    import asyncio as aio

    release = aio.Event()

    async def blocked_store(**kw):
        await release.wait()

    monkeypatch.setattr(archive, "_store_locked", blocked_store)
    monkeypatch.setattr(archive, "_sem", None)
    monkeypatch.setattr(archive, "_key_locks", None)
    monkeypatch.setattr(archive, "_pending_bytes", 0)
    archive._pending.clear()
    original_max_bytes = archive._MAX_PENDING_BYTES
    monkeypatch.setattr(archive, "_MAX_PENDING_BYTES", 1000)

    common = dict(method="GET", endpoint_id=EP, provider="tikhub", caller_body=b"",
                  headers={}, status_code=200, media_type="application/json")
    try:
        archive.record(url="https://api.example/1", body=b"x" * 400, **common)
        assert len(archive._pending) == 1
        assert archive._pending_bytes == 400

        archive.record(url="https://api.example/2", body=b"y" * 400, **common)
        assert len(archive._pending) == 2
        assert archive._pending_bytes == 800

        archive.record(url="https://api.example/3", body=b"z" * 300, **common)
        assert len(archive._pending) == 2, "third recording should be shed (800 + 300 > 1000)"
        assert archive._pending_bytes == 800

        archive.record(url="https://api.example/4", body=b"w" * 150, **common)
        assert len(archive._pending) == 3, "fourth recording should fit (800 + 150 <= 1000)"
        assert archive._pending_bytes == 950
    finally:
        release.set()
        monkeypatch.setattr(archive, "_MAX_PENDING_BYTES", original_max_bytes)
        await aio.gather(*archive._pending, return_exceptions=True)
        archive._pending.clear()
        monkeypatch.setattr(archive, "_pending_bytes", 0)


async def test_pending_bytes_released_when_task_completes(monkeypatch):
    """The done callback releases body bytes so they can be reused by new recordings."""
    import asyncio as aio

    release = aio.Event()
    entered = aio.Event()

    async def blocking_store(**kw):
        entered.set()
        await release.wait()

    monkeypatch.setattr(archive, "_store_locked", blocking_store)
    monkeypatch.setattr(archive, "_sem", None)
    monkeypatch.setattr(archive, "_key_locks", None)
    monkeypatch.setattr(archive, "_pending_bytes", 0)
    archive._pending.clear()

    common = dict(method="GET", endpoint_id=EP, provider="tikhub", caller_body=b"",
                  headers={}, status_code=200, media_type="application/json")
    try:
        archive.record(url="https://api.example/1", body=b"x" * 500, **common)
        await aio.wait_for(entered.wait(), timeout=1)
        assert archive._pending_bytes == 500

        release.set()
        await aio.gather(*archive._pending, return_exceptions=True)
        await aio.sleep(0)

        assert archive._pending_bytes == 0, "bytes should be released when task completes"
        assert len(archive._pending) == 0
    finally:
        release.set()
        await aio.gather(*archive._pending, return_exceptions=True)
        archive._pending.clear()
        monkeypatch.setattr(archive, "_pending_bytes", 0)


def test_serving_defaults_to_every_endpoint_and_every_team(monkeypatch):
    settings = get_settings()
    assert settings.archive_serve_endpoints == "*" and settings.archive_serve_percent == 100
    assert settings.archive_hit_repeat_price_percent == 10
    assert archive.endpoint_served(EP) and archive.endpoint_served("anything.else")
    assert archive.rollout_reason(EP, "42") == "selected"
    monkeypatch.setattr(settings, "archive_serve_endpoints", "a.b, *")
    assert archive.endpoint_served("c.d")
    monkeypatch.setattr(settings, "archive_serve_endpoints", "a.b")
    assert archive.endpoint_served("a.b") and not archive.endpoint_served("c.d")
    monkeypatch.setattr(settings, "archive_serve_endpoints", "")
    assert not archive.endpoint_served("a.b")                  # the rollback lever
    # A capability family: every endpoint whose capability starts with the prefix.
    monkeypatch.setattr(settings, "archive_serve_endpoints", "capability:people., x.y")
    assert archive.endpoint_served("hunter.people.email.find", "people.email.find")
    assert archive.endpoint_served("x.y", "anything")
    assert not archive.endpoint_served("acme.companies.search", "companies.search")
    assert not archive.endpoint_served("acme.companies.search", "")
    assert archive.rollout_reason("acme.companies.search", "42", "companies.search") == "endpoint_disabled"
    assert archive.rollout_reason("acme.people.search", "42", "people.search") == "selected"
    monkeypatch.setattr(settings, "archive_serve_endpoints", "capability:")
    assert not archive.endpoint_served("a.b", "people.search")  # an empty prefix serves nothing


async def test_a_capability_family_allowlist_gates_serving(clients, serve, monkeypatch):
    capability = catalog_store.load().by_id[EP]["capability"]
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", "capability:people.")
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert "x-treg-cache" not in r.headers
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints",
                        "capability:" + capability.split(".")[0] + ".")
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.headers["X-Treg-Cache"] == "hit"


@pytest.mark.parametrize("endpoints,percent,reason", [
    ("", 100, "endpoint_disabled"), (EP, 0, "rollout_disabled"),
    (EP, 101, "rollout_disabled"),
])
async def test_rollout_bypass_never_queries_cache(clients, serve, monkeypatch,
                                                 endpoints, percent, reason):
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", endpoints)
    monkeypatch.setattr(get_settings(), "archive_serve_percent", percent)
    events = []
    monkeypatch.setattr(call_service.analytics, "capture",
                        lambda who, event, props, **kw: events.append((event, props)))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and "x-treg-cache" not in r.headers
    props = [p for e, p in events if e == "tool_called"][-1]
    assert props["cache_outcome"] == reason


def test_rollout_cohorts_are_stable_and_nested(monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", EP)
    monkeypatch.setattr(get_settings(), "archive_serve_percent", 10)
    first = {str(i) for i in range(1000) if archive.rollout_reason(EP, str(i)) == "selected"}
    assert 50 < len(first) < 150
    assert first == {str(i) for i in range(1000)
                     if archive.rollout_reason(EP, str(i)) == "selected"}
    monkeypatch.setattr(get_settings(), "archive_serve_percent", 50)
    second = {str(i) for i in range(1000) if archive.rollout_reason(EP, str(i)) == "selected"}
    assert first < second
    assert archive.rollout_reason(EP, "") == "missing_cohort"


async def test_cache_reports_miss_hit_bypass_and_lookup_failure(clients, serve, monkeypatch):
    events = []
    monkeypatch.setattr(call_service.analytics, "capture",
                        lambda who, event, props, **kw: events.append((event, props)))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    await clients.get(f"/call/{EP}?aweme_id=7")
    await clients.get(f"/call/{EP}?aweme_id=7", headers={"Cache-Control": "no-cache"})
    async def broken(**kwargs):
        raise RuntimeError("lookup failed")
    monkeypatch.setattr(archive, "lookup", broken)
    response = await clients.get(f"/call/{EP}?aweme_id=7")
    assert response.status_code == 200
    props = [p for e, p in events if e == "tool_called"]
    assert [p["cache_outcome"] for p in props] == [
        "key_missing", "hit", "caller_bypass", "lookup_error"]
    assert props[1]["cache_age_s"] >= 0
    assert props[1]["cache_window_s"] == 3600
    for p in props:
        assert p["cache_lookup_ms"] >= 0
        assert not any(k in p for k in ("key_hash", "volatile_paths", "body", "request_headers",
                                        "cache_comparison_mode", "cache_ttl_policy", "cache_rollout_percent"))


@pytest.mark.parametrize("learned,cap,wanted,age,window,outcome", [
    (86400, 3600, None, 1800, 3600, "hit"),
    (86400, 3600, None, 7200, 3600, "stale"),
    (1800, 3600, None, 900, 1800, "hit"),
    (30 * 86400, None, None, 15 * 86400, 30 * 86400, "hit"),
    (86400, 3600, 600, 900, 600, "stale"),
    (86400, 3600, 7200, 1800, 3600, "hit"),
    (600, 3600, 1800, 900, 600, "stale"),
    (archive.TTL_NEVER, None, None, 7200, None, "ttl_disabled"),
])
async def test_serve_caps_learned_ttl_only_by_declared_and_caller_limits(
    clients, serve, monkeypatch, learned, cap, wanted, age, window, outcome,
):
    from datetime import timedelta
    entry = catalog_store.load().by_id[EP]
    monkeypatch.setitem(entry, "cache", {"mode": "transient", "max_age_s": cap})
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    async with session_maker() as session:
        key = (await session.execute(select(ArchiveKey))).scalars().one()
        snap = (await session.execute(select(ArchiveSnapshot))).scalars().one()
        key.ttl_s = learned
        snap.fetched_at -= timedelta(seconds=age)
        session.add(key)
        session.add(snap)
        await session.commit()
    events = []
    monkeypatch.setattr(call_service.analytics, "capture",
                        lambda who, event, props, **kw: events.append((event, props)))
    headers = {} if wanted is None else {"X-Treg-Max-Age": str(wanted)}
    response = await clients.get(f"/call/{EP}?aweme_id=7", headers=headers)
    assert response.status_code == 200
    assert (response.headers.get("x-treg-cache") == "hit") == (outcome == "hit")
    props = [p for e, p in events if e == "tool_called"][-1]
    assert props["cache_outcome"] == outcome
    if window is not None:
        assert props["cache_window_s"] == window
    if cap is None and outcome == "hit":
        assert learned > archive.ttl_for(entry)


@pytest.mark.parametrize("old,new,paths", [
    ({"items": [{"id": 1}, {"id": 2}]}, {"items": [{"id": 3}, {"id": 4}]}, ["items[*].id"]),
    ({"a": 1}, {"b": 2}, ["a", "b"]),
    ({"a": True}, {"a": 1}, ["a"]),
    ({"a": {"b": {"c": {"d": {"e": {"f": {"g": 1}}}}}}},
     {"a": {"b": {"c": {"d": {"e": {"f": {"g": 2}}}}}}}, ["a.b.c.d.e.f"]),
    ([1], [1, 2], ["[*]"]),
    ({}, {}, []),
])
def test_change_summary_paths(old, new, paths):
    props = archive._change_summary(json.dumps(old).encode(), json.dumps(new).encode())
    assert props["changed_paths"] == paths
    assert props["path_count"] == len(paths)
    assert props["sole_path"] == (paths[0] if len(paths) == 1 else None)


def test_change_summary_bounds_and_non_json():
    props = archive._change_summary(b'{}', json.dumps({f"p{i}": i for i in range(25)}).encode())
    assert len(props["changed_paths"]) == 20
    assert props["path_count"] == props["leaf_count"] == 25
    assert props["truncated"] and props["sole_path"] is None
    assert archive._change_summary(b'not json', b'{}')["changed_paths"] == ["non_json"]


async def test_change_observation_is_read_only(clients, shadow, monkeypatch):
    from treg import analytics
    from tests.test_marketplace_call import _fake_relay
    events = []
    monkeypatch.setattr(analytics, "capture", lambda who, name, props, **kw: events.append((name, props)))
    bodies = [b'{"request_id":"secret-one","value":42}',
              b'{"request_id":"secret-two","value":42}']
    for body in bodies + [bodies[-1]]:
        monkeypatch.setattr(call_service, "relay", _fake_relay(200, body))
        response = await clients.get(f"/call/{EP}?aweme_id=7")
        assert response.content == body
        await archive.drain()
    keys, snaps = await _rows()
    assert (keys[0].change_seen, keys[0].stable_seen, keys[0].ttl_s) == (1, 1, 2700)
    assert snaps[2].body_of == snaps[1].id
    props = [p for name, p in events if name == "archive_change_observed"]
    assert props == [dict(endpoint_id=EP, provider="tikhub", changed_paths=["request_id"],
                          path_count=1, leaf_count=2, sole_path="request_id", truncated=False,
                          masked_by_ignore=False, sample_weight=1.0)]
    assert "secret" not in json.dumps(props) and "call_ref" not in props[0]


async def test_change_observation_is_sampled_before_any_body_is_read(clients, shadow, monkeypatch):
    from treg import analytics
    from tests.test_marketplace_call import _fake_relay
    events = []
    monkeypatch.setattr(analytics, "capture", lambda who, name, props, **kw: events.append((name, props)))
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"value":1}'))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    monkeypatch.setattr(get_settings(), "archive_change_observation_percent", 10.0)

    async def forbidden(*args):
        pytest.fail("a sampled-out observation must not read the previous body")
    with monkeypatch.context() as out:
        out.setattr(analytics.random, "random", lambda: 0.5)
        out.setattr(archive, "_read_change_body", forbidden)
        before = archive.change_outcomes["sampled_out"]
        monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"value":2}'))
        await clients.get(f"/call/{EP}?aweme_id=7")
        await archive.drain()
        assert archive.change_outcomes["sampled_out"] == before + 1

    monkeypatch.setattr(analytics.random, "random", lambda: 0.05)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"value":3}'))
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    observed = [p for name, p in events if name == "archive_change_observed"]
    assert len(observed) == 1 and observed[0]["sample_weight"] == 10.0


@pytest.mark.parametrize("failure", ["missing", "exception", "timeout"])
async def test_change_observation_failure_preserves_record(clients, shadow, monkeypatch, failure):
    import asyncio
    from tests.test_marketplace_call import _fake_relay
    await clients.get(f"/call/{EP}?aweme_id=7")
    await archive.drain()
    async def unavailable(*args):
        if failure == "exception":
            raise RuntimeError("must not leak")
        if failure == "timeout":
            await asyncio.Event().wait()
        return None
    monkeypatch.setattr(archive, "_read_change_body", unavailable)
    if failure == "timeout":
        # The same timeout also bounds the write's own snapshot lookup: too short and a busy test
        # run times that out instead, and the counts drift.
        monkeypatch.setattr(archive, "_CHANGE_TIMEOUT_S", 0.5)
    before = archive.change_outcomes.copy()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"new":42}'))
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200
    keys, snaps = await _rows()
    assert len(snaps) == 2 and keys[0].change_seen == 1
    counter = "body_unavailable" if failure == "missing" else "observation_failed"
    assert archive.change_outcomes[counter] == before[counter] + 1


@pytest.mark.parametrize('paths,at_header', [
    (None, False), ('request_id', False), ([1], False), (['a..b'], False), (['$.a'], False),
    (['a\\.b'], False), ('request_id', True),
])
def test_catalog_rejects_invalid_ignore_paths(tmp_path, paths, at_header):
    import yaml
    doc = {'provider': 'test', 'endpoints': [{'id': 'test.read'}]}
    target = doc if at_header else doc['endpoints'][0]
    target['cache'] = {'mode': 'transient', 'ignore_paths': paths}
    (tmp_path / 'test.yaml').write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match='cache.ignore_paths'):
        catalog_store.load(directory=tmp_path)


@pytest.mark.parametrize('doc_cache,ep,match', [
    ({'sharing': 'public'}, {}, 'never on a provider header'),
    (None, {'cache': {'sharing': 'org'}}, "accepts only 'public'"),
    (None, {'scope': 'own_account', 'cache': {'sharing': 'public'}}, 'impossible on an own_account'),
])
def test_catalog_rejects_misplaced_sharing(tmp_path, doc_cache, ep, match):
    import yaml
    doc = {'provider': 'test', 'endpoints': [{'id': 'test.read', **ep}]}
    if doc_cache:
        doc['cache'] = doc_cache
    (tmp_path / 'test.yaml').write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match=match):
        catalog_store.load(directory=tmp_path)


def test_catalog_accepts_an_endpoint_level_public_sharing(tmp_path):
    import yaml
    doc = {'provider': 'test', 'endpoints': [
        {'id': 'test.read', 'scope': 'any_account', 'cache': {'sharing': 'public'}}]}
    (tmp_path / 'test.yaml').write_text(yaml.safe_dump(doc))
    cat = catalog_store.load(directory=tmp_path)
    assert archive.sharing(cat.by_id['test.read'], own_credential=True) == 'public'


def test_catalog_preserves_ignore_paths_and_defaults(tmp_path):
    import yaml
    paths = ['2fa_enabled', 'data.123status', 'request_id', 'data[*].updated_at', '[*].id', 'matrix[*][*].meta.request-id']
    doc = {'provider': 'test', 'cache': {'mode': 'transient', 'ignore_paths': paths},
           'endpoints': [{'id': 'test.inherit'}, {'id': 'test.override', 'cache': {'mode': 'transient'}}]}
    (tmp_path / 'test.yaml').write_text(yaml.safe_dump(doc))
    cat = catalog_store.load(directory=tmp_path)
    assert cat.by_id['test.inherit']['cache']['ignore_paths'] == paths
    assert cat.by_id['test.override']['cache'].get('ignore_paths', []) == []


@pytest.mark.parametrize('old,new,paths,equal', [
    ({'id': 1, 'a': 2}, {'a': 2, 'id': 3}, ['id'], True),
    ({'a': 2}, {'a': 2, 'id': 3}, ['id'], True),
    ({'a': 2}, {'a': 3}, ['missing'], False),
    ({'rows': [{'id': 1, 'value': 2}]}, {'rows': [{'id': 3, 'value': 2}]}, ['rows[*].id'], True),
    ({'rows': [{'id': 1}]}, {'rows': [{'id': 3}, {'id': 4}]}, ['rows[*].id'], False),
    ({'rows': [1]}, {'rows': [2, 3]}, ['rows[*]'], True),
    ([{'id': 1}], [{'id': 2}], ['[*].id'], True),
    ([[{'id': 1}]], [[{'id': 2}]], ['[*][*].id'], True),
    ({'x': {'id': 1}}, {'x': {'id': 2}}, ['x', 'x.id'], True),
])
def test_ignore_normalization(old, new, paths, equal):
    before, after = json.dumps(old).encode(), json.dumps(new).encode()
    assert (archive._normalized_hash(before, paths) == archive._normalized_hash(after, paths)) is equal


@pytest.mark.parametrize('paths,expected', [([], (0, 1, 1800)), (['request_id'], (1, 0, 5400))])
async def test_ignore_only_changes_learning(clients, serve, monkeypatch, paths, expected):
    from treg import analytics
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setitem(catalog_store.load().by_id[EP], 'cache',
                        {'mode': 'transient', 'ignore_paths': paths})
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    bodies = [b'{"request_id":1,"value":42}', b'{ "value":42, "request_id":2 }']
    for raw in bodies:
        monkeypatch.setattr(call_service, 'relay', _fake_relay(200, raw))
        r = await clients.get(f'/call/{EP}?aweme_id=7', headers={'Cache-Control': 'no-cache'})
        assert r.content == raw and 'x-treg-cache' not in r.headers
        await archive.drain()
    keys, snaps = await _rows()
    assert (keys[0].stable_seen, keys[0].change_seen, keys[0].ttl_s) == expected
    assert [snap.content_hash for snap in snaps] == [archive.content_hash(b) for b in bodies]
    assert all(snap.body_of is None for snap in snaps)
    for raw in bodies:
        result = await archive.resolve_result(keys[0].key_hash, archive.content_hash(raw))
        assert result['response']['body_text'] == raw.decode()
    hit = await clients.get(f'/call/{EP}?aweme_id=7')
    assert hit.headers['x-treg-cache'] == 'hit' and hit.content == bodies[-1]
    await archive.drain()
    observed = [p for name, p in events if name == 'archive_change_observed']
    assert len(observed) == 1 and observed[0]['masked_by_ignore'] is bool(paths)


async def test_missing_ignore_baseline_falls_back_to_bytes(clients, shadow, monkeypatch):
    from treg import archive_bodies
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setitem(catalog_store.load().by_id[EP], 'cache',
                        {'mode': 'transient', 'ignore_paths': ['request_id']})
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, b'{"request_id":1}'))
    await clients.get(f'/call/{EP}?aweme_id=7')
    await archive.drain()
    async def missing(*args, **kwargs):
        return None
    monkeypatch.setattr(archive_bodies, 'read', missing)
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, b'{"request_id":2}'))
    await clients.get(f'/call/{EP}?aweme_id=7')
    keys, snaps = await _rows()
    assert len(snaps) == 2 and (keys[0].stable_seen, keys[0].change_seen) == (0, 1)


async def test_ignore_rechecks_baseline_after_another_process_records(clients, shadow, monkeypatch):
    import asyncio
    monkeypatch.setitem(catalog_store.load().by_id[EP], 'cache',
                        {'mode': 'transient', 'ignore_paths': ['id']})
    monkeypatch.setattr(archive, '_get_key_lock', lambda key: asyncio.Lock())
    common = dict(method='GET', endpoint_id=EP, provider='tikhub', url='https://example.com/race',
                  caller_body=b'', headers={}, status_code=200, media_type='application/json')
    await archive._store(**common, body=b'{"id":1,"value":1}')
    second = b'{"id":2,"value":1}'
    entered, release = asyncio.Event(), asyncio.Event()
    real = archive._ignored_matches
    async def paused(kh, body, paths, initial_results=None):
        matches = await real(kh, body, paths, initial_results)
        if body == second:
            assert matches
            entered.set()
            await release.wait()
        return matches
    monkeypatch.setattr(archive, '_ignored_matches', paused)
    task = asyncio.create_task(archive._store(**common, body=second))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await archive._store(**common, body=b'{"id":3,"value":9}')
    finally:
        release.set()
        await task
    keys, snaps = await _rows()
    assert len(snaps) == 3 and (keys[0].stable_seen, keys[0].change_seen) == (0, 2)


async def test_caller_observation_and_terminal_exclusion(clients, shadow, monkeypatch):
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    monkeypatch.setitem(catalog_store.load().by_id[EP], 'cache',
                        {'mode': 'transient', 'ignore_paths': ['id']})
    common = dict(method='GET', endpoint_id=EP, provider='tikhub', url='https://example.com/origins',
                  caller_body=b'', headers={}, status_code=200, media_type='application/json')
    for i, origin in enumerate(('caller', 'caller', 'async_terminal')):
        await archive._store(**common, body=json.dumps({'id': i}).encode(), origin=origin)
    keys, snaps = await _rows()
    assert len(snaps) == 3 and (keys[0].stable_seen, keys[0].change_seen) == (1, 0)
    observed = [p for name, p in events if name == 'archive_change_observed']
    assert len(observed) == 1 and observed[0]['masked_by_ignore'] is True


async def test_observation_and_ignore_reads_share_archive_budget(clients, shadow, monkeypatch):
    from tests.test_marketplace_call import _fake_relay
    monkeypatch.setitem(catalog_store.load().by_id[EP], 'cache',
                        {'mode': 'transient', 'ignore_paths': ['request_id']})
    seen = []
    for name in ('_ignored_matches', '_read_change_body'):
        original = getattr(archive, name)
        async def checked(*args, _original=original, _name=name):
            assert archive._get_sem()._value < archive._MAX_CONCURRENT_WRITES
            seen.append(_name)
            return await _original(*args)
        monkeypatch.setattr(archive, name, checked)
    for value in (1, 2):
        monkeypatch.setattr(call_service, 'relay', _fake_relay(200, json.dumps({'value': value}).encode()))
        assert (await clients.get(f'/call/{EP}?aweme_id=7')).status_code == 200
        await archive.drain()
    assert '_ignored_matches' in seen and '_read_change_body' in seen


@pytest.mark.parametrize('skip', ['disabled', 'old_hash_only', 'oversize', 'action'])
async def test_change_skips_unavailable_or_disabled_without_io(clients, shadow, monkeypatch, skip):
    from tests.test_marketplace_call import _fake_relay
    settings = get_settings()
    if skip == 'old_hash_only':
        monkeypatch.setattr(settings, 'archive_max_body_bytes', 0)
    if skip == 'action':
        monkeypatch.setitem(catalog_store.load().by_id[EP], 'kind', 'action')
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, b'{"value":1}'))
    await clients.get(f'/call/{EP}?aweme_id=7')
    await archive.drain()
    if skip == 'old_hash_only':
        monkeypatch.setattr(settings, 'archive_max_body_bytes', 2_000_000)
    if skip == 'oversize':
        monkeypatch.setattr(settings, 'archive_max_body_bytes', 0)
    if skip == 'disabled':
        monkeypatch.setattr(settings, 'archive_change_observation_enabled', False)
    async def forbidden(*args):
        pytest.fail('skipped observation must not start any read/compute')
    monkeypatch.setattr(archive, '_read_change_body', forbidden)
    # TTL comparison remains active when optional change reporting is disabled.
    compute = archive._change_compute
    async def no_observation_compute(fn, *args):
        assert fn is not archive._change_summary
        return await compute(fn, *args)
    monkeypatch.setattr(archive, '_change_compute', no_observation_compute)
    before = archive.change_outcomes.copy()
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, b'{"value":2}'))
    await clients.get(f'/call/{EP}?aweme_id=7')
    await archive.drain()
    assert archive.change_outcomes == before
    assert len((await _rows())[1]) == 2


async def test_cancelled_change_compute_keeps_slot_until_thread_finishes():
    import asyncio
    import threading
    started, release = threading.Event(), threading.Event()
    def compute():
        started.set()
        release.wait(2)
    async def run():
        async with archive._get_sem():
            await archive._change_compute(compute)
    task = asyncio.create_task(run())
    try:
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
        assert archive._get_sem()._value == archive._MAX_CONCURRENT_WRITES - 1
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert archive._get_sem()._value == archive._MAX_CONCURRENT_WRITES


@pytest.mark.parametrize('before,after,equal', [
    (b'{"a":1,"nested":{"b":2,"c":3}}', b'{ "nested":{"c":3,"b":2}, "a":1 }', True),
    (b'[{"a":1,"b":2}]', b'[{"b":2,"a":1}]', True),
    (b'{"a":[1,2]}', b'{"a":[2,1]}', False),
    (b'{"a":true}', b'{"a":1}', False),
    (b'{"a":"1"}', b'{"a":1}', False),
    (b'{"a":1.0}', b'{"a":1}', False),
    (b'{"a":1}', b'{"a":2}', False),
])
def test_default_json_equality(before, after, equal):
    assert (archive._normalized_hash(before, []) == archive._normalized_hash(after, [])) is equal


@pytest.mark.parametrize('body,non_json', [
    (b'{"a":1,"a":2}', False), (b'{"a":0.1234567890123456789}', False), (b'{"a":1e-500}', False),
    (b'{"a":1e500}', False), (b'{"a":NaN}', True), (b'plain text', True), (b'\xff', True),
])
def test_ambiguous_or_lossy_json_comparison_falls_back(body, non_json):
    assert archive._normalized_hash(body, []) is None
    if non_json:
        assert archive._change_summary(body, b'{}')['changed_paths'] == ['non_json']


async def test_a_direct_call_names_the_routed_tool_for_its_job(clients: AsyncClient, serve):
    """A successful call to one provider's endpoint names the routed tool for the same job, so an
    agent can be pointed to the tool that picks the provider and falls back."""
    live = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert live.status_code == 200
    assert live.headers["X-Treg-Routed-Tool"] == "treg.tiktok.video.comments"


async def test_a_direct_call_the_route_cannot_pick_names_no_routed_tool(clients: AsyncClient, serve,
                                                                        monkeypatch):
    """An endpoint of the job the route does not pick is only listed beside it; naming the route
    would send the agent away from the provider it chose."""
    from treg.domain.catalog import store as catalog_store
    route = catalog_store.load().by_id["treg.tiktok.video.comments"]
    monkeypatch.setitem(route, "routed_children",
                        [c for c in route.get("routed_children") or [] if c != EP])
    live = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert live.status_code == 200
    assert "X-Treg-Routed-Tool" not in live.headers


async def test_pruner_keeps_an_answer_a_live_retry_row_points_to(clients: AsyncClient, shadow, monkeypatch):
    """A retry row that dropped its own copy names an archive answer for the rest of its 24-hour
    window; stripping it would turn the replay into a 410 for an answer the team paid for."""
    from datetime import timedelta

    from tests.test_marketplace_call import _fake_relay
    from treg.models import IdempotentCall, Membership

    for n in range(4):
        monkeypatch.setattr(call_service, "relay",
                            _fake_relay(200, b'{"v": %d, "pad": "%s"}' % (n, b"x" * 300)))
        await clients.get(f"/call/{EP}?aweme_id=7")
        await archive.drain()
    await _age_versions(days=30)
    keys, snaps = await _rows()
    oldest = min(snaps, key=lambda s: s.version)
    async with session_maker() as s:
        m = (await s.execute(select(Membership))).scalars().first()
        s.add(IdempotentCall(org_id=m.org_id, membership_id=m.id, key="trimmed", status="done",
                             response_status=200, response_body=None, call_ref="c-trimmed",
                             archive_key_hash=keys[0].key_hash, archive_content_hash=oldest.content_hash,
                             expires_at=archive._utcnow() + timedelta(hours=12)))
        await s.commit()
    assert await archive.prune_once() == 1               # v2 stripped; v1 is still needed
    _, snaps = await _rows()
    assert next(s for s in snaps if s.id == oldest.id).body is not None
    async with session_maker() as s:                     # once the row expires, it may go
        row = (await s.execute(select(IdempotentCall))).scalars().one()
        row.expires_at = archive._utcnow() - timedelta(minutes=1)
        s.add(row)
        await s.commit()
    assert await archive.prune_once() == 1


# ---------------------------------------------------------------------------------------------
# A request body over archive_max_request_body_bytes: identified on the key, bytes not kept

_URL = "https://api.tikhub.io/api/v1/tiktok/app/v3/fetch_post_comment"
_ANSWER = b'{"answer": true}'


async def _store_question(caller_body: bytes, answer: bytes = _ANSWER, method: str = "POST") -> str:
    await archive._store(method=method, endpoint_id=EP, provider="tikhub", url=_URL,
                         caller_body=caller_body, headers={}, status_code=200,
                         media_type="application/json", body=answer)
    return cache_key(method, EP, _URL, caller_body, {})


def test_a_request_body_is_kept_up_to_the_limit_and_identified_above_it(monkeypatch):
    import hashlib
    monkeypatch.setattr(get_settings(), "archive_max_request_body_bytes", 8)
    at_limit, over = b"12345678", b"123456789"
    assert archive._request_body_to_keep(b"") is None
    assert archive._request_body_to_keep(at_limit) == at_limit
    assert archive.stored_request_body(at_limit) == (at_limit, None)
    assert archive.stored_request_body(None) == (None, None)
    kept = archive._request_body_to_keep(over)
    assert over not in kept
    assert archive.stored_request_body(kept) == (
        None, {"sha256": hashlib.sha256(over).hexdigest(), "size_bytes": 9})


def test_a_stored_marker_is_never_read_as_a_request_body(monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_max_request_body_bytes", 1024)
    lookalike = archive._request_body_to_keep(b"x" * 2000)
    kept = archive._request_body_to_keep(lookalike)        # a caller sending marker-shaped bytes
    assert kept != lookalike
    assert archive.stored_request_body(kept)[1]["size_bytes"] == len(lookalike)
    for unreadable in (b"not json", b"[" * 200000):
        assert archive.stored_request_body(archive._REQUEST_BODY_OMITTED + unreadable) == (
            None, {"sha256": None, "size_bytes": None})


async def test_an_over_limit_question_is_still_answered_from_the_archive(clients, serve, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_max_request_body_bytes", 64)
    asked, other = b'{"media": "' + b"a" * 200 + b'"}', b'{"media": "' + b"b" * 200 + b'"}'
    kh = await _store_question(asked)
    async with session_maker() as s:
        key = (await s.execute(select(ArchiveKey).where(ArchiveKey.key_hash == kh))).scalars().one()
    assert len(key.req_body) < len(asked) and archive.stored_request_body(key.req_body)[0] is None
    common = dict(method="POST", endpoint_id=EP, url=_URL, request_headers={}, cohort="team")
    hit = await archive.lookup(caller_body=asked, **common)
    assert hit is not None and hit["body"] == _ANSWER
    assert await archive.lookup(caller_body=other, **common) is None   # same size, another question


async def test_a_result_names_an_over_limit_request_body_without_its_bytes(clients, serve, monkeypatch):
    import hashlib
    monkeypatch.setattr(get_settings(), "archive_max_request_body_bytes", 64)
    small, big = b'{"q": 1}', b'{"media": "' + b"a" * 200 + b'"}'
    found = await archive.resolve_result(await _store_question(small), archive.content_hash(_ANSWER))
    assert found["request"] == {"method": "POST", "url": _URL, "body_text": small.decode()}
    found = await archive.resolve_result(await _store_question(big), archive.content_hash(_ANSWER))
    assert found["stored"] is True and found["response"]["body_text"] == _ANSWER.decode()
    assert found["request"]["body_text"] is None
    assert found["request"]["body_omitted"] == {
        "sha256": hashlib.sha256(big).hexdigest(), "size_bytes": len(big)}
