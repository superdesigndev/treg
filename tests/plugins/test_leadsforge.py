import pytest

from treg.domain.plugins import Answer, leadsforge


@pytest.mark.parametrize("doc,unanswered", [
    ({"status": "succeeded", "email": "ana@acme.example"}, False), ({"status": "not_found", "email": None}, False),
    (None, False),
    ({"status": "succeeded", "email": None}, True), ({"status": "succeeded", "email": "ana"}, True),
    ({"status": "not_found", "email": "ana@acme.example"}, True), ({"status": "failed", "email": None}, True),
    ({}, True), ([], True), ({"error": "x", "status": "succeeded", "email": "ana@acme.example"}, True),
])
def test_finder_unanswered_needs_a_status_that_fits_the_address(doc, unanswered):
    assert leadsforge.finder_unanswered(None, Answer(status=200, headers={}, raw=b"", body=doc)) is unanswered
