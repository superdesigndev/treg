import pytest

from treg.domain.plugins import Answer, Request, dropcontact


def _answer(doc: object) -> Answer:
    return Answer(status=200, headers={}, raw=b"", body=doc)


SENT = Request(method="POST", query={}, body={"data": [{"email": "ana@acme.example"}]})
NOT_SENT = Request(method="POST", query={}, body={"data": [{"first_name": "Ana"}]})


@pytest.mark.parametrize("request_", [None, NOT_SENT, Request(method="POST", query={}, body=None)])
@pytest.mark.parametrize("doc,miss", [
    ({"data": [{"email": [{"email": "ana@acme.example"}]}]}, False), ({"data": [{"email": [{"email": None}]}]}, True),
    ({"data": [{"email": []}]}, True), ({"data": [{}]}, True), ({"data": []}, True), (None, True),
])
def test_no_email_is_a_record_without_an_address(request_, doc, miss):
    assert dropcontact.no_email(request_, _answer(doc)) is miss


def test_a_record_sent_with_an_address_is_billed_without_one():
    assert dropcontact.no_email(SENT, _answer({"data": [{"email": []}]})) is False
