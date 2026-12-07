"""Sixtyfour's people search on treg's key: a bounded first page, or a cursor alone."""
import json

import pytest

from treg.application.call import resolve
from treg.domain.catalog import store

FIRST = {"query": "designers in Berlin", "mode": "people", "page_size": 10, "max_results": 10,
         "persist_history": False, "output_shape": "raw"}


@pytest.fixture
def ep():
    return store.load().by_id["sixtyfour.people.search"]


@pytest.mark.parametrize("body", [FIRST, {"cursor": "abc"}])
def test_both_pages_are_served(ep, body):
    raw = json.dumps(body).encode()
    resolve._enforce_strict_body(ep, raw)
    resolve._enforce_platform_request(ep, raw)


@pytest.mark.parametrize(("body", "parameter"), [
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
def test_any_other_request_is_refused_before_a_hold(ep, body, parameter):
    with pytest.raises(resolve.ResolutionFailed) as refused:
        resolve._enforce_platform_request(ep, json.dumps(body).encode())
    assert refused.value.detail["parameter"] == parameter
