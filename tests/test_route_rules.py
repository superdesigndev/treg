"""Published route rules: parsing, matching, the worker's snapshot, and the routed plan."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from treg import call_variant
from treg.application import call_events as ev
from treg.application.call import route_rules as reader_app
from treg.application.call import service as call_service
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import rules as R
from treg.infra import kv

from test_call_events import _flushed, events_on  # noqa: F401
from test_marketplace_call import platform_on  # noqa: F401
from test_routing import ROUTED, _first_providers, _relay_by_provider, enrichment_on, people_search_on  # noqa: F401


def envelope(version=1, rules=None, enabled=True, **config):
    return json.dumps({"version": version, "config": {
        "schema_version": 1, "enabled": enabled,
        "rules": rules if rules is not None else [
            {"id": "find-fr", "capability": "people.email.find", "match": {"tld": "fr"},
             "order": ["tomba"]}],
        **config}})


# ---- parsing and matching ----------------------------------------------------------------------

def test_a_rule_set_parses_into_rules_and_a_canonical_form():
    parsed = R.parse(envelope(version=3))
    assert parsed.version == 3 and parsed.enabled
    assert parsed.rules == (R.Rule("find-fr", "people.email.find", (("tld", "fr"),), ("tomba",)),)
    assert parsed.canonical == R.parse(envelope(version=4)).canonical


@pytest.mark.parametrize("max_hops", [1, 5, R.MAX_HOPS])
def test_a_rule_may_cap_how_many_providers_are_asked(max_hops):
    parsed = R.parse(envelope(rules=[_rule(max_hops=max_hops)]))
    assert parsed.rules[0].max_hops == max_hops
    assert R.parse(envelope(rules=[_rule()])).rules[0].max_hops is None
    assert '"max_hops":' in parsed.canonical
    with pytest.raises(dataclasses.FrozenInstanceError):
        parsed.rules[0].max_hops = 2  # type: ignore[misc]


@pytest.mark.parametrize("variant", R.VARIANTS)
def test_a_rule_may_belong_to_a_route_variant_and_set_its_check(variant):
    parsed = R.parse(envelope(rules=[_rule(variant=variant, verify="strict")]))
    assert (parsed.rules[0].variant, parsed.rules[0].verify) == (variant, "strict")
    default = R.parse(envelope(rules=[_rule()])).rules[0]
    assert (default.variant, default.verify) == (None, None)


def test_each_variant_counts_its_own_rules_toward_the_capability_limit():
    many = [_rule(id=f"r{i}") for i in range(R.MAX_RULES_PER_CAPABILITY)]
    more = [_rule(id=f"q{i}", variant="pro") for i in range(R.MAX_RULES_PER_CAPABILITY)]
    assert len(R.parse(envelope(rules=many + more)).rules) == 2 * R.MAX_RULES_PER_CAPABILITY


def _rule(**overrides):
    return {"id": "r", "capability": "people.email.find", "match": {"tld": "fr"},
            "order": ["tomba"], **overrides}


@pytest.mark.parametrize("raw", [
    "{", " " * (R.MAX_BYTES + 1), '{"version":1,"version":1,"config":{}}',
    json.dumps({"version": 1}), envelope(version=0), envelope(version=True),
    envelope(version=2147483648), envelope(schema_version=2), envelope(enabled="yes"),
    envelope(extra=True), envelope(rules={}),
    envelope(rules=[_rule(), _rule()]),                    # duplicate id
    envelope(rules=[_rule(id="Upper")]), envelope(rules=[_rule(extra=1)]),
    envelope(rules=[{"id": "r", "capability": "people.email.find", "order": ["tomba"]}]),
    envelope(rules=[_rule(match={})]), envelope(rules=[_rule(match={"tld": ""})]),
    envelope(rules=[_rule(match={"tld": 1})]), envelope(rules=[_rule(match={"TLD": "fr"})]),
    envelope(rules=[_rule(order=[])]), envelope(rules=[_rule(order=["tomba", "tomba"])]),
    envelope(rules=[_rule(order=["Tomba"])]), envelope(rules=[_rule(order="tomba")]),
    envelope(rules=[_rule(reason="")]),
    envelope(rules=[_rule(max_hops=0)]), envelope(rules=[_rule(max_hops=R.MAX_HOPS + 1)]),
    envelope(rules=[_rule(max_hops=True)]), envelope(rules=[_rule(max_hops="3")]),
    envelope(rules=[_rule(max_hops=2.0)]), envelope(rules=[_rule(max_hops=None)]),
    envelope(rules=[_rule(variant="default")]), envelope(rules=[_rule(variant="Quality")]),
    envelope(rules=[_rule(variant=None)]), envelope(rules=[_rule(verify=True)]),
    envelope(rules=[_rule(verify="false", variant="pro")]), envelope(rules=[_rule(verify=None, variant="pro")]),
    envelope(rules=[_rule(verify="strict")]),               # a check on a default rule would never run
    envelope(rules=[_rule(id=f"r{i}") for i in range(R.MAX_RULES_PER_CAPABILITY + 1)]),
])
def test_a_malformed_rule_set_is_refused(raw):
    with pytest.raises((ValueError, TypeError)):
        R.parse(raw)


def test_a_rule_must_be_able_to_take_effect():
    contracts = catalog_store.load().contracts
    check = lambda rule: R.check_against(  # noqa: E731
        R.parse(envelope(rules=[rule])), contracts, reader_app._servers_of, ev.segment_checks)
    check(_rule())
    # a call recorded as name + domain may also carry a LinkedIn URL, which this finder takes
    check(_rule(match={"input_type": "domain+full_name"}, order=["aviato"]))
    check(_rule(match={"tld": "中国"}))
    check(_rule(max_hops=3))
    check(_rule(variant="pro", verify="strict"))
    check(_rule(capability="people.phone.find", match={"input_type": "linkedin_url"}, order=["surfe"],
                variant="pro", verify="name"))
    for rule, why in (
            # people.email.find has a check but no name check
            (_rule(verify="name", variant="pro"), "has no check for verify name"),
            (_rule(capability="people.search", match={"input_type": "q"}, order=["exa"], verify="true",
                   variant="pro"),
             "has no check for verify true"),
            (_rule(capability="no.such"), "no contract"),
            (_rule(match={"seniority": "vp"}), "records no seniority"),
            # a provider with an email finder in the catalog but no routed child for the capability
            (_rule(order=["tomba", "anyapi"]), "anyapi cannot serve routed"),
            # a capability with no routed endpoint
            (_rule(capability="people.phone.verify", match={"input_type": "phone"}, order=["twilio"]),
             "is not routed"),
            # a web search never records a domain segment
            (_rule(capability="web.search", order=["exa"]), "records no tld"),
            # a variant spelled in another order is never recorded
            (_rule(match={"input_type": "full_name+domain"}), "never records input_type=full_name"),
            (_rule(match={"domain_class": "startup"}), "never records domain_class"),
            # `{q}` comes first, so a call carrying both is always recorded as `q`
            (_rule(capability="google.serp.organic", match={"input_type": "ai_overview+q"}, order=["x"]),
             "never records input_type=ai_overview"),
            (_rule(match={"tld": "FR"}), "never records tld"),
            # a finder that takes a name and a domain cannot answer a LinkedIn-only call
            (_rule(match={"input_type": "linkedin_url"}, order=["hunter"]), "hunter cannot serve .* for linkedin_url"),
    ):
        with pytest.raises(ValueError, match=why):
            check(rule)


def test_segment_checks_are_what_the_event_can_record():
    contracts = catalog_store.load().contracts
    find = ev.segment_checks(contracts["people.email.find"])
    assert {"input_type", "tld", "domain_class"} <= set(find)
    assert find["input_type"]("domain+full_name") and not find["input_type"]("full_name+domain")
    assert find["tld"]("fr") and find["tld"]("中国") and not find["tld"]("FR") and not find["tld"](".fr")
    assert ev.segment(contracts["people.email.find"], {"full_name": "A B", "domain": "example.中国"})[1]["tld"] == "中国"
    # A phone identity records the number's country calling code, never the number.
    phone = ev.segment_checks(contracts["people.phone.verify"])
    assert set(phone) == {"input_type", "calling_code"}
    assert phone["calling_code"]("44") and not phone["calling_code"]("+44") and not phone["calling_code"]("4412")


def test_the_most_specific_rule_wins_then_the_first_listed():
    parsed = R.parse(envelope(rules=[
        _rule(id="fr", order=["hunter"]), _rule(id="fr-again", order=["tomba"]),
        _rule(id="fr-named", match={"tld": "fr", "input_type": "domain+full_name"}, order=["enrow"]),
    ]))
    find = "people.email.find"
    assert R.match(parsed, find, {"tld": "fr", "input_type": "domain+full_name"}).id == "fr-named"
    assert R.match(parsed, find, {"tld": "fr", "input_type": "linkedin_url"}).id == "fr"
    assert R.match(parsed, find, {"tld": "de"}) is None
    assert R.match(parsed, "people.phone.find", {"tld": "fr"}) is None
    assert R.match(R.parse(envelope(enabled=False)), find, {"tld": "fr"}) is None
    assert R.match(None, find, {"tld": "fr"}) is None


def test_a_variant_call_matches_only_its_variants_rules():
    parsed = R.parse(envelope(rules=[
        _rule(id="fr", order=["hunter"]),
        _rule(id="fr-pro", order=["tomba"], variant="pro"),
        _rule(id="any-pro", match={"input_type": "domain+full_name"}, order=["enrow"], variant="pro"),
    ]))
    find = "people.email.find"
    assert R.match(parsed, find, {"tld": "fr"}).id == "fr"
    assert R.match(parsed, find, {"tld": "fr"}, "pro").id == "fr-pro"
    assert R.match(parsed, find, {"tld": "de", "input_type": "domain+full_name"}, "pro").id == "any-pro"
    assert R.match(parsed, find, {"tld": "fr"}, "other") is None


# ---- the worker's snapshot ---------------------------------------------------------------------

@pytest.fixture
def snapshot_env(monkeypatch):
    clock = [100.0]
    store = SimpleNamespace(read_route_rules=AsyncMock(return_value=None))
    monkeypatch.setattr(reader_app, "_clock", lambda: clock[0])
    monkeypatch.setattr(reader_app, "_store", lambda: store)
    monkeypatch.setattr(reader_app, "_servers_of", lambda cap, variant: {"tomba", "hunter", "enrow"})
    return reader_app.Reader(), store, clock


async def _read(reader, refresh_s=30):
    """What a plan sees once the refresh it started has landed."""
    reader.current(refresh_s)
    if reader.task is not None:
        await reader.task
    return reader.current(refresh_s)[1]


async def test_one_read_per_refresh_interval_and_a_missing_key_means_no_rules(snapshot_env):
    reader, store, clock = snapshot_env
    assert reader.current(30) == (False, None), "a cold worker plans in the YAML order"
    await reader.task
    assert reader.current(30) == (True, None), "read: none published"
    store.read_route_rules.return_value = envelope()
    assert await _read(reader) is None, "the next read waits for the interval"
    clock[0] += 30
    assert (await _read(reader)).version == 1
    assert store.read_route_rules.await_count == 2
    store.read_route_rules.return_value = None
    clock[0] += 30
    assert await _read(reader) is None


async def test_a_plan_never_waits_for_a_slow_read(snapshot_env):
    reader, store, clock = snapshot_env
    store.read_route_rules.return_value = envelope()
    assert (await _read(reader)).version == 1
    gate = asyncio.Event()

    async def hangs():
        await gate.wait()
    store.read_route_rules.side_effect = hangs
    clock[0] += 30
    seen = [reader.current(30) for _ in range(8)]
    assert all(observed and snap.version == 1 for observed, snap in seen)
    await asyncio.sleep(0)
    assert store.read_route_rules.await_count == 2, "concurrent plans share one refresh"
    gate.set()
    await reader.task


async def test_an_unchanged_value_is_not_checked_again(snapshot_env, monkeypatch):
    reader, store, clock = snapshot_env
    store.read_route_rules.return_value = envelope()
    checks = []
    original = R.check_against
    monkeypatch.setattr(R, "check_against", lambda *a: checks.append(1) or original(*a))
    for _ in range(3):
        await _read(reader)
        clock[0] += 30
    assert len(checks) == 1


@pytest.mark.parametrize("bad", [
    kv.FlowControlReadFailure.UNAVAILABLE, kv.FlowControlReadFailure.INVALID, "{",
    envelope(version=2, rules=[_rule(order=["nobody"])]),       # names a provider that serves nothing
    envelope(version=1, rules=[_rule(order=["hunter"])]),       # different content, same version
    envelope(version=0),
])
async def test_every_failure_keeps_the_last_valid_rule_set(snapshot_env, bad):
    reader, store, clock = snapshot_env
    store.read_route_rules.return_value = envelope(version=1)
    assert (await _read(reader)).version == 1
    store.read_route_rules.return_value = bad
    clock[0] += 30
    kept = await _read(reader)
    assert kept.version == 1 and kept.rules[0].order == ("tomba",)


async def test_a_read_that_raises_keeps_the_rules_and_a_higher_version_replaces_them(snapshot_env):
    reader, store, clock = snapshot_env
    store.read_route_rules.return_value = envelope(version=1)
    await _read(reader)
    store.read_route_rules.side_effect = RuntimeError("boom")
    clock[0] += 30
    assert (await _read(reader)).version == 1
    store.read_route_rules.side_effect = None
    store.read_route_rules.return_value = envelope(version=2, rules=[_rule(order=["hunter"])])
    clock[0] += 30
    assert (await _read(reader)).rules[0].order == ("hunter",)


# ---- the routed plan and its event -------------------------------------------------------------

@pytest.fixture
async def published(monkeypatch):
    """Route rules on, with the published set served from a fake store and already read."""
    reader_app.reset()
    store = SimpleNamespace(read_route_rules=AsyncMock(return_value=envelope()))
    monkeypatch.setattr(reader_app, "_store", lambda: store)
    monkeypatch.setattr(reader_app, "get_settings", lambda: SimpleNamespace(
        route_rules_enabled=True, route_rules_refresh_s=30))

    async def publish(raw):
        store.read_route_rules.return_value = raw
        reader_app._reader.next_refresh = 0.0
        await _read(reader_app._reader)
    await publish(envelope())
    yield publish
    reader_app.reset()


async def test_a_published_rule_goes_ahead_of_the_yaml_order(clients, enrichment_on, monkeypatch, published):
    cat = catalog_store.load()
    monkeypatch.setitem(cat.contracts, "people.email.find", dataclasses.replace(
        cat.contracts["people.email.find"], prefer_by_domain_suffix={"fr": ("hunter",)}))
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    assert await _first_providers(ROUTED, {"full_name": "Jean Dupont", "domain": "acme.fr"}) == ["leadmagic", "hunter"]
    assert await _first_providers(ROUTED, {"full_name": "Jean Dupont", "domain": "acme.de"}, n=1) != ["leadmagic"]
    header = await _first_providers(ROUTED, {"full_name": "Jean Dupont", "domain": "acme.fr"}, header="hunter", n=1)
    assert header == ["hunter"], "the caller's prefer header replaces published rules"


@pytest.mark.parametrize("contents, first", [(True, "exa"), (None, "crawl4ai")])
async def test_a_web_search_rule_on_contents_puts_exa_first_only_when_passages_are_asked(
        clients, platform_on, monkeypatch, published, contents, first):
    """What `prefer_when: {sent: [contents]}` did, as a published rule: `contents: true` goes to the
    provider that returns passages; `false` or no flag keeps the snippet-only default."""
    from treg.config import get_settings
    for p in ("CRAWL4AI", "EXA"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "crawl4ai,exa")
    get_settings.cache_clear()
    await published(envelope(version=2, rules=[
        {"id": "web-search-contents", "capability": "web.search", "match": {"contents": "true"}, "order": ["exa"]}]))
    body = {"q": "top B2B sales influencers on Instagram", **({} if contents is None else {"contents": contents})}
    got = await _first_providers("treg.web.search", body, n=1)
    get_settings.cache_clear()
    assert got == [first]


PEOPLE_SEARCH_RULES = [
    # What people.search's prefer_when did, as published rules (treg-internal route rule set).
    {"id": "q", "capability": "people.search", "match": {"input_type": "q", "title_class": "none"},
     "order": ["exa", "parallel"]},
    {"id": "q-open", "capability": "people.search",
     "match": {"input_type": "q", "company_given": "false", "name_given": "false"}, "order": ["exa", "parallel"]},
    {"id": "title", "capability": "people.search", "match": {"input_type": "title", "name_given": "false"},
     "order": ["exa"]},
]


@pytest.mark.parametrize("identity, first, rule", [
    ({"q": "head of tax in phoenix"}, ["exa", "parallel"], "q-open"),
    ({"q": "executives", "company_domain": "openai.com"}, ["exa", "parallel"], "q"),
    ({"title": "Head of Tax", "location": "Phoenix"}, ["exa"], "title"),
    ({"title": ["Head of Tax"], "location": "Phoenix"}, ["exa"], "title"),
    ({"title": ["Head of Tax", "Tax Director"]}, ["exa"], "title"),
    # company scoped: prefer_when named no provider, so cost order, and no rule matches
    ({"q": "in phoenix", "title": "Head of Tax", "company_domain": "openai.com"}, None, None),
])
async def test_people_search_rules_route_what_prefer_when_did(
        clients, people_search_on, published, identity, first, rule):
    """The routed plan under the published replacement for people.search's prefer_when, shape by
    shape: the rule each request matches, and the order build_plan() gives it."""
    contract = catalog_store.load().contracts["people.search"]
    parsed = R.parse(envelope(version=2, rules=PEOPLE_SEARCH_RULES))
    R.check_against(parsed, catalog_store.load().contracts, reader_app._servers_of, ev.segment_checks)
    input_type, meta, _ = ev.segment(contract, identity)
    found = R.match(parsed, "people.search", {**meta, "input_type": input_type})
    assert (found.id if found else None) == rule
    without = await _first_providers("treg.people.search", identity, n=99)
    await published(envelope(version=2, rules=PEOPLE_SEARCH_RULES))
    got = await _first_providers("treg.people.search", identity, n=99)
    # A rule only reorders: its providers that scoping lets answer go first, the rest keep their order.
    lead = [p for p in first or () if p in without]
    assert got == lead + [p for p in without if p not in lead]
    assert sorted(got) == sorted(without)


async def test_leading_filter_applies_to_both_recorded_orders(clients, people_search_on, published):
    from treg.application.call import route

    await published(envelope(version=2, rules=[
        {"id": "title", "capability": "people.search", "match": {"input_type": "title"}, "order": ["icypeas"]}]))
    body = {"title": "Fitness Coach", "platform": "instagram"}
    caller = SimpleNamespace(org_id=1, org=SimpleNamespace(id=1, platform_overflow_disabled=False))
    plan = await route.build_plan(catalog_store.load().by_id["treg.people.search"], body, caller,
                                  route.RouteOptions.from_headers(lambda key: None))
    actual = [c.endpoint["id"] for c in plan.candidates]
    assert actual[0] == "exa.people.search" and "icypeas.people.search" in actual
    assert plan.orders["default"][0] == actual[0]
    assert plan.orders["rule"] == actual
    assert await _first_providers("treg.people.search", body, header="icypeas", n=1) == ["icypeas"]


async def test_a_domain_written_with_the_dns_root_matches_its_tld(clients, enrichment_on, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    contract = catalog_store.load().contracts["people.email.find"]
    assert ev.segment(contract, {"full_name": "Jean Dupont", "domain": "acme.fr."})[1]["tld"] == "fr"
    assert await _first_providers(ROUTED, {"full_name": "Jean Dupont", "domain": "acme.fr."}, n=1) == ["leadmagic"]


async def test_a_warmed_worker_plans_its_first_call_with_the_published_set(clients, enrichment_on, monkeypatch):
    reader_app.reset()
    store = SimpleNamespace(read_route_rules=AsyncMock(return_value=envelope(rules=[_rule(order=["leadmagic"])])))
    monkeypatch.setattr(reader_app, "_store", lambda: store)
    monkeypatch.setattr(reader_app, "get_settings", lambda: SimpleNamespace(
        route_rules_enabled=True, route_rules_refresh_s=30))
    await reader_app.warm()
    assert reader_app.decide("people.email.find", {"tld": "fr", "input_type": "domain+full_name"}).rule.order == ("leadmagic",)
    assert reader_app._reader.task is None, "the first call does not start a second read"
    reader_app.reset()


async def test_off_by_default_the_published_set_is_never_read(clients, enrichment_on, monkeypatch):
    from treg.application.call import route as call_route
    reader_app.reset()
    store = SimpleNamespace(read_route_rules=AsyncMock(return_value=envelope()))
    monkeypatch.setattr(reader_app, "_store", lambda: store)
    monkeypatch.setattr(call_route.call_events, "segment", lambda *a: pytest.fail("segmented while off"))
    await _first_providers(ROUTED, {"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert store.read_route_rules.await_count == 0 and reader_app._reader.task is None


async def _parent_meta(clients, events_on, body, headers=None):
    routed = await clients.post(f"/call/{ROUTED}", json=body, headers=headers or {})
    assert routed.status_code == 200, routed.text
    events = await _flushed(events_on)
    ref = routed.headers["x-treg-call-id"]
    children = [e for e in events if e.get("parent_ref") == ref]
    assert children and not any("route_order" in (c.get("input_meta") or {}) for c in children), \
        "children join by parent_ref"
    return next(e for e in events if e["call_ref"] == ref)["input_meta"]


TOMBA_HIT = {"tomba": [(200, {"data": {"email": "j.dupont@acme.fr", "score": 96,
                                       "verification": {"status": "valid"}}})]}


async def test_the_routed_event_records_the_version_the_rule_and_what_ordered_it(
        clients, enrichment_on, events_on, monkeypatch, published):
    from test_routing import _example
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"leadmagic": [(200, _example("leadmagic.people.email.find"))], "*": [(200, {})] * 5}, seen))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert seen[0][0] == "leadmagic"
    assert meta == {"domain_class": "company", "tld": "fr", "route_order": "rule",
                    "route_rules_version": "2", "route_rule": "r", "route_variant": "pro",
                    "route_variant_default": "true", "route_variant_fallback": "default"}


async def test_a_rule_that_names_the_default_first_did_not_order_the_call(
        clients, enrichment_on, events_on, monkeypatch, published):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), []))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert meta["route_order"] == "default" and meta["route_rule"] == "find-fr"


async def test_a_segment_no_rule_matches_still_records_the_version(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=8, enabled=False))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), []))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert meta["route_order"] == "default" and meta["route_rules_version"] == "8"
    assert "route_rule" not in meta


async def test_a_rule_whose_provider_the_caller_excluded_did_not_order_the_call(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), []))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"},
                              {"X-Treg-Route-Exclude": "leadmagic"})
    assert meta["route_order"] == "default" and meta["route_rule"] == "r"


async def test_a_rule_pick_skipped_by_the_cost_ceiling_did_not_order_the_call(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), seen))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"},
                              {"X-Treg-Route-Max-Cost": "0.019"})
    assert [p for p, *_ in seen] == ["tomba"], "leadmagic is over the ceiling and never called"
    assert meta["route_order"] == "default" and meta["route_rule"] == "r"


def _attributed(orders, calls):
    """Run the calls ((endpoint, called?) in attempt order) through the attribution."""
    from treg.application.call import route as call_route
    parent = SimpleNamespace(route_summary={"route_rule": {"route_rule": "r"}})
    plan = SimpleNamespace(orders=orders)
    tried = []
    for endpoint, called in calls:
        call_route._note_call(parent, plan, SimpleNamespace(endpoint={"id": endpoint}),
                              SimpleNamespace(reached_provider=called), tried)
        tried.append(call_route.Attempt(endpoint, endpoint, "miss" if called else "skipped", None, 0))
    return parent.route_summary["route_rule"]


DEFAULT = ["tomba", "findymail", "hunter"]


@pytest.mark.parametrize("orders, calls, want", [
    # the rule's pick refused locally (policy, allowance, ceiling): the default first was called
    ({"default": DEFAULT, "rule": ["leadmagic", *DEFAULT]},
     [("leadmagic", False), ("tomba", True), ("findymail", True)], {"route_order": "default"}),
    # the same retries with the rule on as off: nothing to attribute to it
    ({"default": DEFAULT, "rule": ["tomba", "hunter", "findymail"]},
     [("tomba", True), ("findymail", True)], {"route_order": "default"}),
    ({"default": DEFAULT}, [("tomba", True), ("findymail", True)], {"route_order": "default"}),
    # the rule moved the first call, then a retry
    ({"default": DEFAULT, "rule": ["leadmagic", "hunter", "tomba", "findymail"]},
     [("leadmagic", True), ("hunter", True)], {"route_order": "rule", "route_retry_order": "rule"}),
    # neither order would have made this retry next: quality reordered it
    ({"default": DEFAULT}, [("tomba", True), ("hunter", True)],
     {"route_order": "default", "route_retry_order": "quality"}),
    ({"default": DEFAULT}, [], {}),
    ({"default": DEFAULT}, [("tomba", False), ("findymail", False)], {}),   # nothing reached
    ({}, [("hunter", False), ("tomba", True)], {"route_order": "header"}),
    ({}, [("hunter", False)], {}),                                          # header, nothing reached
])
def test_attribution_follows_the_providers_actually_called(orders, calls, want):
    assert _attributed(orders, calls) == {"route_rule": "r", **want}


async def test_a_rule_pick_refused_by_the_teams_policy_did_not_order_the_call(
        clients, enrichment_on, events_on, monkeypatch, published):
    from treg.application.call import authorize
    from treg.domain.governance import access

    real = access.check_deny

    def deny_leadmagic(rules, url, *args, **kwargs):
        if "leadmagic" in url:
            raise access.AccessPolicyError("blocked by this team's policy")
        return real(rules, url, *args, **kwargs)
    monkeypatch.setattr(authorize.access_policy, "check_deny", deny_leadmagic)
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), seen))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert [p for p, *_ in seen] == ["tomba"], "leadmagic is refused here and never called"
    assert meta["route_order"] == "default" and "route_retry_order" not in meta


@pytest.fixture
def busy_reserve(monkeypatch):
    """Money admission times out for the first `n[0]` reserves, before anything leaves."""
    from contextlib import asynccontextmanager

    from treg.infra import money_admission
    n, real = [0], money_admission.admit

    @asynccontextmanager
    async def admit(org_ids, *, operation, **kwargs):
        if operation == "reserve" and n[0] > 0:
            n[0] -= 1
            raise money_admission.ReserveAdmissionTimeout()
        async with real(org_ids, operation=operation, **kwargs):
            yield
    monkeypatch.setattr(money_admission, "admit", admit)
    return n


async def test_a_rule_pick_refused_by_money_admission_did_not_order_the_call(
        clients, enrichment_on, events_on, monkeypatch, published, busy_reserve):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    busy_reserve[0] = 1
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), seen))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert [p for p, *_ in seen] == ["tomba"]
    assert meta["route_order"] == "default"


async def test_no_provider_reached_records_no_order(clients, enrichment_on, events_on, monkeypatch,
                                                     published, busy_reserve):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    busy_reserve[0] = 99
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), seen))
    routed = await clients.post(f"/call/{ROUTED}", json={"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert seen == [] and routed.status_code >= 400
    over = await clients.post(f"/call/{ROUTED}", json={"full_name": "Jean Dupont", "domain": "acme.fr"},
                              headers={"X-Treg-Route-Prefer": "leadmagic", "X-Treg-Route-Max-Cost": "0.000001"})
    assert seen == [] and over.status_code >= 400
    events = await _flushed(events_on)
    for r in (routed, over):
        meta = next(e for e in events if e["call_ref"] == r.headers["x-treg-call-id"])["input_meta"]
        assert "route_order" not in meta and meta["route_rule"] == "r"


def _relay_blocking(blocked: set[str], answers: dict, seen: list):
    """The scripted relay, refusing `blocked` providers locally as the real relay's address check
    does: before the send, so the provider never sees the request."""
    from treg.application.call.types import GatewayFailed
    inner = _relay_by_provider(answers, seen)

    async def _relay(request, upstream_url, *args, **kwargs):
        if any(b in upstream_url for b in blocked):
            raise GatewayFailed("ssrf_refused", status_code=502, detail="non-public address")
        return await inner(request, upstream_url, *args, **kwargs)
    return _relay


@pytest.mark.parametrize("blocked, leadmagic, order", [
    ({"leadmagic"}, [], "default"),                                   # refused here: never reached
    (set(), [(503, {"error": "unavailable"})], "rule"),               # reached, failed upstream
])
async def test_a_provider_refused_before_the_send_is_not_reached(
        clients, enrichment_on, events_on, monkeypatch, published, blocked, leadmagic, order):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_blocking(
        blocked, {**copy.deepcopy(TOMBA_HIT), "leadmagic": leadmagic}, seen))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert [p for p, *_ in seen] == ([] if blocked else ["leadmagic"]) + ["tomba"]
    assert meta["route_order"] == order


async def test_every_provider_refused_before_the_send_records_no_order(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_blocking({"://"}, {}, seen))
    routed = await clients.post(f"/call/{ROUTED}", json={"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert seen == [] and routed.status_code >= 400
    events = await _flushed(events_on)
    meta = next(e for e in events if e["call_ref"] == routed.headers["x-treg-call-id"])["input_meta"]
    assert "route_order" not in meta and meta["route_rule"] == "r"


# ---- max_hops: the walk stops after the rule's number of providers asked ------------------------

async def _walk(clients, events_on, relay_answers, monkeypatch, headers=None, blocked=(), **extra):
    """The routed call, the providers whose request left (in order, once each) and the parent's
    `input_meta`. Every provider not scripted answers an empty miss."""
    hosts = []
    inner = _relay_blocking(set(blocked), relay_answers, [])

    async def _relay(request, upstream_url, *args, **kwargs):
        response = await inner(request, upstream_url, *args, **kwargs)
        hosts.append(upstream_url)
        return response
    monkeypatch.setattr(call_service, "relay", _relay)
    routed = await clients.post(f"/call/{ROUTED}", json={"full_name": "Jean Dupont", "domain": "acme.fr", **extra},
                                headers=headers or {})
    events = await _flushed(events_on)
    meta = next(e for e in events if e["call_ref"] == routed.headers["x-treg-call-id"])["input_meta"]
    tried = [t for t in routed.json()["_treg"]["tried"] if t["outcome"] != "skipped"]
    asked = [t["provider"] for t in tried if any(_host_of(t["provider"], h) for h in hosts)]
    return routed, list(dict.fromkeys(asked)), meta


def _host_of(provider: str, url: str) -> bool:
    return provider.replace("-", "") in url.replace("-", "")


MISSES = {"*": [(200, {})] * 30}


async def test_a_rules_max_hops_ends_the_walk_with_the_normal_miss(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"])]))
    _, uncapped, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch)
    assert len(uncapped) > 2 and "route_stop" not in meta and "route_max_hops" not in meta
    await published(envelope(version=3, rules=[_rule(order=["leadmagic"], max_hops=2)]))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch)
    assert asked == uncapped[:2]
    assert routed.status_code == 200 and routed.headers["x-treg-route-outcome"] == "miss"
    treg = routed.json()["_treg"]
    assert treg["outcome"] == "miss" and treg["stopped_at_max_hops"] == 2
    assert [t["provider"] for t in treg["tried"]] == asked, "providers past the cap are not attempts"
    assert meta["route_max_hops"] == "2" and meta["route_stop"] == "max_hops" and meta["route_rule"] == "r"



async def test_a_cap_reached_on_failures_says_so_in_route_failed(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"], max_hops=1)]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"leadmagic": [(503, {"error": "unavailable"})], "*": [(200, {})] * 30}, seen))
    routed = await clients.post(f"/call/{ROUTED}", json={"full_name": "Jean Dupont", "domain": "acme.fr"})
    assert [p for p, *_ in seen] == ["leadmagic"] and routed.status_code == 502, routed.text
    assert '"stopped_at_max_hops":1' in routed.text.replace(" ", "")

async def test_an_answer_within_the_cap_is_not_a_stop(clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["tomba"], max_hops=1)]))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(TOMBA_HIT), monkeypatch)
    assert asked == ["tomba"] and routed.json()["_treg"]["outcome"] == "hit"
    assert "stopped_at_max_hops" not in routed.json()["_treg"]
    assert meta["route_max_hops"] == "1" and "route_stop" not in meta


async def test_a_provider_refused_before_the_send_is_not_a_hop(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"], max_hops=1)]))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch, blocked={"leadmagic"})
    assert len(asked) == 1 and asked != ["leadmagic"], "the refused pick left no request: the next provider is the hop"
    tried = routed.json()["_treg"]["tried"]
    assert tried[0]["provider"] == "leadmagic" and tried[0]["outcome"] != "miss"
    assert meta["route_stop"] == "max_hops"


async def test_more_endpoints_of_a_provider_already_asked_are_not_a_new_hop(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["tomba"], max_hops=1)]))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch,
                                      linkedin_url="https://www.linkedin.com/in/jeandupont")
    tried = routed.json()["_treg"]["tried"]
    assert asked == ["tomba"] and {t["provider"] for t in tried} == {"tomba"}
    assert len(tried) == len([e for e in catalog_store.load().by_id[ROUTED]["routed_children"]
                              if e.startswith("tomba.")]) > 1, "every tomba endpoint the plan holds still runs"
    assert meta["route_stop"] == "max_hops"


async def test_a_caller_prefer_header_replaces_the_rule_and_its_cap(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"], max_hops=1)]))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch,
                                      headers={"X-Treg-Route-Prefer": "leadmagic"})
    assert asked[0] == "leadmagic" and len(asked) > 1
    assert "stopped_at_max_hops" not in routed.json()["_treg"]
    assert meta["route_rule"] == "r" and "route_max_hops" not in meta and "route_stop" not in meta


async def test_a_caller_header_is_recorded_as_what_ordered_the_call(
        clients, enrichment_on, events_on, monkeypatch, published):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(copy.deepcopy(TOMBA_HIT), []))
    meta = await _parent_meta(clients, events_on, {"full_name": "Jean Dupont", "domain": "acme.fr"},
                              {"X-Treg-Route-Prefer": "tomba"})
    assert meta["route_order"] == "header" and meta["route_rule"] == "find-fr"


@pytest.mark.parametrize("rated_on, first, provider, order", [
    ("linkedin_url", "blitzapi", "harvest", "quality"),   # quality moved the rule's pick down
    ("email", "harvestapi", "harvest", "rule"),           # no rating for this variant: the rule decided
])
async def test_what_ordered_the_first_attempt_is_what_changed_it(
        clients, platform_on, events_on, monkeypatch, published, rated_on, first, provider, order):
    from test_route_quality_upgrade import LINKEDIN, _Reader, _rated
    from test_routing import _example
    from treg.application.call import route as call_route
    from treg.config import get_settings

    for p in ("BLITZAPI", "HARVESTAPI"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "blitzapi,harvestapi")
    get_settings.cache_clear()
    await published(envelope(version=2, rules=[_rule(id="enrich-li", capability="people.enrich",
                                                     match={"input_type": "linkedin_url"}, order=[first])]))
    seen = []
    snapshot = _rated({"harvestapi.linkedin.user.profile": (0.78, 0.99),
                       "blitzapi.people.enrich": (0.8, 0.8)}, rated_on)
    monkeypatch.setattr(call_route, "_route_quality_reader", _Reader(snapshot))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"harvest": [(200, _example("harvestapi.linkedin.user.profile"))]}, seen))
    routed = await clients.post("/call/treg.people.enrich", json=LINKEDIN, headers={"X-Treg-Route-Quality": "1"})
    assert routed.status_code == 200, routed.text
    assert [s[0] for s in seen] == [provider]
    events = await _flushed(events_on)
    meta = next(e for e in events if e["call_ref"] == routed.headers["x-treg-call-id"])["input_meta"]
    assert meta["route_order"] == order and meta["route_rule"] == "enrich-li"
    get_settings.cache_clear()


async def test_a_decisive_reordering_of_the_providers_left_is_recorded(
        clients, platform_on, events_on, monkeypatch, published):
    from test_route_decisive import ADDRESS, ON, VERIFY, _Reader, _quality, _word
    from test_route_verify import _bb, _relay
    from treg.application.call import route as call_route
    from treg.config import get_settings

    for p in ("BOUNCEBAN", "TOMBA", "HUNTER"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA_SECRET", "PLATFORM-TOMBA-SECRET")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "bounceban,tomba,hunter")
    get_settings.cache_clear()
    await published(envelope(version=2, rules=[_rule(id="verify-co", capability="people.email.verify",
                                                     match={"domain_class": "company"}, order=["bounceban"])]))
    retry = []
    for best, other in (("hunter", "tomba"), ("tomba", "hunter")):
        seen = []
        monkeypatch.setattr(call_route, "_route_quality_reader", _Reader(_quality(
            {f"{best}.people.email.verify": (0.95, 0.99), f"{other}.people.email.verify": (0.6, 0.9)})))
        monkeypatch.setattr(call_service, "relay", _relay(
            {"bounceban": [_bb("unknown")], f"{best}-verify": [_word("invalid")],
             f"{other}-verify": [_word("valid")]}, seen))
        events_on.clear()
        r = await clients.post(f"/call/{VERIFY}", json=ADDRESS, headers=ON)
        assert r.status_code == 200, r.text
        assert seen == ["bounceban", f"{best}-verify"]
        meta = next(e for e in await _flushed(events_on)
                    if e["call_ref"] == r.headers["x-treg-call-id"])["input_meta"]
        assert meta["route_rule"] == "verify-co"
        retry.append(meta.get("route_retry_order"))
    # One of the two ratings matches the price order of the providers left, the other changes it.
    assert sorted(retry, key=str) == sorted(["quality", None], key=str)
    get_settings.cache_clear()


# ---- storage -----------------------------------------------------------------------------------

@pytest.fixture(params=["model", "migration"])
async def rule_table(request):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from treg.infra import db
    from treg.models import RouteRuleVersion

    table = RouteRuleVersion.__table__
    migration = import_module("treg.alembic.versions.0096_route_rule_version")
    await db.reset_db()
    async with db._engine.connect() as connection:
        transaction = await connection.begin()
        try:
            if request.param == "migration":
                await connection.run_sync(table.drop)

                def upgrade(sync):
                    with Operations.context(MigrationContext.configure(sync)):
                        migration.upgrade()
                await connection.run_sync(upgrade)
            yield connection, table
        finally:
            await transaction.rollback()


async def test_only_an_approved_version_can_be_published(rule_table):
    from datetime import datetime

    import sqlalchemy as sa

    connection, table = rule_table
    now = datetime(2026, 1, 1)
    row = {"version": 1, "config": json.loads(envelope())["config"], "reason": "synthetic",
           "created_by": "agent", "created_at": now}
    await connection.execute(table.insert().values(**row))
    for bad in ({"publish_status": "pending"},                          # not approved
                {"review_status": "approved"},                         # no reviewer
                {"review_status": "approved", "reviewed_by": "op", "reviewed_at": now,
                 "publish_status": "published"}):                      # no publisher
        with pytest.raises(sa.exc.IntegrityError):
            async with connection.begin_nested():
                await connection.execute(table.update().where(table.c.version == 1).values(**bad))
    await connection.execute(table.update().where(table.c.version == 1).values(
        review_status="approved", reviewed_by="op", reviewed_at=now,
        publish_status="published", published_by="agent", published_at=now))
    got = (await connection.execute(sa.select(table.c.config, table.c.publish_status))).one()
    assert got.publish_status == "published" and got.config["rules"][0]["id"] == "find-fr"


# ---- route variants: `<endpoint_id>:pro`, or `X-Treg-Route: pro` -------------------------

VARIANT_RULES = [_rule(order=["leadmagic"], max_hops=1),
                 _rule(id="q", order=["tomba"], max_hops=1, variant="pro", verify="strict")]


async def test_a_variant_call_is_ordered_by_its_variants_rule(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=VARIANT_RULES))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch,
                                      headers={"X-Treg-Route": "pro", "X-Treg-Route-Verify": "false"})
    assert asked == ["tomba"] and routed.headers["x-treg-route-variant"] == "pro"
    assert meta["route_rule"] == "q" and meta["route_variant"] == "pro"
    assert "route_variant_fallback" not in meta
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch,
                                      headers={"X-Treg-Route": "flash"})
    assert asked == ["leadmagic"] and routed.headers["x-treg-route-variant"] == "flash"
    assert meta["route_rule"] == "r" and meta["route_variant"] == "flash"
    assert "route_variant_default" not in meta


async def test_the_variant_suffix_orders_the_call_as_the_header_does(
        clients, enrichment_on, monkeypatch, published):
    await published(envelope(version=2, rules=VARIANT_RULES))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {})] * 30}, []))
    routed = await clients.post(f"/call/{ROUTED}:pro", json={"full_name": "Jean Dupont", "domain": "acme.fr"},
                                headers={"X-Treg-Route-Verify": "false"})
    assert routed.status_code == 200, routed.text
    assert [t["provider"] for t in routed.json()["_treg"]["tried"]] == ["tomba"]
    assert routed.headers["x-treg-route-variant"] == "pro"


# A pro rule for another segment: a `.fr` call asking for pro has none, so takes the default.
ELSEWHERE_RULES = [VARIANT_RULES[0], _rule(id="q-de", match={"tld": "de"}, order=["tomba"], max_hops=1,
                                           variant="pro", verify="strict")]


async def test_a_variant_with_no_rule_for_the_segment_takes_the_default_rule(
        clients, enrichment_on, events_on, monkeypatch, published):
    await published(envelope(version=2, rules=ELSEWHERE_RULES))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch,
                                      headers={"X-Treg-Route": "pro"})
    assert asked == ["leadmagic"] and routed.headers["x-treg-route-variant"] == "flash"
    assert meta["route_rule"] == "r" and meta["route_variant"] == "pro"
    assert meta["route_variant_fallback"] == "default"


async def test_an_unknown_route_variant_header_is_a_400(clients, enrichment_on, published):
    routed = await clients.post(f"/call/{ROUTED}", json={"full_name": "Jean Dupont", "domain": "acme.fr"},
                                headers={"X-Treg-Route": "fastest"})
    assert routed.status_code == 400 and "X-Treg-Route must be one of pro, flash, free" in routed.text


@pytest.mark.parametrize("gone", ["quality", "cheapest", "max"])
async def test_a_retired_variant_name_is_refused(clients, enrichment_on, published, gone):
    """`quality` became `max`, `max` became `pro`, and `cheapest` was taken down: none orders a call."""
    body = {"full_name": "Jean Dupont", "domain": "acme.fr"}
    suffix = await clients.post(f"/call/{ROUTED}:{gone}", json=body)
    assert suffix.status_code == 400 and suffix.json()["detail"]["error"] == "unknown_call_variant"
    header = await clients.post(f"/call/{ROUTED}", json=body, headers={"X-Treg-Route": gone})
    assert header.status_code == 400
    if gone != "max":
        with pytest.raises(ValueError, match="variant is one of pro, flash"):
            R.parse(envelope(rules=[_rule(variant=gone)]))


def test_a_published_max_rule_is_read_as_pro():
    """Rule sets published before the rename still write `max`; they keep ordering `:pro` calls."""
    parsed = R.parse(envelope(rules=[_rule(variant="max", verify="strict")]))
    assert (parsed.rules[0].variant, parsed.rules[0].verify) == ("pro", "strict")
    assert R.match(parsed, "people.email.find", {"tld": "fr"}, "pro").id == "r"


async def test_a_flash_call_runs_the_rules_without_a_variant(
        clients, enrichment_on, events_on, monkeypatch, published):
    """`flash` names the rules without a variant: with no flash rule it walks them."""
    await published(envelope(version=2, rules=VARIANT_RULES))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch,
                                      headers={"X-Treg-Route": "flash"})
    assert asked == ["leadmagic"] and meta["route_rule"] == "r"
    assert routed.headers["x-treg-route-variant"] == "flash" and meta["route_variant"] == "flash"


async def test_a_call_with_no_variant_runs_pro_and_says_so(
        clients, enrichment_on, events_on, monkeypatch, published):
    """Pro is the default: a call that names no variant is ordered by the Pro rule, runs its check,
    and its event says the default chose it."""
    await published(envelope(version=2, rules=VARIANT_RULES))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch)
    assert asked == ["tomba"] and meta["route_rule"] == "q"
    assert routed.headers["x-treg-route-variant"] == "pro"
    assert meta["route_variant"] == "pro" and meta["route_variant_default"] == "true"
    from treg.application.call import route as route_app
    options = route_app.RouteOptions.from_headers(lambda _: None)
    route_app._default_route(options, sponsored=False)
    contract = catalog_store.load().contracts["people.email.find"]
    route_app._variant_verify(route_app.resolve_rules(contract, {"full_name": "Jean Dupont", "domain": "acme.fr"},
                                                      options), options)
    assert (options.route, options.verify, options.verify_strict) == ("pro", True, True)


@pytest.mark.parametrize("headers, sponsored", [({"x-treg-route": "free"}, False), ({}, True)])
def test_a_free_call_keeps_the_rules_without_a_variant(headers, sponsored):
    """A free call (`X-Treg-Route: free`, or `:free` on the sponsored service) names no variant and
    does not get the default's: its check could not run there, and it runs on the base rules."""
    from treg.application.call import route as route_app
    options = route_app.RouteOptions.from_headers(headers.get)
    route_app._default_route(options, sponsored=sponsored)
    assert options.route is None and not options.route_default


