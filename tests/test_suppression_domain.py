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


MB = 1_000_000
HOSTILE = {
    "linkedin lists": 'linkedin:["a",' * (MB // 14),
    "unclosed lists": "linkedin:[" + 'linkedin:["a"' * (MB // 13),
    "linkedin fields": 'linkedin_x="' * (MB // 12),
    "one long handle": "linkedin=" + "a" * MB,
    "profile urls": "linkedin.com/in/" * (MB // 16),
    "email signs": "a@" * (MB // 2),
    "email dots": "a@b." * (MB // 4),
    "long local part": "%" * MB + "@",
    "long domain": "x@" + "a." * (MB // 2),
    "spaced digits": "1 " * (MB // 2),
    "digit run": "1" * MB,
    "brackets": "(1" * (MB // 2),
    "escapes": "\\u0040" * (MB // 6),
    "spaced fields": "linkedin:" + " " * MB,
    "spaced lists": 'linkedin :  [ "a" ' * (MB // 18),
    "one long list": '{"linkedin_ids": [' + '"jane-doe",' * (MB // 11) + '"x"]}',
    "email joiners": "=a|b" * (MB // 4) + "@x.com " + "a=b@c.co " * (MB // 9),
    "deep json": '{"linkedin":' * 50_000 + "1" + "}" * 50_000,
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_every_scan_stays_linear_on_hostile_text(name):
    """A caller writes the request: no shape of 1 MB may hold a worker. Each took under 0.15 s
    when written; the list patterns once took 5 s."""
    import time
    text = HOSTILE[name]
    fields = frozenset({"identifier", "identifiers"})
    started = time.monotonic()
    sup.found(text)
    sup.found_in_fields(text.replace("linkedin", "identifiers"), fields)
    sup.path_profiles(text)
    assert time.monotonic() - started < 1.5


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


def test_a_json_control_escape_does_not_hide_an_identifier():
    text = json.dumps({"bio": "Reach me:\njane@acme.com", "notes": "phone:\n4155550123\tthanks"})
    assert {("email", "jane@acme.com"), ("phone", "4155550123")} <= sup.found(text)
    assert ("email", "njane@acme.com") not in sup.found(text)
    # an escaped backslash before an `n` is a backslash and a letter, not a newline
    assert ("email", "njane@acme.com") in sup.found(r'{"a": "x\\njane@acme.com"}')


@pytest.mark.parametrize("text", [
    "4155550123 4155550199", "+1-415-555-0123x12", "415/555-0123", "415–555–0123",
    "415 555 0123", "+1 415 555 0123 +1 415 555 0199", "phone=415/555/0123",
])
def test_phone_spellings_providers_accept_are_read(text):
    assert ("phone", "4155550123") in sup.found(text)


def test_a_linkedin_profile_may_hold_any_letter():
    assert sup.normalize("linkedin", "linkedin.com/in/j%C3%B6rg-m") == "jörg-m"
    assert ("linkedin", "jörg-m") in sup.found('{"linkedin_id": "Jörg-M"}')


def test_answers_are_read_for_profiles_too():
    assert "linkedin" in sup.ANSWER_KINDS


@pytest.mark.parametrize("endpoint_id", [
    "enrichlayer.person.reverse-email", "enrichlayer.company.employees.list",
    "moltsets.linkedin.profile.search", "icypeas.companies.emails.role",
    "leadsforge.linkedin.company.followers.search", "pdl.x.person-subjectrequest",
])
def test_contact_and_people_search_endpoints_are_checked(endpoint_id):
    from treg.domain.catalog import store
    assert sup.applies(store.load().by_id[endpoint_id])


def test_the_poll_of_a_checked_async_endpoint_is_checked():
    from treg.domain.catalog import store
    eps = store.load().by_id
    assert not sup.applies(eps["sixtyfour.jobs.get"])
    assert "sixtyfour.jobs.get" in sup.poll_endpoints(eps.values())


def test_no_checked_endpoint_spools_its_answer_unread():
    """The answer check reads a buffered answer; a spooled one goes to disk unread. (A free list
    that would stream is read whole instead when its endpoint is checked.)"""
    from treg.domain.catalog import store
    eps = store.load().by_id.values()
    polls = sup.poll_endpoints(eps)
    assert [e["id"] for e in eps if (sup.applies(e) or e["id"] in polls)
            and e.get("spooled_response")] == []


@pytest.mark.parametrize("text", [
    '{"linkedin_public_identifier":\n        "jane-doe"}',
    '{"linkedin_handle"   \t :\r\n "jane-doe"}',
    '{"person_linkedin_public_identifiers":\n  [\n    "jane-doe"\n  ]}',
])
def test_any_json_whitespace_around_a_linkedin_field_is_read(text):
    assert ("linkedin", "jane-doe") in sup.found(text)
    names = frozenset({"linkedin_public_identifier", "linkedin_handle", "person_linkedin_public_identifiers"})
    assert ("linkedin", "jane-doe") in sup.found_in_fields(text, names)


@pytest.mark.parametrize("text", [
    '{"person_linkedin_public_identifiers": ["jane-doe"' + " " * 20_001 + "]}",
    '{"person_linkedin_public_identifiers": ["x[y]", "jane-doe"]}',
    '{"person_linkedin_public_identifiers": ["x]", "jane-doe"]}',
    '{"q": {"filters": [{"linkedin_urls": ["https://www.linkedin.com/in/Jane-Doe/"]}]}}',
])
def test_every_linkedin_list_item_is_read_however_long_or_odd(text):
    assert ("linkedin", "jane-doe") in sup.found(text)
    names = frozenset({"person_linkedin_public_identifiers", "linkedin_urls"})
    assert ("linkedin", "jane-doe") in sup.found_in_fields(text, names)


def test_a_large_people_answer_scans_fast_and_is_not_parsed_as_json(monkeypatch):
    """An answer is read as text only: an 8 MB list of people took 2.8 s when it was also parsed."""
    import time
    people = [{"email": f"p{i}@acme{i % 50}.com", "phone": f"+1 415 555 {i % 10000:04d}",
               "linkedin_url": f"https://www.linkedin.com/in/person-{i}", "bio": "Builds.\nSells."}
              for i in range(50_000)]
    text = json.dumps({"data": people})
    listed = {(k, sup.digest(KEY, k, "zz")) for k in sup.KINDS}
    monkeypatch.setattr(sup.json, "loads", lambda *_: pytest.fail("an answer was parsed as JSON"))
    started = time.monotonic()
    assert not sup.blocked(text, KEY, listed, kinds=sup.ANSWER_KINDS, structural=False)
    assert time.monotonic() - started < 2.0


def test_only_the_kinds_on_the_list_are_looked_for(monkeypatch):
    monkeypatch.setattr(sup, "_phones", lambda text: pytest.fail("phones read for an email-only list"))
    assert sup.blocked("call jane@acme.com or 415 555 0123", KEY,
                       {("email", sup.digest(KEY, "email", "jane@acme.com"))})


@pytest.mark.parametrize("email", ["jane=work@acme.com", "jane/ops@acme.com", "o'brien@acme.com",
                                   "j{x}@acme.com", "jane.doe@acme.com"])
def test_an_email_is_read_with_its_whole_local_part(email):
    want = ("email", sup.normalize("email", email))
    assert want in sup.found(json.dumps({"email": email}))
    assert want in sup.found(f"email={email}&x=1")
    assert want in sup.found(f"?email={email}")


@pytest.mark.parametrize("prefix", ["email=", "?email=", "a=1&b=2&email=", "x" * 300 + "&email="])
def test_a_long_address_after_a_field_name_is_read(prefix):
    address = "long.firstname.lastname.for.notifications.and.integrations.user@acme.com"
    assert ("email", address) in sup.found(prefix + address)
