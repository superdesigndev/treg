"""People suppression: which identifiers name a person, how they are normalized and keyed, and
which catalog endpoints are checked.

Pure rules. A suppressed person is kept only as an HMAC digest of a normalized identifier, so the
list never holds an address; `application.suppression` keeps the list, `application.call` asks it.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from functools import lru_cache
from urllib.parse import unquote

KINDS = ("email", "phone", "linkedin")
ANSWER_KINDS = ("email", "phone")  # a public profile URL in an answer stays; contact details do not

# Bounded and anchored to the start of a run, so a long run without an `@` costs linear time.
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+'-])[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
_PHONE = re.compile(r"(?<![\w.])\+?\d[\d ().-]{5,20}\d(?![\w])")
_LINKEDIN = re.compile(r"linkedin\.com/in/([^/?#\s\"'<>\\]+)", re.IGNORECASE)
# A field named for LinkedIn holding a bare handle (`linkedin_public_identifier`, `linkedin_handle`).
_LINKEDIN_FIELD = re.compile(r"linkedin\w{0,40}[\"']?\s{0,5}[:=]\s{0,5}[\"']?([A-Za-z0-9%_-]{2,100})(?![A-Za-z0-9%_.:/-])",
                             re.IGNORECASE)
# The same fields holding a list: `"person_linkedin_public_identifiers": ["jane-doe", ...]`.
_LINKEDIN_LIST = re.compile(r"linkedin\w{0,40}[\"']?\s{0,5}:\s{0,5}\[([^\]]{0,20000})\]", re.IGNORECASE)
_LIST_ITEM = re.compile(r"[\"']([A-Za-z0-9%_-]{2,100})[\"']")
_SLUG = re.compile(r"^[A-Za-z0-9%_-]{2,100}$")
_UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")
_GMAIL = ("gmail.com", "googlemail.com")
_PHONE_MIN, _PHONE_MAX, _PHONE_KEY = 7, 15, 10

_PEOPLE_CAPABILITIES = frozenset({
    "companies.emails.list", "companies.employees", "companies.founders",
    "linkedin.company.people", "linkedin.user.profile",
})


def normalize(kind: str, raw: str) -> str | None:
    """The one form an identifier is keyed by, or None when `raw` is not one.

    Email: lowercase, no `+tag`, and no dots in a Gmail local part (Gmail ignores them). Phone: the
    last ten digits, so `+1 415 ...`, `(415) ...` and `415.` spellings meet; fewer than seven
    digits is not a phone. LinkedIn: the `/in/` profile slug, lowercase."""
    if kind == "email":
        e = (raw or "").strip().lower()
        local, _, domain = e.rpartition("@")
        if not local or not domain or "." not in domain:
            return None
        local = local.split("+", 1)[0]
        if domain in _GMAIL:
            local = local.replace(".", "")
        return f"{local}@{domain}" if local else None
    if kind == "phone":
        digits = re.sub(r"\D", "", raw or "")
        if not _PHONE_MIN <= len(digits) <= _PHONE_MAX:
            return None
        return digits[-_PHONE_KEY:]
    if kind == "linkedin":
        s = (raw or "").strip()
        m = _LINKEDIN.search(s)
        slug = m.group(1) if m else s
        slug = unquote(slug).strip("/").lower()
        return slug if _SLUG.match(slug) else None
    raise ValueError(f"unknown identifier kind: {kind}")


def digest(key: bytes, kind: str, normalized: str) -> str:
    """Hex HMAC-SHA256 of one normalized identifier; the kind is part of the message."""
    return hmac.new(key, f"{kind}\x1f{normalized}".encode(), hashlib.sha256).hexdigest()


def _readable(text: str) -> str:
    """`text` with JSON's `\\uXXXX` and `\\/` escapes undone, so an escaped address still reads."""
    if "\\" not in text:
        return text
    return _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text.replace("\\/", "/"))


def found(text: str, kinds: tuple[str, ...] = KINDS) -> set[tuple[str, str]]:
    """Every (kind, normalized identifier) written anywhere in `text`."""
    text = _readable(text)
    out: set[tuple[str, str]] = set()
    if "email" in kinds and "@" in text:
        out.update(("email", n) for m in _EMAIL.finditer(text) if (n := normalize("email", m.group(0))))
    if "phone" in kinds:
        out.update(("phone", n) for m in _PHONE.finditer(text) if (n := normalize("phone", m.group(0))))
    if "linkedin" in kinds and "linkedin" in text.lower():
        out.update(("linkedin", n) for m in _LINKEDIN.finditer(text)
                   if (n := normalize("linkedin", m.group(1))))
        out.update(("linkedin", n) for m in _LINKEDIN_FIELD.finditer(text)
                   if (n := normalize("linkedin", m.group(1))))
        out.update(("linkedin", n) for m in _LINKEDIN_LIST.finditer(text)
                   for item in _LIST_ITEM.finditer(m.group(1))
                   if (n := normalize("linkedin", item.group(1))))
    return out


