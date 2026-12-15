"""People opt-out, the answer side: which identifiers an answer names, and the answer without the rows
of a listed person, or why it must be withheld whole. Pure rules, read from the answer's structure alone
(docs/context/architecture/suppression.md)."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field

from ... import jsonspans
from . import PHONE_MIN, SLUG_WORDS, field_key, names, naming_keys
from . import decoded, encoded
from . import identifiers as _identifiers
from .jsonvalues import APART, JSON_DEPTH, JsonObject, json_leaves, loads, unescape
from .jsonvalues import KEY as _KEY

# The member or element position at each level: a repeated key is not ambiguous.
Path = tuple[int, ...]
Keys = tuple[str, ...]

_PHONE_PARTS = ("phone", "mobile", "landline", "msisdn", "whatsapp", "e164", "fax", "cellular", "telefon",
                "directdial")  # anywhere in a key
_PHONE_WORDS = frozenset({"tel", "cell", "dial", "sms", "mob"})  # only as a whole word of a key
_SAID_PHONE = "\0phone"  # stands on a key path for a field beside it that says "phone"
_KEY_MAX = 320  # longer than any email, profile URL or phone
_PHONE_AS_KEY = re.compile(
    r"\s*(?:\+[\d\s().\-]+|\(\d+\)[\d\s.\-]+|\d+(?:\s+\d+)+|(?:\d{1,3}[\-.])?\d{2,4}[\-.]\d{3,4}[\-.]\d{4})\s*")
_SAYS = ("type", "kind", "label")
_WRITTEN_PHONE = re.compile(r"\+[\s(]*\d|\d[\s()\-‐-―]+\d")
_AFTER_PHONE_WORD = re.compile(
    rf"(?:(?:{'|'.join(_PHONE_PARTS)})\w{{0,10}}|\b(?:{'|'.join(sorted(_PHONE_WORDS))}))\W{{0,5}}\d", re.IGNORECASE)
_DOTTED = re.compile(r"\s*\(?\d+\)?(?:\.\d+){2,}\s*")
_URL = re.compile(r"\s*(?:(?:[a-z][a-z0-9+.-]*:)?//|www\.)\S*\s*", re.IGNORECASE)
_DIGIT = re.compile(r"\d")
_LETTER = re.compile(r"[^\W\d_]")

_IDENTITY_KEYS = SLUG_WORDS | {"vanity"}
_NOT_IDENTITY = ("company", "school", "industry", "organization", "employer", "institut")

_HANDLE_KEYS = ("handle", "username", "identifier", "slug", "vanity", "url")
_IMAGE = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".avif", ".ico", ".bmp")

_NO_NUMBER = frozenset({"id", "ids", "at", "on", "date", "time", "verified", "type", "status", "code"})
_JUNK_EMAIL = re.compile(r"[!#$&*/=?^`{|}~]")

_SHARED = frozenset({"company", "companies", "school", "schools", "employer", "employers", "organization",
                     "organizations", "organisation", "organisations", "org", "industry", "institution",
                     "institutions", "university", "location", "locations", "place", "places"})
_EMAIL_WORDS = frozenset({"email", "emails", "mail", "mails"})
_HOME_PAGE_EMAIL = _EMAIL_WORDS | {"home", "page", "homepage", "address", "addresses"}
_DEPTH_MAX = 40
WORK_MAX = 10_000_000
_SIMILAR_ITEMS, _SIMILAR = 20, 0.5


def _shared(key: str) -> bool:
    """Whether a field holds what colleagues share: a company's or a place's, or a home page's email."""
    words = names.key_words(key)
    return not _SHARED.isdisjoint(words) or (
        words <= _HOME_PAGE_EMAIL and ("homepage" in words or {"home", "page"} <= words)
        and not _EMAIL_WORDS.isdisjoint(words))


def _phone_key(key: str) -> bool:
    folded = field_key(key)
    return (any(part in folded for part in _PHONE_PARTS)
            or not _PHONE_WORDS.isdisjoint(names.key_words(key)))


def _written_phone(value: str) -> bool:
    """Whether a number under no phone key is written as a phone: after a phone word, with a leading
    `+`, in groups, or in a sentence. A number that stands alone and a URL are not."""
    if not _DIGIT.search(value):
        return False
    if _AFTER_PHONE_WORD.search(value):
        return True
    if _URL.fullmatch(value):
        return False
    return (_WRITTEN_PHONE.search(value) is not None or _DOTTED.fullmatch(value) is not None
            or len(value.split(None, 1)) > 1 and _LETTER.search(value) is not None)


