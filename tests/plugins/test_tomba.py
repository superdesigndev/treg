import pytest

from treg.domain.plugins import Answer, Request, tomba


def _answer(doc: object) -> Answer:
    return Answer(status=200, headers={}, raw=b"", body=doc)


@pytest.mark.parametrize("limit,credits", [
    ("1", 1), ("10", 1), ("11", 2), (50, 5), ("0", 1), ("x", 1), ("", 1), (None, 1)])
def test_page_credits_rounds_the_page_up_to_tens(limit, credits):
    query = {} if limit is None else {"limit": limit}
    assert tomba.page_credits(Request(method="GET", query=query, body=None)) == credits


@pytest.mark.parametrize("doc,credits", [
    ({"data": {"emails": []}, "meta": {"pageSize": 50}}, 0),
    ({"data": {"emails": [{}]}, "meta": {"pageSize": 50}}, 5),
    ({"data": {"emails": [{}]}, "meta": {"pageSize": 1}}, 1),
    ({"data": {"emails": [{}]}, "meta": {"pageSize": 0}}, None),
    ({"data": {"emails": [{}]}, "meta": {"pageSize": True}}, None),
    ({"data": {"emails": [{}]}}, None), ({"data": {}}, None), ({"error": "x"}, None), ([], None), (None, None),
])
def test_page_billed_is_the_page_size_unless_the_page_is_empty(doc, credits):
    assert tomba.page_billed(Request(method="GET", query={}, body=None), _answer(doc)) == credits


@pytest.mark.parametrize("doc,miss", [
    ({"data": {"email": "ana@acme.example"}}, False), ({"data": {"email": "ana@gmail.com"}}, True),
    ({"data": {"email": None}}, True), ({"data": [{"email": "ana@acme.example"}]}, True), (None, True),
])
def test_no_work_email_wants_an_address_at_a_company_domain(doc, miss):
    assert tomba.no_work_email(None, _answer(doc)) is miss
