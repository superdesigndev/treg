"""People opt-out, names in an answer: whether a field names a person, and whose names an object holds.
The rule is in docs/context/architecture/suppression.md."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterator

from . import field_key
from .jsonvalues import JsonObject

Words = tuple[str, ...]

# A key holding one of these, or one of these as a whole word, names a company, a place or a job.
_NOT_PERSON_PARTS = ("company", "school", "industry", "organization", "organisation", "employer", "institut",
                     "universit", "carrier", "location", "job", "experience", "education")
_NOT_PERSON_WORDS = frozenset({
    "org", "team", "college", "source", "publisher", "brand", "group", "product", "project", "workspace",
    "campaign", "city", "country", "state", "region", "place", "title", "position", "role", "department"})

# A list under a key with one of these words may hold the row's own subject.
_SUBJECT_WORDS = frozenset({"entity", "entities", "person", "persons", "people", "profile", "profiles", "subject",
                            "record"})

_NAME_KEYS = ("fullname", "firstname", "lastname", "displayname", "personname")
# The one word a name key may start with and still name a person: `contact_full_name`, not
# `page_display_name`, `legal_full_name` or `owner_full_name`.
_PERSON_PREFIX = ("profile", "contact")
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


def _name_key(key: str) -> bool:
    """Whether an object or a list under `key` holds a name's parts."""
    return field_key(key).endswith((*_NAME_KEYS, *_MAYBE_NAME_KEYS))


def _says_person(item: object) -> bool:
    return isinstance(item, JsonObject) and any(
        key.lower() == "type" and isinstance(value, str) and value.lower() == "person" for key, value in item)


class People:
    """The names in one answer. Each object is read once; `spend` is told how much work was done."""

    def __init__(self, spend: Callable[[int], None]) -> None:
        self._spend = spend
        self._own: dict[tuple[int, bool], set[Words]] = {}
        self._about: dict[tuple[int, int], bool] = {}
        self._others: dict[tuple[int, int], bool] = {}

    def _is_name(self, key: str, value: str, *, loose: bool, under: bool = False) -> bool:
        """Whether the string `value` under `key` names a person. `under`: an object above it is a
        company's, a place's or a job's."""
        folded = field_key(key)
        sure = folded in _NAME_KEYS or any(
            folded.endswith(name) and folded[:-len(name)] in _PERSON_PREFIX for name in _NAME_KEYS)
        maybe = folded in _MAYBE_NAME_KEYS
        wider = loose and (folded.endswith(_NAME_KEYS) or _HALF.fullmatch(folded) is not None)
        if not (sure or maybe or wider) or len(value) > _NAME_MAX or not any(map(str.isalpha, value)):
            return False
        if under and (maybe or folded.endswith("displayname")):
            return False
        if not _LABELS.isdisjoint(words(value)) or not_person(key):
            return False
        return sure or loose or len(value.split()) > 1

    def _objects(self, value: object, *, loose: bool, rows: object = None) -> Iterator[tuple[JsonObject, bool, bool]]:
        """(object, is the value of a name field, is under a company, place or job) for `value` and the
        objects inside it that are in no list and not in the object of rows `rows`. Loose also opens a
        list of one, and goes under a company."""
        stack = [(value, False, False)]
        while stack:
            item, is_name, under = stack.pop()
            while loose and isinstance(item, list) and not isinstance(item, JsonObject) and len(item) == 1:
                item = item[0]
            if not isinstance(item, JsonObject) or item is rows or (loose and self._about.get((id(item), 0)) is False):
                continue
            self._spend(len(item))
            yield item, is_name, under
            for key, inner in item:
                if isinstance(inner, list):
                    bad = not_person(key) or not loose and "account" in field_key(key)
                    if loose or not bad:
                        stack.append((inner, loose and _name_key(key), under or bad))

    def is_person(self, row: object) -> bool:
        """Whether a row names a person, in itself or in an object inside it; else in its subject: the one
        object of a list in it under a subject key, when that object says `type: person`."""
        objects = [item for item, _, _ in self._objects(row, loose=False)]
        return any(map(self._has_name, objects)) or self._subject(objects) is not None

    def same_subject(self, rows: list) -> bool:
        """Whether every row names a person only through its subject, and all by the same names."""
        first = None
        for row in rows:
            objects = [item for item, _, _ in self._objects(row, loose=False)]
            if any(map(self._has_name, objects)) or (subject := self._subject(objects)) is None:
                return False
            names = frozenset(self.all(subject))
            if not names or first is not None and names != first:
                return False
            first = names
        return True

    def _subject(self, objects: list[JsonObject]) -> JsonObject | None:
        return next((inner[0] for item in objects for key, inner in item
                     if isinstance(inner, list) and not isinstance(inner, JsonObject) and len(inner) == 1
                     and _says_person(inner[0]) and not _SUBJECT_WORDS.isdisjoint(key_words(key))
                     and not not_person(key) and "account" not in field_key(key)
                     and self._names_someone(inner[0])), None)

    def _names_someone(self, row: object) -> bool:
        return any(map(self._has_name, (item for item, _, _ in self._objects(row, loose=False))))

    def _has_name(self, item: JsonObject) -> bool:
        """Whether one of the object's own fields names a person by the strict test."""
        return any(isinstance(value, str) and self._is_name(key, value, loose=False) for key, value in item)

    def anyone(self, root: object) -> bool:
        """Whether an object anywhere in `root`, in any list, names a person by the wider test."""
        stack = [root]
        while stack:
            item = stack.pop()
            if isinstance(item, JsonObject):
                if self.own(item):
                    return True
                for key, inner in item:
                    if isinstance(inner, JsonObject) and _name_key(key) and self.own(inner, is_name=True):
                        return True
                    if isinstance(inner, list):
                        stack.append(inner)
            elif isinstance(item, list):
                self._spend(len(item))
                stack.extend(item)
        return False

    def about_one(self, container: list, rows: object = None) -> bool:
        """Whether `container`, above a list or the object of rows `rows`, names a person in itself or
        beside it."""
        known = id(container), id(rows) if rows is not None else 0
        if known not in self._about:
            beside = [container] if isinstance(container, JsonObject) else container
            self._about[known] = any(
                isinstance(value, str) and self._is_name("name" if is_name else key, value, loose=True, under=under)
                for one in beside for item, is_name, under in self._objects(one, loose=True, rows=rows)
                for key, value in item)
        return self._about[known]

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
                if isinstance(inner, JsonObject) and _name_key(key):
                    found |= self.own(inner, is_name=True)
        return {name for name in found if len(name) > 1} or found

    def two_people(self, rows: list) -> bool:
        """Whether at least two rows name people, and not the same one."""
        first: set[Words] | None = None
        for row in rows:
            if not self.is_person(row) or not (found := self.all(row)):
                continue
            if first is None:
                first = found
            elif not any(_same(name, mine) for name in found for mine in first):
                return True
        return False

    def one_name(self, rows: list) -> bool:
        """Whether every row names someone, and all by the same name."""
        found = [self.all(row) for row in rows]
        return all(found) and all(any(_same(name, mine) for name in names for mine in found[0])
                                  for names in found[1:])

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
