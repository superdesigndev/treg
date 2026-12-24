import pytest

from treg.domain.plugins import Answer, Request, aviato


def _get(**query) -> Request:
    return Request(method="GET", query=query, body={})


def _post(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


def _answer(doc: object, status: int = 200) -> Answer:
    return Answer(status=status, headers={}, raw=b"", body=doc)


@pytest.mark.parametrize(("query", "held"), [
    ({}, {"lookup": 1}), ({"rescrape": "true"}, {"lookup": 1, "rescrape": 1}),
    ({"rescrape": " YES "}, {"lookup": 1, "rescrape": 1}), ({"rescrape": "false"}, {"lookup": 1}),
    ({"preview": "true", "rescrape": "true"}, {}), ({"preview": "1"}, {}), ({"preview": ["false", "true"]}, {}),
])
def test_company_held_carries_the_rescrape_rider_and_frees_a_preview(query, held):
    assert aviato.company_held(_get(**query)) == held


@pytest.mark.parametrize(("query", "doc", "billed"), [
    ({}, {"name": "Stripe"}, {"lookup": 1}),
    ({}, {"name": None}, {"lookup": 0}),
    ({"rescrape": "true"}, {"name": None}, {"lookup": 1}),
    ({"preview": "true"}, {"name": "Stripe"}, {"lookup": 0}),
    ({}, [{"name": "Stripe"}], None),
    ({}, None, None),
])
def test_company_billed_bills_a_found_company_or_any_rescrape(query, doc, billed):
    assert aviato.company_billed(_get(**query), _answer(doc)) == billed


def test_a_single_enrich_204_is_free():
    assert aviato.company_billed(_get(), _answer(None, 204)) == {"lookup": 0}
    assert aviato.person_billed(_get(), _answer(None, 204)) == {"lookup": 0}


@pytest.mark.parametrize(("body", "held"), [
    ({"lookups": [{}, {}], "rescrape": True}, {"lookup": 2, "rescrape": 2}),
    ({"lookups": [{}]}, {"lookup": 1}), ({"lookups": []}, {"lookup": 1}), ({"lookups": "x"}, {"lookup": 1}),
    ([1], {"lookup": 1}),
])
def test_companies_held_holds_every_lookup(body, held):
    assert aviato.companies_held(_post(body)) == held


@pytest.mark.parametrize(("doc", "billed"), [
    ({"companies": [{"lookupSuccessful": True}, {"lookupSuccessful": False}, None, {"lookupSuccessful": "true"}]},
     {"lookup": 1}),
    ({"companies": []}, {"lookup": 0}), ({"companies": None}, None), ([{"lookupSuccessful": True}], None),
])
def test_companies_billed_counts_found_rows(doc, billed):
    assert aviato.companies_billed(_post({}), _answer(doc)) == billed


@pytest.mark.parametrize(("query", "held"), [
    ({}, {"lookup": 1}), ({"email": "a@example.test"}, {"lookup": 1, "email": 1}), ({"email": ""}, {"lookup": 1}),
    ({"email": "a@example.test", "rescrape": "true"}, {"lookup": 1, "email": 1, "rescrape": 1}),
    ({"preview": "true", "email": "a@example.test"}, {}),
])
def test_person_held_carries_the_email_and_rescrape_riders(query, held):
    assert aviato.person_held(_get(**query)) == held


@pytest.mark.parametrize(("query", "doc", "billed"), [
    ({}, {"fullName": "A"}, {"lookup": 1}),
    ({"email": "a@example.test"}, {"fullName": "A"}, {"lookup": 1, "email": 1}),
    ({"email": "a@example.test"}, {"fullName": None}, {"lookup": 0}),
    ({"rescrape": "true", "email": "a@example.test"}, {}, {"lookup": 1, "email": 1}),
    ({"preview": "yes"}, {"fullName": "A"}, {"lookup": 0}),
    ({}, "x", None),
])
def test_person_billed_bills_a_found_person_or_any_rescrape(query, doc, billed):
    assert aviato.person_billed(_get(**query), _answer(doc)) == billed


@pytest.mark.parametrize(("body", "held"), [
    ({"lookups": [{"linkedinURL": "u"}, {"email": "e@x"}]}, {"lookup": 2, "email": 2}),
    ({"lookups": [{"email": ""}], "rescrape": "1"}, {"lookup": 1, "rescrape": 1}),
    ({"lookups": [{}], "preview": True}, {}),
    ({}, {"lookup": 1}),
])
def test_people_held_holds_every_lookup_with_its_riders(body, held):
    assert aviato.people_held(_post(body)) == held


@pytest.mark.parametrize(("body", "doc", "billed"), [
    ({}, [{"lookupSuccessful": True}, {"lookupSuccessful": False}, None], {"lookup": 1}),
    ({"rescrape": True}, [{"lookupSuccessful": True}] * 2, {"lookup": 2, "rescrape": 2}),
    ({"preview": "true"}, [{"lookupSuccessful": True}], {"lookup": 0}),
    ({}, {"people": []}, None),
])
def test_people_billed_counts_found_rows_never_the_email_rider(body, doc, billed):
    assert aviato.people_billed(_post(body), _answer(doc)) == billed


@pytest.mark.parametrize(("doc", "none"), [
    ({"phones": [{"phoneNumber": "+1 415 200 1234"}]}, False),
    ({"phones": [{"phoneNumber": "+1 123 456 7890"}, {"phoneNumber": "+1 415 200 1234"}]}, False),
    ({"phones": [{"phoneNumber": "+1 123 456 7890"}]}, True),
    ({"phones": []}, True),
    ({"error": "x"}, True),
])
def test_a_phone_answer_with_no_number_anyone_can_dial_is_a_miss(doc, none):
    assert aviato.no_usable_phone(None, _answer(doc)) is none
