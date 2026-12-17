"""Live vendor badges for the benchmark, as self-contained SVG.

A badge is embedded on other sites as `<img src=…svg>`. Browsers load nothing from inside an SVG
used as an image (no web fonts, no remote images), so the pixel headline is drawn as squares from
a small bitmap face, the vendor logo is inlined as a data URI, and other text uses system fonts."""

from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path

from . import benchmark_pages as bp

LOGOS = Path(__file__).parent / "web" / "logos"
SANS = "Inter,-apple-system,Segoe UI,Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"

LIGHT = {"bg": "#ffffff", "edge": "#dfe2df", "ink": "#101010", "mut": "#676e69", "head": "#05764e",
         "right": "#05764e", "wrong": "#c9372c", "none": "#e9ebe9", "mark_bg": "#101010", "mark_fg": "#ffffff"}
DARK = {"bg": "#101010", "edge": "#101010", "ink": "#ffffff", "mut": "#a7aea9", "head": "#3ddc97",
        "right": "#3ddc97", "wrong": "#ff6b5e", "none": "#2a2d2b", "mark_bg": "#ffffff", "mark_fg": "#101010"}


# Only a vendor first alone (outside the margin of error) gets the gold trophy.
GOLD = "#e3a812"
TROPHY = ["#.#####.#", "#.#####.#", ".#######.", "..#####..", "...###...", "....#....", "...###...", "..#####.."]

# A 5x7 pixel face for the headline: one string per row, "#" is a lit pixel.
GLYPHS = {
    "0": [".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."],
    "1": ["..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."],
    "2": [".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"],
    "3": ["####.", "....#", "....#", ".###.", "....#", "....#", "####."],
    "4": ["...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."],
    "5": ["#####", "#....", "####.", "....#", "....#", "#...#", ".###."],
    "6": ["..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."],
    "7": ["#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."],
    "8": [".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."],
    "9": [".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."],
    "#": [".#.#.", ".#.#.", "#####", ".#.#.", "#####", ".#.#.", ".#.#."],
    "=": [".....", ".....", "#####", ".....", "#####", ".....", "....."],
    ".": [".....", ".....", ".....", ".....", ".....", ".##..", ".##.."],
    "-": [".....", ".....", ".....", "#####", ".....", ".....", "....."],
    "T": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."],
    "i": ["..#..", ".....", ".##..", "..#..", "..#..", "..#..", ".###."],
    "e": [".....", ".....", ".###.", "#...#", "#####", "#....", ".###."],
    "d": ["....#", "....#", ".####", "#...#", "#...#", "#...#", ".####"],
    "s": [".....", ".....", ".####", "#....", ".###.", "....#", "####."],
    "t": [".#...", ".#...", "####.", ".#...", ".#...", ".#..#", "..##."],
    "n": [".....", ".....", "####.", "#...#", "#...#", "#...#", "#...#"],
    "r": [".....", ".....", "#.##.", "##..#", "#....", "#....", "#...."],
    "h": ["#....", "#....", "####.", "#...#", "#...#", "#...#", "#...#"],
    "o": [".....", ".....", ".###.", "#...#", "#...#", "#...#", ".###."],
    "p": [".....", ".....", "####.", "#...#", "####.", "#....", "#...."],
    " ": [".....", ".....", ".....", ".....", ".....", ".....", "....."],
}


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def pixel_width(text: str, scale: float) -> float:
    return max(0, len(text) * 6 - 1) * scale


def pixel_text(text: str, x: float, y: float, scale: float, fill: str) -> str:
    """`text` in the pixel face, top-left at (x, y); characters the face lacks are skipped."""
    out = []
    for i, ch in enumerate(text):
        for r, line in enumerate(GLYPHS.get(ch, GLYPHS[" "])):
            for c, px in enumerate(line):
                if px == "#":
                    out.append(f'<rect x="{x + (i * 6 + c) * scale:.1f}" y="{y + r * scale:.1f}" '
                               f'width="{scale:.1f}" height="{scale:.1f}"/>')
    return f'<g fill="{fill}" shape-rendering="crispEdges">{"".join(out)}</g>'


