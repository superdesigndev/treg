"""Exa's outcome plugins."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, exa

_WALL = "Verify you are human by completing the action below."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("results,missed", [
    ([{"url": "https://example.com", "text": "Example Domain is for use in documents."}], False),
    ([{"url": "https://example.com", "highlights": ["Example Domain is for documents."]}], False),
    ([{"url": "https://example.com", "summary": "A page about example domains."}], False),
    ([{"url": "https://a.com", "text": _WALL}, {"url": "https://b.com", "text": "Opening hours are 9 to 5."}], False),
    ([{"url": "https://example.com", "text": _WALL}], True),
    ([{"url": "https://example.com", "text": "", "highlights": [], "summary": None}], True),
    ([], True),
    (None, True),
])
def test_no_page_needs_every_result_empty_or_a_wall(results, missed):
    assert exa.no_page(None, _answer({"results": results})) is missed


@pytest.mark.parametrize("results,missed", [
    ([{"url": "https://list.com", "highlights": ["See instagram.com/some.chef for recipes"]}], False),
    ([{"url": "https://list.com", "highlights": ["Top Instagram chefs: @some.chef"]}], False),
    ([{"url": "https://list.com", "highlights": ["Top chefs: @some.chef"]}], True),
    ([{"url": "https://list.com", "highlights": ["See instagram.com/explore"]}], True),
    ([{"url": "https://list.com", "highlights": None}], True),
    ([], True),
    ({"a": 1}, True),
    (None, True),
])
def test_no_handles_reads_the_accounts_the_passages_name(results, missed):
    assert exa.no_handles(None, _answer({"results": results})) is missed


@pytest.mark.parametrize("body", [None, [], "text"])
def test_an_answer_that_is_no_object_is_a_miss(body):
    assert exa.no_page(None, _answer(body)) is True
    assert exa.no_handles(None, _answer(body)) is True
