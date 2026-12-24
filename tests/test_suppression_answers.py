"""Reading a people tool's answer and choosing the rows to remove. Every person here is made up."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from treg.application.phone_keys import keys_of_digits
from treg.domain.suppression import answers

PHONE = "4155550100"


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _found(value, kind: str, **kw) -> set[str]:
    return {norm for k, norm in answers.identifiers(_text(value), **kw) if k == kind}


def _remove(value, *listed: tuple[str, str]) -> answers.Removal:
    return answers.remove(_text(value), frozenset(), lambda kind, norm: (kind, norm) in listed, keys_of_digits)


def _why(value, *listed: tuple[str, str]) -> str:
    """Why the answer is withheld whole."""
    removal = _remove(value, *listed)
    assert removal.text is None, removal
    return removal.reason


def _left(value, *listed: tuple[str, str]):
    """The answer without its listed rows."""
    removal = _remove(value, *listed)
    assert removal.text is not None and removal.rows, removal
    return json.loads(removal.text)


def _email(value: str) -> tuple[str, str]:
    return "email", value


JANE, OMAR, LIN = ({"name": f"{first} Example", "email": f"{first.lower()}@example.com"}
                   for first in ("Jane", "Omar", "Lin"))


@pytest.mark.parametrize("answer, read", [
    ({"id": 4155550100}, False),
    ({"phone": 4155550100}, True),
    ({"phone": 4155550100.0}, True),
    ({"phones": [{"number": PHONE}]}, True),
    ({"workTel": PHONE}, True),
    ({"hotel": PHONE, "telemetry": PHONE}, False),
    ({"contacts": [{"company_id": 4155550100}]}, False),
    ({"photo": "https://img.example/4155550100.jpg"}, False),
    ({"photo": "//img.example/a-4155550100-100.jpg"}, False),
    ({"lat": "37.7749295"}, False),
    ({"lat": 37.7749295}, False),
    ({"bio": "call +1 415 555 0100"}, True),
    ({"bio": "call 415.555.0100"}, True),
    ({"bio": "call 4155550100"}, True),
    ({"bio": "Call: 4155550100"}, True),
    ({"bio": "https://jane.example call 4155550100"}, True),
    ({"other": "+14155550100"}, True),
    ({"other": "415-555-0100"}, True),
    ({"other": "(415)5550100"}, True),
    ({"other": "415–555–0100"}, True),
    ({"other": PHONE}, False),
    ({"extra": json.dumps({"phone": PHONE})}, True),
    ({"workFax": PHONE, "x": 1}, True),
    ({"cellular_no": PHONE}, True),
    ({"telefono": PHONE}, True),
    ({"direct_dial": PHONE}, True),
    ({"mob": PHONE}, True),
    ({"mobster": PHONE}, False),
    ({"type": "phone", "value": PHONE}, True),
    ({"value": PHONE, "kind": "Work mobile"}, True),
    ({"label": "cell", "values": [PHONE]}, True),
    ({"type": "phone", "company": {"id": PHONE}}, False),
    ({"type": "phone", "results": [{"id": PHONE}]}, False),
    ({"type": "email", "value": PHONE}, False),
    ({"extra": json.dumps({"type": "phone", "value": PHONE})}, True),
    ({"other": "415.555.0100"}, True),
    ({"other": "Tel:4155550100"}, True),
    ({"other": "mobile=4155550100"}, True),
    ({"other": "https://wa.example/send?phone=4155550100"}, True),
    ({"other": "hotel:4155550100"}, False),
    ({"extra": json.dumps({"id": PHONE})}, False),
    ("name,phone\nJane Example,4155550100\n", True),
])
def test_where_a_phone_is_read(answer, read):
    assert bool({PHONE, f"1{PHONE}"} & _found(answer, "phone")) is read


def test_a_phone_tool_reads_every_number():
    assert _found({"data": [{"number": 4155550100}]}, "phone") == set()
    assert PHONE in _found({"data": [{"number": 4155550100}]}, "phone", phone_tool=True)


@pytest.mark.parametrize("answer, slugs", [
    ({"linkedin_headline": "Head of Sales"}, set()),
    ({"linkedin_handle": "jane-doe"}, {"jane-doe"}),
    ({"linkedin_id": 12345678}, set()),
    ({"company": {"linkedin_handle": "acme"}}, set()),
    ({"company_linkedin": "acme"}, set()),
    ({"linkedin": {"headline": "Founder"}}, set()),
    ({"note": "see https://www.linkedin.com/in/jane-doe/"}, {"jane-doe"}),
    ({"vendor_field": "jane-doe"}, set()),
])
def test_where_a_linkedin_name_is_read(answer, slugs):
    assert _found(answer, "linkedin") == slugs


def test_the_endpoints_own_identity_field_names_a_profile():
    assert _found({"vendor_field": "jane-doe"}, "linkedin", slug_fields=frozenset({"vendorfield"})) == {"jane-doe"}


@pytest.mark.parametrize("key", ["username", "handle", "publicIdentifier", "vanity"])
def test_a_generic_name_is_a_handle_only_in_a_linkedin_tools_answer(key):
    answer = {"data": {key: "jane-doe"}}
    assert _found(answer, "linkedin") == set()
    assert _found(answer, "linkedin", linkedin_tool=True) == {"jane-doe"}
    text = json.dumps({"data": [{key: "jane-doe", "email": "jane@example.com"}]})
    assert ("linkedin", "jane-doe") not in answers.sure_identifiers(text)
    assert ("linkedin", "jane-doe") in answers.sure_identifiers(text, linkedin_tool=True)


def test_an_email_is_read_anywhere():
    assert _found({"a": [{"b": "write to <Jane.Example@example.com>"}]}, "email") == {"jane.example@example.com"}
    assert _found({"script": "jane\\u0040example.com"}, "email") == {"jane@example.com"}
    assert _found("not json, jane@example.com", "email") == {"jane@example.com"}


def test_every_identifier_read_is_found_again_to_remove_it():
    answer = {"people": [{**JANE, "phones": [{"number": "+1 (415) 555-0100"}]}, {**OMAR, "bio": "or 415.555.0100"}],
              "extra": json.dumps({"mail": JANE["email"]}), "linkedin_url": "linkedin.com/in/omar-example"}
    text = json.dumps(answer)
    for identifier in answers.identifiers(text):
        assert _remove(text, identifier).text != text, identifier
    assert _remove(text).text == text


def test_one_listed_person_loses_one_row():
    assert _left({"total": 3, "people": [JANE, OMAR, LIN]}, _email("omar@example.com")) == {
        "total": 3, "people": [JANE, LIN]}


def test_a_shared_value_removes_every_row_that_holds_it():
    shared = {**LIN, "email": JANE["email"]}
    assert _left([JANE, OMAR, shared], _email("jane@example.com")) == [OMAR]


def test_two_listed_people_in_two_lists_lose_both_rows():
    answer = {"current": [JANE, OMAR], "past": [LIN, {"name": "Ana Example", "email": "ana@example.com"}]}
    assert _left(answer, _email("jane@example.com"), _email("lin@example.com")) == {
        "current": [OMAR], "past": answer["past"][1:]}


def test_a_comment_row_is_named_by_its_author():
    comments = [{"author": "Jane Example", "text": "jane@example.com"}, {"author": "Omar Example", "text": "hi"}]
    assert _left({"comments": comments}, _email("jane@example.com")) == {"comments": comments[1:]}


def test_the_outermost_list_decides_the_row():
    people = [{**JANE, "mails": [{"type": "a", "to": "j2@example.com"}, {"type": "b", "to": "j3@example.com"}]}, OMAR]
    assert _left(people, _email("j3@example.com")) == [OMAR]


DESKS = [{"name": "Paris desk", "email": "jane@example.com"}, {"name": "London desk", "email": "j2@example.com"}]
LABELLED = [{"name": "Work email", "email": "jane@example.com"}, {"name": "Home email", "email": "j2@example.com"}]


@pytest.mark.parametrize("answer, reason", [
    ({"full_name": "Jane Example", "emails": DESKS}, "one_person"),
    ({"name": "Jane Example", "emails": DESKS}, "one_person"),
    ({"name": "Jane", "emails": DESKS}, "one_person"),
    ({"name": "王小明", "emails": DESKS}, "one_person"),
    ({"profile": {"full_name": "Jane Example"}, "emails": DESKS}, "one_person"),
    ({"person": [{"full_name": "Jane Example"}], "emails": DESKS}, "one_person"),
    ([{"full_name": "Jane Example"}, {"emails": DESKS}], "one_person"),
    ({"data": [{"full_name": "Jane Example", "contact": {"emails": DESKS}}]}, "one_person"),
    ({"profile_full_name": "Jane Example", "emails": DESKS}, "one_person"),
    ({"person_full_name": "Jane Example", "emails": DESKS}, "one_person"),
    ({"given_name": "Jane", "family_name": "Example", "emails": DESKS}, "one_person"),
    ({"name": {"first": "Jane", "last": "Example"}, "emails": DESKS}, "one_person"),
    ({"name": {"full": "Jane Example"}, "emails": DESKS}, "one_person"),
    ({"account": {"full_name": "Jane Example"}, "emails": DESKS}, "one_person"),
    ({"emails": LABELLED}, "no_name"),
    ({"emails": [{"company_full_name": "Acme Widgets", "email": "jane@example.com"},
                 {"company_full_name": "Beta Widgets", "email": "j2@example.com"}]}, "no_name"),
    ({"emails": [{"name": "work", "email": "jane@example.com"}, {"name": "home", "email": "j2@example.com"}]},
     "no_name"),
    ({"emails": [{"display_name": "Work", "email": "jane@example.com"},
                 {"display_name": "Home", "email": "j2@example.com"}]}, "no_name"),
    ({"phones": [{"first_name": "Mobile", "email": "jane@example.com"},
                 {"first_name": "Office", "email": "j2@example.com"}]}, "no_name"),
    ({"emails": [{"full_name": "primary", "email": "jane@example.com"},
                 {"full_name": "other", "email": "j2@example.com"}]}, "no_name"),
    ({"experience": {"items": [{"name": "Acme Corp", "email": "jane@example.com"},
                               {"name": "Beta Corp", "email": "j2@example.com"}]}}, "no_name"),
])
def test_a_part_of_one_person_is_never_a_row(answer, reason):
    assert _why(answer, _email("jane@example.com")) == reason


OMAR_ROW = {"name": "Omar Sample", "email": "omar@sample.example", "linkedin_url": None}


@pytest.mark.parametrize("kept, kinds", [
    ({"name": "jane  EXAMPLE"}, ()),
    ({"first_name": "Jane", "last_name": "Example"}, ()),
    ({"surname": "Example", "called": "Jane"}, ()),
    ({"name": "Example, Jane"}, ()),
    ({"bio": "Met Jane Example in Paris"}, ()),
    ({"Jane Example": True}, ()),
    ({"mail": "jane@other.example"}, ("email",)),
    ({"jane@other.example": 1}, ("email",)),
    ({"url": "https://LinkedIn.com/IN/Jane-X9"}, ("linkedin",)),
    ({"who": "jane-x9"}, ("linkedin",)),
    ({"mobile": 4155550100}, ("phone",)),
    ({"code": 4155550100}, ()),
    ({"tel": "(0415) 555 0100"}, ("phone",)),
    ({"fax": "+1 415 555 0100"}, ("phone",)),
    ({"name": "J\u00e1n\u00e9 EX\u00c1MPLE"}, ()),
    ({"name": "Dr. Jane Example, PhD (she/her)"}, ()),
    ({"name": "Jane M. Example, PhD (she/her)"}, ()),
    ({"name": "Jane Quincy Example"}, ()),
    ({"first": "Jane Q.", "last": "Example"}, ()),
    ({"name": "Janet Example"}, ()),
    ({"name": "Ana Example", "city": "Jane"}, ()),
])
def test_an_identifier_of_the_removed_person_that_stays_withholds_the_answer_and_a_name_does_not(kept, kinds):
    """Two people may share a name; only an email, a phone or a LinkedIn profile is that person."""
    jane = {"name": "Jane Example", "email": "jane@example.com", "mail": "Jane@other.example",
            "linkedin_url": "https://www.linkedin.com/in/jane-x9", "phone": "4155550100"}
    removal = _remove({"people": [jane, OMAR_ROW], "extra": [kept, {"page": 2}]}, _email("jane@example.com"))
    assert (removal.reason, removal.left) == (("left_over", kinds) if kinds else ("", ()))


def test_another_row_with_the_same_name_is_kept():
    other = {"name": "Jane Example", "email": "jane@other.example"}
    assert _left([JANE, OMAR, other], _email("jane@example.com")) == [OMAR, other]
    short = [{"first_name": "Jane", "email": "jane@example.com"}, {"first_name": "Omar", "email": "o@sample.example"}]
    assert _left({"people": short, "note": "ask Jane"}, _email("jane@example.com"))["people"] == short[1:]


def test_the_same_name_does_not_hide_the_removed_persons_own_email():
    jane = {**JANE, "mail": "jane@other.example"}
    other = {"name": "Jane Example", "email": "jane@other.example"}
    assert _remove([jane, OMAR, other], _email("jane@example.com")).left == ("email",)


def test_a_headline_after_a_name_is_not_the_name():
    people = [{"name": f"{name} - Founder & CEO, Acme", "email": f"{name[:3]}@x.example"}
              for name in ("Jane Example", "Omar Sample")]
    assert _left(people, _email("jan@x.example")) == people[1:]
    same = {"name": "Jane Example", "email": None}
    assert _left([*people, same], _email("jan@x.example")) == [people[1], same]


def test_colleagues_may_share_a_company_a_place_and_a_job():
    def person(name):
        return {"full_name": name, "email": f"{name[:3]}@sample.example", "company": {"name": "Acme Widgets"},
                "city": {"name": "New York"}, "position": {"name": "Head of Sales"}}
    assert _left([person("Jane Example"), person("Omar Sample")], _email("jan@sample.example")) == [
        person("Omar Sample")]


EXECUTIVES = [{"name": "Jane Example", "title": "CEO"}, {"name": "Lin Third", "title": "CFO"}]


def test_case_1_the_same_name_in_a_second_list_stays():
    answer = {"people": [JANE, OMAR_ROW], "executives": EXECUTIVES}
    assert _left(answer, _email("jane@example.com")) == {"people": [OMAR_ROW], "executives": EXECUTIVES}


def test_case_2_the_listed_value_is_in_another_persons_row():
    people = [{**OMAR_ROW, "referred_by": JANE}, {**OMAR_ROW, "name": "Jane Example", "email": None}]
    assert _why(people, _email("jane@example.com")) == "other_person"
    assert _why([{**OMAR_ROW, "team": [JANE, LIN]}, OMAR_ROW], _email("jane@example.com")) == "other_person"
    same = {**OMAR_ROW, "name": "Jane Example", "email": None, "contact": {"first_name": "Jane", "email": "jane@example.com"}}
    assert _left([same, OMAR_ROW], _email("jane@example.com")) == [OMAR_ROW]


def test_case_3_a_profile_written_another_way():
    jane = {**JANE, "linkedin_url": "https://LinkedIn.com/IN/jane-x9"}
    nameless = {"name": "", "email": None, "linkedin_handle": "jane-x9"}
    assert _remove([jane, OMAR_ROW, nameless], _email("jane@example.com")).left == ("linkedin",)


FIRST = ("Ann", "Bob", "Cyd", "Dan", "Eve", "Fay", "Gus", "Hal", "Ida", "Jon")
LAST = ("Lee", "Ray", "Dow", "Fox", "Orr", "Poe", "Kim", "Roe", "Wu", "Zed")
ACME = {"id": 4155550188, "name": "Acme Corp", "logo": "https://img.example/1700000000123/4155550100.png",
        "revenue": 4155550000, "phone": "+1 212 555 0100", "email": "info@acme.example",
        "linkedin_url": "https://linkedin.com/company/acme"}


def _colleagues(shared: dict, *, phones: bool = True) -> dict:
    """Ten people at one company; their own phones differ only in the last group."""
    return {"results": [
        {"id": 900100200 + n * 7919, "name": f"{first} {last}", "email": f"{first.lower()}@acme.example",
         "linkedin_url": f"https://linkedin.com/in/{first.lower()}-{last.lower()}",
         "updated_at": "2026-11-02T10:15:00Z", "phone": f"+1 415 555 01{n:02d}" if phones else None, **shared}
        for n, (first, last) in enumerate(zip(FIRST, LAST))]}


@pytest.mark.parametrize("shared, skipped", [
    ({"company": ACME}, {"email": 1, "phone": 1}),
    ({"company_id": 4155550188, "company_phone": "+1 212 555 0100", "company_domain": "acme.example",
      "organization_logo": "https://img.example/4155550100.png"}, {"phone": 1}),
    ({"company": {"name": "Acme Corp"}, "location": {"id": 4155550123, "name": "San Jose"}}, {}),
    ({}, {}),
])
@pytest.mark.parametrize("phones", [True, False])
def test_colleagues_lose_only_the_listed_row(shared, skipped, phones):
    people = _colleagues(shared, phones=phones)
    for n, first in enumerate(FIRST):
        removal = _remove(people, _email(f"{first.lower()}@acme.example"))
        assert json.loads(removal.text) == {"results": people["results"][:n] + people["results"][n + 1:]}
        assert removal.skipped == skipped


def test_a_shared_phone_under_no_company_key_still_withholds():
    removal = _remove(_colleagues({"hq_phone": "+1 212 555 0100"}), _email("ann@acme.example"))
    assert removal.left == ("phone",)


@pytest.mark.parametrize("phone, kept", [("+1 415 555 0101", "4155550101"), ("+1 415 555 0101", "+1 (415) 555-0101")])
def test_a_removed_phone_is_found_written_another_way(phone, kept):
    people = _colleagues({}, phones=False)
    people["results"][0]["phone"] = phone.removeprefix("+1 ") if kept[0] != "+" else phone
    people["results"][3]["bio"] = f"or call {kept}"
    assert _remove(people, _email("ann@acme.example")).left == ("phone",)


def test_the_listed_value_is_searched_in_company_fields_too():
    people = [{**OMAR_ROW, "company": {"note": "founded by Jane Example"}}, {**JANE, "company": {}}]
    assert _left(people, _email("jane@example.com")) == people[:1]
    jane = {**JANE, "company": {"phone": "4155550100"}}
    people = [{**OMAR_ROW, "company": {"fax": "+1 415 555 0100"}}, {**jane, "company": {}}, jane]
    assert _why([*people, LIN], *(("phone", key) for key in keys_of_digits("4155550100"))) == "left_over"


@pytest.mark.parametrize("row", [
    {"updated": 1700000000}, {"phone_verified_at": 1700000000}, {"phone_verified_at": "15-01-2024"},
    {"span": "2019-2023"}, {"joined": "15.01.2024"}, {"id": 4155550100}, {"note": "revenue 250 000 000"},
    {"geo": "37.7749295 -122.4194155"}, {"lat": "+37.7749295"}, {"photo": "avatar@2x.png"},
    {"phones": [{"id": 4155550100, "number": None}]}, {"bio": "Joined 2019 2023, id 4155550100"},
])
def test_a_date_an_id_or_an_amount_that_rows_share_never_withholds(row):
    people = [{**JANE, **row}, {**OMAR_ROW, **row}, {"name": "Lin Third", "email": "lin@x.example", **row}]
    assert _left(people, _email("jane@example.com")) == people[1:]


@pytest.mark.parametrize("key, shared", [
    ("company_phone", True), ("companyPhone", True), ("organization_phone", True), ("place_phone", True),
    ("marketplace_phone", False), ("account_phone", False), ("accompanying_phone", False)])
def test_a_shared_field_is_known_by_a_whole_word_of_its_key(key, shared):
    people = [{**JANE, key: "+1 212 555 0100"}, {**OMAR_ROW, key: "+1 212 555 0100"}]
    removal = _remove(people, _email("jane@example.com"))
    assert (removal.left, removal.skipped) == (((), {"phone": 1}) if shared else (("phone",), {}))


def test_a_key_above_the_row_shares_nothing():
    people = [{**JANE, "phone": "+1 212 555 0100"}, {**OMAR_ROW, "phone": "+1 212 555 0100"}]
    assert _remove({"place": people}, _email("jane@example.com")).left == ("phone",)


@pytest.mark.parametrize("beside", ["org", "team", "university", "source", "publisher", "group"])
def test_a_name_beside_the_list_under_a_group_is_no_person(beside):
    assert _left({beside: {"name": "Growth Squad"}, "people": [JANE, OMAR]}, _email("jane@example.com"))
    assert _why({beside: {"full_name": "Ana Fourth"}, "people": [JANE, OMAR]},
                _email("jane@example.com")) == "one_person"


@pytest.mark.parametrize("path", [("company", "owner"), ("job", "recruiter"), ("location", "manager"),
                                  ("company", "advisor"), ("place", "owner")])
def test_another_person_under_a_company_a_job_or_a_place_is_another_person(path):
    first, second = path
    people = [{**OMAR_ROW, first: {"name": "Acme Corp", second: JANE}}, {**OMAR_ROW, "name": "Jane Example"}]
    assert _why(people, _email("jane@example.com")) == "other_person"
    people = [{**OMAR_ROW, first: {"name": "Acme Corp", "email": "jane@example.com"}}, {**OMAR_ROW, "name": "Lin Third",
                                                                                      "email": "l@x.example"}]
    assert _left(people, _email("jane@example.com")) == people[1:]


def _entity_row(first: str, entities: list | None = None) -> dict:
    """A search result that names its person only in a list of entities."""
    slug = f"{first.lower()}-example"
    person = {"id": f"https://people.example/{slug}", "type": "person", "version": 1,
              "properties": {"name": f"{first} Example", "firstName": first, "lastName": "Example",
                             "location": "Berlin, Germany",
                             "workHistory": [{"title": "Head of Sales", "company": {"name": "Acme Widgets"}}]}}
    return {"id": f"https://people.example/{slug}", "title": f"{first} Example",
            "url": f"https://www.linkedin.com/in/{slug}", "author": "Searchco",
            "image": "https://img.example/a.jpg", "entities": [person] if entities is None else entities}


def test_a_row_named_only_by_its_one_person_entity_is_a_person():
    results = [_entity_row(first) for first in ("Jane", "Omar", "Lin")]
    answer = {"requestId": "0" * 32, "results": results}
    assert _left(answer, ("linkedin", "omar-example")) == {"requestId": "0" * 32, "results": [results[0], results[2]]}


@pytest.mark.parametrize("change", [
    {"type": "organization"}, {"type": None}, {"kind": "person"}])
def test_an_entity_that_does_not_say_person_names_no_row(change):
    results = [_entity_row(first) for first in ("Jane", "Omar")]
    for row in results:
        row["entities"][0] = {key: value for key, value in row["entities"][0].items() if key != "type"} | change
    assert _why({"results": results}, ("linkedin", "omar-example")) == "no_name"


def test_the_type_of_an_entity_is_read_in_any_case():
    results = [_entity_row(first) for first in ("Jane", "Omar")]
    for row in results:
        row["entities"][0]["Type"] = row["entities"][0].pop("type").upper()
    assert _left({"results": results}, ("linkedin", "omar-example")) == {"results": results[:1]}


def test_a_list_of_two_people_entities_is_not_opened():
    results = [_entity_row(first) for first in ("Jane", "Omar")]
    for row in results:
        row["entities"] = row["entities"] * 2
    assert _why({"results": results}, ("linkedin", "omar-example")) == "no_name"


@pytest.mark.parametrize("key", ["employers", "company_people", "account_people", "organizations"])
def test_a_one_person_entity_under_a_company_or_an_account_field_names_no_row(key):
    results = [_entity_row(first) for first in ("Jane", "Omar")]
    for row in results:
        row[key] = row.pop("entities")
    assert _why({"results": results}, ("linkedin", "omar-example")) == "no_name"


def test_one_unnamed_persons_entries_with_a_named_source_are_withheld():
    """Without `type: person` the source's name would make each entry a person: one email would go and
    the other stay."""
    entries = [{"email": "jane@example.com", "sources": [{"name": "Acme Site"}]},
               {"email": "jane.private@example.org", "sources": [{"name": "Acme Site"}]}]
    assert _why({"emails": entries}, _email("jane@example.com")) == "no_name"


def _search_answer(*firsts: str) -> dict:
    """The example search answer's shape, its two people renamed and copied to one row per name."""
    example = json.loads((Path(answers.__file__).parents[2] / "catalog/examples/exa.people.search.json").read_text())
    rows = [row for row in example["results"] if isinstance(row, dict)]
    results = []
    for n, first in enumerate(firsts):
        text = json.dumps(rows[n % len(rows)])
        for old_first, old_last in (("Jane", "Doe"), ("John", "Smith")):
            text = (text.replace(f"{old_first.lower()}-{old_last.lower()}", f"{first.lower()}-sample")
                    .replace(f"{old_first} {old_last}", f"{first} Sample")
                    .replace(f'"{old_first}"', f'"{first}"').replace(f'"{old_last}"', '"Sample"'))
        results.append(json.loads(text.replace("example1", f"p{n}").replace("example2", f"p{n}")))
    return {**example, "results": results}


