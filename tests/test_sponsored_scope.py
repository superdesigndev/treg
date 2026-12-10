"""treg's public scope rule for sponsored calls, and the colon a call variant needs kept out of ids."""
import logging

import pytest
import yaml

from treg import policy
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


@pytest.fixture
def opened(monkeypatch):
    """A registry whose extension opens every endpoint it is asked about."""
    asked = []

    def opens(endpoint_id):
        asked.append(endpoint_id)
        return True

    async def grant(ctx):
        return policy.SponsorGrant()

    async def done(ctx, grant, outcome):
        return None
    registry = policy.PolicyRegistry()
    registry.on_sponsor(is_sponsored_endpoint=opens, admission=grant, finish=done)
    monkeypatch.setattr(policy, "registry", registry)
    monkeypatch.setattr(sponsored, "_warned", set())
    return asked


def test_sponsored_needs_both_the_extension_and_the_scope_rule(opened, monkeypatch, caplog):
    cat = catalog_store.Catalog()
    assert sponsored.is_sponsored(_ep(), cat) is True
    with caplog.at_level(logging.WARNING, logger="treg"):
        for _ in range(2):
            assert sponsored.is_sponsored(_ep({**FIXED, "type": "per_result"}, id="p.rows"), cat) is False
    assert caplog.text.count("event=sponsored_out_of_scope endpoint=p.rows") == 1
    monkeypatch.setattr(policy, "registry", policy.PolicyRegistry())
    assert sponsored.is_sponsored(_ep(), cat) is False


def test_a_trial_pool_provider_is_out_of_scope(opened):
    assert sponsored.is_sponsored(_ep(), catalog_store.Catalog(trial_pools={"p": 50})) is False


def test_the_shipped_catalog_has_endpoints_in_scope_and_none_routed_or_async():
    cat = catalog_store.load()
    in_scope = [ep for ep in cat.by_id.values() if sponsored.fixed_price_per_call(ep)]
    assert in_scope
    assert not [ep["id"] for ep in in_scope if ep["kind"] == "routed" or ep["async"]]


def test_the_catalog_refuses_an_endpoint_id_with_a_colon(tmp_path):
    (tmp_path / "test.yaml").write_text(yaml.safe_dump({"provider": "test", "endpoints": [{"id": "test.read:free"}]}))
    with pytest.raises(CatalogSchemaError, match="contains ':'"):
        catalog_store.load(directory=tmp_path)
