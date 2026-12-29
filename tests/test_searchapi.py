import pytest

from treg import oauth_providers
from treg.application.call.resolve import QueryValues, ResolutionFailed, _enforce_catalog_query
from treg.domain.catalog import params, store


def test_every_searchapi_tool_can_run_on_treg_key():
    cat = store.load()
    rows = [e for e in cat.endpoints if e.get("provider") == "searchapi"]
    assert rows
    assert [e["id"] for e in rows if not cat.platform_eligible(e)] == []


def test_treg_key_is_sent_as_a_bearer_header():
    bindings = oauth_providers.platform_bindings(oauth_providers.get("searchapi"))
    assert ("Authorization", "Bearer {secret}") in {(b["name"], b["format"]) for b in bindings}


def _own_request(row):
    """The row's test request, or for a generated row the examples on its parameters."""
    fields = row["input"]["queryParams"]
    query = (row.get("test_request") or {}).get("queryParams") or {
        name: field["example"] for name, field in fields.items() if "example" in field}
    return {k: params.wire(v) for k, v in query.items()}


def test_a_tool_refuses_every_engine_but_its_own():
    rows = [e for e in store.load().endpoints
            if e.get("provider") == "searchapi" and "engine" in e["input"]["queryParams"]]
    engines = [e["input"]["queryParams"]["engine"]["enum"][0] for e in rows]
    assert len(engines) == len(set(engines))
    for i, row in enumerate(rows):
        own = _own_request(row)
        assert own["engine"] == engines[i]
        _enforce_catalog_query(row, QueryValues(tuple(own.items())), False)
        # The core tools are where a caller would try another engine; the next row covers the rest.
        for engine in {*engines[:16], engines[i - 1]} - {engines[i]}:
            for query in ({**own, "engine": engine}.items(), [*own.items(), ("engine", engine)]):
                with pytest.raises(ResolutionFailed) as refused:
                    _enforce_catalog_query(row, QueryValues(tuple(query)), False)
                assert refused.value.status_code == 400