def test_a_routed_calls_own_follow_up_keeps_the_rules_without_a_variant():
    """An upgrade, a check or a name lookup names no variant: the call it serves decides the checks."""
    from treg.application.call import route as route_app
    options = route_app.RouteOptions.from_headers(lambda _: None)
    route_app._default_route(options, sponsored=False, child=True)
    assert options.route is None and not options.route_default


def test_a_flash_default_sets_no_variant(monkeypatch):
    """Turning the default back to the base rules restores calls that name no variant as they were."""
    from treg.application.call import route as route_app
    monkeypatch.setattr(call_variant, "DEFAULT_ROUTE", "flash")
    options = route_app.RouteOptions.from_headers(lambda _: None)
    route_app._default_route(options, sponsored=False)
    assert options.route is None and not options.route_default


@pytest.mark.parametrize("named, checked", [({}, False), ({"x-treg-route": "pro"}, True)])
async def test_a_call_that_picks_its_providers_gets_no_default_check(published, named, checked):
    """`X-Treg-Route-Prefer` replaces the default's order, and with no variant named the Pro check
    goes with it: it would bill a check the caller never asked for. Naming pro keeps it."""
    from treg.application.call import route as route_app
    await published(envelope(version=2, rules=VARIANT_RULES))
    contract = catalog_store.load().contracts["people.email.find"]
    options = route_app.RouteOptions.from_headers({"x-treg-route-prefer": "leadmagic", **named}.get)
    route_app._default_route(options, sponsored=False)
    route_app._variant_verify(route_app.resolve_rules(contract, {"full_name": "Jean Dupont", "domain": "acme.fr"},
                                                      options), options)
    assert options.route == "pro" and options.verify is checked