def _mark(x: float, y: float, size: float, bg: str, fg: str) -> str:
    k = size / 512
    return (f'<g transform="translate({x} {y}) scale({k:.5f})"><rect width="512" height="512" rx="112" fill="{bg}"/>'
            f'<rect x="111" y="111" width="140.5" height="140.5" rx="20" fill="{fg}"/>'
            f'<rect x="260.5" y="260.5" width="140.5" height="140.5" rx="20" fill="{fg}"/></g>')


@lru_cache(maxsize=256)
def _logo_uri(vendor: str) -> str | None:
    f = LOGOS / f"{vendor}.svg"
    if not f.is_file() or "/" in vendor or vendor.startswith("."):
        return None
    return "data:image/svg+xml;base64," + base64.b64encode(f.read_bytes()).decode()


def _matrix(right: int, wrong: int, x: float, y: float, cell: float, gap: float, c: dict) -> str:
    out = []
    for i in range(100):
        fill = c["right"] if i < right else c["wrong"] if i >= 100 - wrong else c["none"]
        cx, cy = x + (i % 10) * (cell + gap), y + (i // 10) * (cell + gap)
        out.append(f'<rect class="m" x="{cx:.1f}" y="{cy:.1f}" width="{cell}" height="{cell}" rx="1" fill="{fill}"/>')
    return "".join(out)


def describe(badge: bp.Badge | None) -> str:
    if badge is None:
        return "treg benchmark: independent tests of data APIs"
    claim = badge.headline if badge.kind != "tested" else f"net score {badge.headline}"
    return (f"{bp.name(badge.vendor)}: {claim} on treg's {badge.board.name} benchmark "
            f"({badge.board.input_label}), {bp.badge_month(badge)}")


def _headline(badge: bp.Badge) -> tuple[str, str]:
    """The pixel headline and the result line under it."""
    if badge.kind == "rank":
        pos, n = bp.badge_place(badge)
        if badge.headline == bp.WIN:
            return bp.WIN, f"best of {n} vendors"
        if badge.headline == bp.TIED:
            k = bp.tied(badge)
            return bp.WIN, (f"tied with {k - 1} others" if k and k > 1 else "tied for first place")
        return badge.headline, f"of {n} vendors"
    if badge.kind == "award":
        return bp.WIN, f"{badge.headline.lower()} of {bp.badge_place(badge)[1]} vendors"
    return badge.headline, "net score"


def _trophy_colour(badge: bp.Badge | None, c: dict) -> str | None:
    """Gold for a vendor first alone; the text colour for one tied for first; none otherwise."""
    if badge is None or badge.kind != "rank":
        return None
    return GOLD if badge.headline == bp.WIN else c["ink"] if badge.headline == bp.TIED else None


def _trophy(x: float, y: float, s: float, fill: str) -> str:
    cells = "".join(f'<rect x="{x + c * s:.1f}" y="{y + r * s:.1f}" width="{s}" height="{s}"/>'
                    for r, line in enumerate(TROPHY) for c, px in enumerate(line) if px == "#")
    return f'<g class="trophy" fill="{fill}" shape-rendering="crispEdges">{cells}</g>'


def _text_width(text: str, size: float) -> float:
    return len(text) * size * 0.56


def card_svg(badge: bp.Badge | None, theme: str = "light", grid: bool = True) -> str:
    """The card badge. With `grid`, the 100 answers sit on the right; without, the text is centred."""
    c = DARK if theme == "dark" else LIGHT
    w, h = 250, 146
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img">',
             f"<title>{esc(describe(badge))}</title>",
             f'<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="14" fill="{c["bg"]}" stroke="{c["edge"]}"/>',
             _mark(14, 13, 15, c["mark_bg"], c["mark_fg"]),
             f'<text x="35" y="25" font-family="{MONO}" font-size="11" font-weight="500" fill="{c["ink"]}">treg benchmark</text>',
             f'<text x="{w - 14}" y="25" text-anchor="end" font-family="{MONO}" font-size="11" fill="{c["mut"]}">{esc(bp.badge_month(badge) if badge else bp.month())}</text>']
    if badge is None:
        parts.append(f'<text x="14" y="80" font-family="{SANS}" font-size="15" font-weight="700" fill="{c["ink"]}">Independent tests</text>'
                     f'<text x="14" y="100" font-family="{SANS}" font-size="12" fill="{c["mut"]}">of data APIs for agents</text>')
        parts.append("</svg>")
        return "".join(parts)
    big, under = _headline(badge)
    trophy = _trophy_colour(badge, c)
    icon = 9 * 3.4 + 8 if trophy else 0
    room = (128 if grid else 210) - icon
    scale = 4.0 if pixel_width(big, 4.0) <= room else room / max(1, pixel_width(big, 1))
    head_w = icon + pixel_width(big, scale)
    x0 = 14 if grid else (w - head_w) / 2
    if trophy:
        parts.append(_trophy(x0, 41, 3.4, trophy))
    parts.append(pixel_text(big, x0 + icon, 40, scale, c["head"]))
    tx, anchor = (14, "start") if grid else (w / 2, "middle")
    parts.append(f'<text x="{tx}" y="90" text-anchor="{anchor}" font-family="{SANS}" font-size="13.5" font-weight="700" fill="{c["ink"]}">'
                 f"{esc(badge.board.name)}</text>"
                 f'<text x="{tx}" y="105" text-anchor="{anchor}" font-family="{SANS}" font-size="11" fill="{c["mut"]}">'
                 f"{esc(badge.board.input_label)}</text>"
                 f'<text x="{tx}" y="120" text-anchor="{anchor}" font-family="{SANS}" font-size="11" font-weight="600" fill="{c["ink"]}">'
                 f"{esc(under)}</text>")
    logo = _logo_uri(badge.vendor)
    who = bp.name(badge.vendor)
    lw = 17 if logo else 0
    vx = 14 if grid else (w - lw - _text_width(who, 11.5)) / 2
    if logo:
        parts.append(f'<image x="{vx:.1f}" y="127" width="12" height="12" href="{logo}"/>')
    parts.append(f'<text x="{vx + lw:.1f}" y="137" font-family="{SANS}" font-size="11.5" font-weight="500" fill="{c["mut"]}">'
                 f"{esc(who)}</text>")
    if grid:
        right, wrong = bp.grid(badge.row.right, badge.row.wrong)
        parts.append(_matrix(right, wrong, 166, 52, 6, 1.4, c))
    parts.append("</svg>")
    return "".join(parts)