def test_the_example_search_answer_loses_only_the_listed_row():
    answer = _search_answer("Ana", "Ben", "Cyd")
    assert _left(answer, ("linkedin", "ben-sample-example")) == {**answer, "results": [answer["results"][0],
                                                                                answer["results"][2]]}


def _entries(*who: tuple[str, str]) -> dict:
    """One person's contact entries, each with a list of one person object under a key."""
    return {"emails": [{"value": value, key: [{"type": "person", "name": name}]}
                       for value, (key, name) in zip(("jane@acme.example", "jd@mail.example"), who)]}


@pytest.mark.parametrize("who, reason", [
    ((("verified_by", "Amy Poe"), ("verified_by", "Amy Poe")), "no_name"),
    ((("verified_by", "Amy Poe"), ("verified_by", "Tom Ray")), "no_name"),
    ((("person", "Jane Doe"), ("person", "Jane Doe")), "one_person"),
    ((("person", "Jane Doe"), ("person", "Doe, Jane")), "one_person"),
])
def test_entries_named_only_by_a_side_person_or_all_by_one_subject_are_withheld(who, reason):
    assert _why(_entries(*who), _email("jane@acme.example")) == reason


def test_rows_with_different_subjects_are_cut():
    answer = _entries(("person", "Jane Doe"), ("person", "Omar Sample"))
    assert _left(answer, _email("jane@acme.example")) == {"emails": answer["emails"][1:]}


