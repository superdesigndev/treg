"""Every tool labelled `people_data` refuses a listed person by each identity input it declares, and
its example answer, with that person put in, is caught by the answer prefilter. One made-up person,
no network: a new people tool whose input or answer the opt-out check cannot read fails here."""
from __future__ import annotations

import json
from urllib.parse import quote, urlencode

from scripts import catalog_validate as validator
from treg.application import suppression as staff_suppression
from treg.application.call import suppression, suppression_rehearse as rehearsal
from treg.domain import suppression as rules
from treg.domain.catalog import params as catalog_params
from treg.domain.catalog import store as catalog_store

KEY = b"made-up-test-key"
EMAIL = "optout-test@example.com"
PHONE = "+1 212 555 0134"
SLUG = "optout-test-person"
PROFILE_URL = f"https://www.linkedin.com/in/{SLUG}"
ORGANISATION_WORDS = ("company", "companies", "organization", "organisation", "employer", "school")
LISTED = KEY, frozenset((kind, rules.digest(KEY, kind, norm))
                        for kind, value in (("email", EMAIL), ("phone", PHONE), ("linkedin", SLUG))
                        for norm in staff_suppression.keys(kind, value))

# (row id, parameter) -> why the request check cannot read a listed person there.
REQUEST_EXCEPTIONS: dict[tuple[str, str], str] = {}
# (row id, kind) -> why the answer prefilter cannot find a listed person put in the example answer.
ANSWER_EXCEPTIONS: dict[tuple[str, str], str] = {}


def _people_rows() -> list[dict]:
    return [row for row in catalog_store.load().endpoints if rules.applies(row)]


def _strings(spec: dict) -> bool:
    kinds = catalog_params.types_of(spec)
    if "array" in kinds and isinstance(spec.get("items"), dict):
        kinds += catalog_params.types_of(spec["items"])
    return not kinds or bool({"string", "integer", "number"} & set(kinds))


def _identity_values(row: dict, path: tuple[str, ...], spec: dict, slug_fields: frozenset[str]) -> list[str]:
    """The made-up person's values this parameter takes, judged from its name and its own words."""
    if isinstance(spec.get("properties"), dict) or not _strings(spec):
        return []
    name, whole = rules.field_key(path[-1]), rules.field_key(".".join(path))
    note = f"{spec.get('note') or ''} {spec.get('description') or ''}".lower()
    values = []
    if "email" in name:
        values.append(EMAIL)
    if "phone" in name or "mobile" in name:
        values.append(PHONE)
    if "linkedin" in name or ("linkedin" in note and ("url" in note or "profile" in note)):
        values.append(PROFILE_URL)
    if ("linkedin" in name or validator.takes_bare_linkedin(spec) or whole in slug_fields
            or (rules.linkedin_tool(row) and name in rules.SLUG_WORDS)):
        values.append(SLUG)
    return list(dict.fromkeys(values))


def _request(row: dict, where: str, path: tuple[str, ...], value: str) -> tuple[list, str, bytes, str] | None:
    """(query, path, body, content type) of a call that sends `value` in one parameter."""
    template = str(row.get("path") or "")
    filled = template
    for name, _ in ((row.get("input") or {}).get("pathParams") or {}).items():
        filled = filled.replace("{" + name + "}", quote(value, safe="") if (name,) == path else "x")
    if where == "query":
        return [(path[0], value)], filled, b"", ""
    if where == "path":
        return [], filled, b"", ""
    body_type = (row.get("input") or {}).get("bodyType")
    if body_type == "form":
        return ([], filled, urlencode({path[0]: value}).encode(), "application/x-www-form-urlencoded") \
            if len(path) == 1 else None
    if body_type not in (None, "json"):
        return None
    doc: object = value
    for segment in reversed(path):
        doc = {segment: doc}
    return [], filled, json.dumps(doc).encode(), "application/json"


def _refused(row: dict, request: tuple[list, str, bytes, str], slug_fields: frozenset[str]) -> bool:
    k, digests = LISTED
    found = rules.request_identifiers(*request, slug_fields, str(row.get("path") or ""),
                                      linkedin_tool=rules.linkedin_tool(row))
    return any(suppression.is_listed(k, digests, kind, norm) for kind, norm in found)


