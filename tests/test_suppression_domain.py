"""People suppression rules: normalizing, finding identifiers in text, digests, which endpoints."""
from __future__ import annotations

import json

import pytest

from treg.domain import suppression as sup

KEY = b"k" * 32


@pytest.mark.parametrize("raw, want", [
    ("Jane.Doe@Acme.com", "jane.doe@acme.com"),
    ("  jane@acme.com ", "jane@acme.com"),
    ("jane+news@acme.com", "jane@acme.com"),
    ("J.a.n.e+x@Gmail.com", "jane@gmail.com"),
    ("jane.doe@googlemail.com", "janedoe@googlemail.com"),
])
def test_email_normalizing(raw, want):
    assert sup.normalize("email", raw) == want


@pytest.mark.parametrize("raw", ["", "no-at-sign", "@acme.com", "jane@"])
def test_bad_email_is_none(raw):
    assert sup.normalize("email", raw) is None


@pytest.mark.parametrize("raw, want", [
    ("+1 (415) 555-0123", "4155550123"),
    ("415.555.0123", "4155550123"),
    ("+44 20 7946 0958", "2079460958"),
    ("0049 30 1234567", "9301234567"),
    ("5550123", "5550123"),
])
def test_phone_normalizing_keeps_last_ten_digits(raw, want):
    assert sup.normalize("phone", raw) == want


@pytest.mark.parametrize("raw", ["123456", "abc", ""])
def test_short_phone_is_none(raw):
    assert sup.normalize("phone", raw) is None


@pytest.mark.parametrize("raw, want", [
    ("https://www.linkedin.com/in/Jane-Doe/", "jane-doe"),
    ("linkedin.com/in/jane-doe?trk=x", "jane-doe"),
    ("http://uk.linkedin.com/in/jane%2Ddoe", "jane-doe"),
    ("jane-doe", "jane-doe"),
])
def test_linkedin_normalizing(raw, want):
    assert sup.normalize("linkedin", raw) == want


def test_unknown_kind_raises():
    with pytest.raises(ValueError):
        sup.normalize("name", "Jane")


def test_digest_is_stable_and_kind_separated():
    a = sup.digest(KEY, "email", "jane@acme.com")
    assert a == sup.digest(KEY, "email", "jane@acme.com")
    assert len(a) == 64
    assert a != sup.digest(KEY, "linkedin", "jane@acme.com")
    assert a != sup.digest(b"x" * 32, "email", "jane@acme.com")


def test_found_in_plain_and_json_text():
    text = json.dumps({"data": {"people": [
        {"email": "Jane.Doe+x@Acme.com", "phone": "+1 415 555 0123",
         "linkedin_url": "https://www.linkedin.com/in/jane-doe"}]}})
    found = sup.found(text)
    assert ("email", "jane.doe@acme.com") in found
    assert ("phone", "4155550123") in found
    assert ("linkedin", "jane-doe") in found


def test_found_reads_json_escapes():
    text = json.dumps({"email": "jane@acme.com", "u": "https://linkedin.com/in/jane-doe"},
                      ensure_ascii=True).replace("@", "\\u0040").replace("/", "\\/")
    found = sup.found(text)
    assert ("email", "jane@acme.com") in found
    assert ("linkedin", "jane-doe") in found


def test_found_kinds_filter():
    text = "jane@acme.com https://linkedin.com/in/jane-doe"
    assert sup.found(text, kinds=("email", "phone")) == {("email", "jane@acme.com")}


def test_found_ignores_short_digit_runs_and_ids():
    assert not any(k == "phone" for k, _ in sup.found('{"id": 12345, "year": 2026}'))


def test_blocked_matches_digests():
    blocked = {("email", sup.digest(KEY, "email", "jane@acme.com"))}
    assert sup.blocked("Contact: JANE@acme.com", KEY, blocked)
    assert not sup.blocked("Contact: john@acme.com", KEY, blocked)
    assert not sup.blocked("Contact: JANE@acme.com", KEY, set())