@pytest.mark.parametrize("key", ["home_page_email", "homePageEmail", "homepage_email", "home_page_mail",
                                 "home_page_emails", "home_page_email_address"])
def test_colleagues_share_a_home_page_email(key):
    people = [{**person, key: "info@acme.example"} for person in (JANE, OMAR, LIN)]
    removal = _remove(people, _email("jane@example.com"))
    assert json.loads(removal.text) == people[1:] and removal.skipped == {"email": 1}


@pytest.mark.parametrize("key", ["home_page_email", "homePageEmail"])
def test_the_listed_value_in_a_home_page_email_field_is_still_found(key):
    assert _why([JANE, {**OMAR, key: "jane@example.com"}], _email("jane@example.com")) == "every_row"
    assert _left([JANE, {**OMAR, key: "jane@example.com"}, LIN], _email("jane@example.com")) == [LIN]
    answer = {"people": [JANE, OMAR], "site": {key: "jane@example.com"}}
    assert _why(answer, _email("jane@example.com")) == "no_row"


@pytest.mark.parametrize("key", ["home_email", "homeEmail", "home_phone", "page_email", "personal_email_homepage_url",
                                 "home_mail_page_count"])
def test_a_home_email_is_the_persons_own(key):
    value = "+1 415 555 0177" if "phone" in key else "jane.home@example.org"
    people = [{**JANE, key: value}, OMAR, {**LIN, "other": value}]
    assert _remove(people, _email("jane@example.com")).left == ("phone" if "phone" in key else "email",)


