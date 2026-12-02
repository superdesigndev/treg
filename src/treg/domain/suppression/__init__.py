"""People opt-out: which identifiers name a person, how they are normalized and keyed, and which
catalog endpoints are checked.

Pure rules. An opted-out person is kept only as an HMAC digest of a normalized identifier, so the
list never holds an address; `application` keeps the list and asks it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from functools import lru_cache
from urllib.parse import parse_qsl, unquote

KINDS = ("email", "phone", "linkedin")

# Every pattern is bounded and anchored to the start of a run, so a long run costs linear time.
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+'-])[A-Za-z0-9._%+'-]{1,64}"
                    r"@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
# A run of digits and the separators people write between them (spaces, dots, dashes, slashes,
# brackets, no-break spaces, Unicode dashes); bounded, so a long run is read in pieces.
_PHONE_RUN = re.compile(r"(?<![\w.])\+?\d[\d\s().\-/  ‐-―]{0,40}")
_DIGITS = re.compile(r"\d+")
_LINKEDIN = re.compile(r"linkedin\.com/in/([^/?#\s\"'<>\\]+)", re.IGNORECASE)
_SLUG = re.compile(r"^[\w%-]{2,100}$")  # LinkedIn slugs may hold any letter (`jörg-müller`)
_GMAIL = ("gmail.com", "googlemail.com")
_PHONE_MIN, _PHONE_MAX, _PHONE_KEY = 7, 15, 10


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


@lru_cache(maxsize=4096)
def _run_phones(run: str) -> tuple[str, ...]:
    digits = "".join(_DIGITS.findall(run))
    if _PHONE_MIN <= len(digits) <= _PHONE_MAX:
        return (digits[-_PHONE_KEY:],)
    if len(digits) < _PHONE_MIN:
        return ()
    out: set[str] = set()
    pieces = ["".join(_DIGITS.findall(p)) for p in run.split()]
    for i in range(len(pieces)):
        joined = ""
        for piece in pieces[i:i + 4]:
            joined += piece
            if len(joined) > _PHONE_MAX:
                break
            if len(joined) >= _PHONE_MIN:
                out.add(joined[-_PHONE_KEY:])
    return tuple(out)


def _phones(text: str) -> set[str]:
    """Every phone number written in `text`, normalized. A run with more digits than one number
    holds several (`415 555 0123 415 555 0199`): its space-separated pieces are then read alone
    and joined with up to three neighbours."""
    out: set[str] = set()
    for m in _PHONE_RUN.finditer(text):
        out.update(_run_phones(m.group(0)))
    return out


def identifiers(value: str, field: str = "") -> set[tuple[str, str]]:
    """Every (kind, normalized identifier) written in one value. A value under a field named for
    LinkedIn is also read as a bare profile slug."""
    if not value:
        return set()
    out: set[tuple[str, str]] = set()
    if "@" in value:
        out.update(("email", n) for m in _EMAIL.finditer(value) if (n := normalize("email", m.group(0))))
    out.update(("phone", n) for n in _phones(value))
    if "linkedin" in value.lower():
        out.update(("linkedin", n) for m in _LINKEDIN.finditer(value)
                   if (n := normalize("linkedin", m.group(1))))
    if "linkedin" in field.lower() and (n := normalize("linkedin", value)):
        out.add(("linkedin", n))
    return out


def query_path_identifiers(query: list[tuple[str, str]], path: str) -> set[tuple[str, str]]:
    """Identifiers in each query value (its name is the field) and each unquoted path segment."""
    out: set[tuple[str, str]] = set()
    for name, value in query:
        out |= identifiers(value, name)
    for segment in (path or "").split("/"):
        if segment:
            out |= identifiers(unquote(segment))
    return out


def _json_leaves(root: object):
    """(field, text) for every string and number in a JSON value; a list inherits its parent's key."""
    stack: list[tuple[str, object]] = [("", root)]
    while stack:
        field, value = stack.pop()
        if isinstance(value, dict):
            stack.extend((str(k), v) for k, v in value.items())
        elif isinstance(value, list):
            stack.extend((field, v) for v in value)
        elif isinstance(value, str):
            yield field, value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield field, str(value)


def _body_identifiers(body: bytes, content_type: str) -> set[tuple[str, str]]:
    if not body:
        return set()
    text = body.decode("utf-8", errors="replace")
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    out: set[tuple[str, str]] = set()
    if kind == "application/x-www-form-urlencoded":
        for name, value in parse_qsl(text, keep_blank_values=True):
            out |= identifiers(value, name)
        return out
    if kind.endswith("json") or text.lstrip()[:1] in ("{", "["):
        try:
            root = json.loads(text)
        except (ValueError, RecursionError):
            return identifiers(text)
        for field, leaf in _json_leaves(root):
            out |= identifiers(leaf, field)
        return out
    return identifiers(text)


def request_identifiers(query: list[tuple[str, str]], path: str, body: bytes,
                        content_type: str) -> set[tuple[str, str]]:
    """Every identifier a caller's request names: query, path and body."""
    return query_path_identifiers(query, path) | _body_identifiers(body, content_type)


def note_names_someone(note: str) -> bool:
    """A staff note must say why, never who: True when it carries an email or a phone number."""
    return bool(identifiers(note or ""))


def applies(endpoint: dict) -> bool:
    """Whether a catalog endpoint is labelled `people_data`, and so is checked."""
    return bool(endpoint.get("people_data", False))