def strip_svg(badge: bp.Badge | None, theme: str = "light") -> str:
    c = DARK if theme == "dark" else LIGHT
    inv = DARK if c is LIGHT else LIGHT
    left = "treg benchmark"
    right = "independent tests of data APIs" if badge is None else f"{bp.claim(badge)} · {bp.badge_month(badge)}"
    trophy = _trophy_colour(badge, c)
    h = 28
    lw = 28 + len(left) * 7.3 + 10
    icon = 21 if trophy else 0
    rw = _text_width(right, 13) * 1.02 + 20 + icon
    w = round(lw + rw)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img">'
            f"<title>{esc(describe(badge))}</title>"
            f'<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="7" fill="{c["bg"]}" stroke="{c["edge"]}"/>'
            f'<path d="M7 .5H{lw:.1f}V{h - .5}H7A6.5 6.5 0 0 1 .5 {h - 7}V7A6.5 6.5 0 0 1 7 .5Z" fill="{inv["bg"]}"/>'
            + _mark(7, 6, 16, inv["mark_bg"], inv["mark_fg"])
            + f'<text x="29" y="18.5" font-family="{MONO}" font-size="12" fill="{inv["ink"]}">{left}</text>'
            + (_trophy(lw + 10, 7.2, 1.7, trophy) if trophy else "")
            + f'<text x="{lw + 10 + icon:.1f}" y="18.5" font-family="{SANS}" font-size="13" font-weight="600" fill="{c["ink"]}">'
            f"{esc(right)}</text></svg>")