@pytest.mark.parametrize("answer, own, every", [
    ({"company_email": "info@acme.example", "home_page_email": "hello@acme.example", "email": "jane@example.com"},
     {("email", "jane@example.com")},
     {("email", "jane@example.com"), ("email", "info@acme.example"), ("email", "hello@acme.example")}),
    ({"company": {"phone": "+1 212 555 0100"}, "homePageEmail": "hello@acme.example"}, set(),
     {("phone", "12125550100"), ("email", "hello@acme.example")}),
])
def test_a_rehearsal_never_picks_a_value_colleagues_share(answer, own, every):
    assert answers.sure_identifiers(json.dumps([answer]), own_only=True) == own
    assert every <= answers.sure_identifiers(json.dumps([answer]))


def _employee(first: str) -> dict:
    return {"full_name": f"{first} Example", "email": f"{first.lower()}@acme.example",
            "company_email": "info@acme.example"}


@pytest.mark.parametrize("answer, picked", [
    ({"company": {"name": "Acme Widgets", "company_email": "hello@acme.example",
                  "employees": [_employee("Jane"), _employee("Omar")]}},
     {("email", "jane@acme.example"), ("email", "omar@acme.example")}),
    ({"company": {"emails": ["jane@acme.example", "omar@acme.example"]}},
     {("email", "jane@acme.example"), ("email", "omar@acme.example")}),
    ({"company": {"offices": [{"name": city, "company_phone": "+1 212 555 0100",
                               "staff": [_employee("Jane"), _employee("Omar")]} for city in ("Paris", "Rome")]}},
     {("email", "jane@acme.example"), ("email", "omar@acme.example")}),
    ({"employees": [{**_employee(first), "company": {"emails": ["info@acme.example", "sales@acme.example"]}}
                    for first in ("Jane", "Omar")]},
     {("email", "jane@acme.example"), ("email", "omar@acme.example")}),
    ({"company_email": "info@acme.example"}, set()),
    ({"company": {"email": "info@acme.example"}}, set()),
])
def test_a_rehearsal_judges_a_shared_field_inside_the_row(answer, picked):
    assert answers.sure_identifiers(json.dumps(answer), own_only=True) == picked


