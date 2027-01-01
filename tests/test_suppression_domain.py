"""People opt-out rules: normalizing, digests, finding identifiers in a request, which endpoints."""
from __future__ import annotations

import json
import time
from urllib.parse import quote

import pytest

from treg.domain import suppression as sup
from treg.domain.suppression import applies, identifiers, request_identifiers

KEY = b"k" * 32


@pytest.mark.parametrize("raw, want", [
    ("Jane.Doe@Acme.com", "jane.doe@acme.com"),
    ("  jane@acme.com ", "jane@acme.com"),
    ("jane+news@acme.com", "jane@acme.com"),
    ("J.a.n.e+x@Gmail.com", "jane@gmail.com"),
    ("jane.doe@googlemail.com", "janedoe@gmail.com"),
])
def test_email_normalizing(raw, want):
    assert sup.normalize("email", raw) == want


@pytest.mark.parametrize("raw", ["", "no-at-sign", "@acme.com", "jane@"])
def test_bad_email_is_none(raw):
    assert sup.normalize("email", raw) is None


@pytest.mark.parametrize("text, key", [
    ("06 12 34 56 78", "0612345678"),
    ("06 12 34 56 78", "612345678"),
    ("0033 6 12 34 56 78", "33612345678"),
    ("011 33 6 12 34 56 78", "33612345678"),
    ("+33 (0)6 12 34 56 78", "33612345678"),
    ("415 555 0123 12", "4155550123"),
    ("8 912 345 67 89", "89123456789"),
    ("00 123 456 789 012 345", "123456789012345"),
])
def test_a_phone_run_is_read_in_each_form(text, key):
    assert ("phone", key) in identifiers(text)


def test_a_separate_country_code_field_needs_no_code():
    got = request_identifiers([], "", b'{"country_code": "33", "phone": "612345678"}', "application/json")
    assert ("phone", "612345678") in got


@pytest.mark.parametrize("raw", ["123456", "abc", "", "0 12345", "00 1234"])
def test_short_digit_runs_are_not_phones(raw):
    assert not any(k == "phone" for k, _ in identifiers(raw))


@pytest.mark.parametrize("raw, want", [
    ("https://www.linkedin.com/in/Jane-Doe/", "jane-doe"),
    ("linkedin.com/in/jane-doe?trk=x", "jane-doe"),
    ("http://uk.linkedin.com/in/jane%2Ddoe", "jane-doe"),
    ("jane-doe", "jane-doe"),
])
def test_linkedin_normalizing(raw, want):
    assert sup.normalize("linkedin", raw) == want


def test_a_linkedin_profile_may_hold_any_letter():
    assert sup.normalize("linkedin", "linkedin.com/in/j%C3%B6rg-m") == "jörg-m"


def test_unknown_kind_raises():
    with pytest.raises(ValueError):
        sup.normalize("name", "Jane")


def test_digest_is_stable_and_kind_separated():
    a = sup.digest(KEY, "email", "jane@acme.com")
    assert a == sup.digest(KEY, "email", "jane@acme.com")
    assert len(a) == 64
    assert a != sup.digest(KEY, "linkedin", "jane@acme.com")
    assert a != sup.digest(b"x" * 32, "email", "jane@acme.com")


@pytest.mark.parametrize("note", ["asked 27 Nov", "ref ticket 42"])
def test_clean_note_is_allowed(note):
    assert not sup.note_names_someone(note)


@pytest.mark.parametrize("note", ["from jane@acme.com", "call +1 415 555 0123", "see /in/jane-doe"])
def test_note_with_identifier_is_refused(note):
    assert sup.note_names_someone(note)


def test_applies_follows_the_catalog_label():
    assert applies({"id": "x", "people_data": True}) is True
    assert applies({"id": "x", "people_data": False}) is False
    assert applies({"id": "hub.tool"}) is False


def test_identifiers_finds_each_kind_in_one_value():
    assert ("email", "janedoe@gmail.com") in identifiers("find Jane.Doe+x@Gmail.com please")
    assert ("phone", "14155550100") in identifiers("call +1 (415) 555-0100")
    assert ("linkedin", "jane-doe") in identifiers("https://www.linkedin.com/in/Jane-Doe/")


def test_identifiers_reads_a_bare_slug_only_in_a_linkedin_field():
    assert ("linkedin", "jane-doe") in identifiers("jane-doe", field="linkedin_url")
    assert ("linkedin", "jane-doe") in identifiers("Jane-Doe", field="LinkedIn")
    assert not any(k == "linkedin" for k, _ in identifiers("jane-doe", field="name"))


