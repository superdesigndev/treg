"""Enrichlayer's shared-key request checks and its email count."""

from __future__ import annotations

import pytest

from treg.domain.plugins import Answer, Request, enrichlayer


def _request(**query: object) -> Request:
    return Request(method="GET", query=query, body=None)


@pytest.mark.parametrize("query,refused", [
    ({"url": "https://example.com"}, None),
    ({"use_cache": "if-present"}, None),
    ({"use_cache": "if-recent"}, "use_cache"),
    ({"use_cache": ""}, "use_cache"),
    ({"use_cache": ["if-present", "if-recent"]}, "use_cache"),
    ({"live_fetch": "force"}, "live_fetch"),
    ({"country": "US", "page_size": "1"}, "country"),
    ({"enrich_profile": ""}, "enrich_profile"),
])
def test_base_options_refuse_what_costs_extra(query, refused):
    reason = enrichlayer.base_options(_request(**query))
    assert (reason and reason["parameter"]) == refused


@pytest.mark.parametrize("query,refused", [
    ({}, None),
    ({"enrich_profiles": "enrich", "use_cache": "if-recent"}, None),
    ({"email_validation": "precise"}, None),
    ({"enrich_profiles": "full"}, "enrich_profiles"),
    ({"use_cache": ""}, "use_cache"),
    ({"email_validation": "include"}, "email_validation"),
])
def test_known_options_refuse_a_value_without_a_price(query, refused):
    reason = enrichlayer.known_options(_request(**query))
    assert (reason and reason["parameter"]) == refused


@pytest.mark.parametrize("body,found", [
    ({"emails": ["a@example.com"], "invalid_emails": ["b@example.com"]}, 2),
    ({"emails": ["a@example.com"]}, 1),
    ({"emails": [], "invalid_emails": None}, 0),
    ({"emails": None}, None),
    ({"emails": [], "invalid_emails": "x"}, None),
    ({}, None),
    (None, None),
])
def test_emails_found_counts_the_invalid_ones(body, found):
    answer = Answer(status=200, headers={}, raw=b"", body=body)
    assert enrichlayer.emails_found(_request(), answer) == found


@pytest.mark.parametrize("plugin,name", [
    (enrichlayer.results_returned, "results"), (enrichlayer.employees_returned, "employees"),
    (enrichlayer.numbers_returned, "numbers"), (enrichlayer.emails_found, "emails"),
])
def test_a_list_bills_at_most_the_page_size_asked_for(plugin, name):
    answer = Answer(status=200, headers={}, raw=b"", body={name: ["a", "b", "c"]})
    assert plugin(_request(page_size="2"), answer) == 2
    assert plugin(_request(page_size="5"), answer) == 3
    assert plugin(_request(page_size="5"), Answer(status=200, headers={}, raw=b"", body={})) is None