COMPANY_EMAILS = {"emails": ["jane@acme.example", "omar@acme.example", "info@acme.example"],
                  "valid_emails": ["jane@acme.example", "omar@acme.example"], "count": 3}


def _from_list(value, *listed: tuple[str, str], plain_lists: bool = True) -> answers.Removal:
    return answers.remove(_text(value), frozenset(), lambda kind, norm: (kind, norm) in listed, keys_of_digits,
                          plain_lists=plain_lists)


def test_a_company_tools_plain_list_loses_only_the_listed_value():
    removal = _from_list(COMPANY_EMAILS, _email("jane@acme.example"))
    assert json.loads(removal.text) == {"emails": ["omar@acme.example", "info@acme.example"],
                                        "valid_emails": ["omar@acme.example"], "count": 3}
    assert (removal.values, removal.rows) == (2, 0)
    phones = {"phones": ["+1 415 555 0100", "+1 415 555 0101"]}
    listed = [("phone", key) for key in keys_of_digits("14155550100")]
    assert json.loads(_from_list(phones, *listed).text) == {"phones": ["+1 415 555 0101"]}


def test_without_the_switch_a_plain_list_is_withheld():
    assert _from_list(COMPANY_EMAILS, _email("jane@acme.example"), plain_lists=False).reason == "no_row"
    assert _from_list({"emails": ["jane@example.com", "jane.private@example.org"]}, _email("jane@example.com"),
                      plain_lists=False).reason == "no_row"


@pytest.mark.parametrize("answer, reason", [
    ({**COMPANY_EMAILS, "name": "Jane Example"}, "no_row"),
    ({**COMPANY_EMAILS, "contact": {"first_name": "Jane", "last_name": "Example"}}, "no_row"),
    ({**COMPANY_EMAILS, "staff": [{"full_name": "Lin Third"}, {"full_name": "Ana Fourth"}]}, "no_row"),
    ({**COMPANY_EMAILS, "seen": "jane@acme.example"}, "no_row"),
    ({"emails": ["jane@acme.example", 7]}, "no_row"),
    ({"people": [{"name": "Jane Example", "emails": ["jane@acme.example"]},
                 {"name": "Omar Example", "emails": ["omar@acme.example"]}]}, ""),
])
def test_a_plain_list_in_an_answer_that_names_someone_or_holds_the_value_elsewhere_is_ruled_as_before(
        answer, reason):
    before = _from_list(answer, _email("jane@acme.example"), plain_lists=False)
    after = _from_list(answer, _email("jane@acme.example"))
    assert after == before and before.reason == reason and after.values == 0


@pytest.mark.parametrize("answer", [
    {"rows": [["jane@acme.example", "+14155550100"], ["bob@acme.example", "+14155550101"]]},
    {"columns": ["email", "phone"], "rows": [["jane@acme.example", "+14155550100"],
                                             ["bob@acme.example", "+14155550101"]]},
    [["jane@acme.example", "+14155550100"], ["bob@acme.example", "+14155550101"]],
])
def test_a_list_of_plain_strings_inside_a_list_is_a_record_not_a_list_of_values(answer):
    before = _from_list(answer, _email("jane@acme.example"), plain_lists=False)
    assert _from_list(answer, _email("jane@acme.example")) == before and before.reason == "no_row"


@pytest.mark.parametrize("answer", [
    {"emails": ["jane@acme.example"], "count": 1},
    {**COMPANY_EMAILS, "valid_emails": ["jane@acme.example"]},
])
def test_a_plain_list_the_cut_would_empty_is_withheld(answer):
    assert _from_list(answer, _email("jane@acme.example")).reason == "every_row"


def test_a_listed_value_in_a_key_beside_a_plain_list_withholds():
    answer = {**COMPANY_EMAILS, "by_email": {"jane@acme.example": 1}}
    assert _from_list(answer, _email("jane@acme.example")).reason == "no_row"


def test_a_scan_that_takes_too_much_work_withholds(monkeypatch):
    people = [JANE, OMAR]
    assert _left(people, _email("jane@example.com")) == [OMAR]
    monkeypatch.setattr(answers, "WORK_MAX", 10)
    assert _why(people, _email("jane@example.com")) == "too_much_work"


def test_a_nameless_row_with_the_removed_persons_email_withholds():
    data = [{**JANE, "linkedin_url": "https://linkedin.com/in/janedoe"}, OMAR_ROW,
            {**OMAR_ROW, "name": "", "email": "j@x.example"}]
    data[0] = {**data[0], "email": "j@x.example"}
    assert _remove(data, ("linkedin", "janedoe")).left == ("email",)


def test_case_5_is_a_known_limit():
    """Nothing in the removed entry ties it to the person in the other list. This test says what
    happens, not what should."""
    people = [{"full_name": "Jane Example", "age": 1}, {"full_name": "Omar Sample", "age": 2}]
    emails = [{"name": "Paris desk", "email": "x1@example.com"}, {"name": "Rome desk", "email": "x2@example.com"}]
    assert _left({"people": people, "emails": emails}, _email("x1@example.com")) == {
        "people": people, "emails": emails[1:]}


@pytest.mark.parametrize("depth", [41, 900, 100_000])
def test_case_6_an_answer_nested_too_deep_is_withheld(depth):
    text = '{"a":' * depth + json.dumps([JANE, OMAR]) + "}" * depth
    assert _why(text, _email("jane@example.com")) == "too_deep"
    assert _email("jane@example.com") in answers.identifiers(text)
    assert _why(text, _email("nobody@example.com")) == "too_deep"


def test_one_person_with_two_phones_is_withheld():
    person = {"full_name": "Jane Example",
              "phones": [{"type": "mobile", "number": PHONE}, {"type": "work", "number": "4155550199"}]}
    assert _why(person, ("phone", PHONE)) == "one_person"


@pytest.mark.parametrize("answer, reason", [
    ({"by_email": {"jane@example.com": "valid", "omar@example.com": "valid"}}, "no_row"),
    ({"emails": ["jane@example.com", "omar@example.com"]}, "no_row"),
    ({"people": [JANE]}, "no_row"),
    ("jane@example.com and omar@example.com", "no_row"),
    ({"people": json.dumps([JANE, OMAR])}, "no_row"),
    ({"people": [JANE, {"page": 2}]}, "no_row"),
    ({"people": [JANE, {**OMAR, "email": "jane@example.com"}]}, "every_row"),
])
def test_an_answer_with_no_sure_row_is_withheld(answer, reason):
    assert _why(answer, _email("jane@example.com")) == reason


def test_one_value_with_no_row_withholds_the_whole_answer():
    assert _why({"people": [JANE, OMAR], "seen": "jane@example.com"}, _email("jane@example.com")) == "no_row"


@pytest.mark.parametrize("text", [
    '{"people": [%s, %s], "people": []}',
    '{"people": [%s, %s], "people": [], "total": 2}',
])
def test_a_repeated_key_on_the_path_is_withheld(text):
    assert _why(text % (json.dumps(JANE), json.dumps(OMAR)), _email("jane@example.com")) == "repeated_key"


