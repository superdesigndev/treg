"""People opt-out, names in an answer: whether a field names a person, whose names an object holds, and
whether a text still says one of them. The rule is in docs/context/architecture/suppression.md."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator

from . import field_key
from .jsonvalues import JsonObject

Words = tuple[str, ...]

# A key holding one of these, or one of these as a whole word, names a company, a place or a job.
_NOT_PERSON_PARTS = ("company", "school", "industry", "organization", "organisation", "employer", "institut",
                     "universit", "carrier", "location", "job", "experience", "education")
_NOT_PERSON_WORDS = frozenset({
    "org", "team", "college", "source", "publisher", "brand", "group", "product", "project", "workspace",
    "campaign", "city", "country", "state", "region", "place", "title", "position", "role", "department"})

_NAME_KEYS = ("fullname", "firstname", "lastname", "displayname", "personname")
_MAYBE_NAME_KEYS = ("name", "author")  # may also name a company, a site or a contact label
_HALF = re.compile(r"(.*)(?:first|last|given|family)name")
_LABELS = frozenset({"work", "home", "personal", "business", "office", "email", "phone", "mobile",
                     "primary", "main", "other", "direct", "linkedin", "twitter", "github", "facebook",
                     "instagram", "website", "company"})
_NAME_MAX = 100
_TOKEN = re.compile(r"[^\W_]+")
_KEY_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_HEADLINE = re.compile(r"\s[-\u2013\u2014|]\s.*", re.DOTALL)
_BRACKETS = re.compile(r"\([^()]*\)")
_TITLE = re.compile(r"\b(?:dr|prof|professor|mr|mrs|ms|ph\.?\s?d|m\.?b\.?a)\b\.?")


def key_words(key: str) -> set[str]:
    """The words of a field name: `companyPhone` and `company_phone` are `company` and `phone`."""
    return {word.lower() for word in _KEY_WORD.findall(key)}


def not_person(key: str) -> bool:
    return holds_companies(key) or not _NOT_PERSON_WORDS.isdisjoint(key_words(key))


def holds_companies(key: str) -> bool:
    """Whether a list under `key` is not one of people; a `team` or a `group` may be."""
    folded = field_key(key)
    return any(part in folded for part in _NOT_PERSON_PARTS)


def _fold(text: str) -> str:
    """Lowercase, with no accents."""
    text = text.casefold()
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def words(text: str) -> Words:
    return tuple(_TOKEN.findall(_fold(text)))


def name_words(value: str) -> Words:
    """A name's words, first name first, without titles, degrees, brackets and a headline after it."""
    text = _TITLE.sub(" ", _BRACKETS.sub(" ", _HEADLINE.sub("", _fold(value))))
    last, _, first = text.partition(",")
    if _TOKEN.search(last) and _TOKEN.search(first):
        text = f"{first} {last}"
    return tuple(_TOKEN.findall(text))


def _same(a: Words, b: Words) -> bool:
    return set(a) <= set(b) or set(b) <= set(a) or (a[0], a[-1]) == (b[0], b[-1])


