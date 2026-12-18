"""Load the public snapshot built by `scripts/benchmark_export.py` for /benchmark.

Current boards use net scores rounded to one decimal to calculate ranks and ties.
Past results retain the rank and field size saved for their round.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Literal

from .domain.catalog import store as catalog_store

DATA = Path(__file__).parent / "web" / "media" / "benchmark" / "benchmarks.json"

# Page slug -> capability, in page order. Slugs are public URLs and never change once shipped.
BOARDS = {
    "work-email": "people.email.find",
    "personal-email": "people.email.find.personal",
    "phone": "people.phone.find",
    "people-search": "people.search",
    "people-enrich": "people.enrich",
    "company-search": "companies.search",
    "company-enrich": "companies.enrich",
}

# Public test titles that differ from the published data, including past rounds.
_TEST_TITLES = {"personal-email": "Personal Email"}


@dataclass(frozen=True)
class Row:
    vendor: str
    endpoint: str
    net: float
    cost: float | None
    latency: float | None
    cases: int | None
    right: float | None
    wrong: float | None
    rank_label: str | None
    rank_num: int | None
    joint: bool


@dataclass(frozen=True)
class Board:
    slug: str
    cap: str
    name: str
    desc: str
    win: str
    cost_label: str
    input_label: str
    input_slug: str
    segment: str
    cases: int | None
    rows: tuple[Row, ...]

    @property
    def name_in_sentence(self) -> str:
        return _TEST_TITLES.get(self.slug, self.name.lower())


@dataclass(frozen=True)
class Badge:
    vendor: str
    board: Board
    row: Row
    kind: Literal["rank", "award", "tested"]
    headline: str
    month: str = ""
    pos: tuple[int, int] | None = None


@lru_cache(maxsize=1)
@lru_cache(maxsize=1)
def version() -> str:
    """Changes when the data or the badge drawing changes, so this site's own pages never show a
    badge from the browser cache that an older round or design drew."""
    h = hashlib.sha256(DATA.read_bytes())
    h.update(json.dumps(_TEST_TITLES, sort_keys=True).encode())
    h.update((Path(__file__).parent / "benchmark_badges.py").read_bytes())
    h.update((DATA.parent / "podium-cup.svg").read_bytes())
    return h.hexdigest()[:10]


def data() -> dict:
    return json.loads(DATA.read_text(encoding="utf-8"))


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def name(vendor: str) -> str:
    return data()["names"].get(vendor, vendor)


def month() -> str:
    return data()["round"]["month"]


def built() -> str:
    return data()["round"]["built"]


def parse_rank(label: str | None) -> tuple[int | None, bool]:
    m = re.fullmatch(r"\s*(=?)\s*(\d+)\s*", label or "")
    return (int(m.group(2)), m.group(1) == "=") if m else (None, False)


def _row(r: dict) -> Row:
    num, joint = parse_rank(r.get("rank"))
    return Row(vendor=r["v"], endpoint=catalog_store.load().id_of(r["e"]), net=r["s"],
               cost=r.get("c"), latency=r.get("l"), cases=r.get("n"),
               right=r.get("r"), wrong=r.get("w"), rank_label=r.get("rank"), rank_num=num, joint=joint)


def _ranked(rows: list[Row]) -> tuple[Row, ...]:
    """Ranks each row against every other vendor's best net score: 1 + the vendors scoring higher,
    tied only with a vendor on the same score as shown (one decimal). The export's rank label, which
    groups scores inside a margin of error, is not used."""
    best: dict[str, float] = {}
    for r in rows:
        best[r.vendor] = max(best.get(r.vendor, round(r.net, 1)), round(r.net, 1))
    out = []
    for r in rows:
        net, others = round(r.net, 1), [n for v, n in best.items() if v != r.vendor]
        num, joint = 1 + sum(n > net for n in others), net in others
        out.append(replace(r, rank_num=num, joint=joint, rank_label=f"{'=' if joint else ''}{num}"))
    return tuple(out)


@lru_cache(maxsize=1)
def _all() -> dict[str, list[Board]]:
    by_cap = {j["cap"]: j for j in data()["jobs"]}
    out: dict[str, list[Board]] = {}
    for slug, cap in BOARDS.items():
        j = by_cap[cap]
        title = _TEST_TITLES.get(slug, j["name"])
        out[slug] = [Board(slug=slug, cap=cap, name=title, desc=j["desc"], win=j.get("win", ""),
                           cost_label=j.get("costLabel", "Cost per right answer"), input_label=b["label"],
                           input_slug=slugify(b["label"]), segment=b.get("segment") or "", cases=b.get("cases"),
                           rows=_ranked([_row(r) for r in b["rows"]]))
                     for b in j["boards"]]
    return out


def boards(slug: str) -> list[Board]:
    """The overall boards of a test, one per input, in the published order."""
    return [b for b in _all().get(slug, []) if not b.segment]


def board(slug: str, input_slug: str | None = None) -> Board | None:
    bs = boards(slug)
    if not bs:
        return None
    if input_slug is None:
        return bs[0]
    return next((b for b in bs if b.input_slug == input_slug), None)


SEGMENTS = False


def segments(slug: str, input_slug: str) -> list[Board]:
    if not SEGMENTS:
        return []
    return [b for b in _all().get(slug, []) if b.segment and b.input_slug == input_slug]


def segment(slug: str, input_slug: str, segment_slug: str) -> Board | None:
    return next((b for b in segments(slug, input_slug) if slugify(b.segment) == segment_slug), None)


def best_rows(b: Board) -> list[Row]:
    """One row per vendor: its best net score (a better rank breaks a tie), in board order."""
    best: dict[str, Row] = {}
    for r in b.rows:
        cur = best.get(r.vendor)
        if cur is None or (r.net, -(r.rank_num or 999)) > (cur.net, -(cur.rank_num or 999)):
            best[r.vendor] = r
    keep = set(map(id, best.values()))
    return [r for r in b.rows if id(r) in keep]


def awards(b: Board) -> dict[str, Row | None]:
    rows = best_rows(b)
    priced = [r for r in rows if r.cost]
    timed = [r for r in rows if r.latency is not None]
    return {
        "quality": max(rows, key=lambda r: r.net, default=None),
        "cheapest": min(priced, key=lambda r: (r.cost, -r.net), default=None),
        "fastest": min(timed, key=lambda r: (r.latency, -r.net), default=None),
    }


def vendors() -> list[str]:
    current = {r.vendor for bs in _all().values() for b in bs if not b.segment for r in b.rows}
    return sorted(current | {x.vendor for x in _past()})


def vendor_results(vendor: str) -> list[tuple[Board, Row]]:
    return [(b, r) for slug in BOARDS for b in boards(slug) for r in b.rows if r.vendor == vendor]


WIN, TIED = "1st", "Tied 1st"

_AWARD_HEADLINES = {"quality": "Best quality", "cheapest": "Cheapest", "fastest": "Fastest"}


def good_place(pos: int, field: int) -> bool:
    """A place worth claiming: first, or in the top ten and the top half of the vendors."""
    return pos == 1 or (pos <= 10 and 2 * pos <= field)


def _rank_headline(row: Row, pos: int, field: int) -> str | None:
    if row.rank_num == 1:
        return TIED if row.joint or pos > 1 else WIN
    return ordinal(pos) if good_place(pos, field) else None


@lru_cache(maxsize=1)
def _past() -> tuple[Badge, ...]:
    """Last results of vendors the latest round no longer lists, each dated with its own round."""
    slugs = {cap: slug for slug, cap in BOARDS.items()}
    out = []
    for p in data().get("past") or []:
        slug = slugs.get(p["cap"])
        if slug is None:
            continue
        row = _row(p["row"])
        title = _TEST_TITLES.get(slug, p["test"])
        b = Board(slug=slug, cap=p["cap"], name=title, desc="", win="", cost_label="", input_label=p["label"],
                  input_slug=slugify(p["label"]), segment="", cases=p.get("cases"), rows=(row,))
        pos = (p["ahead"] + 1, p["field"])
        head = _rank_headline(row, *pos)
        out.append(Badge(p["v"], b, row, "rank" if head else "tested", head or f"{row.net:.1f}", p["month"], pos))
    return tuple(out)


def badge_place(badge: Badge) -> tuple[int, int]:
    return badge.pos or place(badge.board, badge.row)


def badge_month(badge: Badge) -> str:
    return badge.month or month()


def _past_badge(vendor: str, slug: str, input_slug: str | None) -> Badge | None:
    return next((x for x in _past() if x.vendor == vendor and x.board.slug == slug
                 and (input_slug is None or x.board.input_slug == input_slug)), None)


def badge_for(vendor: str, slug: str, input_slug: str | None = None) -> Badge | None:
    b = board(slug, input_slug)
    row = next((r for r in best_rows(b) if r.vendor == vendor), None) if b else None
    if row is None:
        return _past_badge(vendor, slug, input_slug)
    rows = best_rows(b)
    head = _rank_headline(row, 1 + sum(o.net > row.net for o in rows), len(rows))
    if head:
        return Badge(vendor, b, row, "rank", head)
    won = [k for k, r in awards(b).items() if r is not None and r.vendor == vendor]
    if won:
        return Badge(vendor, b, row, "award", _AWARD_HEADLINES[won[0]])
    return Badge(vendor, b, row, "tested", f"{row.net:.1f}")


def place(b: Board, row: Row) -> tuple[int, int]:
    """Where a row stands on its board: 1 + the other vendors with a higher net score, out of the
    vendors on the board. The board's own rank label is a tie group, not a place."""
    rows = best_rows(b)
    return 1 + sum(o.net > row.net for o in rows if o.vendor != row.vendor), len(rows)


