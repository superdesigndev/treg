"""Self-contained SVGs for vendor badge previews, embeds and PNG downloads.

An SVG inside an <img> cannot load the site's fonts or images. Inline the artwork and
draw the same pixel ranks as the vendor page, with system fonts for the supporting copy.
"""

from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path

from . import benchmark_pages as bp

LOGOS = Path(__file__).parent / "web" / "logos"
SANS = "Geist,Inter,system-ui,-apple-system,Segoe UI,Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"

CARD_SIZE = (350, 154)
STRIP_SIZE = (222, 254)
LIGHT = {
    "bg": "#ffffff", "edge": "#bbd0c1", "lip": "#e6ede5", "ink": "#10110f", "mut": "#666863",
    "head": "#086a43", "panel": "#d9f4e3", "glow": "#f3fff6", "leaf": "#0d8552",
    "mint": "#e9f6ee", "via": "#086a43", "input": "#242522",
}
DARK = {
    "bg": "#181c1a", "edge": "#40594c", "lip": "#0b120e", "ink": "#f7fbf8", "mut": "#aebcb4",
    "head": "#9bf0be", "panel": "#123226", "glow": "#21543e", "leaf": "#7ddaab",
    "mint": "#1d402e", "via": "#95edb7", "input": "#deebe3",
}

# The illustrations use a 24px grid and share the envelope's registration spark.
_TEST_ICONS = {
    "work-email": """  <path fill="#cef1d9" d="M1 7h18v14H1z"/>
  <path fill="#fff" d="M2 8h16v2h-3v2h-3v2H8v-2H5v-2H2z"/>
  <path fill="#80cea1" d="M2 19h16v2H2zM3 17h2v2H3zm2-2h2v2H5zm8 0h2v2h-2zm2 2h2v2h-2z"/>
  <path fill="#16281f" d="M0 7h2v13H0zM2 6h11v2H2zM2 20h16v2H2zm16-9h2v9h-2zM2 8h2v2H2zm2 2h3v2H4zm3 2h2v2H7zm2 2h2v2H9zm2-2h2v2h-2zm2-2h3v2h-3z"/>""",
    "personal-email": """
      <path fill="#cef1d9" d="M1 8h20v13H1z"/>
      <path fill="#fff" d="M2 9h17v2h-3v2h-3v2H8v-2H5v-2H2z"/>
      <path fill="#16281f" d="M0 7h12v2H2v11h17v-9h2v11H0zM2 9h3v2H2zm3 2h3v2H5zm11 0h3v2h-3z"/>
      <path fill="#118453" d="M7 12h3v1h1v-1h3v1h1v2h-1v1h-1v1h-1v1H9v-1H8v-1H7v-1H6v-2h1z"/>""",
    "phone": """
      <path fill="#16281f" d="M5 1h9v2h2v18h-2v2H5v-2H3V3h2z"/>
      <path fill="#cef1d9" d="M5 3h9v15H5z"/>
      <path fill="#fff" d="M5 3h7v2h-2v2H8v2H5zm3 17h3v1H8z"/>
      <path fill="#118453" d="M6 7h3v3H8v1h1v1h1v1h1v-1h2v3h-3v-1H8v-2H7v-1H6z"/>""",
    "people-search": """
      <path fill="#16281f" d="M4 3h8v2h2v6h-2v2h-2v2h3v2h3v5H0v-5h2v-2h4v-2H4v-2H2V5h2z"/>
      <path fill="#cef1d9" d="M4 7h8v4h-2v2H6v-2H4zM2 17h11v3H2z"/>
      <path fill="#118453" d="M13 11h6v2h2v6h-1v1h2v2h2v2h-4v-2h-2v-1h-5v-2h-2v-6h2z"/>
      <path fill="#fff" d="M13 13h6v6h-6z"/>""",
    "people-enrich": """
      <path fill="#16281f" d="M0 6h13v2H2v12h18v-9h2v11H0z"/>
      <path fill="#cef1d9" d="M2 8h12v3h6v9H2z"/>
      <path fill="#118453" d="M5 10h4v4H5zm0 5h4v1h2v3H3v-3h2z"/>
      <path fill="#16281f" d="M12 12h6v2h-6zm0 4h5v2h-5z"/>""",
    "company-search": """
      <path fill="#16281f" d="M1 3h12v9h2v10H0v-2h1z"/>
      <path fill="#cef1d9" d="M3 5h8v15H3z"/>
      <path fill="#118453" d="M4 7h2v2H4zm4 0h2v2H8zm-4 4h2v2H4zm4 0h2v2H8zm-4 4h2v2H4zm9-4h6v2h2v6h-1v1h2v2h2v2h-4v-2h-2v-1h-5v-2h-2v-6h2z"/>
      <path fill="#fff" d="M13 13h6v6h-6z"/>""",
    "company-enrich": """
      <path fill="#16281f" d="M0 20h2V3h11v8h8v9h2v2H0z"/>
      <path fill="#cef1d9" d="M4 5h7v15H4zm9 8h6v7h-6z"/>
      <path fill="#118453" d="M5 7h2v2H5zm3 0h2v2H8zm-3 4h2v2H5zm3 0h2v2H8zm6 3h4v2h-4zm0 3h4v2h-4z"/>
      <path fill="#16281f" d="M6 16h3v4H6z"/>""",
}