async def test_a_personal_email_rule_can_ask_forager_first(clients, monkeypatch, published):
    """Forager serves an email through its by-email lookup, so a rule that names it for a personal
    email is not left with a provider no child of the call can be."""
    from treg.application.call import route as route_app
    from treg.config import get_settings
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER", "PLATFORM-FORAGER-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER_ACCOUNT", "1234")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "forager,quickenrich")
    monkeypatch.setenv("TREG_PLATFORM_KEY_QUICKENRICH", "PLATFORM-QUICKENRICH-KEY")
    get_settings.cache_clear()
    await published(envelope(version=2, rules=[
        {"id": "q", "capability": "people.enrich", "match": {"input_type": "email", "domain_class": "webmail"},
         "order": ["forager"], "variant": "pro"}]))
    cat = catalog_store.load()
    ask = {"email": "jane.doe@gmail.com"}
    options = route_app.RouteOptions.from_headers({"x-treg-route": "pro"}.get)
    caller = SimpleNamespace(org_id=1, org=SimpleNamespace(id=1, platform_overflow_disabled=False))
    plan = await route_app.build_plan(cat.by_id["treg.people.enrich"], ask, caller, options,
                                      rule_decision=route_app.resolve_rules(cat.contracts["people.enrich"], ask, options))
    assert plan.orders["default"][0] != plan.orders["rule"][0]
    assert plan.candidates[0].endpoint["provider"] == "forager"
    get_settings.cache_clear()