def others(k: int) -> str:
    return f"{k} other{'' if k == 1 else 's'}"


def ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def claim(badge: Badge) -> str:
    """The badge's claim in one line: "1st in Phone number", "Tied 1st in …", "Cheapest in …"."""
    name = badge.board.name
    return f"Tested in {name}" if badge.kind == "tested" else f"{badge.headline} in {name}"


def tied(badge: Badge) -> int | None:
    """How many vendors share first place with this one, itself included; None for a past
    result, whose round no longer lists the others."""
    if badge.month:
        return None
    return sum(r.rank_num == 1 for r in best_rows(badge.board))


def vendor_badges(vendor: str) -> list[Badge]:
    """One badge per test and input the vendor took part in, strongest claim first."""
    seen, out = set(), []
    for b, _ in vendor_results(vendor):
        if (b.slug, b.input_slug) in seen:
            continue
        seen.add((b.slug, b.input_slug))
        badge = badge_for(vendor, b.slug, b.input_slug)
        if badge:
            out.append(badge)
    out += [x for x in _past() if x.vendor == vendor and (x.board.slug, x.board.input_slug) not in seen]

    def strength(x: Badge) -> tuple[bool, int, int, float]:
        if x.kind == "rank":
            tier = (0, 0) if x.headline == WIN else (1, 0) if x.headline == TIED else (2, badge_place(x)[0])
        else:
            tier = (4, 0) if x.kind == "award" else (5, 0)
        return bool(x.month), *tier, -x.row.net

    return sorted(out, key=strength)


def grid(right_pct: float | None, wrong_pct: float | None) -> tuple[int, int]:
    """The 100-square grid: right squares, wrong squares; never more than 100 together. Wrong
    squares are kept first when rounding would overflow, so a vendor's wrong answers never vanish."""
    wrong = max(0, min(100, round(wrong_pct or 0)))
    right = max(0, min(100 - wrong, round(right_pct or 0)))
    return right, wrong


def platforms(slug: str, input_label: str) -> dict | None:
    cap = BOARDS.get(slug)
    return (data().get("platforms") or {}).get(cap or "", {}).get(input_label)