class _Reader:
    """How each value of one answer is read, by its key path and its text."""

    def __init__(self, slug_fields: frozenset[str], phone_tool: bool, *, sure: bool = False,
                 linkedin_tool: bool = False) -> None:
        self.slug_fields, self.phone_tool, self.sure = slug_fields, phone_tool, sure
        self.linkedin_tool = linkedin_tool
        self._paths: dict[Keys, tuple[bool, bool]] = {}
        self._keys: dict[str, tuple[str, bool, bool]] = {}

    def _key(self, key: str) -> tuple[str, bool, bool]:
        """(folded, names an organisation, names a phone)."""
        known = self._keys.get(key)
        if known is None:
            folded = field_key(key)
            known = self._keys[key] = folded, any(word in folded for word in _NOT_IDENTITY), _phone_key(key)
        return known

    def _path(self, keys: Keys) -> tuple[bool, bool]:
        """(a LinkedIn identity field, a phone field). An object's key is no identity field, and is
        read for phones when its object is."""
        known = self._paths.get(keys)
        if known is None and keys[-1:] == (_KEY,):
            known = self._paths[keys] = False, self._path(keys[:-1])[1] if keys[:-1] else self.phone_tool
        if known is None:
            read = [self._key(key) for key in keys]
            folded = [key for key, _, _ in read if key != _SAID_PHONE]
            identity = bool(folded) and not any(organisation for _, organisation, _ in read) and (
                "linkedin" in folded[-1] or (self.linkedin_tool and folded[-1] in _IDENTITY_KEYS)
                or folded[-1] in self.slug_fields or ".".join(folded) in self.slug_fields)
            phone = self.phone_tool or any(phone for _, _, phone in read)
            if self.sure:
                identity = identity and folded[-1].endswith(_HANDLE_KEYS)
                phone = (phone and _category(keys) not in ("id", "date")
                         and _NO_NUMBER.isdisjoint(names.key_words(keys[-1])))
            known = self._paths[keys] = identity, phone
        return known

    def ways(self, keys: Keys, value: str) -> tuple[bool, bool] | None:
        """(read as a bare LinkedIn name, read for phones); None when there is nothing to read."""
        identity, phone = self._path(keys)
        value = unescape(value)
        slug = identity and len(value.split(None, 1)) == 1 and not value.strip().isdigit()
        coded = ("%" in value or "&" in value) and encoded(value)
        if phone:
            phone = _DIGIT.search(value) is not None
        elif not self.sure:
            phone = _written_phone(value) or coded and _written_phone(decoded(value))
        if slug or phone or coded or "@" in value or "/in/" in value.lower():
            return slug, phone
        return None

    def read(self, values: Iterable[tuple[Keys, str]], depth: int = 1) -> set[tuple[str, str]]:
        """Identifiers in (key path, value) pairs; a value that is itself JSON is walked."""
        out: set[tuple[str, str]] = set()
        texts: dict[tuple[bool, bool], dict[str, None]] = {}
        for keys, value in values:
            if depth < JSON_DEPTH and (root := _parsed(value)) is not None:
                out |= self.read(_fields(root, keys), depth + 1)
            elif (ways := self.ways(keys, value)) is not None:
                texts.setdefault(ways, {})[value] = None
        for (slug, phone), seen in texts.items():
            out |= _identifiers(unescape(APART.join(seen)), slug=slug, phones=phone)
        return out


def _too_deep(root: list) -> bool:
    level = [root]
    for _ in range(_DEPTH_MAX):
        level = [inner for item in level
                 for inner in (map(_value, item) if isinstance(item, JsonObject) else item) if isinstance(inner, list)]
        if not level:
            return False
    return True


def _value(member: tuple[str, object]) -> object:
    return member[1]


def _document(text: str) -> list | str:
    """The object or list `text` holds, or why there is none to take a row from."""
    if text.lstrip()[:1] not in ("{", "["):
        return "no_row"
    try:
        root = loads(text)
    except ValueError:
        return "no_row"
    except RecursionError:
        return "too_deep"
    return "too_deep" if _too_deep(root) else root