@pytest.mark.parametrize("suffix, ran", [("", "pro"), (":flash", "flash"), (":pro", "pro")])
@pytest.mark.parametrize("status, error", [(503, "route_failed"), (400, "route_caller_fault")])
async def test_a_routed_failure_names_the_order_that_ran(
        clients, enrichment_on, monkeypatch, published, suffix, ran, status, error):
    """A call that failed after its plan was made still says which order it ran, on HTTP and MCP;
    one refused before routing says nothing."""
    from test_sponsored_forward import _mcp_call
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"], max_hops=1),
                                                _rule(id="q", order=["tomba"], max_hops=1, variant="pro")]))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(status, {"error": "x"})] * 60}, []))
    body = {"full_name": "Jean Dupont", "domain": "acme.fr"}
    routed = await clients.post(f"/call/{ROUTED}{suffix}", json=body)
    assert routed.json()["detail"]["error"] == error, routed.text
    assert routed.headers["x-treg-route-variant"] == ran
    refused = await clients.post(f"/call/{ROUTED}", json=body, headers={"X-Treg-Route": "fastest"})
    assert refused.status_code == 400 and "x-treg-route-variant" not in refused.headers
    out = await _mcp_call(clients, {"endpoint_id": f"{ROUTED}{suffix}", "params": body})
    assert out["status"] == routed.status_code and out["route_variant"] == ran, out