def test_every_people_tool_refuses_a_listed_person_by_each_identity_input():
    rows = _people_rows()
    assert rows
    missed, used, checked = [], set(), 0
    for row in rows:
        fields = suppression.slug_fields(row)
        for where, path, spec in validator.input_params(row.get("input")):
            for value in _identity_values(row, path, spec, fields):
                key = (str(row["id"]), ".".join(path))
                request = _request(row, where, path, value)
                if request is None or _refused(row, request, fields):
                    checked += request is not None
                    continue
                if key in REQUEST_EXCEPTIONS:
                    used.add(key)
                    continue
                missed.append(f"{key[0]} {where} {key[1]} = {value!r}")
    assert checked
    assert not missed, "a listed person goes through:\n" + "\n".join(missed)
    assert not set(REQUEST_EXCEPTIONS) - used, "stale REQUEST_EXCEPTIONS"


def _put(doc: object, kind: str, keys: tuple[str, ...] = ()) -> tuple[object, int]:
    """The answer with every value of `kind` replaced by the made-up person's, and how many."""
    if isinstance(doc, dict):
        out, count = {}, 0
        for k, v in doc.items():
            out[k], n = _put(v, kind, (*keys, str(k)))
            count += n
        return out, count
    if isinstance(doc, list):
        parts = [_put(v, kind, keys) for v in doc]
        return [p for p, _ in parts], sum(n for _, n in parts)
    last = rules.field_key(keys[-1]) if keys else ""
    text = isinstance(doc, str) or doc is None
    if kind == "email" and text and last.endswith(("email", "emails")):
        return EMAIL, 1
    if (kind == "phone" and (text or (isinstance(doc, int) and not isinstance(doc, bool)))
            and last.endswith(("phone", "phones", "phonenumber", "phonenumbers", "mobile"))):
        return PHONE, 1
    if kind == "linkedin":
        if isinstance(doc, str) and validator._PROFILE_URL.search(doc):
            return PROFILE_URL, 1
        organisation = any(w in rules.field_key(k) for k in keys for w in ORGANISATION_WORDS)
        if (text and "linkedin" in last and not organisation and "/" not in (doc or "")
                and not (doc or "").isdigit()):
            return SLUG, 1
    return doc, 0


def test_every_people_tool_example_answer_with_a_listed_person_hits_the_prefilter():
    rows = [row for row in _people_rows() if row.get("example_file")]
    assert rows
    missed, used, checked = [], set(), 0
    for row in rows:
        fields = suppression.slug_fields(row)
        for doc in validator._example_answers(row):
            for kind in rules.KINDS:
                answer, count = _put(doc, kind)
                if not count:
                    continue
                found = rehearsal.prefilter(json.dumps(answer), fields, ".phone" in str(row.get("capability") or ""),
                                            LISTED, rules.linkedin_tool(row))
                checked += 1
                key = (str(row["id"]), kind)
                if found["prefilter_hit"]:
                    continue
                if key in ANSWER_EXCEPTIONS:
                    used.add(key)
                    continue
                missed.append(f"{key[0]} {kind}")
    assert checked
    assert not missed, "the answer prefilter misses a listed person:\n" + "\n".join(missed)
    assert not set(ANSWER_EXCEPTIONS) - used, "stale ANSWER_EXCEPTIONS"


def test_a_company_slug_equal_to_a_listed_persons_slug_is_not_refused():
    """A parameter that names a company is no person's profile field: on every people tool, a
    company whose slug a listed person shares is still served."""
    refused, checked = [], 0
    for row in _people_rows():
        fields = suppression.slug_fields(row)
        for where, path, _ in validator.input_params(row.get("input")):
            name = rules.field_key(path[-1])
            if len(path) != 1 or "linkedin" in name or not any(w in name for w in ORGANISATION_WORDS):
                continue
            for value in (SLUG, f"https://www.linkedin.com/company/{SLUG}"):
                request = _request(row, where, path, value)
                if request is None:
                    continue
                checked += 1
                if _refused(row, request, fields):
                    refused.append(f"{row['id']} {where} {path[0]} = {value!r}")
    assert checked
    assert not refused, "a company is refused as a person:\n" + "\n".join(refused)