def _parsed(text: str) -> list | None:
    root = _document(text)
    return None if isinstance(root, str) else root


def identifiers(text: str, slug_fields: frozenset[str] = frozenset(), *,
                phone_tool: bool = False, linkedin_tool: bool = False) -> set[tuple[str, str]]:
    """Every (kind, normalized identifier) an answer names. `slug_fields` are the endpoint's own
    LinkedIn identity fields; a generic identity name (`_IDENTITY_KEYS`) is one only on a
    `linkedin_tool`; a `phone_tool`'s answer is read for phones everywhere, as is text that is not
    JSON or is nested too deep."""
    root = _parsed(text)
    if root is None:
        return _identifiers(unescape(text), slug=False)
    return _Reader(slug_fields, phone_tool, linkedin_tool=linkedin_tool).read(_fields(root))


def sure_identifiers(text: str, slug_fields: frozenset[str] = frozenset(), *,
                     own_only: bool = False, linkedin_tool: bool = False) -> set[tuple[str, str]]:
    """The identifiers that surely are one person's: fewer than `identifiers` reads, which also takes
    a date, an id or a file name for one rather than miss a person. `own_only` leaves out the values
    under a field colleagues share inside their row."""
    root = _parsed(text)
    if root is not None:
        fields = ((keys, value) for _, keys, value, own in _leaves(root, rows=own_only)
                  if not any(map(_shared, own)))
    found = (_identifiers(unescape(text), slug=False, phones=False) if root is None
             else _Reader(slug_fields, False, sure=True, linkedin_tool=linkedin_tool).read(fields))
    return _surely(found)


def _surely(found: set[tuple[str, str]]) -> set[tuple[str, str]]:
    return {(kind, norm) for kind, norm in found
            if kind != "email" or not (_JUNK_EMAIL.search(norm) or norm.endswith(_IMAGE))}


def _says_phone(item: JsonObject) -> bool:
    return any(isinstance(value, str) and key.lower() in _SAYS and _phone_key(value) for key, value in item)


def _leaves(root: object, keys: Keys = (), *, rows: bool = False,
            with_keys: bool = True) -> Iterator[tuple[Path, Keys, str, Keys]]:
    """(position, key path, text, row keys) of every string and number, as `json_leaves` reads them,
    and, `with_keys`, of every object key that may hold an identifier (`naming_keys`), at its
    member's position under the key path `(*object's, _KEY)`. With `rows`, the row keys are those below the outermost list of similar objects on the path, else
    below the innermost list, else all; without, they are empty."""
    stack: list[tuple[Path, Keys, object, Keys, bool]] = [((), keys, root, keys, False)]
    while stack:
        path, keys, value, own, in_row = stack.pop()
        if isinstance(value, JsonObject):
            if _SAID_PHONE in keys:
                keys = tuple(key for key in keys if key != _SAID_PHONE)
            if _says_phone(value):
                keys = *keys, _SAID_PHONE
            if with_keys:
                for at in naming_keys([key for key, _ in value]):
                    yield (*path, at), (*keys, _KEY), value[at][0], own
            stack.extend(((*path, at), (*keys, key), item, (*own, key) if rows else own, in_row)
                         for at, (key, item) in enumerate(value))
        elif isinstance(value, list):
            if rows and not in_row:
                own, in_row = (), _similar(value)
            stack.extend(((*path, at), keys, item, own, in_row) for at, item in enumerate(value))
        elif isinstance(value, str):
            yield path, keys, value, own
        else:
            for _, text in json_leaves(value):
                yield path, keys, text, own


def _fields(root: object, keys: Keys = ()) -> Iterator[tuple[Keys, str]]:
    return ((keys, text) for _, keys, text, _ in _leaves(root, keys))


def _locate(root: list, reader: _Reader, listed: Callable[[str, str], bool],
            spend: Callable[[int], None]) -> list[Path]:
    known: dict[tuple[str, tuple[bool, bool]], bool] = {}
    out = []
    for path, keys, value, _ in _leaves(root):
        spend(len(path))
        ways = reader.ways(keys, value)
        if value.lstrip()[:1] in ("{", "["):
            hit = any(listed(kind, norm) for kind, norm in reader.read([(keys, value)]))
        elif ways is None:
            continue
        else:
            hit = known.get((value, ways))
            if hit is None:
                hit = known[value, ways] = any(
                    listed(kind, norm) for kind, norm in reader.read([(keys, value)]))
        if hit:
            out.append(path)
    return out


