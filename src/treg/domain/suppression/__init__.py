"""People opt-out: which identifiers name a person, how they are normalized and keyed, and which
catalog endpoints are checked.

Pure rules. An opted-out person is kept only as an HMAC digest of a normalized identifier, so the
list never holds an address; `application` keeps the list and asks it.
"""
from __future__ import annotations

import codecs
import hashlib
import hmac
import html
import re
import unicodedata
from functools import lru_cache
from urllib.parse import parse_qsl, unquote

from .jsonvalues import APART, JSON_DEPTH, KEY, json_leaves, loads, unescape

KINDS = ("email", "phone", "linkedin")
KEYCHECK_KIND = "keycheck"
KEYCHECK_VALUE = "treg-suppression-key-check-v1"

_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+'-])[A-Za-z0-9._%+'-]{1,64}"
                    r"@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
# Every local-part character RFC 5322 allows unquoted; read as a second match, since `=`, `/`, `?`
# and `&` also join a query (`email=jane@...`) where the narrow match above is the address.
_EMAIL_WIDE = re.compile(r"(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~-])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
                         r"@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
_WIDE_ONLY = re.compile(r"[!#$&*/=?^`{|}~]")
# An address with a letter outside ASCII (`jané@exämple.com`); read only in text that is not ASCII.
_EMAIL_UNICODE = re.compile(r"(?<![\w.%+'-])[\w.%+'-]{1,64}@(?:[^\W_]|-){1,63}(?:\.(?:[^\W_]|-){1,63}){1,8}")
# What makes a value worth decoding (`encoded`): an `@`, a `+` before a digit, a slash of a LinkedIn
# URL, a letter of `/in/` or a letter outside ASCII written %-encoded (any depth) or as an HTML
# character reference (with or without its `;`); a %-code or reference beside a plain `@` in an
# address; or a second layer (`&amp;#64;`, `%26%2364%3B`, `&#37;40`).
_SLASH = r"(?:%(?:25)*2f|&#0*47;?|&#x0*2f;?|&sol;?)"
_ENCODED_SIGN = re.compile(  # by first character, so the search tries one short branch per position
    rf"%(?:25)*(?:40|2b\d|2fin{_SLASH}|[c-f][0-9a-f]%(?:25)*[89ab][0-9a-f]|26(?:%(?:25)*23|[a-z]+%(?:25)*3b))"
    rf"|&(?:#0*(?:64|43;?\d|47;?in{_SLASH}|37)|#x0*(?:40|2b;?\d|2f;?in{_SLASH}|25)|commat|plus;?\d"
    rf"|sol;?in{_SLASH}|amp;(?:#|[a-z]+;))"
    r"|linkedin\.com\S{0,6}?[%&]",
    re.IGNORECASE)
# Every sign starts with one of these; a value without one (`%%%%`, `& `) needs no longer search.
_SIGN_START = re.compile(r"%[0-9a-f]{2}|&[#a-z]|linkedin\.com", re.IGNORECASE)
# The local part before and the domain after a plain `@`, with %-codes and references in them.
_LOCAL_BEFORE = re.compile(r"[\w.+'%&#;-]{1,80}$")
_DOMAIN_AFTER = re.compile(r"[\w.%&#;-]{1,255}")
_CODE = re.compile(r"%[0-9a-f]{2}|&#?\w{1,8};?", re.IGNORECASE)
# The references for `@`, `/` and `+`, also without their `;`: `html.unescape` reads `&#x40example`
# as one hex number and knows `&commat;` only in lower case.
_SIGN_REFERENCE = re.compile(r"&#x0*(40|2f|2b)(?![0-9a-f]*;)|&#0*(64|47|43)(?![0-9;])"
                             r"|&(commat|sol|plus);?", re.IGNORECASE)
_SIGN_CHARACTER = {"40": "@", "2f": "/", "2b": "+", "64": "@", "47": "/", "43": "+",
                   "commat": "@", "sol": "/", "plus": "+"}
_DECODE_ROUNDS = 6
_PERCENT_CODE = re.compile(r"%[0-9A-Fa-f]{2}")
_ISO_DATE = (r"(?:19|20)[0-9]{2}(?P<sep>[-/])(?:0[1-9]|1[0-2])(?P=sep)(?:0[1-9]|[12][0-9]|3[01])"
             r"(?:[T ](?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,9})?)?"
             r"(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?"
             r"(?![\sT().:\-/\u00a0\u202f\u2010-\u2015]{0,40}[0-9])")
_PHONE_RUN = re.compile(rf"(?<![\w.])(?:(?P<date>{_ISO_DATE})"
                        r"|\+?[0-9](?:[0-9\s().\-/\u00a0\u202f\u2010-\u2015]|T(?=[0-9])){0,40})")
_DIGITS = re.compile(r"[0-9]+")
_OTHER_DIGITS = re.compile(r"(?:(?![0-9])\d)+")
_LINKEDIN = re.compile(r"(?:linkedin\.com(?:/mwlite)?|(?<![\w./-]))/in/([^/?#\s\"'<>\\]+)", re.IGNORECASE)
_SLUG_LIST = re.compile(r"[,;|\s]+")
_SLUG_END = re.compile(r"[?#]")
_SLUG = re.compile(r"^[\w%-]{2,100}$")  # LinkedIn slugs may hold any letter (`jörg-müller`)
_GMAIL = ("gmail.com", "googlemail.com")  # one mailbox: Gmail serves both
PHONE_MIN, _PHONE_MAX = 7, 15
_INTL_PREFIXES = ("00", "011")  # dialled before a country code instead of `+`


def normalize(kind: str, raw: str) -> str | None:
    """The one form an identifier is keyed by, or None when `raw` is not one.

    Email: NFC, lowercase, the domain in punycode, no `+tag`, and on Gmail no dots in the local part and `gmail.com` for
    `googlemail.com` (Gmail ignores the dots and serves both domains). LinkedIn: the `/in/` profile
    slug (from a URL, or a path with or without its leading `/`) or `@handle`, lowercase, without a
    query or fragment. A phone has several keys, made when staff add it; a request is read for each
    form a phone may take there (`_run_phones`)."""
    if kind == "email":
        e = unicodedata.normalize("NFC", (raw or "").strip()).lower()
        local, _, domain = e.rpartition("@")
        if not local or not domain or "." not in domain:
            return None
        if not domain.isascii():
            try:
                domain = domain.encode("idna").decode("ascii")
            except UnicodeError:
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


def keycheck_digest(key: bytes) -> str:
    """The digest the key-check row holds when the list was written with `key`."""
    return digest(key, KEYCHECK_KIND, KEYCHECK_VALUE)


def key_check_state(stored: str | None, key: bytes | None, has_entries: bool) -> tuple[str, bool]:
    """(state, blocks) for the list's key-check digest `stored` (None when there is no row) and the
    key in use: `ok`, `mismatch` (another key wrote the row), `missing` (no row) or `unconfigured`
    (no key). A list with no entries is never blocked by its row: nobody on it can be missed."""
    if key is None:
        return "unconfigured", True
    if stored is None:
        return "missing", has_entries
    if hmac.compare_digest(stored, keycheck_digest(key)):
        return "ok", False
    return "mismatch", has_entries


def key_may_name(key: str) -> bool:
    """Whether an object key could hold an identifier, decided before any pattern runs: it holds an
    `@`, a LinkedIn profile path, a JSON escape, a `%` or a `&` (an encoded `@` or `/`), enough
    digits for a phone, or is itself JSON. A key
    is never read as a bare LinkedIn name, so no other key can hold one."""
    sign = _KEY_SIGN.search(key)
    if sign is None:
        return False
    if not sign.group().isdigit():
        return True
    return sum(map(str.isdigit, key)) >= PHONE_MIN or _KEY_TEXT_SIGN.search(key, sign.end()) is not None


def naming_keys(keys: list[str]) -> list[int]:
    """The positions of the keys that `key_may_name` takes; one search first, over them all."""
    if _KEY_SIGN.search("\n".join(keys)) is None:
        return []
    return [at for at, key in enumerate(keys) if key_may_name(key)]


_KEY_TEXT_SIGN = re.compile(r"[@\\{\[%&]|/in/", re.IGNORECASE)
_KEY_SIGN = re.compile(r"[@\\{\[%&]|/in/|\d", re.IGNORECASE)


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


def _intl_prefix(run: str, digits: str) -> int | None:
    """How many digits come before the country code: 0 after a `+`, 2 or 3 after `00` or `011`;
    None when the run has no international prefix."""
    if run[:1] == "+":
        return 0
    return next((len(p) for p in _INTL_PREFIXES if digits.startswith(p)), None)


@lru_cache(maxsize=4096)
def _run_phones(run: str) -> tuple[str, ...]:
    """Every number one run may hold: as written, without a `(0)` after its country code
    (`+33 (0)6 ...`), without a trunk `0` after a country code of 1 to 3 digits (`+33 06 ...`), and
    without a last group of digits that may be an extension (`415 555 0123 12`). A run too long for
    one number is read in pieces (`415 555 0123 415 555 0199`), and each side of a `/` alone."""
    out: set[str] = set()
    written = run.split()
    groups = [g if g.isdigit() else "".join(_DIGITS.findall(g)) for g in written]
    whole = "".join(groups)
    if not _add_whole(out, whole):
        _add_pieces(out, groups)
    if len(groups) > 1:
        _add_whole(out, "".join(groups[:-1]))
    if "(0)" in run:
        bare = ["".join(_DIGITS.findall(w.replace("(0)", ""))) if "(0)" in w else g
                for w, g in zip(written, groups)]
        _add_whole(out, "".join(bare))
        if len(bare) > 1:
            _add_whole(out, "".join(bare[:-1]))
    elif (prefix := _intl_prefix(run, whole)) is not None:
        last = len(groups[-1]) if len(groups) > 1 else 0
        for at in range(prefix + 1, prefix + 4):
            if whole[at:at + 1] == "0":
                cut = whole[:at] + whole[at + 1:]
                _add_whole(out, cut)
                if last and at < len(whole) - last:
                    _add_whole(out, cut[:-last])
    if "/" in run:
        for side in run.split("/"):
            if side.strip():
                out.update(_run_phones(side.strip()))
    return tuple(out)


def ascii_digits(text: str) -> str:
    """`text` with every decimal digit of another script (`٤`, `４`) written as its ASCII digit."""
    if text.isascii():
        return text
    return _OTHER_DIGITS.sub(lambda m: "".join(str(unicodedata.decimal(c)) for c in m.group()), text)


def _phones(text: str) -> set[str]:
    """Every phone number written in `text`, in each form `_run_phones` reads, with digits of any
    script read as ASCII digits. An ISO date or timestamp (`2026-12-03T10:15:00Z`) is not read."""
    out: set[str] = set()
    for m in _PHONE_RUN.finditer(ascii_digits(text)):
        if m.group("date") is None:
            out.update(_run_phones(m.group(0)))
    return out


# Field names under which a bare value is a LinkedIn profile slug on a checked LinkedIn tool (compared
# lowercase with `-` and `_` removed, against every segment of the field's key path); a name holding
# `linkedin` counts on any tool.
SLUG_WORDS = frozenset({"identifier", "publicidentifier", "profileidentifier", "profile", "profileurl",
                        "profileurlorurn", "username", "handle", "urn", "slug"})


def field_key(name: str) -> str:
    """A field name or dotted key path as slug fields are compared: lowercase, no `-` or `_`."""
    return name.lower().replace("-", "").replace("_", "")


def _slug_field(path: tuple[str, ...], slug_fields: frozenset[str] | None, words: bool) -> bool:
    """Whether a value at this key path is read as a bare LinkedIn slug. `slug_fields` is None off a
    checked endpoint: only a name holding `linkedin` then counts. A name in `SLUG_WORDS` counts only
    when `words` (a LinkedIn tool). An object's key is never one."""
    if path[-1:] == (KEY,):
        return False
    keys = [field_key(p) for p in path]
    if any("linkedin" in k for k in keys):
        return True
    if slug_fields is None:
        return False
    return (words and any(k in SLUG_WORDS for k in keys)) or ".".join(keys) in slug_fields


def _after_each_plus(emails: list[str]) -> list[str]:
    """Each address read from after each `+` in its local part."""
    out: list[str] = []
    for e in emails:
        end = e.find("@")
        at = e.find("+", 0, end)
        while at >= 0:
            out.append(e[at + 1:])
            at = e.find("+", at + 1, end)
    return out


_JOINERS = "='?&/|{}`"


def _last_joiner(match: str) -> int:
    local = match[:match.rindex("@")]
    return max(local.rfind(c) for c in _JOINERS)


def encoded(value: str) -> bool:
    """Whether `value` holds an identifier sign written %-encoded or as an HTML reference."""
    if "%" not in value and "&" not in value or _SIGN_START.search(value) is None:
        return False
    return _ENCODED_SIGN.search(value) is not None or "@" in value and _code_beside_at(value)


def _code_beside_at(value: str) -> bool:
    at = value.find("@")
    while at >= 0:
        local = _LOCAL_BEFORE.search(value, max(0, at - 80), at)
        domain = _DOMAIN_AFTER.match(value, at + 1)
        if any(m and _CODE.search(m.group()) for m in (local, domain)):
            return True
        at = value.find("@", at + 1)
    return False


def _reference(match: re.Match) -> str:
    return _SIGN_CHARACTER[next(g for g in match.groups() if g).lower()]


def decoded(value: str) -> str:
    """`value` with its %-encoding and HTML character references undone, layer by layer, up to
    `_DECODE_ROUNDS` rounds, so `jane%40example.com`, `jane&#64;example.com`, `jane&amp;#64;example.com`
    and a %-coded profile URL read as written plainly. `value` itself when there is nothing to undo."""
    out = value
    for _ in range(_DECODE_ROUNDS):
        before = out
        if _PERCENT_CODE.search(out) is not None:
            out = unquote(out)
        if "&" in out:
            out = html.unescape(_SIGN_REFERENCE.sub(_reference, out))
        if out == before:
            break
    return out


def identifiers(value: str, field: str = "", *, slug: bool | None = None,
                phones: bool = True) -> set[tuple[str, str]]:
    """Every (kind, normalized identifier) written in one value, as written and with its %-encoding
    and HTML character references undone (`decoded`; only the values joined by `APART` that are
    `encoded` are read again). The value is also read as a bare LinkedIn
    profile slug when `slug` is True, or, left None, when `field` is named for LinkedIn. Phones are
    left out when `phones` is False."""
    if not value:
        return set()
    out = _read(value, field, slug=slug, phones=phones)
    if "%" in value or "&" in value:
        changed = [plain for piece in value.split(APART)
                   if encoded(piece) and (plain := decoded(piece)) != piece]
        if changed:
            out |= _read(APART.join(changed), field, slug=slug, phones=phones)
    return out


def _read(value: str, field: str, *, slug: bool | None, phones: bool) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    if "@" in value:
        found = set(_EMAIL.findall(value))
        if not value.isascii():
            found.update(_EMAIL_UNICODE.findall(unicodedata.normalize("NFC", value)))
        if _WIDE_ONLY.search(value):
            wide = _EMAIL_WIDE.findall(value)
            found.update(wide)
            # These characters may also end an expression before the address (`address='jane!doe@`).
            found.update([m[i + 1:] for m in wide if (i := _last_joiner(m)) >= 0])
        # Form encoding writes a space as `+`, so `find+jane.doe+work@` may be `find jane.doe+work@`.
        found.update(_after_each_plus([f for f in found if "+" in f]))
        # `'` and `%` are valid in a local part (`o'brien@`) and are also an SQL string quote and a
        # LIKE wildcard (`'%jane@...%'`).
        found.update([f.lstrip("'%") for f in found if f[0] in "'%"])
        out.update(("email", n) for f in found if (n := normalize("email", f)))
    if phones:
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


def _scan(values, slug_fields: frozenset[str] | None, depth: int = 0, *,
          words: bool = False) -> set[tuple[str, str]]:
    """Identifiers in (key path, value) pairs. A value that is itself JSON is walked like a body,
    its keys added to the path, up to `JSON_DEPTH` levels; other text has its JSON escapes undone.
    Distinct values are read together, joined by `APART`, which ends every identifier pattern, once
    for those read as bare LinkedIn slugs and once for the rest."""
    out: set[tuple[str, str]] = set()
    by_path: dict[tuple[str, ...], dict[str, None]] = {}
    for path, value in values:
        if depth < JSON_DEPTH and value.lstrip()[:1] in ("{", "["):
            try:
                root = loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                out |= _scan(json_leaves(root, path, keys=naming_keys), slug_fields, depth + 1, words=words)
                continue
        by_path.setdefault(path, {})[value] = None
    texts: tuple[list[str], list[str]] = ([], [])
    for path, seen in by_path.items():
        texts[_slug_field(path, slug_fields, words)].extend(seen)
    for slug, joined in enumerate(texts):
        if joined:
            out |= identifiers(unescape(APART.join(joined)), slug=bool(slug))
    return out


def _template_slugs(path: str, template: str, slug_fields: frozenset[str],
                    words: bool) -> set[tuple[str, str]]:
    """Slugs in the path segments that the endpoint's path template names as an identity parameter
    (`/collect/{identifier}`). The template is matched against the tail of the request path."""
    tpl = [s for s in (template or "").split("/") if s]
    segs = [s for s in (path or "").split("?", 1)[0].split("/") if s]
    if not tpl or len(segs) < len(tpl):
        return set()
    out: set[tuple[str, str]] = set()
    for want, got in zip(tpl, segs[-len(tpl):]):
        if want.startswith("{") and want.endswith("}"):
            if _slug_field((want[1:-1],), slug_fields, words) and (n := normalize("linkedin", unquote(got))):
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
                           template: str = "", linkedin_tool: bool = False) -> set[tuple[str, str]]:
    """Identifiers in each query value (its name is the field) and each unquoted path segment.
    With `slug_fields` (a checked endpoint), a bare value is a slug under a name in `slug_fields`, on
    a `linkedin_tool` under any name in `SLUG_WORDS` too, and in a path segment the endpoint's
    `template` names that way."""
    out = _scan([*(((name,), value) for name, value in query),
                 *(((), unquote(segment)) for segment in (path or "").split("/") if segment)], slug_fields,
                words=linkedin_tool)
    if slug_fields is not None:
        out |= _template_slugs(path, template, slug_fields, linkedin_tool)
    return out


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
                      slug_fields: frozenset[str] | None, words: bool) -> set[tuple[str, str]]:
    if not body:
        return set()
    text = body_text(body)
    if text is None:
        text = body.decode("utf-8", errors="replace")
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    if kind == "application/x-www-form-urlencoded":
        return _scan((((name,), value) for name, value in
                      (*parse_qsl(text, keep_blank_values=True), *raw_query_pairs(text))), slug_fields,
                     words=words)
    if kind.endswith("json") or text.lstrip()[:1] in ("{", "["):
        try:
            root = loads(text)
        except (ValueError, RecursionError):
            return identifiers(unescape(text))
        return _scan(json_leaves(root, keys=naming_keys), slug_fields, 1, words=words)
    return identifiers(unescape(text))