def test_a_repeated_key_inside_the_row_is_withheld():
    text = '[{"name": "Jane Example", "email": "jane@example.com", "email": "x@example.com"}, %s]' % json.dumps(OMAR)
    assert _why(text, _email("jane@example.com")) == "repeated_key"


def test_a_similar_people_list_in_an_unnamed_profile_loses_one_row():
    profile = {"headline": "Engineer", "email": "ana@example.com", "similar_people": [JANE, OMAR]}
    assert _left(profile, _email("jane@example.com")) == {**profile, "similar_people": [OMAR]}


def test_a_similar_people_list_in_a_named_profile_is_withheld():
    """The list cannot be told from the named person's own contact entries."""
    profile = {"full_name": "Ana Example", "similar_people": [JANE, OMAR]}
    assert _why(profile, _email("jane@example.com")) == "one_person"


def test_every_kept_byte_is_unchanged():
    row = '{"name": "Jane Example", "email": "jane@example.com"}'
    before = '{ "total" : 1.50,\n\t"id":12345678901234567890123, "people":[\n  {"name":"Z\\u00e9 \\/ Example" , "n":1e400},\n  '
    after = '{"name":"Omar Example","email":"omar@example.com" }\n] ,"next" : null}\n'
    text = before + row + " ,  " + after
    assert _remove(text, _email("jane@example.com")).text == before + after


def test_possible_phones_the_reading_skips_are_counted_by_field_category():
    text = json.dumps({"rows": [{"company_id": 4155550100, "photo_url": "https://img.example/4155550101.jpg",
                                 "phone": "4155550102", "blob": "4155550103", "created_at": 4155550104},
                                {"company_id": 4155550100, "blob": "12345"}],
                       "list": [], "jane@example.com": "4155550105"})
    assert answers.skipped_phones(text, lambda digits: len(digits) == 10) == {
        "id": 1, "url": 1, "date": 1, "other": 2}
    assert answers.skipped_phones(text, lambda digits: False) == {}
    assert answers.skipped_phones("[4155550100, 4155550101, 4155550102]", lambda digits: True, most=2) == {
        "none": 2, "not_tried": 1}
    many = json.dumps({"x": "https://img.example/4155550100/4155550101/4155550102"})
    tried = []
    assert answers.skipped_phones(many, lambda digits: bool(tried.append(digits)), most=2) == {"not_tried": 1}
    assert len(tried) == 2


@pytest.mark.parametrize("answer, picked", [
    ({"photo": "avatar@2x.png"}, set()),
    ({"link": "//host.example/verify/jane@example.com"}, {("email", "jane@example.com")}),
    ({"when": "15-01-2024", "span": "2019-2023", "code": "8400-2912", "bio": "since 2019 2023"}, set()),
    ({"uuid": "12345678-1234-1234-1234-123456789012"}, set()),
    ({"phones": [{"id": 4155550100, "updated_at": "15-01-2024", "number": "4155550101"}]},
     {("phone", "4155550101")}),
    ({"linkedin_status": "active", "linkedin_handle": "jane-doe"}, {("linkedin", "jane-doe")}),
    ("call 4155550100 or jane@example.com", {("email", "jane@example.com")}),
])
def test_only_what_surely_names_a_person_is_picked_for_a_rehearsal(answer, picked):
    assert answers.sure_identifiers(_text(answer)) == picked


# --- the work grows with the answer, not faster. Counted in function calls, which machine load does
# not change; a step that is quadratic would do about four times the work on twice the answer.

def _work(run) -> int:
    calls = 0

    def count(*_) -> None:
        nonlocal calls
        calls += 1

    sys.setprofile(count)
    try:
        run()
    finally:
        sys.setprofile(None)
    return calls


def _person(n: int) -> dict:
    return {"id": 10_000_000_000 + n, "full_name": f"Person{n} Example", "headline": "Head of Sales at Acme",
            "email": f"person{n}@example.com", "linkedin_url": f"https://www.linkedin.com/in/person-{n}",
            "phones": [{"type": "mobile", "number": f"+1 415 {n % 900 + 100} {n % 9000 + 1000}"}],
            "photo_url": f"https://img.example/{n:012d}/photo.jpg", "created_at": "2026-12-03T10:15:00Z",
            "company": {"id": 9_000_000 + n, "name": "Acme Widgets", "employees": 250, "city": "Paris"}}


LARGE = {
    "people": lambda n: [_person(i) for i in range(n)],
    "one value in many lists": lambda n: {f"team{i}": [JANE, OMAR] for i in range(n)},
    "one value in many rows": lambda n: [{"full_name": f"P{i} Q{i}", "email": "jane@example.com"}
                                         for i in range(n)] + [OMAR],
    "distinct phones": lambda n: {"phones": [f"+33 (0)6 {i:08d} 12" for i in range(n)], "people": [JANE, OMAR]},
    "one row of listed fields": lambda n: [{"name": "Jane Example", "c": {f"f{i}": {"v": "jane@example.com"}
                                                                        for i in range(n)}}, {"name": "Omar S", "c": 1}],
    "wide object": lambda n: {"people": [JANE, OMAR], **{f"k{i}": {"size": f"N{i} M{i}"} for i in range(n)}},
}


@pytest.mark.parametrize("name", sorted(LARGE))
def test_the_work_grows_with_the_answer(name):
    def run(n):
        text = json.dumps(LARGE[name](n))
        listed = _email("jane@example.com" if name != "people" else "person7@example.com")
        return _work(lambda: _remove(text, listed))
    run(800)  # fills the cache of phone runs, so both sizes below read from it
    assert run(800) < 2.6 * run(400)


@pytest.mark.parametrize("answer, found", [
    ({"jane@example.com": {"valid": True}}, ("email", "jane@example.com")),
    ({"results": {"by_email": {"jane@example.com": 1}}}, ("email", "jane@example.com")),
    ({"phones": {"+1 415 555 0100": "mobile"}}, ("phone", "14155550100")),
    ({"https://www.linkedin.com/in/jane-example/": {"age": 1}}, ("linkedin", "jane-example")),
])
def test_an_objects_key_is_read_as_a_value(answer, found):
    assert found in answers.identifiers(_text(answer))


def test_a_key_is_a_sure_identifier_of_its_row():
    answer = [{"full_name": "Jane Example", "emails": {"jane@example.com": "work"}},
              {"full_name": "Omar Example", "emails": {"omar@example.com": "work"}}]
    assert ("email", "jane@example.com") in answers.sure_identifiers(_text(answer), own_only=True)


def test_a_row_holding_the_listed_value_as_a_key_is_cut():
    answer = [{"full_name": "Jane Example", "emails": {"jane@example.com": "work"}},
              {"full_name": "Omar Example", "emails": {"omar@example.com": "work"}}]
    assert _left(answer, _email("jane@example.com")) == answer[1:]


@pytest.mark.parametrize("key, listed", [
    (lambda first: f"https://www.linkedin.com/in/{first.lower()}-example", ("linkedin", "jane-example")),
    (lambda first: f"{first.lower()}@example.com", _email("jane@example.com")),
    (lambda first: {"Jane": "+1 415 555 0100", "Omar": "+1 415 555 0199", "Lin": "+1 415 555 0142"}[first],
     ("phone", PHONE)),
])
def test_an_object_keyed_by_identifiers_is_a_list_of_rows(key, listed):
    rows = {key(first): {"full_name": f"{first} Example", "title": "Engineer"} for first in ("Jane", "Omar", "Lin")}
    removal = _remove(rows, *([listed] if listed[0] != "phone" else [("phone", k) for k in keys_of_digits("14155550100")]))
    assert removal.rows == 1 and json.loads(removal.text) == {k: v for k, v in rows.items() if v["full_name"] != "Jane Example"}