def _identifier_key(key: str) -> bool:
    """Whether a key is an email, a LinkedIn profile URL or a phone written as one (`+`, brackets or
    spaced groups, or dashed or dotted groups that end in four digits); never a date, an id or a bare
    run of digits. A %-encoded or HTML-encoded key is judged as it reads decoded."""
    if len(key) > _KEY_MAX:
        return False
    if encoded(key):
        key = decoded(key)
    if _PHONE_AS_KEY.fullmatch(key):
        return any(kind == "phone" for kind, _ in _identifiers(key, slug=False))
    return ("@" in key or "/in/" in key.lower()) and any(
        kind in ("email", "linkedin") for kind, _ in _identifiers(key, slug=False, phones=False))


def _similar(items: list) -> bool:
    """Whether a list holds at least two objects, with similar keys over its first items."""
    first = items[:_SIMILAR_ITEMS]
    if len(first) < 2 or not all(isinstance(item, JsonObject) for item in first):
        return False
    keys = [{key for key, _ in item} for item in first]
    scores = [len(a & b) / len(a | b) if a | b else 1.0
              for at, a in enumerate(keys) for b in keys[at + 1:]]
    return sum(scores) / len(scores) >= _SIMILAR


class _TooMuchWork(Exception):
    pass


class _Rows:
    """The rows that hold the values at some paths. A row is an item of the outermost list of similar
    objects that holds the value."""

    def __init__(self, people: names.People, spend: Callable[[int], None]) -> None:
        self._people, self._spend = people, spend
        self._similar: dict[int, bool] = {}
        self._values: dict[int, list | None] = {}
        self._named: dict[int, bool] = {}
        self._repeated: dict[int, set[str]] = {}
        self._lists: dict[Path, tuple[list, set[int]]] = {}

    def _repeats(self, item: JsonObject, key: str) -> bool:
        if id(item) not in self._repeated:
            counts = Counter(key for key, _ in item)
            self._repeated[id(item)] = {key for key, n in counts.items() if n > 1}
        return key in self._repeated[id(item)]

    def _is_list(self, items: list) -> bool:
        if id(items) not in self._similar:
            self._similar[id(items)] = _similar(items)
        return self._similar[id(items)]

    def _map_rows(self, item: JsonObject) -> list | None:
        """The values of an object keyed by identifiers, when they are a list of similar objects."""
        if id(item) not in self._values:
            self._spend(len(item))
            self._values[id(item)] = None
            if len(item) > 1 and all(map(_identifier_key, (key for key, _ in item))):
                values = [value for _, value in item]
                if _similar(values):
                    self._values[id(item)] = values
        return self._values[id(item)]

    def _names_people(self, items: list) -> bool:
        if id(items) not in self._named:
            self._named[id(items)] = self._people.two_people(items)
        return self._named[id(items)]

    def find(self, root: list, paths: list[Path]) -> set[Path] | str:
        for path in paths:
            self._spend(len(path))
            if reason := self._add(root, path):
                return reason
        for items, indexes in self._lists.values():
            if len(indexes) == len(items):
                return "one_person" if self._people.one_name(items) else "every_row"
        return {(*path, at) for path, (_, indexes) in self._lists.items() for at in indexes}

    def _add(self, root: list, path: Path) -> str:
        """Why the value at `path` is in no sure row; empty when its row is added."""
        value: object = root
        above: list[list] = []
        keys: list[str] = []
        row = None
        for depth, at in enumerate(path):
            if isinstance(value, JsonObject):
                key, inner = value[at]
                if self._repeats(value, key):
                    return "repeated_key"
                if row is None and (values := self._map_rows(value)) is not None:
                    row = inner
                    if reason := self._add_row(values, path[:depth], at, above, keys, value):
                        return reason
                    keys = []
                else:
                    keys.append(key)
            else:
                inner = value[at]
                if row is None and self._is_list(value):
                    row = inner
                    if reason := self._add_row(value, path[:depth], at, above, keys):
                        return reason
                    keys = []
            above.append(value)
            value = inner
            if row is not None and value is not row and isinstance(value, JsonObject):
                whose = names.not_person if isinstance(above[-1], JsonObject) else names.holds_companies
                if not (keys and whose(keys[-1])) and self._people.other(row, value):
                    return "other_person"
        return "" if row is not None else "no_row"

    def _add_row(self, items: list, path: Path, at: int, above: list[list], keys: list[str],
                 rows: JsonObject | None = None) -> str:
        if path not in self._lists:
            if any(self._people.about_one(container, rows) for container in reversed(above)):
                return "one_person"
            if any(names.holds_companies(key) or "account" in field_key(key) for key in keys):
                return "no_name"
            if self._people.same_subject(items):
                return "one_person"
            self._lists[path] = items, set()
        if at not in self._lists[path][1]:
            if not self._people.is_person(items[at]) and not self._names_people(items):
                return "no_name"
            self._lists[path][1].add(at)
        return ""


