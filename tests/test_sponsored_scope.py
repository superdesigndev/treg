"""treg's public scope rule for sponsored calls, and the colon a call variant needs kept out of ids."""
from types import SimpleNamespace

import pytest
import yaml

from treg import policy
from treg.bootstrap import create_app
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


def test_the_startup_check_names_every_listed_endpoint_that_cannot_be_opened():
    cat = catalog_store.Catalog(by_id={
        "p.search": _ep(),
        "p.rows": _ep({**FIXED, "type": "per_result"}, id="p.rows"),
        "t.quote": _ep(id="t.quote", provider="t"),
    }, trial_pools={"t": 20})
    sponsored.check_sponsored_endpoints([], cat)
    sponsored.check_sponsored_endpoints(["p.search"], cat)
    with pytest.raises(RuntimeError) as refused:
        sponsored.check_sponsored_endpoints(["t.quote", "p.search", "p.rows", "p.gone", "p.search:free"], cat)
    assert str(refused.value) == ("sponsored endpoints that cannot be opened: p.gone (unknown), "
                                  "p.rows (out of scope), p.search:free (unknown), t.quote (trial pool)")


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
def installs(monkeypatch):
    """Install one extension, as `create_app` finds it through its entry point."""
    monkeypatch.setattr(policy, "registry", policy.registry)

    def install(extension):
        point = SimpleNamespace(name="daily", load=lambda: extension)
        monkeypatch.setattr(policy, "entry_points", lambda group: [point] if group == policy.ENTRY_POINT_GROUP else [])
    return install


def test_treg_does_not_start_when_a_listed_endpoint_cannot_be_opened(installs):
    cat = catalog_store.load()
    open_id = next(i for i, ep in sorted(cat.by_id.items())
                   if sponsored.fixed_price_per_call(ep) and ep["provider"] not in cat.trial_pools)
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
