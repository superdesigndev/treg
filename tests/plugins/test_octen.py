"""Octen's hold, usage, request-check and outcome plugins."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, Request, octen

_WALL = "Verify you are human by completing the action below."


def _request(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


_FULL = {"full_content": {"enable": True}}


@pytest.mark.parametrize("held,body,units", [
    (octen.search_held, {"count": 11}, {"call": 1, "full_content_extra": 0}),
    (octen.search_held, {"count": 11, **_FULL}, {"call": 1, "full_content_extra": 1}),
    (octen.search_held, {"count": 101, **_FULL}, {"call": 1, "full_content_extra": 0}),
    (octen.search_held, None, {"call": 1, "full_content_extra": 0}),
    (octen.broad_held, {"max_queries": 4, "search_options": {"count": 12, **_FULL}},
     {"subquery": 4, "full_content_extra": 8}),
    (octen.broad_held, {}, {"subquery": 5, "full_content_extra": 0}),
    (octen.news_held, {"count": 100, "subjects": {"count": 5, "max_sub_news": 20}, **_FULL},
     {"call": 1, "full_content_extra": 190}),
    (octen.news_held, {"count": 11, "subjects": {"enable": False}, **_FULL},
     {"call": 1, "full_content_extra": 1}),
    (octen.extract_held, {"urls": ["a", "b"], "mode": "auto"}, {"advanced": 2}),
    (octen.extract_held, {}, {"advanced": 20}),
])
def test_the_hold_is_the_most_the_request_can_use(held, body, units):
    assert held(_request(body)) == units


@pytest.mark.parametrize("used,body,usage,units", [
    (octen.search_used, {"count": 11, **_FULL}, {"full_content_extra_count": 1},
     {"call": 1, "full_content_extra": 1}),
    (octen.search_used, {"count": 11}, {"full_content_extra_count": 1}, {"call": 1, "full_content_extra": 0}),
    (octen.news_used, {}, {"full_content_extra_count": 0}, {"call": 1, "full_content_extra": 0}),
    (octen.broad_used, {"max_queries": 4}, {"num_search_queries": 2, "full_content_extra_count": 0},
     {"subquery": 2, "full_content_extra": 0}),
    (octen.broad_used, {"max_queries": 1}, {"num_search_queries": 2, "full_content_extra_count": 0}, None),
    (octen.broad_used, {}, {"num_search_queries": True, "full_content_extra_count": 0}, None),
    (octen.extract_used, {"urls": ["a", "b"]}, {"successful_urls": 1, "successful_by_mode": {
        "standard_urls": 1, "advanced_urls": 0}}, {"standard": 1, "advanced": 0}),
    (octen.extract_used, {"urls": ["a"]}, {"successful_urls": 2, "successful_by_mode": {
        "standard_urls": 1, "advanced_urls": 1}}, None),
    (octen.extract_used, {"urls": ["a", "b"]}, {"successful_urls": 2, "successful_by_mode": {
        "standard_urls": 1, "advanced_urls": 0}}, None),
])
def test_usage_never_passes_what_the_request_allows(used, body, usage, units):
    assert used(_request(body), _answer({"code": 0, "meta": {"usage": usage}})) == units
    assert used(_request(body), _answer({"code": 0})) is None
    assert used(_request(body), _answer({"meta": {"usage": usage}})) is None
    assert used(_request(body), _answer({"code": 400})) == {}


@pytest.mark.parametrize("bounded,body,parameter", [
    (octen.search_bounded, {"query": "x", "count": 100, **_FULL}, None),
    (octen.search_bounded, None, "body"),
    (octen.search_bounded, {"query": " "}, "body.query"),
    (octen.search_bounded, {"query": "x", "count": 101}, "body.count"),
    (octen.search_bounded, {"query": "x", "full_content": {"enable": "yes"}}, "body.full_content"),
    (octen.broad_bounded, {"query": "x", "max_queries": 30, "search_options": {"count": 1}}, None),
    (octen.broad_bounded, {"query": "x", "max_queries": 31}, "body.max_queries"),
    (octen.broad_bounded, {"query": "x", "search_options": []}, "body.search_options"),
    (octen.broad_bounded, {"query": "x", "search_options": {"count": 101}}, "body.search_options.count"),
    (octen.news_bounded, {"query": "x", "subjects": {"count": 5}}, None),
    (octen.news_bounded, {"query": "x", "subjects": {"enable": 1}}, "body.subjects"),
    (octen.news_bounded, {"query": "x", "subjects": {"max_sub_news": 21}}, "body.subjects.max_sub_news"),
    (octen.extract_bounded, {"urls": ["https://example.com"], "mode": "auto"}, None),
    (octen.extract_bounded, {"urls": ["https://example.com"] * 21}, "body.urls"),
    (octen.extract_bounded, {"urls": ["https://example.com"], "mode": "fast"}, "body.mode"),
    (octen.extract_bounded, [], "body"),
])
def test_treg_key_serves_only_a_bounded_request(bounded, body, parameter):
    reason = bounded(_request(body))
    assert (reason or {}).get("parameter") == parameter


@pytest.mark.parametrize("page,missed", [
    ({"full_content": "An example page."}, False),
    ({"highlights": ["An example page."]}, False),
    ({"full_content": _WALL}, True),
    ({"full_content": "", "highlights": None}, True),
])
def test_no_page_reads_every_extracted_page(page, missed):
    assert octen.no_page(None, _answer({"code": 0, "data": {"results": [page]}})) is missed
    assert octen.no_page(None, _answer({"code": 0})) is True