def test_icon(slug: str, size: int) -> str:
    return f"""<svg viewBox="0 0 24 24" width="{size}" height="{size}" aria-hidden="true" shape-rendering="crispEdges">
      {_TEST_ICONS[slug]}
      <path class="spark" fill="#118453" d="M18 0h2v3h1v1h3v2h-3v1h-1v3h-2V7h-1V6h-3V4h3V3h1z"/>
    </svg>"""


# Outlines from the site's GeistPixel-400.woff2. Each advance and path is in 38-unit cells.
GLYPHS = {
    "0": (15, "M1 -14H2V-16H3V-18H5V-19H10V-18H12V-16H13V-14H14V-5H13V-3H12V-1H10V0H5V-1H3V-3H2V-5H1ZM3 -14V-5H5V-7H6V-9H7V-11H8V-13H9V-15H10V-17H5V-16H4V-14ZM5 -3V-2H10V-3H11V-5H12V-14H11V-13H10V-11H9V-9H8V-7H7V-5H6V-3Z"),
    "1": (13, "M2 -16H6V-19H8V-2H11V0H2V-2H6V-14H2Z"),
    "2": (17, "M2 -15H3V-17H4V-18H6V-19H12V-18H14V-16H15V-11H14V-10H13V-9H11V-8H9V-7H8V-6H7V-5H6V-4H5V-2H15V0H2V-2H3V-4H4V-6H5V-7H6V-8H7V-9H9V-10H11V-11H12V-12H13V-16H12V-17H6V-16H5V-15H4V-13H2Z"),
    "3": (16, "M2 -16H3V-18H5V-19H11V-18H12V-17H13V-12H12V-11H10V-12H11V-16H10V-17H5V-16H4V-14H2ZM2 -5H4V-3H5V-2H11V-3H12V-7H11V-8H10V-9H6V-11H10V-10H12V-9H13V-7H14V-3H13V-1H11V0H4V-1H3V-2H2Z"),
    "4": (18, "M2 -7H3V-9H4V-10H5V-11H6V-12H7V-13H8V-14H9V-15H10V-16H11V-17H12V-19H14V-6H16V-4H14V0H12V-4H2ZM4 -7V-6H12V-14H11V-13H10V-12H9V-11H8V-10H7V-9H6V-8H5V-7Z"),
    "5": (15, "M2 -14H3V-19H13V-17H5V-14H4V-11H5V-10H4V-9H2ZM2 -5H4V-3H5V-2H10V-3H11V-4H12V-8H11V-10H10V-11H5V-12H6V-13H10V-12H12V-10H13V-9H14V-4H13V-2H12V-1H11V0H5V-1H3V-3H2Z"),
    "6": (17, "M2 -14H3V-16H4V-18H6V-19H12V-18H14V-16H15V-14H13V-16H12V-17H6V-16H5V-14H4V-10H5V-9H4V-4H5V-3H6V-2H11V-3H12V-4H13V-8H12V-9H11V-10H5V-11H6V-12H12V-11H13V-10H14V-8H15V-4H14V-2H13V-1H11V0H6V-1H4V-2H3V-4H2Z"),
    "7": (15, "M1 -19H14V-17H13V-15H12V-13H11V-12H10V-11H9V-8H8V-5H7V0H5V-6H6V-9H7V-11H8V-13H9V-14H10V-15H11V-17H1Z"),
    "8": (17, "M2 -7H3V-9H4V-10H6V-11H11V-10H13V-9H14V-7H15V-3H14V-1H12V0H5V-1H3V-3H2ZM3 -16H4V-18H6V-19H11V-18H13V-16H14V-12H13V-11H11V-12H12V-16H11V-17H6V-16H5V-12H6V-11H4V-12H3ZM4 -7V-3H5V-2H12V-3H13V-7H12V-8H11V-9H6V-8H5V-7Z"),
    "9": (17, "M2 -15H3V-17H4V-18H6V-19H11V-18H13V-17H14V-15H15V-5H14V-3H13V-1H11V0H6V-1H4V-2H3V-3H2V-5H4V-4H5V-3H6V-2H11V-3H12V-5H13V-9H12V-10H13V-15H12V-16H11V-17H6V-16H5V-15H4V-10H5V-9H12V-8H11V-7H5V-8H3V-10H2Z"),
    "s": (13, "M1 -11H2V-13H3V-14H10V-13H11V-12H12V-10H10V-12H4V-11H3V-9H4V-8H8V-7H11V-6H12V-2H11V-1H10V0H3V-1H2V-2H1V-4H3V-3H4V-2H10V-5H8V-6H4V-7H2V-9H1Z"),
    "t": (10, "M1 -14H3V-17H5V-14H9V-12H5V-2H9V0H5V-1H4V-2H3V-12H1Z"),
    "n": (15, "M2 -14H4V-12H5V-11H4V0H2ZM5 -13H6V-14H11V-13H12V-12H13V0H11V-11H10V-12H5Z"),
    "d": (15, "M1 -10H2V-12H3V-13H4V-14H9V-13H10V-12H5V-11H4V-10H3V-4H4V-3H5V-2H10V-1H9V0H4V-1H3V-2H2V-4H1ZM10 -12H11V-19H13V0H11V-2H10V-4H11V-10H10Z"),
    "r": (12, "M2 -14H6V-12H7V-11H6V-2H9V0H2V-2H4V-12H2ZM7 -13H8V-14H11V-12H7Z"),
    "h": (15, "M2 -19H4V-12H5V-11H4V0H2ZM5 -13H6V-14H11V-13H12V-12H13V0H11V-11H10V-12H5Z"),
    "T": (16, "M1 -19H15V-17H9V0H7V-17H1Z"),
    "i": (10, "M1 -14H6V-2H9V0H1V-2H4V-12H1ZM4 -19H6V-16H4Z"),
    "e": (14, "M1 -10H2V-12H3V-13H4V-14H10V-13H11V-12H12V-10H13V-6H3V-4H4V-3H5V-2H10V-3H11V-4H13V-2H12V-1H10V0H4V-1H3V-2H2V-4H1ZM3 -10V-8H11V-10H10V-11H9V-12H5V-11H4V-10Z"),
    "C": (18, "M1 -13H2V-15H3V-17H4V-18H6V-19H12V-18H15V-17H16V-15H17V-12H15V-15H14V-16H13V-17H6V-16H5V-15H4V-13H3V-6H4V-4H5V-3H6V-2H13V-3H14V-4H15V-7H17V-4H16V-2H15V-1H12V0H6V-1H4V-2H3V-4H2V-6H1Z"),
    "a": (15, "M2 -12H3V-13H5V-14H10V-13H12V-11H13V-2H14V0H12V-1H11V-2H10V-3H11V-7H10V-6H5V-5H4V-2H10V-1H9V0H4V-1H3V-2H2V-6H3V-7H5V-8H10V-9H11V-11H10V-12H5V-11H4V-10H2Z"),
    "p": (15, "M2 -14H4V-12H5V-10H4V-4H5V-2H4V4H2ZM5 -13H6V-14H11V-13H12V-12H13V-11H14V-3H13V-2H12V-1H11V0H6V-1H5V-2H10V-3H11V-4H12V-10H11V-11H10V-12H5Z"),
    "F": (15, "M2 -19H14V-17H4V-10H13V-8H4V0H2Z"),
    ".": (5, "M1 -3H4V0H1Z"),
    "-": (10, "M1 -9H9V-7H1Z"),
    " ": (10, ""),
}


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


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


