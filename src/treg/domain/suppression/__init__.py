"""People opt-out: which identifiers name a person, how they are normalized and keyed, and which
catalog endpoints are checked.

Pure rules. An opted-out person is kept only as an HMAC digest of a normalized identifier, so the
list never holds an address; `application` keeps the list and asks it.
"""
from __future__ import annotations

import codecs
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
# Every local-part character RFC 5322 allows unquoted; read as a second match, since `=`, `/`, `?`
# and `&` also join a query (`email=jane@...`) where the narrow match above is the address.
_EMAIL_WIDE = re.compile(r"(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~-])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
                         r"@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
_WIDE_ONLY = re.compile(r"[!#$&*/=?^`{|}~]")
# A run of digits and the separators people write between them (spaces, dots, dashes, slashes,
# brackets, no-break spaces, Unicode dashes); bounded, so a long run is read in pieces.
_PHONE_RUN = re.compile(r"(?<![\w.])\+?\d[\d\s().\-/  ‐-―]{0,40}")
_DIGITS = re.compile(r"\d+")
# A profile URL, its mobile `/mwlite/` form, or a bare `/in/<slug>` path that starts a value or a
# word (not one inside another path such as `/v1/in/x`).
_LINKEDIN = re.compile(r"(?:linkedin\.com(?:/mwlite)?|(?<![\w./-]))/in/([^/?#\s\"'<>\\]+)", re.IGNORECASE)
_SLUG_LIST = re.compile(r"[,;|\s]+")
_SLUG_END = re.compile(r"[?#]")
_SLUG = re.compile(r"^[\w%-]{2,100}$")  # LinkedIn slugs may hold any letter (`jörg-müller`)
_GMAIL = ("gmail.com", "googlemail.com")  # one mailbox: Gmail serves both
PHONE_MIN, _PHONE_MAX = 7, 15  # digits in a run read as a phone
_INTL_PREFIXES = ("00", "011")  # dialled before a country code instead of `+`


def normalize(kind: str, raw: str) -> str | None:
    """The one form an identifier is keyed by, or None when `raw` is not one.

    Email: lowercase, no `+tag`, and on Gmail no dots in the local part and `gmail.com` for
    `googlemail.com` (Gmail ignores the dots and serves both domains). LinkedIn: the `/in/` profile
    slug (from a URL, or a path with or without its leading `/`) or `@handle`, lowercase, without a
    query or fragment. A phone has several keys, made when staff add it; a request is read for each
    form a phone may take there (`_run_phones`)."""
    if kind == "email":
        e = (raw or "").strip().lower()
        local, _, domain = e.rpartition("@")
        if not local or not domain or "." not in domain:
            return None
        local = local.split("+", 1)[0]
        if domain in _GMAIL:
            local, domain = local.replace(".", ""), _GMAIL[0]
        return f"{local}@{domain}" if local else None
    if kind == "linkedin":
        s = (raw or "").strip()
        m = _LINKEDIN.search(s)
        slug = m.group(1) if m else _SLUG_END.split(s, maxsplit=1)[0]
        slug = unquote(slug).strip().strip("/").lower().removeprefix("in/").removeprefix("@")
        return slug if _SLUG.match(slug) else None
    if kind == "phone":
        raise ValueError("a phone has several keys, made when staff add it")
    raise ValueError(f"unknown identifier kind: {kind}")


@lru_cache(maxsize=4)
def _keyed(key: bytes):
    return hmac.new(key, digestmod=hashlib.sha256)


def digest(key: bytes, kind: str, normalized: str) -> str:
    """Hex HMAC-SHA256 of one normalized identifier; the kind is part of the message."""
    mac = _keyed(key).copy()
    mac.update(f"{kind}\x1f{normalized}".encode())
    return mac.hexdigest()


def _add_forms(out: set[str], digits: str) -> None:
    """Add one digit run as written, without an international prefix (`00`, `011`) and without a
    trunk `0`, each kept when it is 7 to 15 digits long."""
    n = len(digits)
    if PHONE_MIN <= n <= _PHONE_MAX:
        out.add(digits)
    if digits[:1] == "0":
        for cut in (1, *(len(p) for p in _INTL_PREFIXES if digits.startswith(p))):
            if PHONE_MIN <= n - cut <= _PHONE_MAX:
                out.add(digits[cut:])


def _add_whole(out: set[str], digits: str) -> bool:
    """Add a run read as one number; False when it holds too many digits for one."""
    if len(digits) > _PHONE_MAX and not any(
            digits.startswith(p) and len(digits) - len(p) <= _PHONE_MAX for p in _INTL_PREFIXES):
        return False
    _add_forms(out, digits)
    return True


def _add_pieces(out: set[str], groups: list[str]) -> None:
    """A run with more digits than one number: its space-separated groups read alone and joined
    with up to three neighbours, as written."""
    for i in range(len(groups)):
        joined = ""
        for group in groups[i:i + 4]:
            joined += group
            if len(joined) > _PHONE_MAX:
                break
            if len(joined) >= PHONE_MIN:
                out.add(joined)


@lru_cache(maxsize=4096)
def _run_phones(run: str) -> tuple[str, ...]:
    """Every number one run may hold: as written, without a `(0)` after its country code
    (`+33 (0)6 ...`), and without a last group of digits that may be an extension (`415 555 0123 12`).
    A run too long for one number is read in pieces (`415 555 0123 415 555 0199`)."""
    out: set[str] = set()
    written = run.split()
    groups = ["".join(_DIGITS.findall(g)) for g in written]
    if not _add_whole(out, "".join(groups)):
        _add_pieces(out, groups)
    if len(groups) > 1:
        _add_whole(out, "".join(groups[:-1]))
    if "(0)" in run:
        bare = ["".join(_DIGITS.findall(w.replace("(0)", ""))) if "(0)" in w else g
                for w, g in zip(written, groups)]
        _add_whole(out, "".join(bare))
        if len(bare) > 1:
            _add_whole(out, "".join(bare[:-1]))
    return tuple(out)


def _phones(text: str) -> set[str]:
    """Every phone number written in `text`, in each form `_run_phones` reads. A run with more
    digits than one number holds several (`415 555 0123 415 555 0199`): its space-separated pieces
    are then read alone and joined with up to three neighbours."""
    out: set[str] = set()
    for m in _PHONE_RUN.finditer(text):
        out.update(_run_phones(m.group(0)))
    return out


# Field names under which a bare value is a LinkedIn profile slug on a checked endpoint (compared
# lowercase with `-` and `_` removed, against every segment of the field's key path); a name holding
# `linkedin` counts too.
SLUG_WORDS = frozenset({"identifier", "publicidentifier", "profileidentifier", "profile", "profileurl",
                        "profileurlorurn", "username", "handle", "urn", "slug"})


def field_key(name: str) -> str:
    """A field name or dotted key path as slug fields are compared: lowercase, no `-` or `_`."""
    return name.lower().replace("-", "").replace("_", "")


def _slug_field(path: tuple[str, ...], slug_fields: frozenset[str] | None) -> bool:
    """Whether a value at this key path is read as a bare LinkedIn slug. `slug_fields` is None off a
    checked endpoint: only a name holding `linkedin` then counts."""
    keys = [field_key(p) for p in path]
    if any("linkedin" in k for k in keys):
        return True
    if slug_fields is None:
        return False
    return any(k in SLUG_WORDS for k in keys) or ".".join(keys) in slug_fields


def identifiers(value: str, field: str = "", *, slug: bool | None = None) -> set[tuple[str, str]]:
    """Every (kind, normalized identifier) written in one value. The value is also read as a bare
    LinkedIn profile slug when `slug` is True, or, left None, when `field` is named for LinkedIn."""
    if not value:
        return set()
    out: set[tuple[str, str]] = set()
    if "@" in value:
        found = set(_EMAIL.findall(value))
        if _WIDE_ONLY.search(value):
            found.update(_EMAIL_WIDE.findall(value))
        # Form encoding writes a space as `+`, so `find+jane.doe+work@` may be `find jane.doe+work@`.
        found.update([f[i + 1:] for f in found for i, c in enumerate(f.partition("@")[0]) if c == "+"])
        # `'` and `%` are valid in a local part (`o'brien@`) and are also an SQL string quote and a
        # LIKE wildcard (`'%jane@...%'`).
        found.update([f.lstrip("'%") for f in found if f[0] in "'%"])
        out.update(("email", n) for f in found if (n := normalize("email", f)))
    out.update(("phone", n) for n in _phones(value))
    if "/in/" in value.lower():
        out.update(("linkedin", n) for m in _LINKEDIN.finditer(value)
                   if (n := normalize("linkedin", m.group(1))))
    if slug is None:
        slug = "linkedin" in field.lower()
    if slug:
        out.update(("linkedin", n) for piece in set(_SLUG_LIST.split(value))
                   if (n := normalize("linkedin", piece)))
    return out


_JSON_DEPTH = 3  # a JSON value inside a JSON string inside a query value, and so on, read this deep
_ESCAPE = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(["\\/bfnrt]))')
_SIMPLE_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _unescape(text: str) -> str:
    """Text with its JSON escapes undone (`\\u002e` -> `.`, `\\/` -> `/`), so an identifier written
    escaped in text that is not valid JSON is still seen. One linear pass."""
    if "\\" not in text:
        return text
    return _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)) if m.group(1) else _SIMPLE_ESCAPES[m.group(2)], text)


