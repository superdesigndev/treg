import pytest

from treg.domain.plugins import Answer, findymail


@pytest.mark.parametrize("doc,unanswered", [
    ({"contact": {"email": "ana@acme.example"}}, False), ({"contact": {"email": None}}, False),
    ({"contact": None}, False), (None, False),
    ({"contact": {}}, True), ({"contact": {"email": "ana"}}, True), ({"contact": "ana"}, True), ({}, True), ([], True),
    ({"error": "x", "contact": {"email": "ana@acme.example"}}, True),
])
def test_finder_unanswered_is_neither_an_address_nor_a_null_one(doc, unanswered):
    assert findymail.finder_unanswered(None, Answer(status=200, headers={}, raw=b"", body=doc)) is unanswered