def describe(badge: bp.Badge | None) -> str:
    if badge is None:
        return "treg benchmark: independent tests of data APIs"
    claim = badge.headline if badge.kind != "tested" else f"net score {badge.headline}"
    return (f"{bp.name(badge.vendor)}: {claim} on treg's {badge.board.name} benchmark "
            f"via {badge.board.input_label}, {bp.badge_month(badge)}")


def _logo(vendor: str, x: float, y: float, size: float) -> str:
    """The vendor logo with round corners, or nothing when there is no logo."""
    logo = _logo_uri(vendor)
    if not logo:
        return ""
    return (f'<clipPath id="lg"><rect x="{x}" y="{y}" width="{size}" height="{size}" rx="{size * .25:.1f}"/></clipPath>'
            f'<image x="{x}" y="{y}" width="{size}" height="{size}" href="{logo}" clip-path="url(#lg)"/>')


def caption(badge: bp.Badge) -> str:
    return "net score" if badge.kind == "tested" else f"of {bp.badge_place(badge)[1]} vendors"


def _rank(text: str, size: float, width: float) -> str:
    """Centre a headline on the seal with the same -.055em tracking as the hero."""
    if not all(ch in GLYPHS for ch in text):
        return f'<text text-anchor="middle" y="6" font-size="17" font-weight="600">{esc(text)}</text>'
    tracking = .055 / .038
    advance = sum(GLYPHS[ch][0] - tracking for ch in text)
    scale = min(size * .038, width / advance)
    x = -advance / 2
    paths = []
    for ch in text:
        cells, outline = GLYPHS[ch]
        if outline:
            paths.append(f'<path transform="translate({x:.2f} 9.5)" d="{outline}"/>')
        x += cells - tracking
    return f'<g transform="scale({scale:.4f})">{"".join(paths)}</g>'