def request_identifiers(query: list[tuple[str, str]], path: str, body: bytes, content_type: str,
                        slug_fields: frozenset[str] = frozenset(),
                        template: str = "", linkedin_tool: bool = False) -> set[tuple[str, str]]:
    """Every identifier a checked endpoint's request names: query, path and body. `slug_fields` are
    the endpoint's own LinkedIn identity fields (from its routing adapter and its `linkedin: true`
    parameters), as `field_key` keys; `template` is its catalog path; `linkedin_tool` (see
    `linkedin_tool`) also reads every name in `SLUG_WORDS` as one."""
    return (query_path_identifiers(query, path, slug_fields=slug_fields, template=template,
                                   linkedin_tool=linkedin_tool)
            | _body_identifiers(body, content_type, slug_fields, linkedin_tool))


# A date or time is not a phone number: `2026-12-02`, `02/12/2026`, `14:30`.
_DATE = re.compile(r"(?<!\d)(?<!\d[-/.])(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})"
                   r"(?:[T ]\d{1,2}:\d{2}(?::\d{2})?)?(?![-/.]?\d)|(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")


def note_names_someone(note: str) -> bool:
    """A staff note must say why, never who: True when it carries an email, a phone number or a
    LinkedIn profile path."""
    return bool(identifiers(_DATE.sub(" ", note or "")))


def applies(endpoint: dict) -> bool:
    """Whether a catalog endpoint is labelled `people_data`, and so is checked."""
    return bool(endpoint.get("people_data", False))


def linkedin_tool(endpoint: dict) -> bool:
    """Whether a catalog endpoint is a LinkedIn tool, by its `platform`: only there is a bare value
    under a generic name (`SLUG_WORDS`: `username`, `handle`, ...) a LinkedIn slug."""
    return str(endpoint.get("platform") or "").strip().lower() == "linkedin"
