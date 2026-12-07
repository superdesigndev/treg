import json

import pytest

from treg.domain.plugins import Answer, Request, contactout

REQUEST = Request(method="POST", query={}, body={"profiles": []})


def _answer(doc: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(doc).encode(), body=doc)


def test_profiles_matched_counts_profiles_not_hashes():
    doc = {"status_code": 200, "matches": {"emails": ["h"] * 11}, "matches_found": 4,
           "unmatched": ["u"], "unmatched_count": 1}
    assert contactout.profiles_matched(REQUEST, _answer(doc)) == 4


@pytest.mark.parametrize("doc", [{"matches_found": None}, {"matches_found": "4"}, {"matches_found": 4.5},
                                 {"matches_found": -1}, {"matches_found": True}, {}, [], None])
def test_profiles_matched_reads_no_count_without_a_whole_number(doc):
    assert contactout.profiles_matched(REQUEST, _answer(doc)) is None


def _req(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


def _job(result: object) -> Answer:
    return _answer({"data": {"uuid": "u", "status": "DONE", "result": result}})


def test_verdicts_billed_counts_only_the_verdicts_contactout_bills():
    result = {"a@x.com": "valid", "b@x.com": "invalid", "c@x.com": "accept_all",
              "d@x.com": "unknown", "e@x.com": "disposable", "f@x.com": None}
    assert contactout.verdicts_billed(_req({}), _job(result)) == 3
    assert contactout.verdicts_billed(_req({}), _job({})) == 0


@pytest.mark.parametrize("doc", [{"status": "QUEUED", "job_id": "j"}, {"data": {"result": []}}, [], None])
def test_verdicts_billed_reads_nothing_without_a_result_object(doc):
    assert contactout.verdicts_billed(_req({}), _answer(doc)) is None


@pytest.mark.parametrize(("body", "held"), [
    ({"profiles": ["a", "b"]}, {"work_email": 2, "personal_email": 2}),
    ({"profiles": ["a", "b"], "include_phone": True}, {"work_email": 2, "personal_email": 2, "phone": 2}),
    ({"profiles": ["a"], "email_type": "work"}, {"work_email": 1}),
    ({"profiles": ["a"], "email_type": "personal", "include_phone": True}, {"personal_email": 1, "phone": 1}),
    ({"profiles": ["a"], "email_type": "none"}, {}),
    ({"profiles": ["a"], "include_phone": "true"}, {"work_email": 1, "personal_email": 1, "phone": 1}),
    ({"profiles": ["a"], "include_phone": "false"}, {"work_email": 1, "personal_email": 1}),
    ({"profiles": ["a"], "email_type": "WORK"}, {"work_email": 1}),
    ({"profiles": ["a"], "email_type": "other"}, {"work_email": 1, "personal_email": 1}),
    ({"profiles": ["a"], "email_type": ["work"]}, {"work_email": 1, "personal_email": 1}),
    (None, {"work_email": 0, "personal_email": 0}),
])
def test_contacts_held_holds_every_profile_at_each_type_it_asks_for(body, held):
    assert contactout.contacts_held(_req(body)) == held


def test_contacts_found_counts_profiles_per_asked_type():
    result = {
        "p1": {"emails": ["w", "p"], "personal_emails": ["p"], "work_emails": ["w"], "phones": ["1", "2"]},
        "p2": {"emails": ["p"], "personal_emails": ["p"], "work_emails": [], "phones": []},
        "p3": {"emails": [], "personal_emails": [], "work_emails": [], "phones": []},
    }
    asked_all = _req({"profiles": ["p1", "p2", "p3"], "include_phone": True})
    assert contactout.contacts_found(asked_all, _job(result)) == {"work_email": 1, "personal_email": 2, "phone": 1}
    work_only = _req({"profiles": ["p1", "p2", "p3"], "email_type": "work"})
    assert contactout.contacts_found(work_only, _job(result)) == {"work_email": 1}


def test_contacts_found_reads_nothing_without_a_result_object():
    assert contactout.contacts_found(_req({"profiles": ["p"]}), _answer({"status": "QUEUED", "job_id": "j"})) is None


def _get(**query) -> Request:
    return Request(method="GET", query=query, body={})


def _post(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


def _status(doc: object, status: int = 200) -> Answer:
    return Answer(status=status, headers={}, raw=b"", body=doc)


@pytest.mark.parametrize(("work", "personal", "phone", "found"), [
    (False, False, False, {}),
    (True, False, False, {"work_email": 1}),
    (False, True, False, {"personal_email": 1}),
    (True, False, True, {"work_email": 1, "phone": 1}),
    (True, True, True, {"work_email": 1, "personal_email": 1, "phone": 1}),
])
def test_linkedin_found_bills_each_contact_type_once_per_profile(work, personal, phone, found):
    doc = {"status_code": 200, "profile": {
        "work_email": ["a@example.test", "b@example.test"] if work else [],
        "personal_email": ["c@example.test"] if personal else [],
        "phone": ["123", "456"] if phone else [],
        "email": ["duplicate-combined@example.test"], "contact_availability": {"phone": True}}}
    assert contactout.linkedin_found(_get(), _status(doc)) == found
    assert contactout.linkedin_held(_get()) == {"work_email": 1, "personal_email": 1, "phone": 1}


@pytest.mark.parametrize(("profile_only", "doc", "found"), [
    (True, {"status_code": 200, "profile": {"full_name": "Synthetic Example"}}, {"search": 1}),
    (True, {"status_code": 200, "profile": {}}, {}),
    (True, {"status_code": 200, "profile": []}, {}),
    (True, {"status_code": 403, "profile": {"full_name": "Synthetic Example"}}, {}),
    ("true", {"status_code": 200, "profile": {"full_name": "Synthetic Example"}}, {"search": 1}),
    ("1", {"status_code": 200, "profile": {"full_name": "Synthetic Example"}}, {"search": 1}),
])
def test_linkedin_profile_only_bills_the_profile_alone(profile_only, doc, found):
    assert contactout.linkedin_held(_get(profile_only=profile_only)) == {"search": 1}
    assert contactout.linkedin_found(_get(profile_only=profile_only), _status(doc)) == found


def test_search_counts_returned_profiles_and_contacts_not_availability_or_total():
    doc = {"status_code": 200, "metadata": {"total_results": 10000}, "profiles": {
        "one": {"contact_info": {"work_emails": ["a@example.test", "b@example.test"], "phones": ["1"]}},
        "two": {"contact_availability": {"personal_email": True}},
        "three": {"contact_info": {"personal_emails": ["c@example.test"]}}}}
    assert contactout.search_found(_post({"reveal_info": True}), _status(doc)) == {
        "search": 3, "work_email": 1, "personal_email": 1, "phone": 1}
    assert contactout.search_found(_post({"reveal_info": False}), _status(doc)) == {"search": 3}
    assert contactout.search_found(_post({}), _status({"status_code": 200, "profiles": []})) == {"search": 0}
    assert contactout.search_held(_post({"page_size": 3, "reveal_info": True})) == {
        "search": 3, "work_email": 3, "personal_email": 3, "phone": 3}
    assert contactout.search_held(_post({"reveal_info": False})) == {"search": 25}
    assert contactout.search_held(_post({"page_size": "3"})) == {"search": 25}


def test_decision_makers_hold_a_whole_page():
    assert contactout.decision_held(_get(reveal_info="true")) == {
        "search": 25, "work_email": 25, "personal_email": 25, "phone": 25}
    assert contactout.decision_held(_get(reveal_info="false")) == {"search": 25}
    doc = {"status_code": 200, "profiles": [{"contact_info": {"phone": "1"}}, {}, "x"]}
    assert contactout.decision_found(_get(reveal_info="true"), _status(doc)) == {"search": 1, "phone": 1}


def test_person_and_email_enrichment_skip_the_echoed_address():
    doc = {"status_code": 200, "profile": {"email": "input@example.test", "workEmail": "work@example.test",
                                           "phone": "123"}}
    asked = {"email": "input@example.test", "include": ["work_email", "personal_email", "phone"]}
    assert contactout.person_found(_post(asked), _status(doc)) == {"search": 1, "work_email": 1, "phone": 1}
    assert contactout.person_found(_post({}), _status(doc)) == {"search": 1}
    assert contactout.email_found(_get(email="input@example.test", include="work_email"), _status(doc)) == {
        "work_email": 1, "phone": 1}
    combined = {"status_code": 200, "profile": {"work_email": ["w@example.test"], "personal_email": [],
                                                "email": ["w@example.test"]}}
    assert contactout.person_found(_post({"include": ["work_email", "personal_email"]}), _status(combined)) == {
        "search": 1, "work_email": 1}


@pytest.mark.parametrize(("body", "held"), [
    ({"include": ["phone"]}, {"search": 1, "phone": 1}),
    ({"include": "work_email,phone"}, {"search": 1, "work_email": 1, "phone": 1}),
    ({"include": 5}, {"search": 1, "work_email": 1, "personal_email": 1, "phone": 1}),
    ({}, {"search": 1}),
])
def test_person_held_reads_include(body, held):
    assert contactout.person_held(_post(body)) == held


def test_email_held_always_holds_personal_and_phone():
    assert contactout.email_held(_get(email="a@example.test")) == {"personal_email": 1, "phone": 1}
    assert contactout.email_held(_get(include="work_email")) == {"work_email": 1, "personal_email": 1, "phone": 1}


@pytest.mark.parametrize(("query", "held"), [
    ({"email_type": "work"}, {"work_email": 1}),
    ({"email_type": "work", "include_phone": "true"}, {"work_email": 1, "phone": 1}),
    ({"email_type": "personal", "include_phone": "true"}, {"personal_email": 1, "phone": 1}),
    ({"email_type": "none", "include_phone": True}, {"phone": 1}),
    ({}, {"work_email": 1, "personal_email": 1}),
    ({"email_type": ["work", "personal"]}, {"personal_email": 1}),
])
def test_contact_held_holds_each_selected_type(query, held):
    assert contactout.contact_held(_get(**query)) == held


@pytest.mark.parametrize("body", [None, "not json", [], {}, {"status_code": 200},
                                  {"status_code": 200, "profile": "unexpected"}])
def test_contact_found_needs_recognizable_hit_evidence(body):
    assert contactout.contact_found(_get(email_type="work"), _status(body)) == {}


def test_a_single_lookup_204_is_free_but_a_page_reads_its_body():
    doc = {"status_code": 200, "profile": {"work_email": ["w@x"]}, "companies": [{"name": "a"}]}
    assert contactout.contact_found(_get(email_type="work"), _status(doc, 204)) == {}
    assert contactout.companies_found(_post({}), _status(doc, 204)) == {"search": 1}


@pytest.mark.parametrize(("rows", "found"), [
    ([], {"search": 0}), ([{"name": "A"}, None, {}], {"search": 1}),
    ({"example.test": {"name": "A"}, "missing.test": None}, {"search": 1}), (None, {}), ("x", {}),
])
def test_companies_count_returned_companies(rows, found):
    answer = _status({"status_code": 200, "companies": rows})
    assert contactout.domains_found(_post({}), answer) == found
    assert contactout.companies_found(_post({}), answer) == found


@pytest.mark.parametrize(("domains", "held"), [
    (["a.test", "b.test"], 2), ([], 1), ("a.test", 30), ([f"d{i}" for i in range(31)], 30)])
def test_domains_held_holds_each_domain_up_to_thirty(domains, held):
    assert contactout.domains_held(_post({"domains": domains})) == {"search": held}
    assert contactout.companies_held(_post({"domains": domains})) == {"search": 25}


def test_a_hold_reads_the_query_when_there_is_no_body():
    assert contactout.search_held(Request(method="POST", query={"reveal_info": ["false", "true"]}, body={})) == {
        "search": 25, "work_email": 25, "personal_email": 25, "phone": 25}
    assert contactout.search_held(Request(method="POST", query={"reveal_info": "true"}, body=[1])) == {"search": 25}


# Treg's key serves a ContactOut split route only with its fixed selectors, read as the inline check
# in resolve.py read them before these rows moved to v2: a JSON object body when the request has one,
# else the query; a boolean also as the text true or false in any case, or a JSON 0 or 1.
_MISSING = object()
_QUERY_TEXT = ["true", "True", "TRUE", "tRuE", "false", "False", "FALSE", "1", "0", "yes", "", " true", "true ",
               _MISSING]
_BODY_VALUES = [True, False, "true", "True", "TRUE", "false", "False", "FALSE", 0, 1, 0.0, 1.0, None, "no", "",
                [True], _MISSING]


def _query(**values) -> Request:
    return Request(method="GET", query={k: v for k, v in values.items() if v is not _MISSING}, body=None)


def _body(**values) -> Request:
    return Request(method="POST", query={}, body={k: v for k, v in values.items() if v is not _MISSING})


@pytest.mark.parametrize("value", _QUERY_TEXT)
def test_decision_makers_take_reveal_info_as_text_in_any_case(value):
    assert (contactout.no_reveal(_query(reveal_info=value)) is None) is (value in ("false", "False", "FALSE"))
    assert (contactout.reveal(_query(reveal_info=value)) is None) is (value in ("true", "True", "TRUE", "tRuE"))


@pytest.mark.parametrize("value", _BODY_VALUES)
def test_search_takes_reveal_info_as_a_boolean_its_text_or_zero_and_one(value):
    off = value is False or value in ("false", "False", "FALSE") or (type(value) in (int, float) and value == 0)
    on = value is True or value in ("true", "True", "TRUE") or (type(value) in (int, float) and value == 1)
    assert (contactout.no_reveal(_body(reveal_info=value)) is None) is off
    assert (contactout.revealing_page(_body(reveal_info=value, page_size=3)) is None) is on


@pytest.mark.parametrize(("size", "served"), [
    (1, True), (3, True), (25, True), (26, False), (0, False), (-1, False), ("3", False), (3.0, False),
    (True, False), (None, False), (_MISSING, False)])
def test_revealing_search_names_a_page_size_from_1_to_25(size, served):
    for reveal_info in (True, "true"):
        reason = contactout.revealing_page(_body(reveal_info=reveal_info, page_size=size))
        assert (reason is None) is served
        if not served:
            assert reason["parameter"] == "page_size"


@pytest.mark.parametrize(("check", "email_type"), [
    (contactout.work_email, "work"), (contactout.personal_email, "personal")])
@pytest.mark.parametrize("value", ["work", "WORK", "work ", "personal", "PERSONAL", "personal,work", "none", "",
                                   _MISSING])
def test_contact_routes_take_email_type_exactly(check, email_type, value):
    assert (check(_query(email_type=value, include_phone="true")) is None) is (value == email_type)


@pytest.mark.parametrize("email_type", ["none", "None", "work", _MISSING])
@pytest.mark.parametrize("include_phone", _QUERY_TEXT)
def test_phone_route_takes_no_email_and_a_phone(email_type, include_phone):
    served = email_type == "none" and include_phone in ("true", "True", "TRUE", "tRuE")
    assert (contactout.phone_only(_query(email_type=email_type, include_phone=include_phone)) is None) is served


@pytest.mark.parametrize(("check", "include"), [
    (contactout.include_work_email, ["work_email"]), (contactout.include_personal_email, ["personal_email"])])
@pytest.mark.parametrize("value", [["work_email"], ["personal_email"], ["WORK_EMAIL"], "work_email",
                                   ["work_email", "phone"], [], None, _MISSING])
def test_enrichment_routes_take_include_exactly(check, include, value):
    assert (check(_body(include=value)) is None) is (value == include)


def test_a_check_reads_the_body_when_there_is_one_else_the_query():
    query_on = {"reveal_info": "true"}
    assert contactout.reveal(Request(method="GET", query=query_on, body=None)) is None
    assert contactout.reveal(Request(method="GET", query=query_on, body={})) is not None
    assert contactout.reveal(Request(method="GET", query={"reveal_info": "false"}, body={"reveal_info": True})) is None
    assert contactout.reveal(Request(method="GET", query={"reveal_info": ["false", "true"]}, body=None)) is None


@pytest.mark.parametrize(("doc", "none", "unnamed"), [
    ({"companies": {"a.test": {"name": "A"}}}, False, False),
    ({"companies": [{"name": "A"}]}, False, False),
    ({"companies": []}, False, True),
    ({"companies": {}}, False, True),
    ({"companies": [{"domain": "a"}]}, False, True),
    ({"companies": None}, True, True),
    ({"companies": "x"}, True, True),
    ({}, True, True),
    ([], True, True),
])
def test_company_misses(doc, none, unnamed):
    assert contactout.no_companies(None, _status(doc)) is none
    assert contactout.no_company_name(None, _status(doc)) is unnamed
