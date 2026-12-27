"""Parallel's outcome plugin and its research request check."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, Request, parallel

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"results": [{"full_content": _PAGE}], "errors": []}, False),
    ({"results": [{"full_content": None, "excerpts": ["An excerpt"]}]}, False),
    ({"results": [{"full_content": _WALL, "excerpts": ["An excerpt"]}]}, True),
    ({"results": [{"full_content": "", "excerpts": []}]}, True),
    ({"results": []}, True),
    ({"results": [{"full_content": ""}, {"full_content": _PAGE}], "usage": [{"count": 2}]}, False),
    ({"results": [{}, {}], "usage": []}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_one_page_and_counts_several(body, missed):
    assert parallel.no_page(None, _answer(body)) is missed


@pytest.mark.parametrize("settings,refused", [
    (None, False),
    ({}, False),
    ({"location": "us", "data_sources": {}}, False),
    ({"data_sources": {"free": ["pubmed"], "excluded": ["particle"]}}, False),
    ({"data_sources": {"free": ["pubmed"], "pay_per_use": []}}, False),
    ({"data_sources": {"pay_per_use": ["carbonarc"]}}, True),
    ({"data_sources": {"free": ["pubmed"], "pay_per_use": ["carbonarc"]}}, True),
    ({"data_sources": {"metered": ["carbonarc"]}}, True),
    ({"data_sources": ["carbonarc"]}, True),
    ({"data_sources": "carbonarc"}, True),
])
def test_no_paid_sources_refuses_what_parallel_bills_beside_the_run(settings, refused):
    body = {"processor": "lite", "input": "x"} | ({} if settings is None else {"advanced_settings": settings})
    reason = parallel.no_paid_sources(Request(method="POST", query={}, body=body))
    assert (reason is not None) is refused
    if refused:
        assert reason["parameter"] == "body.advanced_settings.data_sources"


def test_no_paid_sources_takes_a_request_without_a_body():
    assert parallel.no_paid_sources(Request(method="POST", query={}, body=None)) is None
