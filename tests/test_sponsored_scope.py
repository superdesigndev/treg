"""treg's public scope rule for sponsored calls, and the colon a call variant needs kept out of ids."""
import json
from types import SimpleNamespace

import pytest
import yaml

from treg import policy
from treg.application.call import resolve, settle
from treg.application.call import sponsored as sponsored_call
from treg.bootstrap import create_app
from treg.config import get_settings
from treg.domain.catalog import sponsored
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.schema import CatalogSchemaError

FIXED = {"type": "per_call", "value": 0.002, "currency": "USD", "per": 1, "unit": "call",
         "source": "docs", "source_url": "https://example.com", "checked": "2026-12-01", "confidence": "documented"}


def _ep(cost=FIXED, **row):
    return {"id": "p.search", "provider": "p", "kind": "action", "async": None, "cost": cost, **row}


@pytest.mark.parametrize("cost", [
    FIXED,
    {**FIXED, "type": "per_success", "currency": "credit", "value": 5},
    {k: v for k, v in FIXED.items() if k not in ("per", "unit")},
    {**FIXED, "display": {"unit": "success"}, "bills_miss": True},
    {**FIXED, "flat": True},
])
def test_a_synchronous_fixed_price_per_call_is_in_scope(cost):
    assert sponsored.fixed_price_per_call(_ep(cost)) is True


@pytest.mark.parametrize("cost", [
    {**FIXED, "type": "per_result"},
    {**FIXED, "type": "free", "value": 0},
    {**FIXED, "value": 0},
    {**FIXED, "value": None},
    {**FIXED, "unit": "page"},
    {**FIXED, "per": 1000},
    {**FIXED, "reported_charge": {"path": "cost", "unit": "usd"}},
    {**FIXED, "reserve": {"entities": {}}},
    {**FIXED, "table": [{"when": "x", "value": 1}]},
    {**FIXED, "varies": True},
    {**FIXED, "usage": {"unit": "token"}},
    {**FIXED, "settle": "usage"},
    {**FIXED, "modifiers": {"a": {"location": "query", "when": "x"}}},
    {**FIXED, "display": {"unit": "call", "variable": True}},
    None,
])
def test_a_price_that_depends_on_the_request_or_answer_is_out_of_scope(cost):
    assert sponsored.fixed_price_per_call(_ep(cost)) is False


@pytest.mark.parametrize("row", [{"async": {"poll": {}}}, {"kind": "routed"}])
def test_async_and_routed_rows_are_out_of_scope(row):
    assert sponsored.fixed_price_per_call(_ep(**row)) is False


def _NOTHING_READ(ep):
    return None


def test_the_startup_check_names_every_listed_endpoint_that_cannot_be_opened():
    cat = catalog_store.Catalog(by_id={
        "p.search": _ep(),
        "p.rows": _ep({**FIXED, "type": "per_result"}, id="p.rows"),
        "t.quote": _ep(id="t.quote", provider="t"),
    }, trial_pools={"t": 20})
    sponsored.check_sponsored_endpoints([], cat, _NOTHING_READ)
    sponsored.check_sponsored_endpoints(["p.search"], cat, _NOTHING_READ)
    with pytest.raises(RuntimeError) as refused:
        sponsored.check_sponsored_endpoints(["t.quote", "p.search", "p.rows", "p.gone", "p.search:free"], cat,
                                            _NOTHING_READ)
    assert str(refused.value) == ("sponsored endpoints that cannot be opened: p.gone (unknown), "
                                  "p.rows (out of scope), p.search:free (unknown), t.quote (trial pool)")


def test_the_startup_check_refuses_an_endpoint_the_settle_charges_from_the_answer():
    cat = catalog_store.Catalog(by_id={"p.search": _ep(), "p.billed": _ep(id="p.billed")})
    with pytest.raises(RuntimeError) as refused:
        sponsored.check_sponsored_endpoints(["p.search", "p.billed"], cat,
                                            lambda ep: "settled from the answer" if ep["id"] == "p.billed" else None)
    assert str(refused.value) == "sponsored endpoints that cannot be opened: p.billed (settled from the answer)"


@pytest.mark.parametrize("endpoint_id", [
    "akta.companies.news",
    "companyenrich.companies.workforce",
    "cloro.google.serp.organic",
    "exa.web.search",
    "leadmagic.people.email.find",
])
def test_a_row_the_settle_charges_from_the_answer_is_named_so(endpoint_id):
    cat = catalog_store.load()
    assert settle.settles_from_answer(cat.by_id[endpoint_id], cat) is True


