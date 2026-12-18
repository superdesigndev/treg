"""Head-to-head results from the same published endpoints as the comparison tray."""
from __future__ import annotations

import io
import json
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlencode

from PIL import Image

from . import benchmark_pages as bp

METRICS = {"quality": "Higher net score", "cost": "Lower cost", "speed": "Faster median response"}
PATH = "/benchmark/compare"
PARTS = bp.DATA.parent / "comparison-parts.png"


@lru_cache(maxsize=1)
def boards() -> list[tuple[bp.Board, dict[str, bp.Row]]]:
    return [(b, {r.vendor: r for r in bp.best_rows(b)}) for slug in bp.BOARDS for b in bp.boards(slug)]


@lru_cache(maxsize=1)
def vendors() -> dict[str, str]:
    names = bp.data()["names"]
    return {v: names.get(v, v) for _, rows in boards() for v in rows}


@lru_cache(maxsize=128)
def opponents(vendor: str) -> list[tuple[str, int]]:
    """Count shared tests, or all tests per vendor when the other side is empty."""
    shared: dict[str, set[str]] = {}
    for board, rows in boards():
        if not vendor or vendor in rows:
            for slug in rows:
                if slug != vendor:
                    shared.setdefault(slug, set()).add(board.slug)
    return sorted(((v, len(tests)) for v, tests in shared.items()), key=lambda x: (-x[1], vendors()[x[0]]))


def default_pair() -> tuple[str, str]:
    if "sixtyfour" in vendors() and "apollo" in dict(opponents("sixtyfour")):
        return "sixtyfour", "apollo"
    left = next(v for v in vendors() if opponents(v))
    return left, opponents(left)[0][0]


def href(left: str, right: str, metric: str) -> str:
    query = {"left": left, "right": right, "metric": metric}
    return PATH + "?" + urlencode({key: value for key, value in query.items() if value})


@dataclass(frozen=True)
class Match:
    board: bp.Board
    values: tuple[float | None, float | None]
    winner: int | None
    rows: tuple[bp.Row, bp.Row]

    @property
    def gap(self) -> float | None:
        left, right = self.values
        if left is None or right is None:
            return None
        return abs(left - right)


@dataclass(frozen=True)
class Score:
    pair: tuple[str, str]
    metric: str
    matches: list[Match]
    wins: tuple[int, int]
    total: int

    @property
    def leader(self) -> int | None:
        return None if self.wins[0] == self.wins[1] else int(self.wins[1] > self.wins[0])

    @property
    def verdict(self) -> str:
        if not self.total:
            return "No shared prices recorded" if self.metric == "cost" else "No shared response times recorded"
        if self.leader is None:
            if any(self.wins):
                return "Each vendor wins the same number of comparisons"
            return "Both vendors tied" if self.total == 1 else "Every comparison is tied"
        name = vendors()[self.pair[self.leader]]
        verb = {"quality": "scores higher", "cost": "costs less", "speed": "responds faster"}[self.metric]
        if self.total == 1:
            return f"{name} {verb}"
        count = max(self.wins)
        fraction = f"all {count}" if count == self.total else f"{count} of {self.total}"
        return f"{name} {verb} in {fraction} comparisons"


def score(left: str, right: str, metric: str) -> Score:
    def value(row: bp.Row) -> float | None:
        if metric == "quality":
            return round(row.net, 1)
        if metric == "cost":
            return row.cost or None
        return row.latency

    wins = [0, 0]
    total = 0
    matches = []
    for board, rows in boards():
        if left not in rows or right not in rows:
            continue
        a, b = value(rows[left]), value(rows[right])
        winner = None
        if a is not None and b is not None:
            total += 1
            if a != b:
                winner = int(b > a if metric == "quality" else b < a)
                wins[winner] += 1
        matches.append(Match(board, (a, b), winner, (rows[left], rows[right])))
    return Score((left, right), metric, matches, (wins[0], wins[1]), total)


def exclusive_inputs(vendor: str, other: str) -> list[bp.Board]:
    return [b for b, rows in boards() if vendor in rows and other not in rows]


@lru_cache(maxsize=1)
def _artwork() -> tuple[Image.Image, dict]:
    with Image.open(PARTS) as sheet:
        return sheet.convert("RGB"), json.loads(sheet.info["boxes"])


@lru_cache(maxsize=96)
def share_image(left: str, right: str, metric: str) -> bytes:
    """Compose the score from the same tiles as the page without a browser on the server."""
    result = score(left, right, metric)
    sheet, boxes = _artwork()
    image = sheet.crop(boxes["frame"])

    def stamp(name: str, x: int, y: int) -> None:
        part = sheet.crop(boxes[name])
        image.paste(part, (x - part.width // 2, y - part.height // 2))

    stamp(metric, 600, 520)
    for side, vendor in enumerate(result.pair):
        stamp("vendor-" + vendor, 208 + side * 784, 311)
        color = "mint" if result.leader == side else "paper"
        digit = str(result.wins[side]) if result.total else "none"
        stamp(color + digit, 487 + side * 226, 311)
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=91, optimize=True)
    return output.getvalue()