@pytest.mark.parametrize("text", [
    "4155550123 4155550199", "+1-415-555-0123x12", "415/555-0123", "415–555–0123",
    "415 555 0123", "+1 415 555 0123 +1 415 555 0199", "phone=415/555/0123",
])
def test_phone_spellings_providers_accept_are_read(text):
    found = {n for k, n in identifiers(text) if k == "phone"}
    assert found & {"14155550123", "4155550123"}  # the keys of +1 415 555 0123


def test_identifiers_ignores_short_digit_runs():
    assert not any(k == "phone" for k, _ in identifiers("2026 12"))


@pytest.mark.parametrize("prefix", ["email=", "?email=", "x" * 300 + "&email="])
def test_a_long_address_after_a_field_name_is_read(prefix):
    address = "long.firstname.lastname.for.notifications.and.integrations.user@acme.com"
    assert ("email", address) in identifiers(prefix + address)


def test_request_identifiers_reads_query_path_json_and_form():
    got = request_identifiers([("email", "a@x.com")], "people/b%40x.com",
                              b'{"filters": {"linkedin": ["jane-doe"], "phone": 4155550100}}',
                              "application/json")
    assert {("email", "a@x.com"), ("email", "b@x.com"), ("linkedin", "jane-doe"),
            ("phone", "4155550100")} <= got
    assert ("email", "c@x.com") in request_identifiers([], "", b"q=c%40x.com",
                                                       "application/x-www-form-urlencoded")
    assert ("email", "d@x.com") in request_identifiers([], "", b"{not json d@x.com", "application/json")


def test_request_identifiers_reads_escaped_json_and_nested_lists():
    body = b'{"a": [{"mail": "j\\u0061ne@acme.com"}, ["x", {"linkedin_url": "Jane-Doe"}]]}'
    got = request_identifiers([], "", body, "application/json; charset=utf-8")
    assert ("email", "jane@acme.com") in got
    assert ("linkedin", "jane-doe") in got


def test_request_identifiers_reads_a_linkedin_query_name_as_a_slug():
    assert ("linkedin", "jane-doe") in request_identifiers([("linkedin_url", "jane-doe")], "", b"", "")


def test_query_path_identifiers_leaves_the_body_out():
    got = sup.query_path_identifiers([("e", "a@x.com")], "p/b%40x.com")
    assert got == {("email", "a@x.com"), ("email", "b@x.com")}


def test_request_identifiers_handles_empty_and_undecodable_input():
    assert request_identifiers([], "", b"", "application/json") == set()
    assert ("email", "e@x.com") in request_identifiers([], "", b"\xff e@x.com", "")


