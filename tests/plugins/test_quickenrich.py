"""QuickEnrich's miss, hold and settle plugins."""

from __future__ import annotations

import pytest

from treg.domain.plugins import Answer, Request, quickenrich


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=b"", body=body)


def _request(**query: object) -> Request:
    return Request(method="GET", query=query, body=None)


@pytest.mark.parametrize("plugin,name", [
    (quickenrich.no_email, "email"), (quickenrich.no_phone, "employee_phone"),
    (quickenrich.no_name, "first_name"), (quickenrich.no_name, "last_name"),
])
@pytest.mark.parametrize("value,missed", [
    ("found", False), ("", True), (" ", True), ("N/A", True), ("null", True), ("None", True), (None, True), (7, True),
])
def test_a_miss_reads_quickenrich_s_words_for_no_value(plugin, name, value, missed):
    assert plugin(None, _answer({"data": {name: value}})) is missed


@pytest.mark.parametrize("body", [None, [], {}, {"data": None}, {"data": []}, {"data": {}}])
def test_an_answer_without_a_record_is_a_miss(body):
    assert quickenrich.no_email(None, _answer(body)) is True
    assert quickenrich.no_phone(None, _answer(body)) is True
    assert quickenrich.no_name(None, _answer(body)) is True


@pytest.mark.parametrize("email,meta,credits", [
    ("N/A", {"credits_used": 1}, 0), ("a@example.com", {"credits_used": 1}, 1),
    ("a@example.com", {"credits_used": 0}, 0), ("a@example.com", {}, None),
])
def test_email_credits_never_bill_a_phone_only_answer(email, meta, credits):
    answer = _answer({"data": {"email": email, "employee_phone": "+1 555"}, "meta": meta})
    assert quickenrich.email_credits(_request(), answer) == credits


@pytest.mark.parametrize("query,held", [({}, 1), ({"title": ""}, 1), ({"title": "CEO"}, 20)])
def test_a_title_search_holds_its_whole_page(query, held):
    assert quickenrich.domain_credits_held(_request(**query)) == held


_ROWS = [{"email": "a@example.com"}, {"email": "N/A", "employee_phone": "+1 555"}, {"email": "", "employee_phone": None}]


@pytest.mark.parametrize("title,body,credits", [
    ("CEO", {"data": _ROWS, "meta": {"credits_used": 3}}, 3),
    ("CEO", {"data": _ROWS, "meta": {"credits_used": 0}}, 0),
    ("CEO", {"data": _ROWS}, 2),
    ("", {"data": _ROWS}, 1),
    ("", {"data": _ROWS, "meta": {"credits_used": True}}, 1),
    ("", {"data": _ROWS, "meta": {"credits_used": -1}}, 1),
    ("", {"data": []}, 0),
    ("", {"data": None}, None),
    ("", {"data": ["row"]}, None),
    ("", None, None),
])
def test_domain_credits_prefer_the_reported_figure(title, body, credits):
    assert quickenrich.domain_credits(_request(title=title), _answer(body)) == credits


@pytest.mark.parametrize("body,credits", [
    ({"data": [{}, {}], "meta": {"credits_used": 1}}, 1),
    ({"data": [{}, {}]}, 2),
    ({"data": []}, 0),
    ({"data": {}}, None),
    (None, None),
])
def test_company_credits_prefer_the_reported_figure(body, credits):
    assert quickenrich.company_credits(_request(), _answer(body)) == credits