class People:
    """The names in one answer. Each object is read once; `spend` is told how much work was done."""

    def __init__(self, spend: Callable[[int], None]) -> None:
        self._spend = spend
        self._own: dict[tuple[int, bool], set[Words]] = {}
        self._about: dict[int, bool] = {}
        self._others: dict[tuple[int, int], bool] = {}

    def _is_name(self, key: str, value: str, *, loose: bool, under: bool = False) -> bool:
        """Whether the string `value` under `key` names a person. `under`: an object above it is a
        company's, a place's or a job's."""
        folded = field_key(key)
        sure = folded in _NAME_KEYS
        maybe = folded in _MAYBE_NAME_KEYS
        wider = loose and (folded.endswith(_NAME_KEYS) or _HALF.fullmatch(folded) is not None)
        if not (sure or maybe or wider) or len(value) > _NAME_MAX or not any(map(str.isalpha, value)):
            return False
        if under and (maybe or folded.endswith("displayname")):
            return False
        if not _LABELS.isdisjoint(words(value)) or not_person(key):
            return False
        return sure or loose or len(value.split()) > 1

    def _objects(self, value: object, *, loose: bool) -> Iterator[tuple[JsonObject, bool, bool]]:
        """(object, is the value of a name field, is under a company, place or job) for `value` and the
        objects inside it that are in no list. Loose also opens a list of one, and goes under a company."""
        stack = [(value, False, False)]
        while stack:
            item, is_name, under = stack.pop()
            while loose and isinstance(item, list) and not isinstance(item, JsonObject) and len(item) == 1:
                item = item[0]
            if not isinstance(item, JsonObject) or (loose and self._about.get(id(item)) is False):
                continue
            self._spend(len(item))
            yield item, is_name, under
            for key, inner in item:
                if isinstance(inner, list):
                    bad = not_person(key) or not loose and "account" in field_key(key)
                    if loose or not bad:
                        named = field_key(key).endswith((*_NAME_KEYS, *_MAYBE_NAME_KEYS))
                        stack.append((inner, loose and named, under or bad))

    def is_person(self, row: object) -> bool:
        """Whether a row names a person, in itself or in an object inside it."""
        return any(isinstance(value, str) and self._is_name(key, value, loose=False)
                   for item, _, _ in self._objects(row, loose=False) for key, value in item)

    def about_one(self, container: list) -> bool:
        """Whether `container`, above a list, names a person in itself or beside the list."""
        if id(container) not in self._about:
            beside = [container] if isinstance(container, JsonObject) else container
            self._about[id(container)] = any(
                isinstance(value, str) and self._is_name("name" if is_name else key, value, loose=True, under=under)
                for one in beside for item, is_name, under in self._objects(one, loose=True) for key, value in item)
        return self._about[id(container)]

    def own(self, item: JsonObject, *, is_name: bool = False) -> set[Words]:
        """The names in an object's own fields, a first and a last name joined."""
        known = self._own.get((id(item), is_name))
        if known is None:
            self._spend(len(item))
            known = self._own[id(item), is_name] = set()
            halves: dict[str, list[str]] = defaultdict(list)
            for key, value in item:
                if isinstance(value, str) and self._is_name("name" if is_name else key, value, loose=True):
                    half = _HALF.fullmatch(field_key(key))
                    if is_name or half:
                        halves[half[1] if half else ""].extend(name_words(value))
                    else:
                        known.add(name_words(value))
            known.update(tuple(dict.fromkeys(half)) for half in halves.values())
            known.discard(())
        return known

    def all(self, row: object) -> set[Words]:
        """The names a row holds; a single word only when it has no fuller name."""
        found: set[Words] = set()
        for item, _, _ in self._objects(row, loose=False):
            found |= self.own(item)
            for key, inner in item:
                if isinstance(inner, JsonObject) and field_key(key).endswith((*_NAME_KEYS, *_MAYBE_NAME_KEYS)):
                    found |= self.own(inner, is_name=True)
        return {name for name in found if len(name) > 1} or found

    def other(self, row: JsonObject, item: JsonObject) -> bool:
        """Whether `item`, an object inside `row`, names someone `row` does not."""
        known = self._others.get((id(row), id(item)))
        if known is None:
            own = self.own(row) or self.all(row)
            theirs = self.own(item)
            self._spend(len(own) * len(theirs))
            known = self._others[id(row), id(item)] = bool(own) and any(
                not any(_same(name, mine) for mine in own) for name in theirs)
        return known


class Search:
    """Finds people's names in a JSON value: as whole words in a string or a key, or split over two
    fields of one object. A full name is found by its first and last word, whatever is between."""

    def __init__(self, people: Iterable[Words]) -> None:
        self._phrases: set[Words] = set()
        self._ends: set[Words] = set()
        self._firsts: dict[Words, set[str]] = defaultdict(set)
        for name in people:
            first, last = name[0], name[-1]
            self._phrases |= {name, (first, last), (last, first)} if len(name) > 1 else {name}
            self._ends |= {(first, last), (last, first)}
            for at in range(1, len(name)):
                self._firsts[name[at:]].add(first)
        self._words = frozenset(word for phrase in self._phrases for word in phrase)
        self._lengths = {len(phrase) for phrase in self._phrases}

    def _says(self, text: str) -> bool:
        said = words(text)
        if self._words.isdisjoint(said):
            return False
        if any(said[at:at + n] in self._phrases for n in self._lengths for at in range(len(said) - n + 1)):
            return True
        plain = _BRACKETS.sub(" ", text)
        name = name_words(plain) if len(text) <= _NAME_MAX and "@" not in plain and "/" not in plain else ()
        return 1 < len(name) <= 5 and (name[0], name[-1]) in self._ends

    def found(self, root: object) -> bool:
        stack = [root]
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                if self._says(item):
                    return True
            elif isinstance(item, JsonObject):
                parts = set()
                for key, value in item:
                    if self._says(key) or isinstance(value, str) and self._says(value):
                        return True
                    if isinstance(value, str) and len(value) <= _NAME_MAX:
                        parts.add(name_words(value))
                    elif isinstance(value, list):
                        stack.append(value)
                firsts = {part[0] for part in parts if 0 < len(part) < 3}
                if any(not firsts.isdisjoint(self._firsts.get(part, ())) for part in parts):
                    return True
            elif isinstance(item, list):
                stack.extend(item)
        return False