@pytest.mark.parametrize("endpoint_id", ["serpapi.google.serp.organic", "fetchinio.linkedin.user.profile"])
def test_a_row_the_settle_charges_at_its_listed_price_is_not(endpoint_id):
    cat = catalog_store.load()
    assert settle.settles_from_answer(cat.by_id[endpoint_id], cat) is False


@pytest.mark.parametrize("row,reads", [
    ({"settle": None}, False),
    ({"settle": {"reported": {"header": "x-credit-cost", "unit": "credit"}}}, True),
    ({"settle": {"count": {"path": "response.rows"}}}, True),
    ({"settle": {"usage": {"path": "response.usage.total", "unit": "token"}}}, True),
    ({"settle": {"plugin": "pages"}}, True),
])
def test_every_v2_settle_form_reads_the_answer(row, reads):
    v2 = {**_ep(), "price": {"value": "1", "currency": "USD"}, "bill": {"miss": "free", "error": "free"}, **row}
    assert settle.settles_from_answer(v2, catalog_store.load()) is reads


@pytest.mark.parametrize("key", sorted({*settle._CREDIT_HEADERS, *settle._READ_FIRST, *settle._READ_LATER}))
def test_every_provider_rule_of_the_settle_names_the_rows_it_reads(key):
    provider, _, rest = key.partition(".")
    endpoint_id = key if rest else f"{provider}.anything"
    assert settle.reads_provider_answer(provider, endpoint_id) is True
    assert settle.settles_from_answer(_ep(id=endpoint_id, provider=provider), catalog_store.load()) is True


def test_a_flat_row_the_settle_charges_from_the_answer_can_be_opened():
    cat = catalog_store.load()
    assert sponsored_call.unservable(cat.by_id["crawl4ai.wikipedia.search.articles"], cat) is None
    assert sponsored_call.unservable(cat.by_id["crawl4ai.wikipedia.article.detail"], cat) == \
        "settled from the answer"


def test_every_flat_row_is_one_the_settle_charges_from_the_answer():
    cat = catalog_store.load()
    flat = [ep for ep in cat.by_id.values() if (ep.get("cost") or {}).get("flat")]
    assert flat
    assert [ep["id"] for ep in flat if not settle.settles_from_answer(ep, cat)] == []


def test_a_rule_for_one_endpoint_leaves_its_providers_other_rows_alone():
    assert settle.reads_provider_answer("tomba", "tomba.companies.emails.list") is True
    assert settle.reads_provider_answer("tomba", "tomba.people.email.find") is False


@pytest.mark.parametrize("cost", [
    {**FIXED, "reported_charge": {"path": "cost", "unit": "usd"}},
    {**FIXED, "settle": {"count": {"path": "rows"}}},
    {**FIXED, "settle": "usage"},
])
def test_a_row_whose_cost_names_a_settle_reading_reads_the_answer(cost):
    assert settle.settles_from_answer(_ep(cost), catalog_store.load()) is True


_LISTS = ("domains", "companyNames", "names", "lookups", "professional_network_profile_urls", "business_emails",
          "targets", "keywords", "urls", "emails", "ids", "queries")
_COUNTS = ("limit", "perPage", "per_page", "num", "count", "size", "page_size", "pageSize", "max_results", "results")


def test_every_shipped_row_in_scope_holds_its_listed_price_whatever_the_request():
    cat = catalog_store.load()
    large_body = json.dumps({**{key: [f"v{i}" for i in range(40)] for key in _LISTS},
                             **{key: 100 for key in _COUNTS}, "pagination": {"limit": 50}}).encode()
    large_query = resolve.QueryValues(tuple((key, "100") for key in _COUNTS) + (("title", "cto"),))
    in_scope = [ep for ep in cat.by_id.values() if sponsored.fixed_price_per_call(ep)
                and not settle.settles_from_answer(ep, cat)]
    assert len(in_scope) > 1000
    varies = []
    for ep in in_scope:
        cost = cat.cost_view(ep.get("cost"), ep["provider"])
        small = resolve._marketplace_pricing(ep["provider"], ep["id"], cost, resolve.QueryValues(()), b"")[0]
        large = resolve._marketplace_pricing(ep["provider"], ep["id"], cost, large_query, large_body)[0]
        if small != large:
            varies.append((ep["id"], small, large))
    assert varies == []