async def test_a_variant_rule_sets_its_check_unless_the_caller_sent_one(published):
    from treg.application.call import route as route_app
    await published(envelope(version=2, rules=VARIANT_RULES))
    contract = catalog_store.load().contracts["people.email.find"]
    given = {"full_name": "Jean Dupont", "domain": "acme.fr"}
    options = route_app.RouteOptions.from_headers({"x-treg-route": "pro"}.get)
    route_app._variant_verify(route_app.resolve_rules(contract, given, options), options)
    assert (options.verify, options.verify_strict, options.verify_name) == (True, True, False)
    default = route_app.RouteOptions.from_headers({"x-treg-route": "pro"}.get)
    await published(envelope(version=3, rules=ELSEWHERE_RULES))
    route_app._variant_verify(route_app.resolve_rules(contract, given, default), default)
    assert not default.verify
    sent = route_app.RouteOptions.from_headers({"x-treg-route": "pro", "x-treg-route-verify": "false"}.get)
    assert sent.verify_sent and not sent.verify


@pytest.mark.parametrize(("rule", "sent", "flags"), [
    # flags: verify, verify_strict, verify_name, verify_accept
    ("strict", "true", (True, True, False, True)), ("strict", "strict", (True, True, False, False)),
    ("strict", "false", (False, False, False, False)), ("strict", "name", (True, True, True, False)),
    ("true", "strict", (True, True, False, False)), ("true", "false", (False, False, False, False)),
    ("name", "true", (True, False, False, False)), ("name", "strict", (True, True, False, False)),
])
async def test_a_callers_true_keeps_a_strict_rules_bar(published, rule, sent, flags):
    """`true` names no bar, so it keeps the bar of a rule that runs the same check. Any other value is the caller's."""
    from treg.application.call import route as route_app
    phone = rule == "name"
    capability, order = ("people.phone.find", ["leadmagic"]) if phone else ("people.email.find", ["tomba"])
    given = {"full_name": "Jean Dupont", "domain": "acme.fr"}
    await published(envelope(version=2, rules=[
        _rule(capability=capability, order=order, variant="pro", verify=rule,
              **({"match": {"input_type": "linkedin_url"}} if phone else {}))]))
    if phone:
        given = {"linkedin_url": "https://www.linkedin.com/in/jean-dupont"}
    options = route_app.RouteOptions.from_headers({"x-treg-route-verify": sent}.get)
    route_app._default_route(options, sponsored=False)
    decision = route_app.resolve_rules(catalog_store.load().contracts[capability], given, options)
    assert decision[0] and not decision[1], "the Pro rule orders this call"
    route_app._variant_verify(decision, options)
    assert (options.verify, options.verify_strict, options.verify_name, options.verify_accept) == flags