def _cut(text: str, rows: set[Path]) -> str:
    """`text` without the list items and object members at `rows`, every other byte as it was."""
    by_list: dict[Path, set[int]] = {}
    for row in rows:
        by_list.setdefault(row[:-1], set()).add(row[-1])
    inside: dict[Path, list[tuple[int, int]]] = {}

    def span(path: Path) -> tuple[int, int]:
        if not path:
            return jsonspans.skip(text, 0), len(text)
        above = path[:-1]
        if above not in inside:
            at, _ = span(above)
            inside[above] = ([(start, end) for _, _, start, end in jsonspans.members(text, at)[0]]
                             if text[at] == "{" else
                             [(start, end) for start, end, _ in jsonspans.elements(text, at)])
        return inside[above][path[-1]]

    pieces, done = [], 0
    for (start, end), indexes in sorted(((span(path), indexes) for path, indexes in by_list.items()),
                                        key=lambda found: found[0]):
        cut = jsonspans.without_members if text[start] == "{" else jsonspans.without_elements
        pieces += text[done:start], cut(text[start:end], 0, indexes)
        done = end
    return "".join((*pieces, text[done:]))


@dataclass(frozen=True)
class Removal:
    """`text` is the answer without `rows` rows, or None when it must be withheld whole for `reason`
    (the table in docs/context/architecture/suppression.md), with the kinds found for `left_over`.
    `skipped` counts, by kind, the values under a field colleagues share that would have withheld too.
    `values` counts the items taken out of lists of plain strings, when no row was cut."""

    text: str | None
    rows: int = 0
    reason: str = ""
    left: tuple[str, ...] = ()
    skipped: dict[str, int] = field(default_factory=dict)
    values: int = 0


def remove(text: str, slug_fields: frozenset[str], listed: Callable[[str, str], bool],
           phone_keys: Callable[[str], set[str]], *, phone_tool: bool = False,
           plain_lists: bool = False, linkedin_tool: bool = False) -> Removal:
    """The answer without every person `listed`. `phone_keys` gives the keys of the numbers some digits
    may be, none when they are no valid number. With `plain_lists`, an answer that names no person and
    holds the listed values only as items of lists of plain strings loses just those items."""
    root = _document(text)
    if root == "no_row":
        found = identifiers(text, slug_fields, phone_tool=phone_tool, linkedin_tool=linkedin_tool)
        return Removal(None, reason="no_row") if any(listed(*one) for one in found) else Removal(text)
    if isinstance(root, str):
        return Removal(None, reason=root)
    work = 0

    def spend(done: int) -> None:
        nonlocal work
        work += done
        if work > WORK_MAX:
            raise _TooMuchWork

    reader = _Reader(slug_fields, phone_tool, linkedin_tool=linkedin_tool)
    try:
        paths = _locate(root, reader, listed, spend)
        if not paths:
            return Removal(text)
        people = names.People(spend)
        items, emptied = _plain_items(root, paths, spend) if plain_lists else (set(), False)
        if items and not people.anyone(root):
            if emptied:
                return Removal(None, reason="every_row")
            rest = _cut(text, items)
            _, near = _kept(rest, reader)
            if any(listed(*one) for one in near):
                return Removal(None, reason="still_there")
            return Removal(rest, values=len(items))
        chosen = _Rows(people, spend).find(root, paths)
        if isinstance(chosen, str):
            return Removal(None, reason=chosen)
        rest = _cut(text, chosen)
        kept, near = _kept(rest, reader)
        if any(listed(*one) for one in near):
            return Removal(None, reason="still_there")
        removed = [_at(root, path) for path in chosen]
        removed += [((*keys[:-1], _KEY), keys[-1]) for path, (keys, _) in zip(chosen, removed)
                    if isinstance(_at(root, path[:-1])[1], JsonObject)]
        own, skipped = _removed_identifiers(removed, _Reader(slug_fields, False, sure=True, linkedin_tool=linkedin_tool),
                                              near, phone_keys, spend)
        left = {kind for kind, _ in own & near}
        handles = {norm for kind, norm in own if kind == "linkedin"}
        if handles and any(value.strip().lstrip("@").lower() in handles for _, value in kept):
            left.add("linkedin")
    except _TooMuchWork:
        return Removal(None, reason="too_much_work")
    if left:
        return Removal(None, reason="left_over", left=tuple(sorted(left)), skipped=skipped)
    return Removal(rest, len(chosen), skipped=skipped)


