import pytest

from treg.domain.plugins import Answer, Request, leadocean


def _answer(doc: object) -> Answer:
    return Answer(status=200, headers={}, raw=b"", body=doc)


@pytest.mark.parametrize("doc,miss", [
    ({"data": {"status": "verified"}}, False), ({"data": {"status": "risky"}}, True), ({"data": {}}, True),
    ({"data": []}, True), (None, True),
])
def test_unverified_email_is_any_status_but_verified(doc, miss):
    assert leadocean.unverified_email(None, _answer(doc)) is miss


@pytest.mark.parametrize("doc,miss", [
    ({"data": {"best": {"phone": "+16175551212"}}}, True), ({"data": {"best": {"phone": "+16174951212"}}}, False),
    ({"data": {"best": {"phone": "+447790606023"}}}, False), ({"data": {"best": {"phone": None}}}, True),
    ({"data": {"best": None}}, True), (None, True),
])
def test_no_usable_phone_also_refuses_a_number_off_its_plan(doc, miss):
    assert leadocean.no_usable_phone(None, _answer(doc)) is miss


@pytest.mark.parametrize("query,doc,people", [
    ({"limit": "2"}, {"data": [{}, {}, {}]}, 2), ({"limit": "5"}, {"data": [{}, {}, {}]}, 3),
    ({}, {"data": [{}, {}, {}]}, 3), ({"limit": "5"}, {"data": []}, 0), ({"limit": "5"}, {"data": {}}, None),
    ({"limit": "5"}, None, None),
])
def test_people_returned_never_exceed_the_limit_asked_for(query, doc, people):
    assert leadocean.people_returned(Request(method="GET", query=query, body=None), _answer(doc)) == people