class _Object(list):
    """A JSON object as its (key, value) pairs, so a repeated key keeps every value."""


def _loads(text: str) -> object:
    return json.loads(text, object_pairs_hook=_Object)


def _value_identifiers(value: str, path: tuple[str, ...], slug_fields: frozenset[str] | None,
                       depth: int = 0) -> set[tuple[str, str]]:
    """Identifiers in one value at a key path. A value that is itself JSON is walked like a body,
    its keys added to the path, up to `_JSON_DEPTH` levels; other text has its JSON escapes undone."""
    if depth < _JSON_DEPTH and value.lstrip()[:1] in ("{", "["):
        try:
            root = _loads(value)
        except (ValueError, RecursionError):
            pass
        else:
            return _walk(root, path, slug_fields, depth + 1)
    return identifiers(_unescape(value), slug=_slug_field(path, slug_fields))


def _walk(root: object, path: tuple[str, ...], slug_fields: frozenset[str] | None,
          depth: int) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for leaf_path, leaf in _json_leaves(root, path):
        out |= _value_identifiers(leaf, leaf_path, slug_fields, depth)
    return out


def _template_slugs(path: str, template: str, slug_fields: frozenset[str]) -> set[tuple[str, str]]:
    """Slugs in the path segments that the endpoint's path template names as an identity parameter
    (`/collect/{identifier}`). The template is matched against the tail of the request path."""
    tpl = [s for s in (template or "").split("/") if s]
    segs = [s for s in (path or "").split("?", 1)[0].split("/") if s]
    if not tpl or len(segs) < len(tpl):
        return set()
    out: set[tuple[str, str]] = set()
    for want, got in zip(tpl, segs[-len(tpl):]):
        if want.startswith("{") and want.endswith("}"):
            if _slug_field((want[1:-1],), slug_fields) and (n := normalize("linkedin", unquote(got))):
                out.add(("linkedin", n))
        elif want != got:
            return set()
    return out