@lru_cache(maxsize=1)
def _cup_uri() -> str:
    cup = Path(__file__).parent / "web" / "media" / "benchmark" / "podium-cup.svg"
    return "data:image/svg+xml;base64," + base64.b64encode(cup.read_bytes()).decode()


def _emblem(badge: bp.Badge, c: dict[str, str]) -> str:
    if badge.headline in (bp.WIN, bp.TIED):
        tied = badge.headline == bp.TIED
        muted = ' style="filter:saturate(.38)"' if tied else ""
        icon = (f'<image class="trophy {"tied" if tied else "gold"}"{muted} width="40" height="40" '
                f'href="{_cup_uri()}"/>')
    else:
        icon = test_icon(badge.board.slug, 40)
        if c is DARK:
            # Invert the pixel outlines and paper so the icon reads on the dark seal.
            icon = (icon.replace("#16281f", "#b2f1cb").replace("#cef1d9", "#143927")
                    .replace("#fff", "#0a271c").replace("#118453", "#52cd88"))
    emblem = f'<g transform="translate(-20 -20)">{icon}</g>'
    if badge.kind == "tested":
        return emblem
    leaf = ('M2 0h2v2H2v1H1V1h1zM0 3h1v1h1v2H0zm3 0h1v2H3v1H2V4h1zM0 7h2v1h1v1H1V8H0z'
            'm3-1h1v2H3zM2 10h2v1h2v1H3v-1H2zm2-2h1v2H4z')
    return (f'{emblem}<g fill="{c["leaf"]}" opacity=".8" shape-rendering="crispEdges">'
            f'<path transform="translate(-39 -14) scale(2.333)" d="{leaf}"/>'
            f'<path transform="translate(39 -14) scale(-2.333 2.333)" d="{leaf}"/></g>')


def _seal(badge: bp.Badge | None, c: dict[str, str], width: int, height: int) -> str:
    x = width / 2
    if badge is None:
        return _mark(x - 18, height / 2 - 18, 36, c["ink"], c["bg"])
    short = badge.kind == "award" or badge.headline == bp.TIED
    size = 22.6 if short else 33
    icon_y = height / 2 - (26 if short else 29)
    rank_y = icon_y + 27 + size / 2
    return (f'<g transform="translate({x} {icon_y})">{_emblem(badge, c)}</g>'
            f'<g fill="{c["head"]}" transform="translate({x} {rank_y})">'
            f'{_rank(badge.headline, size, width - 16)}'
            f'<text y="{size / 2 + 15}" text-anchor="middle" font-size="11" font-weight="500" '
            f'letter-spacing="-.17">{esc(caption(badge))}</text></g>')


