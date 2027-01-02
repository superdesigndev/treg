"""Shared accounts can only request results charged on the original task."""

import pytest

from treg.domain.plugins import Answer, Request, queryingai


@pytest.mark.parametrize("option", [
    "rawHtml", "rawResponse", "html", "sharedUrl", "citationAnalysis", "geoAudit",
    "sourceInfluence", "entityDetails", "conversationStream", "screenshot",
])
def test_answer_options_refuses_unmetered_or_private_outputs(option):
    request = Request("POST", {}, {"include": {"markdown": True, option: True}})
    assert queryingai.answer_options(request)["parameter"] == "body.include"


@pytest.mark.parametrize("body", [
    {"include": ["markdown"]}, {"include": {"analysis": {"enabled": True}}},
    {"state": "CA", "location": {}}, {"followUps": ["next"]},
    {"followUps": [{"prompt": "another"}] * 5},
    {"followUps": [{"prompt": "next", "select": {}}]},
])
def test_answer_options_rejects_ambiguous_charges(body):
    assert queryingai.answer_options(Request("POST", {}, body))


def test_answer_options_accepts_bounded_turns_and_place_resolution():
    body = {"include": {"markdown": True, "resolvedPlaces": True}, "state": "CA",
            "followUps": [{"prompt": "Where?"}, {"select": {"button": 0}}]}
    assert queryingai.answer_options(Request("POST", {}, body)) is None


def test_extract_used_counts_only_returned_and_still_running_pages():
    request = Request("POST", {}, {"urls": ["https://example.com", "https://example.org", "https://example.invalid"]})
    statuses = [{"status": "success"}, {"status": "error", "error": {"tag": "CRAWL_LIVECRAWL_TIMEOUT"}},
                {"status": "error", "error": {"tag": "CRAWL_UNKNOWN_ERROR"}}]
    answer = Answer(200, {}, b"", {"results": [{"markdown": "Extracted text"}], "statuses": statuses})
    assert queryingai.extract_used(request, answer) == 2
    assert not queryingai.no_page(request, answer)


@pytest.mark.parametrize("tag,charged", [("CRAWL_LIVECRAWL_TIMEOUT", 1), ("CRAWL_UNKNOWN_ERROR", 0)])
def test_no_page_does_not_determine_the_charge(tag, charged):
    request = Request("POST", {}, {"urls": ["https://example.com"]})
    answer = Answer(200, {}, b"", {"results": [], "statuses": [{"status": "error", "error": {"tag": tag}}]})
    assert queryingai.no_page(request, answer)
    assert queryingai.extract_used(request, answer) == charged
