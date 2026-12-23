import pytest

from treg.domain.plugins import Answer, Request, findymail


@pytest.mark.parametrize("doc,unanswered", [
    ({"contact": {"email": "ana@acme.example"}}, False), ({"contact": {"email": None}}, False),
    ({"contact": None}, False), (None, False),
    ({"contact": {}}, True), ({"contact": {"email": "ana"}}, True), ({"contact": "ana"}, True), ({}, True), ([], True),
    ({"error": "x", "contact": {"email": "ana@acme.example"}}, True),
])
def test_finder_unanswered_is_neither_an_address_nor_a_null_one(doc, unanswered):
    assert findymail.finder_unanswered(None, Answer(status=200, headers={}, raw=b"", body=doc)) is unanswered


@pytest.mark.parametrize("body,doc,employees", [
    ({"count": 2}, [{}, {}, {}], 2), ({"count": 5}, [{}, None, {}], 2), ({}, [{}, {}], 1), ({"count": 5}, [], 0),
    ({"count": 5}, {"error": "x"}, None), ({"count": 5}, None, None),
])
def test_employees_returned_never_exceed_the_count_asked_for(body, doc, employees):
    request = Request(method="POST", query={}, body=body)
    assert findymail.employees_returned(request, Answer(status=200, headers={}, raw=b"", body=doc)) == employees