def rows_holding(text: str, slug_fields: frozenset[str], values: Sequence[frozenset[tuple[str, str]]], *,
                 phone_tool: bool = False, linkedin_tool: bool = False) -> list[int]:
    """For each group of `values` (kind, normalised identifier), how many rows of the answer hold
    one of them: items of the outermost list of similar objects, or members of an object keyed by
    identifiers whose values are similar objects. No name test, so a value colleagues share counts in
    every row. One pass over the answer whatever the number of groups. 0 when the answer is no JSON,
    too deep or too much work."""
    root = _parsed(text)
    if root is None:
        return [0] * len(values)
    work = 0

    def spend(done: int) -> None:
        nonlocal work
        work += done
        if work > WORK_MAX:
            raise _TooMuchWork

    groups: dict[tuple[str, str], list[int]] = {}
    for at, group in enumerate(values):
        for one in group:
            groups.setdefault(one, []).append(at)
    reader = _Reader(slug_fields, phone_tool, linkedin_tool=linkedin_tool)
    rows = _Rows(names.People(spend), spend)
    held: list[set[Path]] = [set() for _ in values]
    known: dict[tuple[str, tuple[bool, bool]], frozenset[int]] = {}
    try:
        for path, keys, value, _ in _leaves(root):
            spend(len(path))
            ways = reader.ways(keys, value)
            nested = value.lstrip()[:1] in ("{", "[")
            if not nested and ways is None:
                continue
            hits = known.get((value, ways)) if not nested else None
            if hits is None:
                hits = frozenset(at for one in reader.read([(keys, value)]) for at in groups.get(one, ()))
                if not nested:
                    known[value, ways] = hits
            if hits and (row := _row_of(root, path, rows)) is not None:
                for at in hits:
                    held[at].add(row)
    except _TooMuchWork:
        return [0] * len(values)
    return [len(found) for found in held]


def _row_of(root: list, path: Path, rows: _Rows) -> Path | None:
    value: object = root
    for depth, at in enumerate(path):
        if isinstance(value, JsonObject):
            if rows._map_rows(value) is not None:
                return path[:depth + 1]
            value = value[at][1]
        else:
            if rows._is_list(value):
                return path[:depth + 1]
            value = value[at]
    return None


def _kept(rest: str, reader: _Reader) -> tuple[list[tuple[Keys, str]], set[tuple[str, str]]]:
    """The kept answer's values and keys, and the identifiers in them."""
    kept_root = loads(rest)
    kept = list(_fields(kept_root))
    return kept, reader.read(kept)


def _plain_items(root: list, paths: list[Path], spend: Callable[[int], None]) -> tuple[set[Path], bool]:
    """`paths` when each is an item of a list of plain strings that is not itself an item of a list,
    else empty; and whether cutting them would leave such a list empty."""
    lists: dict[Path, tuple[int, set[int]] | None] = {}
    for path in paths:
        spend(len(path))
        if path[:-1] not in lists:
            _, above = _at(root, path[:-1])
            grand = _at(root, path[:-2])[1] if len(path) > 1 else None
            spend(len(above) if isinstance(above, list) else 1)
            lists[path[:-1]] = (len(above), set()) if (
                isinstance(above, list) and not isinstance(above, JsonObject)
                and all(isinstance(item, str) for item in above)
                and (not isinstance(grand, list) or isinstance(grand, JsonObject))) else None
        if (found := lists[path[:-1]]) is None:
            return set(), False
        found[1].add(path[-1])
    return set(paths), any(size == len(cut) for size, cut in filter(None, lists.values()))


