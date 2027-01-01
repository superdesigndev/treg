"""What a public skill is to an agent, and which one a search names."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

_WORD = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class Skill:
    name: str
    version: int
    title: str
    summary: str
    page: str
    read: str
    files: tuple[str, ...]
    prompt: str = ""
    category: str = ""
    cover: str | None = None
    price: str | None = None
    price_note: str | None = None
    price_measured_on: str | None = None
    search: tuple[str, ...] = ()
    description: str = ""
    text: str = ""
    searchable: bool = True


def parse(row: dict) -> Skill:
    """A row of the skill site's index. Raises KeyError, TypeError or ValueError on one that is not."""
    price = row.get("price") or {}
    files = tuple(str(f) for f in row["files"])
    if "SKILL.md" not in files or not _WORD.search(row["name"]):
        raise ValueError("a skill needs a name and a SKILL.md")
    return Skill(
        name=str(row["name"]), version=int(row["version"]), title=str(row["title"]), summary=str(row["line"]),
        page=str(row["url"]), read=str(row["read"]), files=files, prompt=str(row.get("prompt") or ""),
        category=str(row.get("category") or ""),
        cover=row.get("cover") or next(iter(row.get("covers") or ()), None),
        price=price.get("text"), price_note=price.get("note"), price_measured_on=price.get("measured_on"),
        search=tuple(str(phrase) for phrase in row.get("search") or ()),
        description=str(row.get("description") or ""),
        searchable=row.get("searchable") is not False)


def match(query: str, skills: Iterable[Skill], *, miss_one: bool = False) -> Skill | None:
    """The skill whose publisher listed a phrase `query` holds: every word of the phrase starts a
    word of the query. The most specific phrase wins; equal ones keep the site's order. `miss_one`,
    for a whole sentence, lets a phrase of three words or more lack one."""
    words = _WORD.findall(query.lower())
    best: tuple[tuple[int, float, int], Skill] | None = None
    for skill in skills:
        for phrase in skill.search:
            stems = _WORD.findall(phrase.lower())
            held = [stem for stem in stems if any(word.startswith(stem) for word in words)]
            if not held or len(held) < len(stems) - (miss_one and len(stems) >= 3):
                continue
            rank = (len(held), len(held) / len(stems), sum(map(len, held)))
            if best is None or rank > best[0]:
                best = (rank, skill)
    return best[1] if best else None