@pytest.mark.parametrize("note", ["asked 27 Nov", "ref ticket 42"])
def test_clean_note_is_allowed(note):
    assert not sup.note_names_someone(note)


@pytest.mark.parametrize("note", ["from jane@acme.com", "call +1 415 555 0123"])
def test_note_with_identifier_is_refused(note):
    assert sup.note_names_someone(note)


@pytest.mark.parametrize("ep, want", [
    ({"id": "hunter.people.email.find", "capability": "people.email.find"}, True),
    ({"id": "x.people.thing"}, True),
    ({"id": "lusha.x.decision-makers", "domain": "people"}, True),
    ({"id": "tomba.companies.emails.list", "capability": "companies.emails.list"}, True),
    ({"id": "anyapi.linkedin.company.people", "capability": "linkedin.company.people"}, True),
    ({"id": "influencersclub.creators.enrich.profile", "capability": "creators.profile"}, True),
    ({"id": "anyapi.instagram.profile_contact"}, True),
    ({"id": "hunter.x.leads-list"}, True),
    ({"id": "findymail.contacts.get", "capability": "account.contacts"}, True),
    ({"id": "anyapi.google.serp.maps", "capability": "google.serp.maps"}, False),
    ({"id": "dataforseo.serp.google", "capability": "serp.google"}, False),
    ({"id": "resend.emails.send", "capability": "email.send"}, False),
])
def test_applies(ep, want):
    assert sup.applies(ep) is want


def test_applies_covers_the_live_catalog_people_endpoints():
    from treg.domain.catalog import store
    eps = list(store.load().by_id.values())
    covered = [e for e in eps if sup.applies(e)]
    assert len(covered) >= 300
    assert all(sup.applies(e) for e in eps if ".people." in e["id"])


@pytest.mark.parametrize("text", [
    '{"linkedin_public_identifier": "Jane-Doe"}',
    "linkedin_handle=jane-doe&x=1",
    '{"person": {"linkedinUsername":"jane-doe"}}',
])
def test_found_reads_bare_linkedin_handles(text):
    assert ("linkedin", "jane-doe") in sup.found(text)


def test_a_linkedin_url_field_is_read_as_the_url_not_its_scheme():
    found = sup.found('{"linkedin_url": "https://www.linkedin.com/in/jane-doe"}')
    assert ("linkedin", "jane-doe") in found
    assert ("linkedin", "https") not in found


def test_email_scan_stays_fast_on_hostile_text():
    import time
    hostile = "%" * 200_000 + "a" * 200_000
    started = time.monotonic()
    sup.found(hostile)
    assert time.monotonic() - started < 1.0


def test_a_field_the_catalog_describes_as_linkedin_is_read_as_a_profile():
    from treg.domain.catalog import store
    ep = store.load().by_id["coresignal.people.enrich"]
    names = sup.linkedin_fields(ep)
    assert "identifier" in names
    assert sup.found_in_fields("identifier=Jane-Doe", names) == {("linkedin", "jane-doe")}
    assert sup.found_in_fields('{"identifier": "jane-doe"}', names) == {("linkedin", "jane-doe")}
    assert sup.found_in_fields("other=jane-doe", names) == set()


def test_path_segments_are_read_as_profiles():
    assert ("linkedin", "jane-doe") in sup.path_profiles("/employee_multi_source/collect/Jane-Doe")
    assert sup.path_profiles("") == set()


def test_linkedin_handles_in_lists_are_read():
    text = '{"person_linkedin_public_identifiers": ["Jane-Doe", "john-roe"]}'
    assert {("linkedin", "jane-doe"), ("linkedin", "john-roe")} <= sup.found(text)
    names = frozenset({"identifiers"})
    assert ("linkedin", "jane-doe") in sup.found_in_fields('{"identifiers": ["jane-doe"]}', names)
