import pytest

from treg.domain.plugins import Answer, Request, crustdata


@pytest.mark.parametrize("body,rows", [
    ({"limit": 7}, 7), ({"limit": "7"}, 7), ({"limit": 0}, 1), ({"limit": 5000}, 1000),
    ({}, 20), ({"limit": None}, 20), ({"limit": True}, 20), ({"limit": "many"}, 20), (None, 20),
])
def test_job_rows_reads_the_limit(body, rows):
    assert crustdata.job_rows(Request(method="POST", query={}, body=body)) == rows


@pytest.mark.parametrize("doc,nothing", [
    ([{"matches": [{"company_data": {}}]}], False), ([{"matches": []}, {"matches": [{}]}], False),
    ([{"matches": []}, {"matches": None}, {}], True), ([], True), ({"error": "x"}, False), (None, False),
])
def test_nothing_identified_needs_every_item_unmatched(doc, nothing):
    assert crustdata.nothing_identified(None, Answer(status=200, headers={}, raw=b"", body=doc)) is nothing