def _inscription(badge: bp.Badge | None, c: dict[str, str], x: int, y: int, w: int, h: int) -> str:
    """Vendor, test, input and issuer, shared by the landscape and portrait layouts."""
    if badge:
        logo = _logo(badge.vendor, x, y, 20)
        lines = f"""{logo}
  <text x="{x + (27 if logo else 0)}" y="{y + 15}" font-size="14" font-weight="550"
        letter-spacing="-.35">{esc(bp.name(badge.vendor))}</text>
  <text x="{x}" y="{y + 51}" font-size="20" font-weight="550" letter-spacing="-.72">{esc(badge.board.name)}</text>
  <rect x="{x}" y="{y + 59.5}" width="27" height="17" rx="4" fill="{c["mint"]}"/>
  <text x="{x + 13.5}" y="{y + 72}" text-anchor="middle" font-family="{MONO}" font-size="11" fill="{c["via"]}">via</text>
  <text x="{x + 33}" y="{y + 72}" font-size="12.4" letter-spacing="-.27" fill="{c["input"]}">{esc(badge.board.input_label)}</text>"""
    else:
        lines = (f'<text x="{x}" y="{y + 37}" font-size="19" font-weight="600" letter-spacing="-.6">Independent tests</text>'
                 f'<text x="{x}" y="{y + 59}" font-size="14" fill="{c["mut"]}">of data APIs for agents</text>')
    date = bp.badge_month(badge) if badge else bp.month()
    return f"""<g fill="{c["ink"]}">
  {lines}
  <path d="M{x} {h - 39.5}H{w - 16}" stroke="{c["ink"]}" opacity=".16" stroke-dasharray="3 2"/>
  {_mark(x, h - 31, 14, c["ink"], c["bg"])}
  <text x="{x + 18}" y="{h - 20}" font-size="13" font-weight="650" letter-spacing="-.45">treg</text>
  <text x="{w - 16}" y="{h - 20}" text-anchor="end" font-family="{MONO}" font-size="11" fill="{c["mut"]}">{esc(date)}</text>
</g>"""


def _draw(badge: bp.Badge | None, theme: str, *, portrait: bool) -> str:
    c = DARK if theme == "dark" else LIGHT
    w, h = STRIP_SIZE if portrait else CARD_SIZE
    if portrait:
        # The two half-circle cuts meet the horizontal perforation.
        shape = ('<path d="M16.5 .5H205.5a16 16 0 0 1 16 16V110a6 6 0 0 0 0 12V234.5a16 16 0 0 1-16 16'
                 'H16.5a16 16 0 0 1-16-16V122a6 6 0 0 0 0-12V16.5a16 16 0 0 1 16-16Z"/>')
        panel = (w, 116)
        divider = '<path d="M8 116.5H214" stroke-dasharray="3 3"/>'
        info = _inscription(badge, c, 16, 129, w, h)
    else:
        shape = '<rect x=".5" y=".5" width="349" height="150" rx="16"/>'
        panel = (123, 151)
        divider = '<path d="M122.5 0V151"/>'
        info = _inscription(badge, c, 140, 16, w, h)

    muted = ' style="filter:saturate(.25)"' if badge and badge.kind == "tested" else ""
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}"
    role="img" font-family="{SANS}">
<title>{esc(describe(badge))}</title>
<defs>
  <clipPath id="face">{shape}</clipPath>
  <radialGradient id="mint" cy="42%" r="75%">
    <stop stop-color="{c["glow"]}"/><stop offset="1" stop-color="{c["panel"]}"/>
  </radialGradient>
  <pattern id="hatch" width="4" height="4" patternUnits="userSpaceOnUse" patternTransform="rotate(40)">
    <rect width="1" height="4" fill="{c["leaf"]}" opacity=".045"/>
  </pattern>
</defs>
<rect x=".5" y="{h - 34.5}" width="{w - 1}" height="34" rx="16" fill="{c["lip"]}" stroke="{c["edge"]}"/>
<g clip-path="url(#face)">
  <rect width="{w}" height="{h}" fill="{c["bg"]}"/>
  <g{muted}>
    <rect width="{panel[0]}" height="{panel[1]}" fill="url(#mint)"/>
    <rect width="{panel[0]}" height="{panel[1]}" fill="url(#hatch)"/>
    <g stroke="{c["leaf"]}" opacity="{.36 if portrait else .16}">{divider}</g>
    {_seal(badge, c, *panel)}
  </g>
  {info}
</g>
<g fill="none" stroke="{c["edge"]}">{shape}</g>
</svg>"""


def card_svg(badge: bp.Badge | None, theme: str = "light") -> str:
    return _draw(badge, theme, portrait=False)


def strip_svg(badge: bp.Badge | None, theme: str = "light") -> str:
    return _draw(badge, theme, portrait=True)