def _removed_identifiers(
    removed: list[tuple[Keys, object]], reader: _Reader, near: set[tuple[str, str]],
    phone_keys: Callable[[str], set[str]], spend: Callable[[int], None],
) -> tuple[set[tuple[str, str]], dict[str, int]]:
    """The identifiers of the removed rows' people, a phone under all its keys; and, by kind, how many
    values under a field colleagues share that `near` holds too."""
    own: set[tuple[str, str]] = set()
    skipped: Counter[str] = Counter()
    plain = []
    values = dict.fromkeys((above, keys, value) for above, row in removed for keys, value in _fields(row))
    seen = set()
    for above, keys, value in values:
        shared = any(map(_shared, keys))
        if not shared and len(_DIGIT.findall(value)) < PHONE_MIN:
            plain.append(((*above, *keys), value))
            continue
        spend(10)
        found = _surely(reader.read([((*above, *keys), value)]))
        phones = {norm for kind, norm in found if kind == "phone"}
        if phones:
            spend(100)
            found = {one for one in found if one[0] != "phone"} | {("phone", key) for key in _numbers(phones, phone_keys)}
        if not shared:
            own |= found
        elif value not in seen:
            seen.add(value)
            skipped.update({kind for kind, _ in found & near})
    return own | _surely(reader.read(plain)), dict(skipped)


def _numbers(phones: set[str], phone_keys: Callable[[str], set[str]]) -> set[str]:
    """The keys of one value's phone. A form that begins a longer one lacks the last group: it counts
    only when the whole is no valid number, so that group is an extension."""
    ordered = sorted(phones)
    parts = {norm for norm, longer in zip(ordered, ordered[1:]) if longer.startswith(norm)}
    whole = phones - parts
    for forms in (whole, parts):
        if keys := set().union(*map(phone_keys, forms)):
            return keys | whole
    return whole


def _at(root: list, path: Path) -> tuple[Keys, object]:
    """The key path to the value at `path`, and the value."""
    keys: Keys = ()
    value: object = root
    for at in path:
        if isinstance(value, JsonObject):
            key, value = value[at]
            keys = *keys, key
        else:
            value = value[at]
    return keys, value


_CATEGORIES = (
    ("date", ("date", "time", "year", "month", "day", "created", "updated", "since", "until", "period")),
    ("count", ("count", "total", "num", "amount", "size", "follower", "following", "price", "revenue",
               "employee", "salary", "rank", "score", "rating", "percent", "ratio", "views", "likes",
               "funding")),
    ("location", ("address", "zip", "postal", "postcode", "street", "location", "city", "geo", "lat",
                  "lng", "lon")),
    ("url", ("url", "link", "href", "website", "domain", "uri", "photo", "image", "logo")),
    ("text", ("description", "bio", "summary", "about", "text", "content", "title", "headline", "body",
              "note", "message", "snippet", "comment", "caption", "name")),
)


def _category(keys: Keys) -> str:
    """A field name reduced to one fixed word, so a name that holds a person is never reported."""
    if not keys:
        return "none"
    key = field_key(keys[-1])
    if key in ("key", "pk") or key.endswith(("id", "ids", "urn")):
        return "id"
    return next((name for name, words in _CATEGORIES if any(word in key for word in words)), "other")


def skipped_phones(text: str, valid: Callable[[str], bool], *, most: int = 1000) -> Counter[str]:
    """How many distinct values hold a number `valid` takes for a phone that `identifiers` does not
    read, by field category. After `most` numbers the values left are counted as `not_tried`."""
    out: Counter[str] = Counter()
    root = _parsed(text)
    if root is None:
        return out
    reader = _Reader(frozenset(), False)
    seen: set[tuple[str, str]] = set()
    for _, keys, value, _ in _leaves(root, with_keys=False):
        ways = reader.ways(keys, value)
        if (ways is not None and ways[1]) or value.lstrip()[:1] in ("{", "["):
            continue
        category = _category(keys)
        if (category, value) in seen or not (numbers := [n for kind, n in _identifiers(value, slug=False) if kind == "phone"]):
            continue
        seen.add((category, value))
        for digits in numbers:
            if most == 0:
                out["not_tried"] += 1
                break
            most -= 1
            if valid(digits):
                out[category] += 1
                break
    return out
