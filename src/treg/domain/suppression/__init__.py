"""People suppression: which identifiers name a person, how they are normalized and keyed, and
which catalog endpoints are checked.

Pure rules. A suppressed person is kept only as an HMAC digest of a normalized identifier, so the
list never holds an address; `application.suppression` keeps the list, `application.call` asks it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from functools import lru_cache
from urllib.parse import unquote

KINDS = ("email", "phone", "linkedin")
# An answer naming a suppressed person's profile is about them too: refused like an email or phone.
ANSWER_KINDS = KINDS

# Bounded and anchored to the start of a run, so a long run without an `@` costs linear time.
# Two readings, both bounded and anchored to the start of a run (linear time): the common local-part
# characters, so `email=<a 64-character address>` reads the address; and every character a local
# part may hold (RFC 5322 atext), so `jane=work@acme.com` reads whole (with each tail, below).
_DOMAIN = r"@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}"
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+'-])[A-Za-z0-9._%+'-]{1,64}" + _DOMAIN)
_EMAIL_ATEXT = re.compile(r"(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~-])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,256}"
                          + _DOMAIN)
# Local-part characters that also join a name to a value in text (`email=jane@...`, `a|jane@...`):
# an address is read whole and from after each of them.
_EMAIL_JOINERS = frozenset("!#$%&'*/=?^`{|}~")
# A run of digits and the separators people write between them (spaces, dots, dashes, slashes,
# brackets, no-break spaces, Unicode dashes); bounded, so a long run is read in pieces.
_PHONE_RUN = re.compile(r"(?<![\w.])\+?\d[\d\s().\-/\u00a0\u202f\u2010-\u2015]{0,40}")
_DIGITS = re.compile(r"\d+")
_LINKEDIN = re.compile(r"linkedin\.com/in/([^/?#\s\"'<>\\]+)", re.IGNORECASE)
# A field named for LinkedIn holding a bare handle (`linkedin_public_identifier`, `linkedin_handle`).
_LINKEDIN_FIELD = re.compile(r"linkedin\w{0,40}[\"']?\s*+[:=]\s*+[\"']?([\w%-]{2,100})(?![\w%.:/-])",
                             re.IGNORECASE)
# The same fields holding a list: `"person_linkedin_public_identifiers": ["jane-doe", ...]`. The
# list stops at the next `[` too, so each try scans only to the next bracket (linear time).
_LINKEDIN_LIST = re.compile(r"linkedin\w{0,40}[\"']?\s*+:\s*+\[([^\[\]]*+)\]", re.IGNORECASE)
_LIST_ITEM = re.compile(r"[\"']([\w%-]{2,100})[\"']")
_SLUG = re.compile(r"^[\w%-]{2,100}$")  # LinkedIn slugs may hold any letter (`jörg-müller`)
# One JSON escape: `\uXXXX`, a quote, backslash or slash, or a control character (`\n`, `\t`, ...).
_JSON_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([\"\\/])|[bfnrt])")
_GMAIL = ("gmail.com", "googlemail.com")
_PHONE_MIN, _PHONE_MAX, _PHONE_KEY = 7, 15, 10

_PEOPLE_CAPABILITIES = frozenset({
    "companies.emails.list", "companies.emails.role", "companies.employees",
    "companies.employees.list", "companies.employees.search", "companies.founders",
    "companies.phone.find", "creators.search", "linkedin.company.people", "linkedin.user.profile",
    "linkedin.search.people",
})
_PEOPLE_CAPABILITY_PREFIXES = ("people.", "linkedin.profile.", "linkedin.company.followers")
_PEOPLE_DOMAINS = frozenset({"people", "contacts", "person", "lead"})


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


@lru_cache(maxsize=4)
def _keyed(key: bytes):
    return hmac.new(key, digestmod=hashlib.sha256)


def digest(key: bytes, kind: str, normalized: str) -> str:
    """Hex HMAC-SHA256 of one normalized identifier; the kind is part of the message."""
    mac = _keyed(key).copy()
    mac.update(f"{kind}\x1f{normalized}".encode())
    return mac.hexdigest()


def _readable(text: str) -> str:
    """`text` with JSON's escapes undone, so an escaped address still reads: `\\uXXXX` is its
    character, `\\n` and the other control escapes a space (else `\\njane@...` reads `njane@...`)."""
    if "\\" not in text:
        return text
    return _JSON_ESCAPE.sub(
        lambda m: chr(int(m.group(1), 16)) if m.group(1) else (m.group(2) or " "), text)


def _email_readings(address: str) -> tuple[str, ...]:
    """`jane=work@acme.com` is one address, and `email=jane@acme.com` is a name and an address:
    the whole match and each tail after a joining character are all read."""
    local, _, _ = address.rpartition("@")
    if not any(ch in _EMAIL_JOINERS for ch in local):
        return (address,)
    return (address, *(address[i + 1:] for i, ch in enumerate(local) if ch in _EMAIL_JOINERS))


def _phones(text: str) -> set[str]:
    """Every phone number written in `text`, normalized. A run with more digits than one number
    holds several (`415 555 0123 415 555 0199`): its space-separated pieces are then read alone
    and joined with up to three neighbours."""
    out: set[str] = set()
    for m in _PHONE_RUN.finditer(text):
        digits = "".join(_DIGITS.findall(m.group(0)))
        if _PHONE_MIN <= len(digits) <= _PHONE_MAX:
            out.add(digits[-_PHONE_KEY:])
            continue
        if len(digits) < _PHONE_MIN:
            continue
        pieces = ["".join(_DIGITS.findall(p)) for p in m.group(0).split()]
        for i in range(len(pieces)):
            joined = ""
            for piece in pieces[i:i + 4]:
                joined += piece
                if len(joined) > _PHONE_MAX:
                    break
                if len(joined) >= _PHONE_MIN:
                    out.add(joined[-_PHONE_KEY:])
    return out


def _json_profiles(text: str, wanted) -> set[str]:
    """LinkedIn profiles held by the keys `wanted` accepts, anywhere in a JSON document, whether one
    value or a list: read as JSON, so no length, spacing or odd item hides one. Empty when `text`
    is not JSON."""
    head = text.lstrip()[:1]
    if head not in ("{", "["):
        return set()
    try:
        stack = [json.loads(text)]
    except (ValueError, RecursionError):
        return set()
    out: set[str] = set()
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if wanted(key):
                    for one in (item if isinstance(item, list) else [item]):
                        if isinstance(one, str) and (n := normalize("linkedin", one)):
                            out.add(n)
                if isinstance(item, (dict, list)):
                    stack.append(item)
        elif isinstance(value, list):
            stack.extend(item for item in value if isinstance(item, (dict, list)))
    return out


def found(text: str, kinds: tuple[str, ...] = KINDS, structural: bool = True) -> set[tuple[str, str]]:
    """Every (kind, normalized identifier) written anywhere in `text`. `structural` also reads a
    JSON document as JSON for LinkedIn fields (a caller's request; an answer is read as text)."""
    raw = text
    text = _readable(text)
    out: set[tuple[str, str]] = set()
    if "email" in kinds and "@" in text:
        out.update(("email", n) for m in _EMAIL.finditer(text) if (n := normalize("email", m.group(0))))
        out.update(("email", n) for m in _EMAIL_ATEXT.finditer(text) for whole in _email_readings(m.group(0))
                   if (n := normalize("email", whole)))
    if "phone" in kinds:
        out.update(("phone", n) for n in _phones(text))
    if "linkedin" in kinds and "linkedin" in text.lower():
        out.update(("linkedin", n) for m in _LINKEDIN.finditer(text)
                   if (n := normalize("linkedin", m.group(1))))
        out.update(("linkedin", n) for m in _LINKEDIN_FIELD.finditer(text)
                   if (n := normalize("linkedin", m.group(1))))
        out.update(("linkedin", n) for m in _LINKEDIN_LIST.finditer(text)
                   for item in _LIST_ITEM.finditer(m.group(1))
                   if (n := normalize("linkedin", item.group(1))))
        if structural:
            out.update(("linkedin", n) for n in _json_profiles(raw, lambda key: "linkedin" in key.lower()))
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
    return (re.compile(alternatives + r"[\"']?\s*+[:=]\s*+[\"']?([\w%-]{2,100})(?![\w%.:/-])"),
            re.compile(alternatives + r"[\"']?\s*+:\s*+\[([^\[\]]*+)\]"))


def found_in_fields(text: str, names: frozenset[str]) -> set[tuple[str, str]]:
    """LinkedIn profiles given in the named fields of `text` (a query or a JSON body)."""
    if not names or not text:
        return set()
    field, listed = _field_pattern(names)
    raw = text
    text = _readable(text)
    out = {("linkedin", n) for m in field.finditer(text) if (n := normalize("linkedin", m.group(1)))}
    out.update(("linkedin", n) for m in listed.finditer(text) for item in _LIST_ITEM.finditer(m.group(1))
               if (n := normalize("linkedin", item.group(1))))
    out.update(("linkedin", n) for n in _json_profiles(raw, lambda key: key in names))
    return out


def blocked(text: str, key: bytes, digests: set[tuple[str, str]] | frozenset[tuple[str, str]],
            kinds: tuple[str, ...] = KINDS, structural: bool = True) -> bool:
    """Whether `text` names anyone whose (kind, digest) is in `digests`. Only the kinds the list
    holds are looked for: a list of emails alone never reads a phone number."""
    if not digests or not text:
        return False
    listed = {kind for kind, _ in digests}
    kinds = tuple(k for k in kinds if k in listed)
    if not kinds:
        return False
    return any((kind, digest(key, kind, value)) in digests
               for kind, value in found(text, kinds, structural))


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
    contacts and employees, people search, and any contact, lead or creator-enrichment endpoint."""
    capability = endpoint.get("capability") or ""
    endpoint_id = endpoint.get("id") or ""
    return (capability.startswith(_PEOPLE_CAPABILITY_PREFIXES) or capability in _PEOPLE_CAPABILITIES
            or ".people." in endpoint_id or endpoint.get("domain") in _PEOPLE_DOMAINS
            or bool(_CONTACT_WORD.search(endpoint_id) or _CONTACT_WORD.search(capability)))


def poll_endpoints(endpoints) -> frozenset[str]:
    """Endpoints that collect a checked endpoint's async result (`sixtyfour.jobs.get` returns
    what `sixtyfour.people.intelligence.start` found): checked like the endpoint that started it."""
    return frozenset(
        poll for e in endpoints if applies(e)
        if isinstance(e.get("async"), dict) and isinstance(e["async"].get("poll"), dict)
        and (poll := e["async"]["poll"].get("endpoint")))