def raw_query_pairs(raw_query: str) -> list[tuple[str, str]]:
    """The query or form pairs whose raw text holds a `+`, decoded keeping it. Form decoding reads a
    raw `+` as a space, but many providers read it as a literal `+`, as in `jane+work@acme.com`."""
    out: list[tuple[str, str]] = []
    for pair in (raw_query or "").split("&"):
        if "+" in pair:
            name, _, value = pair.partition("=")
            out.append((unquote(name), unquote(value)))
    return out


def query_path_identifiers(query: list[tuple[str, str]], path: str, *,
                           slug_fields: frozenset[str] | None = None,
                           template: str = "") -> set[tuple[str, str]]:
    """Identifiers in each query value (its name is the field) and each unquoted path segment.
    With `slug_fields` (a checked endpoint), a bare value is a slug under any name in `SLUG_WORDS` or
    `slug_fields`, and in a path segment the endpoint's `template` names that way."""
    out: set[tuple[str, str]] = set()
    for name, value in query:
        out |= _value_identifiers(value, (name,), slug_fields)
    for segment in (path or "").split("/"):
        if segment:
            out |= _value_identifiers(unquote(segment), (), slug_fields)
    if slug_fields is not None:
        out |= _template_slugs(path, template, slug_fields)
    return out


def _json_leaves(root: object, prefix: tuple[str, ...] = ()):
    """(key path, text) for every string and number in a JSON value parsed by `_loads`; a list item
    keeps its parent's path. A whole-number float is read as an int (`4155550100.0` is a phone)."""
    stack: list[tuple[tuple[str, ...], object]] = [(prefix, root)]
    while stack:
        path, value = stack.pop()
        if isinstance(value, _Object):
            stack.extend(((*path, str(k)), v) for k, v in value)
        elif isinstance(value, list):
            stack.extend((path, v) for v in value)
        elif isinstance(value, str):
            yield path, value
        elif isinstance(value, float) and value.is_integer():
            yield path, str(int(value))
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield path, str(value)


