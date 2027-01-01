"""treg's public scope rule for sponsored calls, and the colon a call variant needs kept out of ids."""
from types import SimpleNamespace

import pytest
import yaml

from treg import policy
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


@pytest.mark.parametrize("cost", [FIXED, {**FIXED, "type": "per_result"}, {**FIXED, "type": "free", "value": 0}])
def test_a_synchronous_endpoint_is_in_scope_however_it_is_priced(cost):
    assert sponsored.in_scope(_ep(cost)) is True


@pytest.mark.parametrize("row", [{"async": {"poll": {}}}, {"kind": "routed"}])
def test_async_and_routed_rows_are_out_of_scope(row):
    assert sponsored.in_scope(_ep(**row)) is False


def _NOTHING_READ(ep):
    return None


def test_the_startup_check_names_every_listed_endpoint_that_cannot_be_opened():
    cat = catalog_store.Catalog(by_id={
        "p.search": _ep(),
        "p.job": _ep(id="p.job", **{"async": {"poll": {}}}),
        "p.zero": _ep({**FIXED, "type": "free", "value": 0}, id="p.zero"),
        "t.quote": _ep(id="t.quote", provider="t"),
    }, trial_pools={"t": 20})
    sponsored.check_sponsored_endpoints([], cat, _NOTHING_READ)
    sponsored.check_sponsored_endpoints(["p.search"], cat, _NOTHING_READ)
    with pytest.raises(RuntimeError) as refused:
        sponsored.check_sponsored_endpoints(["t.quote", "p.search", "p.job", "p.zero", "p.gone", "p.search:free"], cat,
                                            _NOTHING_READ)
    assert str(refused.value) == ("sponsored endpoints that cannot be opened: p.gone (unknown), "
                                  "p.job (out of scope), p.search:free (unknown), p.zero (priced at $0), t.quote (trial pool)")


def test_a_route_can_list_a_child_alias_only_alongside_its_current_id():
    aliases = {"old.search": "p.search", "old.other": "p.other"}
    rows = {"p.search": _ep(), "p.other": _ep(id="p.other"),
            "treg.search": _ep(id="treg.search", kind="routed", routed_children=["p.search"])}
    cat = catalog_store.Catalog(by_id=catalog_store.EndpointIndex(rows, aliases), id_aliases=aliases)
    sponsored.check_sponsored_endpoints([], cat, _NOTHING_READ, {"treg.search": ["old.search", "p.search"]})
    for children in (["old.search"], ["old.other", "p.search"]):
        with pytest.raises(RuntimeError, match="not routed by treg.search"):
            sponsored.check_sponsored_endpoints([], cat, _NOTHING_READ, {"treg.search": children})


def test_the_startup_check_names_the_call_path_s_reason():
    cat = catalog_store.Catalog(by_id={"p.search": _ep(), "p.gone": _ep(id="p.gone")})
    with pytest.raises(RuntimeError) as refused:
        sponsored.check_sponsored_endpoints(["p.search", "p.gone"], cat,
                                            lambda ep: "not served on treg's key" if ep["id"] == "p.gone" else None)
    assert str(refused.value) == "sponsored endpoints that cannot be opened: p.gone (not served on treg's key)"


def test_every_shipped_row_a_sponsored_call_can_reach_has_a_price_to_admit_it_at():
    cat = catalog_store.load()
    reachable = [ep for ep in cat.by_id.values()
                 if sponsored.in_scope(ep) and sponsored_call.unservable(ep) is None]
    assert {(ep["cost"] or {}).get("type") for ep in reachable} == {"per_call", "per_success", "per_result", "free"}
    assert [ep["id"] for ep in reachable if (catalog_store.cost_row(ep, cat) or {}).get("usd") is None] == []


def test_treg_starts_with_a_shipped_endpoint_the_provider_reports_its_charge_for(installs, platform_keys):
    listed = ["cloro.google.serp.organic", "crawl4ai.wikipedia.search.articles"]
    platform_keys("serpapi", "cloro", "crawl4ai")
    installs(_listing(["serpapi.google.serp.organic", *listed]))
    create_app("all")
    assert all(policy.registry.sponsor_pool_for(i, source="") is not None for i in listed)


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
    "x.delete-all-connections": "DELETE, which a sponsored call cannot send",
    "x.add-lists-member": "served on the caller's own account",
    "coingecko.coins.get": "not served on treg's key",
    "village.people.email.find": "not served on treg's key",
}
NO_KEY = "airscale.people.email.find"


@pytest.mark.parametrize("endpoint_id", sorted(_UNSERVABLE))
def test_a_shipped_row_no_sponsored_call_can_serve_is_named_with_why(endpoint_id, platform_keys):
    platform_keys("serpapi", "x", "coingecko", "village")
    cat = catalog_store.load()
    assert sponsored.in_scope(cat.by_id[endpoint_id])
    assert sponsored_call.unservable(cat.by_id[endpoint_id]) == _UNSERVABLE[endpoint_id]
    assert sponsored_call.unservable(cat.by_id["serpapi.google.serp.organic"]) is None


def test_a_missing_platform_key_is_not_a_catalog_reason(platform_keys):
    """A deployment fact, not the catalog's: it closes the endpoint at startup instead."""
    cat = catalog_store.load()
    platform_keys("serpapi")
    assert sponsored_call.unservable(cat.by_id[NO_KEY]) is None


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
    assert registry.sponsor_pool_for("a.x", source="").id == "house"
    assert registry.sponsor_pool_for("a.y", source="") is None and registry.sponsor_pool_for("b.z", source="") is None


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
    assert policy.registry.sponsor_pool_for("serpapi.google.serp.organic", source="") is not None
    assert policy.registry.sponsor_pool_for(NO_KEY, source="") is None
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
    closed_id = next(i for i, ep in sorted(cat.by_id.items()) if not sponsored.in_scope(ep))
    installs(_listing([open_id], [closed_id, "nobody.nothing"]))
    with pytest.raises(RuntimeError, match="sponsored endpoints that cannot be opened") as refused:
        create_app("all")
    assert f"{closed_id} (out of scope)" in str(refused.value)
    assert "nobody.nothing (unknown)" in str(refused.value)
    assert str(refused.value).count(" (") == 2, "the open endpoint is not named"
    installs(_listing([open_id], []))
    create_app("all")
    assert policy.registry.sponsor_pool_for(open_id, source="") is not None
    assert policy.registry.sponsor_pool_for(open_id, source="").id == "pool0"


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
    in_scope = [ep for ep in cat.by_id.values() if sponsored.in_scope(ep)]
    assert in_scope
    assert not [ep["id"] for ep in in_scope if ep["kind"] == "routed" or ep["async"]]


def test_the_catalog_refuses_an_endpoint_id_with_a_colon(tmp_path):
    (tmp_path / "test.yaml").write_text(yaml.safe_dump({"provider": "test", "endpoints": [{"id": "test.read:free"}]}))
    with pytest.raises(CatalogSchemaError, match="contains ':'"):
        catalog_store.load(directory=tmp_path)