@pytest.mark.parametrize("keys", [
    ("12345678", "23456789"),
    ("2023-05-01", "2024-05-01"),
    ("4155550100", "4155550199"),
])
def test_an_object_keyed_by_ids_or_dates_is_no_list_of_rows(keys):
    answer = {"history": {keys[0]: {"full_name": "Jane Example", "email": "jane@example.com"},
                          keys[1]: {"full_name": "Jane Example", "email": "jane@new.example"}}}
    assert _why(answer, _email("jane@example.com")) == "no_row"


def test_an_object_of_rows_inside_an_answer_is_cut():
    rows = {f"https://www.linkedin.com/in/{first.lower()}-example": {"full_name": f"{first} Example"}
            for first in ("Jane", "Omar")}
    answer = {"status": 200, "profiles": rows}
    assert _left(answer, ("linkedin", "jane-example")) == {
        "status": 200, "profiles": {k: v for k, v in rows.items() if "omar" in k}}
    assert _why({"full_name": "Jane Example", "profiles": rows}, ("linkedin", "jane-example")) == "one_person"


def test_the_last_member_of_an_object_is_cut_cleanly():
    rows = {f"{first.lower()}@example.com": {"full_name": f"{first} Example"} for first in ("Omar", "Jane")}
    text = json.dumps(rows, indent=2)
    removal = _remove(text, _email("jane@example.com"))
    assert json.loads(removal.text) == {"omar@example.com": {"full_name": "Omar Example"}}


def test_an_object_keyed_by_identifiers_every_one_listed_is_withheld():
    rows = {f"{first.lower()}@example.com": {"full_name": f"{first} Example"} for first in ("Jane", "Omar")}
    assert _why(rows, _email("jane@example.com"), _email("omar@example.com")) == "every_row"


def test_a_long_key_is_read_in_time():
    import time
    start = time.perf_counter()
    _remove({"a@" * 64_000: {"full_name": "Jane Example"}, "jane@example.com": {"full_name": "Jane Example"}},
            _email("jane@example.com"))
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize("fields", [
    {"profile_full_name": "Jane Example"},
    {"contact_full_name": "Jane Example"},
    {"contact_first_name": "Jane", "contact_last_name": "Example"},
])
def test_a_name_key_with_a_prefix_names_the_row(fields):
    answer = [{**fields, "email": "jane@example.com"},
              {**{k: v.replace("Jane", "Omar") for k, v in fields.items()}, "email": "omar@example.com"}]
    assert _left(answer, _email("jane@example.com")) == answer[1:]


@pytest.mark.parametrize("row, other", [
    ({"value": "jane@example.com", "first_name": None, "last_name": None},
     {"value": "omar@example.com", "first_name": "Omar", "last_name": "Example"}),
    ({"email": "jane@example.com", "name": "Jane"}, OMAR),
    ({"email": "jane@example.com", "name": "王小明"}, OMAR),
])
def test_a_nameless_row_in_a_list_that_names_people_is_cut(row, other):
    third = {key: value.replace("Omar", "Lin").replace("omar", "lin") if isinstance(value, str) else value
             for key, value in other.items()}
    answer = {"emails": [row, other, third]}
    assert _left(answer, _email("jane@example.com")) == {"emails": [other, third]}


@pytest.mark.parametrize("answer", [
    {"data": {"emails": [{"address": "jane@example.com", "type": "personal"},
                         {"address": "jane.doe@corp.example", "type": "work", "full_name": "Jane Doe"}]}},
    {"emails": [{"email": "jane@example.com"}, {"email": "o@example.com", "name": "Acme Widgets"}]},
    {"emails": [{"email": "jane@example.com"}, {"email": "j2@example.com", "full_name": "Jane Doe"},
                {"email": "j3@example.com", "full_name": "Jane Doe"}]},
])
def test_a_nameless_row_beside_one_named_person_is_withheld(answer):
    assert _why(answer, _email("jane@example.com")) == "no_name"


def test_rows_that_all_name_the_listed_person_are_one_person():
    answer = {"people": [JANE, {**JANE, "email": "j2@example.com"}]}
    assert _why(answer, _email("jane@example.com"), _email("j2@example.com")) == "one_person"


@pytest.mark.parametrize("key", [
    "company_display_name", "org_full_name", "page_display_name", "account_display_name",
    "channel_display_name", "companyFullName", "legal_full_name", "owner_full_name", "primary_display_name",
    "customer_display_name", "creator_display_name", "preferred_display_name", "lead_owner_full_name",
    "企业_full_name",
])
def test_a_company_or_page_name_key_names_no_person(key):
    answer = [{key: "Acme Pty Ltd", "email": "jane@example.com"}, {key: "Beta Pty Ltd", "email": "omar@example.com"}]
    assert _why(answer, _email("jane@example.com")) == "no_name"


def test_a_name_inside_a_company_object_names_no_person():
    row = {"company": {"display_name": "Acme Widgets"}}
    answer = [{**row, "email": "jane@example.com"}, {**row, "email": "omar@example.com"}]
    assert _why(answer, _email("jane@example.com")) == "no_name"


def test_a_numeric_id_key_is_no_phone():
    answer = {"by_id": {"4155550100": {"full_name": "Jane Example"}, "4155550199": {"full_name": "Omar Example"}}}
    assert not any(kind == "phone" for kind, _ in answers.sure_identifiers(_text(answer), own_only=True))
    assert _remove(answer, ("phone", PHONE)).text == _text(answer)


def test_skipped_phones_counts_values_not_keys():
    answer = {"by_id": {str(4155550000 + n): n for n in range(1500)}, "note": "4155550100"}
    assert answers.skipped_phones(_text(answer), lambda digits: True)["not_tried"] == 0


_KEY_PARTS = ["jane", "example", ".com", "@", "＠", "/in/", "/IN/", "in/", "linkedin", "4155550100", "415 555 0100",
              "+1", "٤١٥", "４１５", "12", "-", " ", "\\u0040", "\\/", "%40", "&#64;", "{", "[", "\"", ":", "_", "x",
              "%2540", "%2F", "%2f", "&#x40;", "&commat;", "&#47;", "&sol;", "é", "e\u0301", "xn--", "%C3%A9"]


def test_a_skipped_key_never_holds_an_identifier():
    """Every key the filter skips is run through the full readers. A reader taught a new spelling
    (`%40`, `&#64;`, a %-coded LinkedIn URL) makes this fail until `key_may_name` lets it through."""
    import random
    from treg.domain.suppression import key_may_name
    from treg.domain.suppression import identifiers as read
    from treg.domain.suppression.jsonvalues import unescape
    pick = random.Random(7)
    keys = ["".join(pick.choices(_KEY_PARTS, k=pick.randint(1, 6))) for _ in range(20_000)]
    skipped = [key for key in keys if not key_may_name(key)]
    assert len(skipped) > 1_000
    for key in skipped:
        assert not read(unescape(key), slug=False), key
        for keys_above in ((), ("phone",)):
            reader = answers._Reader(frozenset(), True)
            assert not reader.read([((*keys_above, answers._KEY), key)]), key



@pytest.mark.parametrize("written", ["jane.doe%40example.com", "jane.doe&#64;example.com", "jane.doe%2540example.com",
                                     "jane.doe&#x40example.com", "jane.doe%2Bwork@example.com", "jane.doe@example%2Ecom",
                                     "jane.doe&amp;#64;example.com", "jane.doe%25252540example.com"])