_BOMS = ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
         (codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))


def body_text(body: bytes) -> str | None:
    """A request body as text: by its byte order mark when it has one, else UTF-8. None when it
    cannot be read that way, or holds a NUL byte (UTF-16 or UTF-32 sent without a mark), so its
    identifiers would go unseen."""
    for bom, encoding in _BOMS:
        if body.startswith(bom):
            try:
                return body.decode(encoding)
            except UnicodeDecodeError:
                return None
    if b"\x00" in body:
        return None
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _body_identifiers(body: bytes, content_type: str,
                      slug_fields: frozenset[str] | None) -> set[tuple[str, str]]:
    if not body:
        return set()
    text = body_text(body)
    if text is None:
        text = body.decode("utf-8", errors="replace")
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    out: set[tuple[str, str]] = set()
    if kind == "application/x-www-form-urlencoded":
        for name, value in [*parse_qsl(text, keep_blank_values=True), *raw_query_pairs(text)]:
            out |= _value_identifiers(value, (name,), slug_fields)
        return out
    if kind.endswith("json") or text.lstrip()[:1] in ("{", "["):
        try:
            root = _loads(text)
        except (ValueError, RecursionError):
            return identifiers(_unescape(text))
        return _walk(root, (), slug_fields, 1)
    return identifiers(_unescape(text))


def request_identifiers(query: list[tuple[str, str]], path: str, body: bytes, content_type: str,
                        slug_fields: frozenset[str] = frozenset(),
                        template: str = "") -> set[tuple[str, str]]:
    """Every identifier a checked endpoint's request names: query, path and body. `slug_fields` are
    the endpoint's own LinkedIn identity fields (from its routing adapter), as `field_key` keys;
    `template` is its catalog path."""
    return (query_path_identifiers(query, path, slug_fields=slug_fields, template=template)
            | _body_identifiers(body, content_type, slug_fields))


# A date or time is not a phone number: `2026-12-02`, `02/12/2026`, `14:30`.
_DATE = re.compile(r"(?<!\d)(?<!\d[-/.])(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})"
                   r"(?:[T ]\d{1,2}:\d{2}(?::\d{2})?)?(?![-/.]?\d)|(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")


def note_names_someone(note: str) -> bool:
    """A staff note must say why, never who: True when it carries an email or a phone number."""
    return bool(identifiers(_DATE.sub(" ", note or "")))


def applies(endpoint: dict) -> bool:
    """Whether a catalog endpoint is labelled `people_data`, and so is checked."""
    return bool(endpoint.get("people_data", False))