@pytest.mark.parametrize("before, after", [("pro", "none"), ("none", "pro")])
async def test_a_rule_set_swapped_mid_call_leaves_the_call_on_the_rule_it_resolved(
        clients, enrichment_on, events_on, monkeypatch, published, before, after):
    """The check, the order, the header and the event come from one decision, even when a refresh
    lands between resolving the rules and planning the call."""
    from treg.application.call import route as route_app
    sets = {"pro": envelope(version=2, rules=VARIANT_RULES),
            "none": envelope(version=3, rules=[VARIANT_RULES[0]])}
    await published(sets[before])
    swapped = R.parse(sets[after])
    real = route_app.resolve_rules

    def resolve_then_swap(*args):
        decision = real(*args)
        reader_app._reader.snapshot = swapped
        return decision
    monkeypatch.setattr(route_app, "resolve_rules", resolve_then_swap)
    verified = []
    monkeypatch.setattr(route_app, "_variant_verify",
                        lambda decision, options: verified.append(decision[0].rule.id if decision[0].rule else None))
    routed, asked, meta = await _walk(clients, events_on, copy.deepcopy(MISSES), monkeypatch,
                                      headers={"X-Treg-Route": "pro"})
    if before == "pro":
        assert asked == ["tomba"] and meta["route_rule"] == "q" and verified == ["q"]
        assert routed.headers["x-treg-route-variant"] == "pro"
    else:
        assert asked == ["leadmagic"] and meta["route_rule"] == "r" and verified == ["r"]
        assert routed.headers["x-treg-route-variant"] == "flash"


@pytest.mark.parametrize("rules, ran", [(VARIANT_RULES, "pro"), (ELSEWHERE_RULES, "flash")])
async def test_an_mcp_variant_call_names_the_order_that_ran_in_text_and_structured_results(
        clients, enrichment_on, monkeypatch, published, rules, ran):
    from test_sponsored_forward import _mcp_call
    await published(envelope(version=2, rules=rules))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {})] * 30}, []))
    # `_call_tool` reads the text block through `mcp_text_result`, which fails when
    # structuredContent drops a key the text carries.
    out = await _mcp_call(clients, {"endpoint_id": f"{ROUTED}:pro",
                                    "params": {"full_name": "Jean Dupont", "domain": "acme.fr"},
                                    "headers": {"X-Treg-Route-Verify": "false"}})
    assert out["status"] == 200, out
    assert out["route_variant"] == ran and out["endpoint_id"] == ROUTED