def test_treg_does_not_start_with_a_shipped_endpoint_the_settle_charges_from_the_answer(installs, platform_keys):
    listed = ["akta.companies.news", "companyenrich.companies.workforce", "cloro.google.serp.organic"]
    platform_keys("serpapi", "akta", "companyenrich", "cloro")
    installs(_listing(["serpapi.google.serp.organic", *listed]))
    with pytest.raises(RuntimeError) as refused:
        create_app("all")
    assert str(refused.value) == "sponsored endpoints that cannot be opened: " + ", ".join(
        f"{i} (settled from the answer)" for i in sorted(listed))


def _listing(*pools):
    """An extension whose pools list these endpoint ids, one pool per argument."""
    class Sponsoring:
        api_version = policy.POLICY_API_VERSION

        def install(self, app, registry):
            async def grant(ctx):
                return policy.SponsorGrant()

            async def done(ctx, grant, outcome):
                return None

            async def balance(ctx):
                return {}
            registry.on_sponsor(pools=[policy.SponsorPool(id=f"pool{i}", endpoints=ids) for i, ids in enumerate(pools)],
                                admission=grant, finish=done, balance=balance)
    return Sponsoring()


@pytest.fixture
def platform_keys(monkeypatch):
    """`platform_keys(*providers)` gives treg its own key for each, as a deploy sets it."""
    def on(*providers):
        monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", ",".join(providers))
        for provider in providers:
            monkeypatch.setenv(f"TREG_PLATFORM_KEY_{provider.upper().replace('-', '_')}", f"key-{provider}")
        get_settings.cache_clear()
    yield on
    get_settings.cache_clear()


_UNSERVABLE = {
    "x.x.delete-all-connections": "DELETE, which a sponsored call cannot send",
    "x.x.add-lists-member": "served on the caller's own account",
    "coingecko.coins.get": "not served on treg's key",
    "village.people.email.find": "not served on treg's key",
}
NO_KEY = "airscale.people.email.find"


@pytest.mark.parametrize("endpoint_id", sorted(_UNSERVABLE))
def test_a_shipped_row_no_sponsored_call_can_serve_is_named_with_why(endpoint_id, platform_keys):
    platform_keys("serpapi", "x", "coingecko", "village")
    cat = catalog_store.load()
    assert sponsored.fixed_price_per_call(cat.by_id[endpoint_id])
    assert sponsored_call.unservable(cat.by_id[endpoint_id], cat) == _UNSERVABLE[endpoint_id]
    assert sponsored_call.unservable(cat.by_id["serpapi.google.serp.organic"], cat) is None


def test_a_missing_platform_key_is_not_a_catalog_reason(platform_keys):
    """A deployment fact, not the catalog's: it closes the endpoint at startup instead."""
    cat = catalog_store.load()
    platform_keys("serpapi")
    assert sponsored_call.unservable(cat.by_id[NO_KEY], cat) is None


def test_closing_endpoints_takes_them_out_of_their_pools_and_keeps_the_rest():
    registry = policy.PolicyRegistry()

    async def handler(*args):
        return None
    registry.on_sponsor(pools=[policy.SponsorPool(id="house", endpoints=["a.x", "a.y"]),
                               policy.SponsorPool(id="acme", label="Acme", endpoints=["b.z"])],
                        admission=handler, finish=handler, balance=handler)
    registry.close_sponsored_endpoints(["a.y", "b.z"])
    assert [(p.id, p.label, p.endpoints) for p in registry.sponsor_pools] == [
        ("house", None, frozenset({"a.x"})), ("acme", "Acme", frozenset())]
    assert registry.is_sponsored_endpoint("a.x") and registry.sponsor_pool("a.x").id == "house"
    assert not registry.is_sponsored_endpoint("a.y") and not registry.is_sponsored_endpoint("b.z")


def test_the_sponsored_service_routes_exactly_the_methods_the_check_allows(forwarding_secret):
    from treg.bootstrap_sponsored import create_sponsored_app
    app = create_sponsored_app()
    [route] = [r for r in app.routes if getattr(r, "path", "") == "/call/{rest:path}"]
    assert route.methods == set(sponsored_call.METHODS)


