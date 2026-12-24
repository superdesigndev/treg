import pytest

from treg import oauth_providers
from treg.application.call.resolve import QueryValues, ResolutionFailed, _enforce_catalog_query
from treg.domain.catalog import store


def test_every_searchapi_tool_can_run_on_treg_key():
    cat = store.load()
    rows = [e for e in cat.endpoints if e.get("provider") == "searchapi"]
    assert rows
    assert [e["id"] for e in rows if not cat.platform_eligible(e)] == []


def test_treg_key_is_sent_as_a_bearer_header():
    bindings = oauth_providers.platform_bindings(oauth_providers.get("searchapi"))
    assert ("Authorization", "Bearer {secret}") in {(b["name"], b["format"]) for b in bindings}


def test_a_tool_refuses_every_engine_but_its_own():
    rows = [e for e in store.load().endpoints if e.get("provider") == "searchapi"]
    engines = {e["id"]: e["input"]["queryParams"]["engine"]["enum"][0] for e in rows}
    for row in rows:
        own = {k: str(v) for k, v in row["test_request"]["queryParams"].items()}
        _enforce_catalog_query(row, QueryValues(tuple(own.items())), False)
        for engine in set(engines.values()) - {engines[row["id"]]}:
            for query in ({**own, "engine": engine}.items(), [*own.items(), ("engine", engine)]):
                with pytest.raises(ResolutionFailed) as refused:
                    _enforce_catalog_query(row, QueryValues(tuple(query)), False)
                assert refused.value.status_code == 400