MB = 1 << 20
HOSTILE = {
    "profile urls": "linkedin.com/in/" * (MB // 16),
    "email signs": "a@" * (MB // 2),
    "email dots": "a@b." * (MB // 4),
    "long local part": "%" * MB + "@",
    "long wide local part": "!" * MB + "@",
    "wide signs": "=a@" * (MB // 3),
    "long domain": "x@" + "a." * (MB // 2),
    "spaced digits": "1 " * (MB // 2),
    "digit run": "1" * MB,
    "brackets": "(1" * (MB // 2),
    "separator run": "1" + " " * MB,
    "escapes": "\\u0040" * (MB // 6),
    "percent codes": "a%40" * (MB // 4),
    "double percent codes": "%2540b." * (MB // 7),
    "html references": "a&#64;b." * (MB // 8),
    "encoded profile urls": "linkedin.com%2Fin%2F" * (MB // 20),
    "iso dates": "2026-12-03T10:15:00.123+02:00 " * (MB // 30),
    "almost dates": "2026-12-0" * (MB // 9),
    "slashes": "0612345678/" * (MB // 11),
    "trunk zeros": "+33 0" * (MB // 5),
    "other digits": "٤" * MB,
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_request_identifiers_is_fast_on_a_hostile_megabyte(name):
    """A blow-up on a megabyte takes seconds or more; a linear scan takes a tenth of one on a laptop,
    and shared CI runners are two to three times slower and noisier."""
    text = HOSTILE[name].encode()[:MB]
    started = time.thread_time()
    request_identifiers([], "", text, "text/plain")
    elapsed = time.thread_time() - started
    assert elapsed < 1.0, elapsed


@pytest.mark.parametrize("text", [
    "".join(f"0033 (0)6 {i:06d} 12 " for i in range(MB // 22)),
    "".join(f"011 0{i:07d} 0 " for i in range(MB // 16)),
    "".join(f"+{i % 1000} (0){i:07d} {i % 97} " for i in range(MB // 20)),
], ids=["bracketed zero", "prefixes", "extensions"])
def test_every_phone_form_of_a_hostile_megabyte_is_read_fast(text):
    """Distinct runs, so none is read from the cache, each with every form `_run_phones` tries. A
    linear scan takes up to a third of a second on a laptop; shared CI runners are two to three times
    slower."""
    started = time.thread_time()
    request_identifiers([], "", text.encode()[:MB], "text/plain")
    elapsed = time.thread_time() - started
    assert elapsed < 3.0, elapsed


def test_request_identifiers_is_bounded_at_the_body_cap():
    text = " ".join(str(i % 9 + 1) for i in range(0, 9 * MB)).encode()[:8 * MB]
    started = time.thread_time()
    request_identifiers([], "", text, "text/plain")
    elapsed = time.thread_time() - started
    assert elapsed < 2.0, elapsed


SLOW_AT_THE_CAP = {
    "tagged form emails": (lambda size: "&".join(f"e=a+b{n}@d.co" for n in range(size // 14)),
                           "application/x-www-form-urlencoded"),
    "bracketed zero phones": (lambda size: "".join(f"+33 (0)6 {n:08d} 12 " for n in range(size // 20)),
                              "text/plain"),
    "short json strings": (lambda size: json.dumps({"e": [f"a{n}@d.co" for n in range(size // 17)]}),
                           "application/json"),
}


@pytest.mark.parametrize("name", sorted(SLOW_AT_THE_CAP))
def test_the_slowest_bodies_at_the_cap_scan_and_digest_in_time(name):
    """The scan and one digest per identifier found, as the call path does, on 8 MiB of distinct
    identifiers: eight times the body takes about eight times as long, on a fast machine or a slow
    one, where a quadratic scan takes 64. The one-megabyte tests above bound the time itself."""
    make, content_type = SLOW_AT_THE_CAP[name]

    def scan(size: int) -> float:
        body = make(size).encode()[:size]
        sup._run_phones.cache_clear()
        started = time.thread_time()
        found = request_identifiers([], "", body, content_type)
        for kind, norm in found:
            sup.digest(KEY, kind, norm)
        elapsed = time.thread_time() - started
        assert len(found) > size // 32, "the body was read"
        return elapsed

    part, whole = min(scan(MB) for _ in range(3)), scan(8 * MB)
    assert whole < 24 * part, (part, whole)


def test_the_digest_is_hmac_sha256():
    import hashlib
    import hmac
    for key in (KEY, b"k" * 100, b""):
        want = hmac.new(key, b"phone\x1f33612345678", hashlib.sha256).hexdigest()
        assert sup.digest(key, "phone", "33612345678") == want


def test_deep_json_does_not_raise():
    body = (b'{"linkedin":' * 50_000) + b"1" + (b"}" * 50_000)
    request_identifiers([], "", body, "application/json")


@pytest.mark.parametrize("field", ["identifier", "publicIdentifier", "profile", "profile_url",
                                   "profileUrlOrUrn", "username", "handle", "urn", "slug", "linkedin-id"])
def test_a_checked_request_reads_a_bare_slug_under_an_identity_name(field):
    assert ("linkedin", "jane-doe") in request_identifiers([(field, "Jane-Doe")], "", b"", "", linkedin_tool=True)


@pytest.mark.parametrize("field", ["identifier", "publicIdentifier", "profile", "profile_url",
                                   "profileUrlOrUrn", "username", "handle", "urn", "slug"])
def test_a_generic_name_is_no_slug_on_a_tool_that_is_not_linkedin(field):
    assert ("linkedin", "jane-doe") not in request_identifiers([(field, "Jane-Doe")], "", b"", "")
    assert ("linkedin", "jane-doe") in request_identifiers([(field, "Jane-Doe")], "", b"", "",
                                                         frozenset({sup.field_key(field)}))
    assert ("linkedin", "jane-doe") in request_identifiers(
        [(field, "https://www.linkedin.com/in/jane-doe")], "", b"", "")


def test_a_bare_slug_is_read_by_its_full_json_key_path():
    body = b'{"profileIdentifier": {"value": "jane-doe"}, "companyDomain": {"value": "acme-co"}}'
    got = request_identifiers([], "", body, "application/json", linkedin_tool=True)
    assert ("linkedin", "jane-doe") in got and ("linkedin", "acme-co") not in got
    assert ("linkedin", "jane-doe") not in request_identifiers([], "", body, "application/json")
    assert ("linkedin", "jane-doe") in request_identifiers(
        [], "", body, "application/json", frozenset({"profileidentifier.value"}))


def test_a_linkedin_tool_is_named_by_its_platform():
    assert sup.linkedin_tool({"id": "treg.linkedin.user.profile", "platform": "linkedin"})
    assert sup.linkedin_tool({"platform": "LinkedIn"})
    assert not sup.linkedin_tool({"id": "acme.instagram.user", "platform": "instagram"})
    assert not sup.linkedin_tool({"people_data": True})


def test_a_bare_slug_is_read_from_the_adapters_own_field():
    assert ("linkedin", "jane-doe") not in request_identifiers([("who", "jane-doe")], "", b"", "")
    assert ("linkedin", "jane-doe") in request_identifiers(
        [("who", "jane-doe")], "", b"", "", frozenset({"who"}))
    assert ("linkedin", "jane-doe") in request_identifiers(
        [], "", b'{"data": {"linked_in": "jane-doe"}}', "application/json", frozenset({"data.linkedin"}))


def test_a_path_segment_is_a_slug_where_the_template_names_an_identity():
    tpl = "/employee_multi_source/collect/{identifier}"
    assert ("linkedin", "jane-doe") in request_identifiers(
        [], "coresignal/employee_multi_source/collect/jane-doe", b"", "", frozenset(), tpl, linkedin_tool=True)
    assert ("linkedin", "jane-doe") in request_identifiers(
        [], "coresignal/employee_multi_source/collect/jane-doe", b"", "", frozenset({"identifier"}), tpl)
    assert ("linkedin", "jane-doe") not in request_identifiers(
        [], "coresignal/employee_multi_source/collect/jane-doe", b"", "", frozenset(), tpl)
    assert ("linkedin", "jane-doe") not in request_identifiers(
        [], "coresignal/other/collect/jane-doe", b"", "", frozenset(), tpl, linkedin_tool=True)
    assert ("linkedin", "jane-doe") not in request_identifiers(
        [], "x/companies/jane-doe", b"", "", frozenset(), "/companies/{company_id}")


def test_off_a_checked_endpoint_only_a_linkedin_name_is_a_slug():
    assert sup.query_path_identifiers([("username", "jane-doe")], "") == set()
    assert ("linkedin", "jane-doe") in sup.query_path_identifiers([("linkedin", "jane-doe")], "")


def test_a_whole_number_float_is_read_as_a_phone():
    assert ("phone", "4155550100") in request_identifiers([], "", b'{"phone": 4155550100.0}', "application/json")


@pytest.mark.parametrize("note", ["asked on 2026-12-02", "received 02/12/2026 14:30", "2026-12-02T09:15:00"])
def test_a_note_with_a_date_is_allowed(note):
    assert not sup.note_names_someone(note)


def test_a_note_with_a_date_and_a_phone_is_refused():
    assert sup.note_names_someone("2026-12-02: call 415 555 0123")


@pytest.mark.parametrize("note", ["call 06.12.34.56.78", "+33 6.12.34.56.78", "call 06/12/34/56/78"])
def test_a_dotted_phone_is_not_taken_for_a_date(note):
    assert sup.note_names_someone(note)


ESCAPED = '{"term":{"emails.address":"jane\\u002edoe@acme.com"}}'


def test_a_json_query_value_is_walked_like_a_body():
    assert ("email", "jane.doe@acme.com") in request_identifiers([("query", ESCAPED)], "", b"", "")
    got = request_identifiers([("q", '{"person": {"publicIdentifier": "jane-doe"}}')], "", b"", "",
                              linkedin_tool=True)
    assert ("linkedin", "jane-doe") in got, "the key path inside the value names the field"


def test_json_inside_a_json_string_and_a_path_segment_is_walked():
    body = json.dumps({"query": ESCAPED}).encode()
    assert ("email", "jane.doe@acme.com") in request_identifiers([], "", body, "application/json")
    assert ("email", "jane.doe@acme.com") in request_identifiers([], "search/" + quote(ESCAPED), b"", "")
    form = ("query=" + quote(ESCAPED)).encode()
    assert ("email", "jane.doe@acme.com") in request_identifiers(
        [], "", form, "application/x-www-form-urlencoded")


def test_escapes_in_text_that_is_not_json_are_undone():
    assert ("email", "jane.doe@acme.com") in request_identifiers(
        [("q", 'name:"x" AND email:"jane\\u002edoe\\u0040acme.com"')], "", b"", "")
    assert ("email", "jane.doe@acme.com") in request_identifiers(
        [], "", b'{broken "jane\\u002edoe@acme.com"', "application/json")
    assert ("linkedin", "jane-doe") in request_identifiers(
        [("u", "https:\\/\\/www.linkedin.com\\/in\\/jane-doe")], "", b"", "")


def test_json_strings_are_walked_only_a_few_levels_deep():
    value = "jane.doe@acme.com"
    for _ in range(10):
        value = json.dumps({"q": value})
    request_identifiers([("query", value)], "", b"", "")  # bounded: no error, no blow-up
    shallow = json.dumps({"q": json.dumps({"q": "jane.doe@acme.com"})})
    assert ("email", "jane.doe@acme.com") in request_identifiers([("query", shallow)], "", b"", "")


def test_nested_json_strings_scan_fast():
    inner = json.dumps({"q": "a@" * 20_000})
    body = json.dumps({"a": [json.dumps({"b": [inner] * 4})] * 6}).encode()[:MB]
    started = time.thread_time()
    request_identifiers([("query", body.decode())], "", body, "application/json")
    assert time.thread_time() - started < 0.5


def test_googlemail_and_gmail_key_the_same():
    assert sup.normalize("email", "Jane.Doe+x@googlemail.com") == sup.normalize("email", "janedoe@gmail.com")
    assert ("email", "janedoe@gmail.com") in identifiers("write to jane.doe@googlemail.com")


def test_a_raw_plus_in_the_query_text_is_kept():
    assert ("email", "jane.doe@acme.com") in sup.query_path_identifiers(
        sup.raw_query_pairs("email=jane.doe+work@acme.com&x=1"), "")
    assert sup.raw_query_pairs("a=b%2Bc&d=e+f") == [("d", "e+f")]


def test_a_raw_plus_in_a_form_body_is_read_both_ways():
    form = "application/x-www-form-urlencoded"
    got = request_identifiers([], "", b"email=jane.doe+work@acme.com", form)
    assert ("email", "jane.doe@acme.com") in got
    got = request_identifiers([], "", b"q=find+someone+x%40acme.com", form)
    assert ("email", "x@acme.com") in got


@pytest.mark.parametrize("raw", ["q=find+jane.doe+work@acme.com", "q=find+jane.doe@acme.com"])
def test_a_plus_before_an_email_may_be_a_space_or_a_tag(raw):
    assert ("email", "jane.doe@acme.com") in sup.query_path_identifiers(sup.raw_query_pairs(raw), "")
    assert ("email", "jane.doe@acme.com") in request_identifiers(
        [], "", raw.encode(), "application/x-www-form-urlencoded")


def test_the_plus_readings_of_one_email_are_bounded():
    local = "+".join(["a"] * 32)
    found = identifiers(f"{local}@acme.com")
    assert ("email", "a@acme.com") in found and len(found) <= 2
    started = time.thread_time()
    identifiers(("+a" * 32 + "@acme.com ") * 20_000)
    assert time.thread_time() - started < 1.0


def test_every_value_of_a_repeated_json_key_is_read():
    body = b'{"email": "jane.doe@acme.com", "email": "x@y.com", "p": {"linkedin": "a-b", "linkedin": "c-d"}}'
    got = request_identifiers([], "", body, "application/json")
    assert {("email", "jane.doe@acme.com"), ("email", "x@y.com"),
            ("linkedin", "a-b"), ("linkedin", "c-d")} <= got
    query = '{"q": {"email": "jane.doe@acme.com", "email": "x@y.com"}}'
    assert ("email", "jane.doe@acme.com") in request_identifiers([("query", query)], "", b"", "")


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32", "utf-8-sig"])
def test_a_body_with_a_byte_order_mark_is_decoded(encoding):
    body = json.dumps({"email": "jane.doe@acme.com"}).encode(encoding)
    assert sup.body_text(body) is not None
    assert ("email", "jane.doe@acme.com") in request_identifiers([], "", body, "application/json")


@pytest.mark.parametrize("body", [
    json.dumps({"email": "jane.doe@acme.com"}).encode("utf-16-le"),
    b"\xfd\xfejane.doe@acme.com\xff",
    "café".encode("latin-1"),
])
def test_a_body_that_is_not_utf8_and_has_no_mark_cannot_be_read(body):
    assert sup.body_text(body) is None


def test_plain_utf8_bodies_are_read():
    assert sup.body_text("jörg@acme.com".encode()) == "jörg@acme.com"
    assert sup.body_text(b"") == ""


@pytest.mark.parametrize("value, field", [
    ("/in/jane-doe/", "q"),
    ("see /in/jane-doe", "q"),
    ("https://www.linkedin.com/mwlite/in/jane-doe", "q"),
    ("@jane-doe", "handle"),
    ("@Jane-Doe", "linkedin"),
    ("john-roe, jane-doe", "handle"),
    ("john-roe;@jane-doe", "username"),
])
def test_more_linkedin_spellings_are_read(value, field):
    assert ("linkedin", "jane-doe") in request_identifiers([(field, value)], "", b"", "", linkedin_tool=True)


@pytest.mark.parametrize("value", ["/v1/in/jane-doe", "https://example.com/files/in/jane-doe", "a.in/jane-doe"])
def test_in_inside_another_path_is_not_a_profile(value):
    assert ("linkedin", "jane-doe") not in request_identifiers([("q", value)], "", b"", "")


@pytest.mark.parametrize("value", ["in/jane-doe", "IN/Jane-Doe/", "jane-doe?trk=x", "jane-doe#about",
                                   "in/jane-doe?trk=x", "john-roe jane-doe", "john-roe | jane-doe",
                                   "john-roe\tjane-doe", "john-roe|in/jane-doe"])
def test_a_slug_field_reads_a_relative_path_a_query_and_any_list(value):
    assert ("linkedin", "jane-doe") in request_identifiers([("username", value)], "", b"", "", linkedin_tool=True)


@pytest.mark.parametrize("value", ["/v1/in/jane-doe", "v1/in/jane-doe", "a.in/jane-doe"])
def test_in_inside_another_path_is_not_a_slug_either(value):
    assert ("linkedin", "jane-doe") not in request_identifiers([("username", value)], "", b"", "",
                                                             linkedin_tool=True)


def test_hostless_profile_paths_scan_fast():
    for text in ("/in/" * (MB // 4), " /in/" * (MB // 5), "@a," * (MB // 3)):
        started = time.thread_time()
        request_identifiers([("handle", text)], "", text.encode(), "text/plain")
        assert time.thread_time() - started < 0.5


def test_an_email_in_sql_quotes_is_read_without_the_quote():
    sql = "SELECT * FROM person WHERE emails.address = 'jane.doe@acme.com'"
    assert ("email", "jane.doe@acme.com") in identifiers(sql)
    assert ("email", "o'brien@acme.com") in identifiers("o'brien@acme.com")
    assert ("email", "o'brien@acme.com") in identifiers("x = 'o'brien@acme.com'")
    like = "SELECT * FROM person WHERE emails.address LIKE '%jane.doe@acme.com%'"
    assert ("email", "jane.doe@acme.com") in identifiers(like)
    assert ("email", "%jane@acme.com") in identifiers("%jane@acme.com")


def test_every_valid_local_part_character_is_read():
    for addr in ("jane!doe@acme.com", "j#a$n&e*@acme.com", "jane/doe=x?y^z`{a}|b~c@acme.com"):
        assert ("email", addr) in identifiers(addr), addr
        assert ("email", addr) in identifiers(f"contact {addr} today"), addr
    assert ("email", "jane@acme.com") in identifiers("email=jane@acme.com&x=1")


@pytest.mark.parametrize("text, key", [
    ("+33 06 12 34 56 78", "33612345678"),
    ("+44 07911 123456", "447911123456"),
    ("+49 0151 23456789", "4915123456789"),
    ("0033 06 12 34 56 78", "33612345678"),
    ("+33 06 12 34 56 78 12", "33612345678"),
])
def test_a_trunk_zero_after_the_country_code_is_read_without_it(text, key):
    assert ("phone", key) in identifiers(text)


@pytest.mark.parametrize("text, key", [
    ("+١٤١٥٥٥٥٠١٠٠", "14155550100"),
    ("４１５５５５０１００", "4155550100"),
    ("call +۱ ۴۱۵ ۵۵۵ ۰۱۰۰ today", "14155550100"),
])
def test_digits_of_any_script_are_read_as_ascii(text, key):
    phones = {n for k, n in identifiers(text) if k == "phone"}
    assert key in phones
    assert all(n.isascii() for n in phones)


@pytest.mark.parametrize("text", [
    "2026-12-03", "2026-12-03 10:15:00", "2026-12-03T10:15:00.123Z", "2026-12-03T10:15:00+02:00",
    "2026/12/03", "2026-12-03 10:15", '{"since": "2026-12-03T10:15:00Z"}', "from 1999-01-31 to 2026-12-03",
])
def test_an_iso_date_or_time_is_not_a_phone(text):
    assert not any(k == "phone" for k, _ in request_identifiers([("q", text)], "", text.encode(), "text/plain"))


@pytest.mark.parametrize("text, key", [
    ("on 2026-12-03 call 415-555-0123", "4155550123"),
    ("2026-12-03 415 555 0123", "4155550123"),
    ("+33-6-12-34-56-78", "33612345678"),
    ("0612-12-12-12", "0612121212"),
])
def test_a_phone_beside_or_shaped_like_a_date_is_still_read(text, key):
    assert ("phone", key) in identifiers(text)


def test_numbers_joined_by_a_slash_are_read_each_alone():
    phones = {n for k, n in identifiers("0612345678/0698765432") if k == "phone"}
    assert {"0612345678", "612345678", "0698765432", "698765432"} <= phones
    assert "4155550123" in {n for k, n in identifiers("415/555-0123") if k == "phone"}


def test_values_of_one_field_are_never_read_as_one():
    form = "application/x-www-form-urlencoded"
    got = request_identifiers([("p", "415 555"), ("p", "0123")], "", b"h=jane&h=doe@acme.com&u=jane-&u=doe", form,
                              frozenset({"u"}))
    assert not any(k == "phone" for k, _ in got)
    assert ("email", "doe@acme.com") in got and ("email", "jane@acme.com") not in got
    assert ("linkedin", "jane-doe") not in got and ("linkedin", "doe") in got


@pytest.mark.parametrize("text", [
    "2025-12-12 34", "2025/12/12 34", "2025-12-12 (34)", "2025-12-12T34", "2025-12-12 34:00",
])
def test_a_date_followed_by_more_digits_is_read_as_a_phone(text):
    assert ("phone", "2025121234") in identifiers(text)


@pytest.mark.parametrize("text", [
    "SELECT * FROM person WHERE emails.address='jane!doe@acme.com'",
    "q=jane!doe@acme.com", "x={jane!doe@acme.com}", "a|jane!doe@acme.com",
])
def test_a_wide_address_after_an_expression_is_read_alone(text):
    assert ("email", "jane!doe@acme.com") in identifiers(text)
    assert ("email", "jane=doe@acme.com") in identifiers("jane=doe@acme.com")


def test_the_key_check_row_values_are_pinned():
    # Changing any of these makes every stored list fail its key check.
    assert sup.KEYCHECK_KIND == "keycheck"
    assert sup.KEYCHECK_VALUE == "treg-suppression-key-check-v1"
    assert sup.keycheck_digest(KEY) == "ac10e7305b9fa2207f0d00b73ba0eedb5c41636eaa3417bfb830ff629b97ed0a"


@pytest.mark.parametrize("stored, key, has_entries, want", [
    (sup.keycheck_digest(KEY), KEY, True, ("ok", False)),
    (sup.keycheck_digest(KEY), KEY, False, ("ok", False)),
    (sup.keycheck_digest(b"old"), KEY, True, ("mismatch", True)),
    (sup.keycheck_digest(b"old"), KEY, False, ("mismatch", False)),
    (None, KEY, True, ("missing", True)),
    (None, KEY, False, ("missing", False)),
    (sup.keycheck_digest(KEY), None, False, ("unconfigured", True)),
    (None, None, True, ("unconfigured", True)),
])
def test_key_check_state(stored, key, has_entries, want):
    assert sup.key_check_state(stored, key, has_entries) == want


def test_request_identifiers_reads_json_keys():
    body = json.dumps({"lookups": {"jane@example.com": {}, "https://linkedin.com/in/jane-example": {}}}).encode()
    got = request_identifiers([], "", body, "application/json")
    assert {("email", "jane@example.com"), ("linkedin", "jane-example")} <= got
    nested = json.dumps({"q": json.dumps({"jane@example.com": 1})}).encode()
    assert ("email", "jane@example.com") in request_identifiers([], "", nested, "application/json")


def test_a_key_under_a_linkedin_field_is_no_bare_slug():
    body = json.dumps({"linkedin": {"url": "https://linkedin.com/in/jane-example"}}).encode()
    got = request_identifiers([], "", body, "application/json")
    assert ("linkedin", "jane-example") in got and ("linkedin", "url") not in got
    nested = json.dumps({"linkedin": json.dumps({"url": "jane-example"})}).encode()
    got = request_identifiers([], "", nested, "application/json")
    assert ("linkedin", "jane-example") in got and ("linkedin", "url") not in got


JANE = ("email", "jane.doe@example.com")
JANE_IN = ("linkedin", "jane-example")
ENCODED_EMAILS = [
    "jane.doe%40example.com", "jane.doe%2540example.com", "jane%2Edoe%40example%2Ecom",
    "jane.doe&#64;example.com", "jane.doe&#x40;example.com", "jane.doe&commat;example.com",
    "JANE.DOE%40EXAMPLE.COM", "jane.doe&#64example.com", "jane.doe&#x40example.com", "jane.doe&COMMAT;example.com",
    "jane.doe%2Bwork@example.com", "jane%2Edoe@example.com", "jane.doe@example%2Ecom",
    "jane.doe&amp;#64;example.com", "jane.doe%26%2364%3Bexample.com", "jane.doe&#37;40example.com",
    "jane.doe%25252540example.com",
]
ENCODED_PROFILES = [
    "https%3A%2F%2Fwww.linkedin.com%2Fin%2Fjane-example", "https%253A%252F%252Fwww.linkedin.com%252Fin%252Fjane-example%252F",
    "linkedin.com&#47;in&#47;jane-example", "linkedin.com&sol;in&sol;jane-example", "www.linkedin.com%2fin%2fJane-Example",
    "linkedin.com%2Fin/jane-example", "linkedin.com%2fin/jane-example", "linkedin.com/in%2Fjane-example",
    "linkedin.com/%69n/jane-example", "linkedin.com&#47in&#47jane-example",
]


@pytest.mark.parametrize("written", ENCODED_EMAILS)
def test_an_encoded_email_is_read(written):
    assert JANE in identifiers(written)
    assert JANE in request_identifiers([], f"people/{written}", b"", "")
    assert JANE in request_identifiers([("q", written)], "", b"", "")
    assert JANE in request_identifiers([], "", json.dumps({"filter": {"email": written}}).encode(), "application/json")
    assert JANE in request_identifiers([], "", json.dumps({written: 1}).encode(), "application/json")


@pytest.mark.parametrize("written", ENCODED_PROFILES)
def test_an_encoded_profile_url_is_read(written):
    assert JANE_IN in identifiers(written)
    assert JANE_IN in request_identifiers([("url", written)], "", b"", "")
    assert JANE_IN in request_identifiers([], "", json.dumps({"profile_url": written}).encode(), "application/json")
    assert JANE_IN in request_identifiers([], "", json.dumps({written: {}}).encode(), "application/json")


@pytest.mark.parametrize("written, listed", [
    ("jané@example.com", "jané@example.com"),
    ("jane@exämple.com", "jane@xn--exmple-cua.com"),
    ("jane@xn--exmple-cua.com", "jane@xn--exmple-cua.com"),
    ("josé.garcia@example.com", "josé.garcia@example.com"),
    ("josé.garcia@example.com", "josé.garcia@example.com"),
    ("JOSÉ.GARCIA@EXAMPLE.COM", "josé.garcia@example.com"),
    ("王小明@example.com", "王小明@example.com"),
    ("jané%40example.com", "jané@example.com"),
    ("jan%C3%A9%40example.com", "jané@example.com"),
    ("jan%C3%A9@example.com", "jané@example.com"),
])
def test_an_email_with_letters_outside_ascii_is_read_as_one_address(written, listed):
    assert sup.normalize("email", listed) == listed
    assert ("email", listed) in identifiers(f"contact {written} today")
    assert ("email", listed) in request_identifiers([], "", json.dumps({"email": written}).encode(), "application/json")


@pytest.mark.parametrize("raw", ["Jane.Doe+news@Example.com", "jane.doe@gmail.com", "J.a.n.e@googlemail.com",
                                 "o'brien@example.co.uk", "x_y-z@sub.example.org"])
def test_an_ascii_email_keeps_its_normal_form(raw):
    local, _, domain = raw.lower().rpartition("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    assert sup.normalize("email", raw) == f"{local}@{domain}"


def test_text_that_only_looks_encoded_reads_nothing_new():
    assert identifiers("50% off, 100%40 sure & more &#64; nothing") == set()
    assert identifiers("%" * 100 + "@") == set()


@pytest.mark.parametrize("written", ["%2B14155550100", "&#43;14155550100", "&plus;14155550100"])
def test_an_encoded_plus_phone_is_read(written):
    assert ("phone", "14155550100") in identifiers(written)