@pytest.fixture
def forwarding_secret(monkeypatch):
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_TOKEN", "forward-secret")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_treg_does_not_start_with_a_listed_endpoint_no_sponsored_call_can_serve(installs, platform_keys):
    platform_keys("serpapi", "x", "coingecko", "village")
    installs(_listing(["serpapi.google.serp.organic", NO_KEY, *_UNSERVABLE]))
    with pytest.raises(RuntimeError) as refused:
        create_app("all")
    assert str(refused.value) == "sponsored endpoints that cannot be opened: " + ", ".join(
        f"{i} ({why})" for i, why in sorted(_UNSERVABLE.items()))


@pytest.mark.parametrize("factory", ["main", "sponsored"])
def test_a_listed_endpoint_without_a_platform_key_is_closed_with_one_error_and_treg_starts(
        installs, platform_keys, forwarding_secret, caplog, factory):
    platform_keys("serpapi")
    installs(_listing(["serpapi.google.serp.organic", NO_KEY]))
    _start(factory)
    assert policy.registry.is_sponsored_endpoint("serpapi.google.serp.organic") is True
    assert policy.registry.is_sponsored_endpoint(NO_KEY) is False
    [line] = [r for r in caplog.records if "sponsored_endpoints_closed" in r.getMessage()]
    assert line.levelname == "ERROR" and f"{NO_KEY} (airscale)" in line.getMessage()


@pytest.mark.parametrize("factory", ["main", "sponsored"])
def test_treg_starts_when_every_listed_endpoint_lacks_its_platform_key(
        installs, platform_keys, forwarding_secret, factory):
    platform_keys("fetchinio")
    installs(_listing(["serpapi.google.serp.organic", NO_KEY]))
    _start(factory)
    assert policy.registry.offers_sponsored_calls is True
    assert not any(pool.endpoints for pool in policy.registry.sponsor_pools)


def _start(factory: str):
    from treg.bootstrap_sponsored import create_sponsored_app
    return create_app("all") if factory == "main" else create_sponsored_app()


@pytest.fixture
def installs(monkeypatch):
    """Install one extension, as `create_app` finds it through its entry point."""
    monkeypatch.setattr(policy, "registry", policy.registry)

    def install(extension):
        point = SimpleNamespace(name="daily", load=lambda: extension)
        monkeypatch.setattr(policy, "entry_points", lambda group: [point] if group == policy.ENTRY_POINT_GROUP else [])
    return install


def test_treg_does_not_start_when_a_listed_endpoint_cannot_be_opened(installs, platform_keys):
    cat = catalog_store.load()
    open_id = "serpapi.google.serp.organic"
    platform_keys("serpapi")
    closed_id = next(i for i, ep in sorted(cat.by_id.items()) if not sponsored.fixed_price_per_call(ep))
    installs(_listing([open_id], [closed_id, "nobody.nothing"]))
    with pytest.raises(RuntimeError, match="sponsored endpoints that cannot be opened") as refused:
        create_app("all")
    assert f"{closed_id} (out of scope)" in str(refused.value)
    assert "nobody.nothing (unknown)" in str(refused.value)
    assert str(refused.value).count(" (") == 2, "the open endpoint is not named"
    installs(_listing([open_id], []))
    create_app("all")
    assert policy.registry.is_sponsored_endpoint(open_id) is True
    assert policy.registry.sponsor_pool(open_id).id == "pool0"


@pytest.mark.parametrize("pools", [(), ([],)])
def test_no_pools_or_empty_pools_start_and_open_nothing(installs, pools):
    installs(_listing(*pools))
    assert create_app("all").state.extensions == ["daily"]
    assert policy.registry.offers_sponsored_calls is True
    assert not any(pool.endpoints for pool in policy.registry.sponsor_pools)


def test_treg_does_not_start_when_pools_contradict_themselves(installs):
    installs(_listing(["a.b"], ["a.b"]))
    with pytest.raises(ValueError, match="a.b is in pools 'pool0' and 'pool1'"):
        create_app("all")


def test_the_shipped_catalog_has_endpoints_in_scope_and_none_routed_or_async():
    cat = catalog_store.load()
    in_scope = [ep for ep in cat.by_id.values() if sponsored.fixed_price_per_call(ep)]
    assert in_scope
    assert not [ep["id"] for ep in in_scope if ep["kind"] == "routed" or ep["async"]]


def test_the_catalog_refuses_an_endpoint_id_with_a_colon(tmp_path):
    (tmp_path / "test.yaml").write_text(yaml.safe_dump({"provider": "test", "endpoints": [{"id": "test.read:free"}]}))
    with pytest.raises(CatalogSchemaError, match="contains ':'"):
        catalog_store.load(directory=tmp_path)