async def test_a_replay_restates_the_variant_that_ran_the_first_time(
        clients, enrichment_on, monkeypatch, published):
    await published(envelope(version=2, rules=VARIANT_RULES))
    asked: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {})] * 30}, asked))
    call = dict(json={"full_name": "Jean Dupont", "domain": "acme.fr"},
                headers={"X-Treg-Route-Verify": "false", "Idempotency-Key": "variant-replay-2"})
    first = await clients.post(f"/call/{ROUTED}:pro", **call)
    assert first.status_code == 200 and first.headers["x-treg-route-variant"] == "pro"
    # The pro rule is withdrawn: a fresh call would now fall back to the default order.
    await published(envelope(version=3, rules=[VARIANT_RULES[0]]))
    seen = len(asked)
    again = await clients.post(f"/call/{ROUTED}:pro", **call)
    assert again.status_code == 200 and again.headers["x-treg-idempotent-replay"] == "true"
    assert again.headers["x-treg-route-variant"] == "pro" and len(asked) == seen


# ---- the catalog says what the default call runs, and offers `:flash`, where Pro rules exist ---

@pytest.mark.parametrize("pro_rule", [True, False])
async def test_a_routed_entry_says_its_default_runs_pro_and_offers_flash(clients, enrichment_on, published, pro_rule):
    from test_mcp_directory import _call_tool, paired_mcp_session
    rules = [_rule(order=["leadmagic"])] + ([_rule(id="q", order=["tomba"], variant="pro")] if pro_rule else [])
    await published(envelope(version=2, rules=rules))
    entry = (await clients.get(f"/catalog/endpoints/{ROUTED}")).json()
    hints = [h for h in entry["hints"] if "Treg Router" in h]
    if pro_rule:
        assert entry["endpoint"]["route_default"] == {
            "variant": "pro", "note": reader_app.offer_text("people.email.find", "pro")[0]}
        assert entry["endpoint"]["route_variants"] == {"flash": {"call_template": catalog_store.call_template(
            catalog_store.load().by_id[ROUTED], "flash"), "note": reader_app.offer_text("people.email.find", "flash")[0]}}
        default, flash = hints
        assert default.startswith(f'"{ROUTED}" with no suffix runs Treg Router Pro, the default. '), default
        assert flash.startswith(f'"{ROUTED}:flash" runs Treg Router Flash: '), flash
        assert "Without :flash the call runs Treg Router Pro, the default." in flash, flash
    else:
        assert "route_default" not in entry["endpoint"] and "route_variants" not in entry["endpoint"]
        assert hints == []
    # The CLI's view: `call_note` says what `call` runs; `call_flash` is verbatim like `call`.
    text = (await clients.get(f"/catalog/endpoints/{ROUTED}", headers={"X-Treg-View": "1"})).json()["text"]
    lines = {line.split(":", 1)[0]: line for line in text.splitlines() if line.startswith("call")}
    if pro_rule:
        assert set(lines) == {"call", "call_note", "call_flash", "call_flash_note"}, text
        assert lines["call_note"].startswith('call_note: "Treg Router Pro: '), lines
        assert lines["call_flash"].startswith(f"call_flash: treg call {ROUTED}:flash ") and "\\" not in lines["call_flash"]
    else:
        assert set(lines) == {"call"} and "Treg Router" not in text, text
    # Both MCP paths; their hints name the receipt's route_variant, and call_template stays plain.
    async with paired_mcp_session() as client:
        for path in ("/mcp/", "/mcp/v2/"):
            out = await _call_tool(client, "catalog_get", {"endpoint_id": ROUTED},
                                   clients.headers["X-Treg-Token"], path=path)
            mcp_hints = [h for h in out.get("hints") or () if "Treg Router" in h]
            assert len(mcp_hints) == (2 if pro_rule else 0), (path, out)
            assert all("route_variant" in h and "X-Treg-Route-Variant" not in h for h in mcp_hints), mcp_hints
            assert json.loads(out["call_template"])["endpoint_id"] == ROUTED
            assert not {"call", "call_note", "call_flash", "call_flash_note"} & out["endpoint"].keys()
            if pro_rule:
                assert f"{ROUTED}:flash" in mcp_hints[1]


async def test_with_flash_the_default_the_catalog_offers_pro_instead(clients, enrichment_on, published, monkeypatch):
    """The offer follows `call_variant.DEFAULT_ROUTE`: the default is never offered, the other
    variant is; a default that is the base rules gets no note of its own."""
    from test_mcp_directory import _call_tool, paired_mcp_session

    monkeypatch.setattr(call_variant, "DEFAULT_ROUTE", "flash")
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"]), _rule(id="q", order=["tomba"], variant="pro")]))
    entry = (await clients.get(f"/catalog/endpoints/{ROUTED}")).json()
    assert list(entry["endpoint"]["route_variants"]) == ["pro"] and "route_default" not in entry["endpoint"]
    [hint] = [h for h in entry["hints"] if "Treg Router" in h]
    assert hint.startswith(f'"{ROUTED}:pro" runs Treg Router Pro: '), hint
    assert "Without :pro the call runs Treg Router Flash, the default, tuned for price." in hint, hint
    text = (await clients.get(f"/catalog/endpoints/{ROUTED}", headers={"X-Treg-View": "1"})).json()["text"]
    assert f"call_pro: treg call {ROUTED}:pro " in text and "call_pro_note:" in text
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": ROUTED},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert not {"call_pro", "call_pro_note"} & out["endpoint"].keys()
    assert json.loads(out["call_template"])["endpoint_id"] == ROUTED
    assert any(f"{ROUTED}:pro" in h and "route_variant" in h for h in out["hints"])


@pytest.mark.parametrize("rules, says, never", [
    # every pro rule checks strictly, each over a whole input type: verified, for those inputs
    ([{"verify": "strict", "match": {"input_type": "linkedin_url"}},
      {"id": "q2", "verify": "strict", "match": {"input_type": "domain+full_name"}},
      {"id": "q3", "verify": "strict", "match": {"input_type": "domain+full_name", "company_country": "AU"}}],
     ["Treg Router Pro: a verified work email (only addresses the check calls valid) for linkedin_url and "
      "domain + full_name inputs.",
      "only one the check calls valid is returned", "If the check cannot run, the email comes back",
      "Other inputs run Treg Router Flash, unchecked.",
      "verified or deliverable emails", "billed at their own price"], ["On some", "rules cover"]),
    # a rule narrower than its input type: no whole type is claimed
    ([{"verify": "strict", "match": {"input_type": "linkedin_url", "company_country": "AU"}}],
     ["a verified work email (only addresses the check calls valid) on the inputs its rules cover.",
      "Other inputs run Treg Router Flash, unchecked."],
     ["linkedin_url inputs"]),
    # only some check: nothing called verified
    ([{"verify": "strict"}, {"id": "q2", "match": {"tld": "de"}}],
     ["the work email most likely to be right", "On some of them the answer is checked"],
     ["verified", "only one the check calls valid"]),
    # every rule checks but keeps what the check rejects: checked, not verified
    ([{"verify": "true"}, {"id": "q2", "verify": "true", "match": {"tld": "de"}}],
     ["the work email most likely to be right", "an email the check calls invalid is still returned"],
     ["verified", "only one the check calls valid"]),
    # no check: not verified, the order is the reason
    ([{}], ["the work email most likely to be right", "answer best for this kind of input",
            "Other inputs run Treg Router Flash."], ["verified", "checked", "billed", "unchecked"]),
])
async def test_the_pro_note_says_what_its_rules_do(clients, enrichment_on, published, rules, says, never):
    """The default call's note is one line naming what the user asks for only as far as the pro rules
    deliver it: verified only when every one drops what the check rejects, for the inputs they cover.
    The hint adds the details: the check, that other inputs run Flash, billing."""
    pro = [_rule(id="q", order=["tomba"], variant="pro") | r for r in rules]
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"]), *pro]))
    entry = (await clients.get(f"/catalog/endpoints/{ROUTED}")).json()
    note = entry["endpoint"]["route_default"]["note"]
    assert note.startswith("Treg Router Pro: ") and " Use it when " in note, note
    for detail in ("Other inputs", "billed", "If the check", "Without :"):
        assert detail not in note, (detail, note)
    [hint] = [h for h in entry["hints"] if h.startswith(f'"{ROUTED}" with no suffix')]
    assert hint.startswith(f'"{ROUTED}" with no suffix runs Treg Router Pro, the default. {note} '), hint
    for text in says:
        assert text in hint, (text, hint)
    for text in never:
        assert text not in hint, (text, hint)