def linkedin_fields(endpoint: dict) -> frozenset[str]:
    """Input fields the catalog describes as taking a LinkedIn profile, whatever their name (a
    Coresignal `identifier` takes the profile slug)."""
    names: set[str] = set()

    def walk(params: object, depth: int = 0) -> None:
        if not isinstance(params, dict) or depth > 3:
            return
        for name, spec in params.items():
            if isinstance(spec, dict):
                said = " ".join(str(spec.get(k, "")) for k in ("note", "description", "example"))
                if ("type" in spec or "note" in spec) and "linkedin" in said.lower():
                    names.add(str(name))
                walk(spec.get("properties"), depth + 1)
                if "type" not in spec:
                    walk(spec, depth + 1)

    walk(endpoint.get("input"))
    return frozenset(names)


@lru_cache(maxsize=512)
def _field_pattern(names: frozenset[str]) -> tuple[re.Pattern, re.Pattern]:
    """(one value, a list of values) for the named fields."""
    alternatives = "(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(n) for n in sorted(names)) + ")"
    return (re.compile(alternatives + r"[\"']?\s{0,5}[:=]\s{0,5}[\"']?([A-Za-z0-9%_-]{2,100})(?![A-Za-z0-9%_.:/-])"),
            re.compile(alternatives + r"[\"']?\s{0,5}:\s{0,5}\[([^\]]{0,20000})\]"))


def found_in_fields(text: str, names: frozenset[str]) -> set[tuple[str, str]]:
    """LinkedIn profiles given in the named fields of `text` (a query or a JSON body)."""
    if not names or not text:
        return set()
    field, listed = _field_pattern(names)
    text = _readable(text)
    out = {("linkedin", n) for m in field.finditer(text) if (n := normalize("linkedin", m.group(1)))}
    out.update(("linkedin", n) for m in listed.finditer(text) for item in _LIST_ITEM.finditer(m.group(1))
               if (n := normalize("linkedin", item.group(1))))
    return out


def blocked(text: str, key: bytes, digests: set[tuple[str, str]] | frozenset[tuple[str, str]],
            kinds: tuple[str, ...] = KINDS) -> bool:
    """Whether `text` names anyone whose (kind, digest) is in `digests`."""
    if not digests or not text:
        return False
    return any((kind, digest(key, kind, value)) in digests for kind, value in found(text, kinds))


def path_profiles(path: str) -> set[tuple[str, str]]:
    """Every URL path segment read as a LinkedIn profile slug: a vendor path such as
    `/collect/<slug>` carries the profile with no field name to go by."""
    return {("linkedin", n) for segment in (path or "").split("/")
            if segment and (n := normalize("linkedin", segment))}


def blocked_path(path: str, key: bytes,
                 digests: set[tuple[str, str]] | frozenset[tuple[str, str]]) -> bool:
    """Whether a path segment is a suppressed LinkedIn profile."""
    return bool(digests) and any(
        (kind, digest(key, kind, value)) in digests for kind, value in path_profiles(path))


def blocked_fields(text: str, names: frozenset[str], key: bytes,
                   digests: set[tuple[str, str]] | frozenset[tuple[str, str]]) -> bool:
    """Whether a LinkedIn profile given in one of `names` is in `digests`."""
    return bool(digests) and any(
        (kind, digest(key, kind, value)) in digests for kind, value in found_in_fields(text, names))


def note_names_someone(note: str) -> bool:
    """A staff note must say why, never who: True when it carries an email or a phone number."""
    return bool(found(note or "", ANSWER_KINDS))


# A contact, a lead or a creator's enrichment, named in the endpoint id or its capability.
_CONTACT_WORD = re.compile(r"(?:^|[._-])(?:contacts?|leads?)(?:[._-]|$)|(?:^|\.)creators\.enrich", re.IGNORECASE)


def applies(endpoint: dict) -> bool:
    """Whether a catalog endpoint can name a person, and so is checked: people data, company
    contacts, and any contact, lead or creator-enrichment endpoint."""
    capability = endpoint.get("capability") or ""
    endpoint_id = endpoint.get("id") or ""
    return (capability.startswith("people.") or capability in _PEOPLE_CAPABILITIES
            or ".people." in endpoint_id or endpoint.get("domain") == "people"
            or bool(_CONTACT_WORD.search(endpoint_id) or _CONTACT_WORD.search(capability)))
