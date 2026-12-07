"""Sixtyfour's people search on treg's key: a bounded first page, or a cursor alone."""
import pytest

from treg.application.call import resolve
from treg.domain.catalog import store
from treg.domain.plugins import Request, sixtyfour

FIRST = {"query": "designers in Berlin", "mode": "people", "page_size": 10, "max_results": 10,
         "persist_history": False, "output_shape": "raw"}


@pytest.mark.parametrize(("body", "parameter"), [
    (FIRST, None),
    ({"cursor": "abc"}, None),
    ({"cursor": ""}, "body.cursor"),
    ({"cursor": "abc", "query": "designers"}, "body.query"),
    ({**FIRST, "cursor": "abc"}, "body.max_results"),
    ({}, "body.query"),
    ({**FIRST, "query": ""}, "body.query"),
    ({**FIRST, "persist_history": True}, "body.persist_history"),
    ({**FIRST, "persist_history": 0}, "body.persist_history"),
    ({**FIRST, "mode": "company"}, "body.mode"),
    *(({k: v for k, v in FIRST.items() if k != name}, f"body.{name}") for name in FIRST),
])
def test_people_search_page(body, parameter):
    reason = sixtyfour.people_search_page(Request(method="POST", query={}, body=body))
    assert (reason or {}).get("parameter") == parameter


@pytest.mark.parametrize("body", [
    b'{"cursor": "abc"}',
    b'{"query": "designers", "mode": "people", "page_size": 10, "max_results": 10,'
    b' "persist_history": false, "output_shape": "raw"}',
])
def test_the_catalog_row_serves_both_pages(body):
    ep = store.load().by_id["sixtyfour.people.search"]
    resolve._enforce_strict_body(ep, body)
    resolve._enforce_platform_request(ep, body)


def test_the_catalog_row_refuses_a_first_page_that_keeps_history():
    ep = store.load().by_id["sixtyfour.people.search"]
    with pytest.raises(resolve.ResolutionFailed):
        resolve._enforce_platform_request(ep, b'{"query": "designers", "mode": "people"}')