def test_an_encoded_email_in_an_answer_is_cut(written):
    answer = [{"full_name": "Jane Example", "email": written}, {"full_name": "Omar Example", "email": "omar@example.com"}]
    assert _left(answer, _email("jane.doe@example.com")) == answer[1:]
    assert _email("jane.doe@example.com") in answers.sure_identifiers(_text(answer), own_only=True)


def test_an_encoded_profile_url_in_an_answer_is_cut():
    answer = [{"full_name": "Jane Example", "url": "https%3A%2F%2Fwww.linkedin.com%2Fin%2Fjane-example"},
              {"full_name": "Omar Example", "url": "https%3A%2F%2Fwww.linkedin.com%2Fin%2Fomar-example"}]
    assert _left(answer, ("linkedin", "jane-example")) == answer[1:]


@pytest.mark.parametrize("written", ["linkedin.com%2Fin/jane-example", "linkedin.com/%69n/jane-example"])
def test_a_profile_url_with_one_encoded_part_in_an_answer_is_cut(written):
    answer = [{"full_name": "Jane Example", "url": written}, {"full_name": "Omar Example", "url": "linkedin.com/in/omar-example"}]
    assert _left(answer, ("linkedin", "jane-example")) == answer[1:]


@pytest.mark.parametrize("written", ["%2B14155550100", "&#43;14155550100"])
def test_an_encoded_plus_phone_under_a_plain_key_is_cut(written):
    answer = [{"full_name": "Jane Example", "note": written}, {"full_name": "Omar Example", "note": "met at a fair"}]
    assert _left(answer, ("phone", "14155550100")) == answer[1:]


def test_an_encoded_key_is_read():
    answer = {"jane.doe%40example.com": {"full_name": "Jane Example"}, "omar%40example.com": {"full_name": "Omar Example"}}
    assert _email("jane.doe@example.com") in answers.identifiers(_text(answer))
    assert _left(answer, _email("jane.doe@example.com")) == {"omar%40example.com": {"full_name": "Omar Example"}}


_PHONE_LISTED = tuple(("phone", k) for k in keys_of_digits("14155550100"))


@pytest.mark.parametrize("jane, others, listed", [
    ("Jane@Example.COM", ("omar@example.com", "lin@example.com"), (_email("jane@example.com"),)),
    ("jane%40example.com", ("omar%40example.com", "lin%40example.com"), (_email("jane@example.com"),)),
    ("jane&#64;example.com", ("omar&#64;example.com", "lin&#64;example.com"), (_email("jane@example.com"),)),
    ("https://www.linkedin.com/in/jane-example/?trk=public", ("https://www.linkedin.com/in/omar-example/",
                                                             "linkedin.com/in/lin-example"), (("linkedin", "jane-example"),)),
    ("HTTPS://WWW.LINKEDIN.COM/IN/Jane-Example", ("https://linkedin.com/in/omar-example",
                                                  "https://linkedin.com/in/lin-example"), (("linkedin", "jane-example"),)),
    ("https%3A%2F%2Fwww.linkedin.com%2Fin%2Fjane-example", ("https%3A%2F%2Fwww.linkedin.com%2Fin%2Fomar-example",
                                                            "https%3A%2F%2Fwww.linkedin.com%2Fin%2Flin-example"),
     (("linkedin", "jane-example"),)),
    ("(415) 555-0100", ("(415) 555-0199", "(415) 555-0142"), _PHONE_LISTED),
    ("+1-415-555-0100", ("+1-415-555-0199", "+1-415-555-0142"), _PHONE_LISTED),
    ("1-415-555-0100", ("1-415-555-0199", "1-415-555-0142"), _PHONE_LISTED),
    ("415.555.0100", ("415.555.0199", "415.555.0142"), _PHONE_LISTED),
    ("+14155550100", ("+14155550199", "+14155550142"), _PHONE_LISTED),
])
def test_a_key_in_another_spelling_cuts_only_its_member(jane, others, listed):
    rows = {key: {"full_name": f"{first} Example", "title": "Engineer"}
            for key, first in zip((jane, *others), ("Jane", "Omar", "Lin"))}
    text = json.dumps({"status": 200, "data": rows})
    removal = _remove(text, *listed)
    assert removal.rows == 1, removal
    assert removal.text == json.dumps({"status": 200, "data": {k: v for k, v in rows.items() if k != jane}})


@pytest.mark.parametrize("answer", [
    {"jane@example.com": {"status": "valid"}},
    {"output": {"jane@example.com": {"status": "valid"}}},
    {"jane@example.com": {"full_name": "Jane Example"}, "omar@example.com": {"page": 1, "items": [], "total": 0}},
    {"jane@example.com": {"full_name": "Jane Example"}, "omar@example.com": "valid", "lin@example.com": 3},
    {"jane@example.com": {"full_name": "Jane Example"}, "results": {"full_name": "Omar Example"}},
])
def test_a_listed_key_with_no_row_or_among_mixed_members_is_withheld(answer):
    assert _remove(answer, _email("jane@example.com")).text is None


def test_a_map_inside_a_map_keyed_by_identifiers_is_cut_with_its_outer_member():
    answer = {"teams": {"t1": {f"{first.lower()}@example.com": {
        "full_name": f"{first} Example", "phones": {f"+1 415 555 01{n:02d}": "mobile"},
        "profiles": {f"https://www.linkedin.com/in/{first.lower()}-example": {"followers": n}}}
        for n, first in enumerate(("Jane", "Omar", "Lin"))}}}
    for listed in [(_email("jane@example.com"),), (("linkedin", "jane-example"),), _PHONE_LISTED]:
        left = _left(answer, *listed)
        assert list(left["teams"]["t1"]) == ["omar@example.com", "lin@example.com"], listed


def _contactout_profile(first: str, n: int) -> dict:
    return {"url": f"https://linkedin.com/in/{first.lower()}-example",
            "full_name": f"{first} Example", "headline": "Engineer at Example Co",
            "company": {"name": "Example Co", "domain": "example.com"},
            "contact_info": {"emails": [f"{first.lower()}@example.com"], "work_emails": [],
                             "phones": [f"+1 415 555 01{n:02d}"]},
            "experience": [{"title": "Engineer", "company_name": "Example Co", "start_date_year": 2020 + n}]}


@pytest.mark.parametrize("indent", [None, 2])
@pytest.mark.parametrize("listed", [("linkedin", "omar-example"), _email("omar@example.com")])
def test_a_map_of_profiles_keyed_by_url_cuts_only_the_listed_member(indent, listed):
    profiles = {f"https://www.linkedin.com/in/{first.lower()}-example": _contactout_profile(first, n)
                for n, first in enumerate(("Jane", "Omar", "Lin"))}
    text = json.dumps({"status_code": 200, "profiles": profiles, "metadata": {"page": 1, "total_results": 3}},
                      indent=indent)
    removal = _remove(text, listed)
    assert removal.rows == 1, removal
    kept = {k: v for k, v in profiles.items() if "omar" not in k}
    assert removal.text == json.dumps({"status_code": 200, "profiles": kept, "metadata": {"page": 1, "total_results": 3}},
                                      indent=indent)


@pytest.mark.parametrize("written", ["jané@exämple.com", "jane@xn--exmple-cua.com"])
def test_an_email_outside_ascii_in_an_answer_is_cut(written):
    answer = [{"full_name": "Jane Example", "email": written}, {"full_name": "Omar Example", "email": "omar@example.com"}]
    listed = ("email", "jané@xn--exmple-cua.com") if "é" in written else ("email", "jane@xn--exmple-cua.com")
    assert _left(answer, listed) == answer[1:]