def test_the_pro_note_names_each_capability_s_ask():
    phone = dict(verifies=["name", "name"], hops=[8, 8], inputs=["linkedin_url", "domain+full_name"])
    assert call_variant.route_note("pro", "people.phone.find", **phone) == (
        "Treg Router Pro: the person's own number (only numbers that match the person's name) for linkedin_url "
        "and domain + full_name inputs. Use it when the user wants direct dials or mobile numbers they will "
        "actually call.")
    assert call_variant.route_details("pro", "people.phone.find", **phone).startswith(
        "Each number is checked against the person's name, and one that does not match is skipped; treg keeps "
        "asking, up to 8 providers, until one does.")
    search = dict(verifies=[None], hops=[5], inputs=["company_domain"])
    assert call_variant.route_note("pro", "people.search", **search) == (
        "Treg Router Pro: the right people first for company_domain inputs. Use it when the list goes to "
        "outreach and a wrong person costs more than the call.")
    assert call_variant.route_details("pro", "people.search", **search).startswith(
        "Providers that return the most matching people")
    company = call_variant.route_note("pro", "companies.enrich", verifies=[None], hops=[None], inputs=["domain"])
    assert company == ("Treg Router Pro: the most complete, correct company profile for domain inputs. Use it "
                       "when the profile feeds account research, scoring or a decision."), company
    jobs = call_variant.route_note("pro", "companies.jobs.search", verifies=[None], hops=[None], inputs=["title"])
    assert jobs == ("Treg Router Pro: better job matches for title inputs. Use it when you will act on the list "
                    "and a wrong job costs more than the call."), jobs
    assert call_variant.route_note("flash", "companies.jobs.search", verifies=[None], hops=[None], inputs=["title"]) == (
        "Treg Router Flash: the same lookup tuned for price, with cheaper providers asked first. Use it for bulk or "
        "exploratory lookups where price matters more than better job matches.")
    other = call_variant.route_note("pro", "jobs.search", verifies=[None], hops=[None], inputs=["query"])
    assert other.startswith("Treg Router Pro: the best answer for query inputs."), other
    # Flash, beside a Pro default, says what it leaves out, from what the Pro rules add.
    assert call_variant.route_note("flash", "people.phone.find", **phone) == (
        "Treg Router Flash: the same lookup tuned for price, with no number check. Use it for bulk or "
        "exploratory lookups where price matters more than the person's own number.")
    assert call_variant.route_note("flash", "people.search", **search) == (
        "Treg Router Flash: the same lookup tuned for price, with cheaper providers asked first. Use it for "
        "bulk or exploratory lookups where price matters more than the right people first.")
    assert call_variant.route_details("flash", "people.phone.find", **phone) == (
        "Without :flash the call runs Treg Router Pro, the default.")



async def test_a_flash_rule_without_a_pro_rule_offers_flash_and_no_default_note(clients, enrichment_on, published):
    """With no pro rule a call with no suffix runs the rules without a variant, so the catalog says
    nothing about it; a `flash` rule makes `:flash` differ, so `:flash` is offered."""
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"]), _rule(id="f", order=["tomba"], variant="flash")]))
    entry = (await clients.get(f"/catalog/endpoints/{ROUTED}")).json()
    assert list(entry["endpoint"]["route_variants"]) == ["flash"] and "route_default" not in entry["endpoint"]
    text = (await clients.get(f"/catalog/endpoints/{ROUTED}", headers={"X-Treg-View": "1"})).json()["text"]
    assert "call_note" not in text and "call_flash:" in text, text


async def test_a_flash_rule_with_a_check_is_not_offered_as_unchecked(published):
    await published(envelope(version=2, rules=[
        _rule(id="p", order=["tomba"], variant="pro", verify="strict"),
        _rule(id="f", order=["leadmagic"], variant="flash", verify="strict")]))
    note = reader_app.offer_text("people.email.find", "flash")[0]
    assert "no email check" not in note and "the email checked only on some inputs" in note, note


def test_the_default_s_note_is_not_said_of_a_free_call():
    from treg.routers.views import catalog as catalog_views
    entry = {"route_default": {"variant": "pro", "note": "Treg Router Pro: checked."}}
    assert catalog_views.route_calls_view(entry)["call_note"] == "Treg Router Pro: checked."
    assert catalog_views.route_calls_view(entry, sponsored=True)["call_note"] is None


async def test_a_rule_set_turned_off_offers_no_pro(clients, enrichment_on, published):
    await published(envelope(version=2, enabled=False, rules=[_rule(id="q", order=["tomba"], variant="pro")]))
    entry = (await clients.get(f"/catalog/endpoints/{ROUTED}")).json()
    assert "route_variants" not in entry["endpoint"] and "route_default" not in entry["endpoint"]


# ---- a search row says it in a short line per route ---------------------------------------------

def _search_routes(text: str) -> list[str]:
    return [line for line in text.splitlines() if ROUTED in line and "Treg Router" in line]


PRO_LINE = "Treg Router Pro (default): a verified work email on some inputs; before you send"
FLASH_LINE = "Treg Router Flash: the same lookup tuned for price, no email check; for bulk or exploring"


@pytest.mark.parametrize("pro_rule", [True, False])
async def test_a_routed_search_row_says_what_its_routes_run_in_a_short_line(
        clients, enrichment_on, published, pro_rule):
    from test_mcp_directory import _call_tool, paired_mcp_session
    rules = [_rule(order=["leadmagic"])] + (
        [_rule(id="q", order=["tomba"], variant="pro", verify="strict")] if pro_rule else [])
    await published(envelope(version=2, rules=rules))
    [row] = [r for r in (await clients.get("/catalog/search", params={"q": "find work email"})).json()["results"]
             if r["id"] == ROUTED]
    text = (await clients.get("/catalog/search", params={"q": "find work email"},
                              headers={"X-Treg-View": "1"})).json()["text"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_search", {"query": "find work email", "limit": 25},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    [mcp_row] = [r for r in out["results"] if r["endpoint_id"] == ROUTED]
    if pro_rule:
        assert row["route_default"] == {"variant": "pro", "note": PRO_LINE}
        assert row["route_variants"] == {"flash": {"note": FLASH_LINE}}
        assert "routes_note:" in text and _search_routes(text) == [
            f'  {ROUTED},"{PRO_LINE}"', f'  "{ROUTED}:flash","{FLASH_LINE}"'], text
        assert mcp_row["routes"] == {ROUTED: PRO_LINE, f"{ROUTED}:flash": FLASH_LINE} and out["routes_note"], out
    else:
        assert "route_default" not in row and "route_variants" not in row
        assert "routes_note" not in text and _search_routes(text) == [], text
        assert not mcp_row.get("routes") and not out.get("routes_note"), out


def test_a_free_page_says_nothing_of_routes():
    """A `:free` call runs the rules without a variant, so a free page names no route."""
    from treg.routers.views import catalog as catalog_views
    row = {"id": ROUTED, "kind": "routed", "provider": "treg", "capability": "people.email.find",
           "route_default": {"variant": "pro", "note": "Treg Router Pro: checked."},
           "route_variants": {"flash": {"note": "Treg Router Flash: cheaper."}}}
    page = {"results": [row], "total": 1}
    view, _ = catalog_views.search(page, query="", days=None, sort="best", connected=set)
    assert [r["id"] for r in view["routes"]] == [ROUTED, f"{ROUTED}:flash"] and view["routes_note"]
    view, _ = catalog_views.search(page | {"daily_free_only": True}, query="", days=None, sort="best", connected=set)
    assert "routes" not in view and "routes_note" not in view


@pytest.mark.parametrize(("capability", "facts", "pro", "flash"), [
    ("companies.enrich", {"verifies": [None], "inputs": ["domain"]},
     "the most complete, correct company profile for domain inputs; accounts you will score or act on",
     "cheaper providers first"),
    ("companies.jobs.search", {"verifies": [None], "inputs": ["title"]},
     "better job matches for title inputs; lists you will act on",
     "cheaper providers first"),
    ("jobs.search", {"verifies": [None], "inputs": [None]}, "the best answer on some inputs; when it must be right",
     "cheaper providers first"),
    # "verified" holds only on the input types the pro rules cover whole
    ("people.email.find", {"verifies": ["strict", "strict"], "inputs": ["domain+full_name", "linkedin_url"]},
     "a verified work email for domain + full_name and linkedin_url inputs; before you send", "no email check"),
    ("people.email.find", {"verifies": ["strict", "strict"], "inputs": ["linkedin_url", None]},
     "a verified work email on some inputs; before you send", "no email check"),
    # `verify: true` checks and still returns an invalid answer: not "verified"
    ("people.email.find", {"verifies": [True], "inputs": ["linkedin_url"]},
     "the work email most likely to be right for linkedin_url inputs; before you send", "no email check"),
    ("people.email.find", {"verifies": ["strict"], "inputs": ["linkedin_url"], "flash_checks": True},
     "a verified work email for linkedin_url inputs; before you send", "the email checked only on some inputs"),
])
def test_a_search_line_says_only_what_the_rules_do(capability, facts, pro, flash):
    assert call_variant.search_line("pro", capability, **facts) == f"Treg Router Pro (default): {pro}"
    assert call_variant.search_line("flash", capability, **facts) == (
        f"Treg Router Flash: the same lookup tuned for price, {flash}; for bulk or exploring")


async def test_a_search_row_with_only_flash_rules_does_not_say_the_bare_id_runs_pro(clients, enrichment_on, published):
    from treg.routers.views import catalog as catalog_views
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"]), _rule(id="f", order=["tomba"], variant="flash")]))
    [row] = [r for r in (await clients.get("/catalog/search", params={"q": "find work email"})).json()["results"]
             if r["id"] == ROUTED]
    assert "route_default" not in row and set(row["route_variants"]) == {"flash"}
    text = (await clients.get("/catalog/search", params={"q": "find work email"},
                              headers={"X-Treg-View": "1"})).json()["text"]
    assert f'routes_note: "{catalog_views.ROUTES_FLASH_NOTE}"' in text and "runs Pro" not in text, text
