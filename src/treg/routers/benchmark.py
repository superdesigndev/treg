"""The benchmark pages: `/benchmark`, `/benchmark/<test>`, `/benchmark/vendors/<vendor>`, and the
live vendor badges at `/benchmark/badge/<vendor>/<test>.svg`.

Every number comes from `benchmark_pages` (the bundled, published boards); this module only lays it
out. The boards describe treg.to's own benchmark runs, so like `/compare` the pages exist on the
hosted deployment only. Nothing here touches the database or the network: a page is rendered once
per address and kept in memory."""
from __future__ import annotations

import json
from functools import lru_cache
from html import escape
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from .. import benchmark_badges as bb
from .. import benchmark_compare as bc
from .. import benchmark_heroes as heroes
from .. import benchmark_pages as bp
from ..config import get_settings
from .compare import _respond
from .web import _hosted, _site_footer, og_image

router = APIRouter()

CONTACT = "dev@treg.to"
_FONTS = ("https://fonts.googleapis.com/css2?family=Geist:wght@300..600"
          "&family=Geist+Mono:wght@400;500&display=swap")
_MARK = ('<svg viewBox="0 0 512 512" aria-hidden="true"><rect width="512" height="512" rx="112" fill="#101010"/>'
         '<rect x="111" y="111" width="140.5" height="140.5" rx="20" fill="#fff"/>'
         '<rect x="260.5" y="260.5" width="140.5" height="140.5" rx="20" fill="#fff"/></svg>')
TOP = 10


def e(s: object) -> str:
    return escape(str(s), quote=True)


def _base() -> str:
    return get_settings().public_url.rstrip("/")


def money(c: float | None) -> str:
    if c is None:
        return "–"
    if c == 0:
        return "no charge recorded"
    return f"${c:.2f}" if c >= 1 else f"${c:.3f}" if c >= 0.1 else f"${c:.4f}"


def secs(s: float | None) -> str:
    return "–" if s is None else (f"{s:.1f} s" if s < 10 else f"{s:.0f} s")


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{x:.1f}%"


def _logo(vendor: str, cls: str = "lg") -> str:
    loading = "eager" if cls == "vl" else "lazy"
    return (f'<img class="{cls}" src="/logos/{e(vendor)}.svg" alt="" width="20" height="20" loading="{loading}" '
            f'decoding="async" onerror="this.style.visibility=\'hidden\'">')


def _cells(right: float | None, wrong: float | None, cls: str, *, tip_vendor: str = "") -> str:
    r, w = bp.grid(right, wrong)
    unanswered = 100 - r - w
    inner = '<i class="r"></i>' * r + '<i class="w"></i>' * w + '<i class=""></i>' * unanswered
    label = f"{r} right, {w} wrong, {unanswered} no answer, out of 100"
    tip = (f' data-answer-vendor="{e(bp.name(tip_vendor))}" data-counts="{r} {w} {unanswered}"'
           if tip_vendor else "")
    return f'<div class="{cls}" role="img" aria-label="{label}" title="{label}"{tip}>{inner}</div>'


def _rank(r: bp.Row) -> str:
    return e(r.rank_label or "–")


_ICON = ('<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" '
         'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{}</svg>')
_INFO = _ICON.format('<circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4"/><path d="M8 4.8h.01"/>')
_DOWNLOAD = _ICON.format('<path d="M8 2.5v8"/><path d="M4.5 7.5 8 11l3.5-3.5"/><path d="M2.5 13.5h11"/>')
_ARROW = _ICON.format('<path d="M2 8h12M9 3l5 5-5 5"/>')
_UP_RIGHT = _ICON.format('<path d="M3 13 13 3M4 3h9v9"/>')
_DOWN = _ICON.format('<path d="m3.5 6 4.5 4.5L12.5 6"/>')
_SEARCH = _ICON.format('<circle cx="7" cy="7" r="5"/><path d="m11 11 3 3"/>')
_COMPARE = _ICON.format('<path d="M8 1.5v13M5 4H2v8h3m6-8h3v8h-3"/>')
_PLUS = _ICON.format('<path d="M2 8h12M8 2v12"/>')
_SHARE = _ICON.format('<path d="M8 10V1.5m-3 3 3-3 3 3M3 7H2v7h12V7h-1"/>')
_PLAQUE = _ICON.format('<rect x="1.5" y="3.5" width="13" height="9" rx="1.8"/><path d="M6 3.5v9"/>')
_TICKET = _ICON.format('<path d="M3 6.5V3a1.5 1.5 0 0 1 1.5-1.5h7A1.5 1.5 0 0 1 13 3v3.5a1.5 1.5 0 0 0 0 3'
                       'V13a1.5 1.5 0 0 1-1.5 1.5h-7A1.5 1.5 0 0 1 3 13V9.5a1.5 1.5 0 0 0 0-3ZM7 8h2"/>')
_CLOSE = _ICON.format('<path d="M3 3l10 10M13 3 3 13"/>')
_REPLAY = _ICON.format('<path d="M2 3v4h4"/><path d="M2.2 7a6 6 0 1 1 1.1 4.6"/>')


def _board_href(slug: str, input_slug: str | None = None, segment: str | None = None) -> str:
    q = {k: v for k, v in (("input", input_slug), ("segment", segment)) if v}
    return f"/benchmark/{slug}" + (f"?{urlencode(q)}" if q else "")


def _badge_url(vendor: str, b: bp.Board, theme: str = "light", style: str = "") -> str:
    q = {}
    first = bp.board(b.slug)
    if first and first.input_slug != b.input_slug:
        q["input"] = b.input_slug
    if theme == "dark":
        q["theme"] = "dark"
    if style:
        q["style"] = style
    return f"{_base()}/benchmark/badge/{quote(vendor)}/{b.slug}.svg" + (f"?{urlencode(q)}" if q else "")


# ---------------------------------------------------------------- shell

@lru_cache(maxsize=1)
def _comparison_tray() -> str:
    boards = [{"test": b.name, "input": b.input_label, "href": _board_href(b.slug, b.input_slug),
               "scores": {v: f"{r.net:.1f}" for v, r in rows.items()}}
              for b, rows in bc.boards()]
    links = "".join(f'<a class="pair-line" href="{e(b["href"])}"></a>' for b in boards)
    data = json.dumps({"vendors": bc.vendors(), "boards": boards}, separators=(",", ":")).replace("<", "\\u003c")
    slot = f"""<div class="pair-slot">
      <button class="pair-pick" type="button" aria-controls="pair-picker" aria-expanded="false">
        <span class="pair-add">{_PLUS}</span><span class="pair-name">Add vendor</span>
      </button>
      <button type="button" class="pair-remove" hidden>{_CLOSE}</button>
    </div>"""
    return f"""<script type="application/json" id="pair-data">{data}</script>
<aside class="pair" id="pair" aria-label="Compare vendors" hidden>
  <template id="pair-links">{links}</template>
  <div class="pair-bar">
    {slot}<span class="pair-vs" aria-hidden="true">vs</span>{slot}
    <button class="pair-go btn dk" type="button" aria-expanded="false" aria-controls="pair-preview" disabled>Compare {_ARROW}</button>
    <button class="pair-close" type="button" aria-label="Close and clear comparison">{_CLOSE}</button>
  </div>
  <section class="pair-panel" id="pair-picker" aria-label="Vendor picker" hidden>
    <label class="pair-search">{_SEARCH}<input type="search" placeholder="Find a vendor"
      aria-label="Search vendors to compare" aria-controls="pair-options" autocomplete="off"></label>
    <div id="pair-options"></div>
    <p class="pair-empty" role="status" hidden>No matching vendors</p>
  </section>
  <section class="pair-panel" id="pair-preview" aria-label="Net scores by test and input" hidden>
    <div class="pair-results"></div>
    <p class="pair-summary">{_trophy(bp.WIN)}<span></span><a href="/benchmark/compare">Full comparison {_ARROW}</a></p>
  </section>
  <span class="pair-status" role="status"></span>
</aside>"""


def _compare_link(vendor: str = "") -> str:
    href = bc.PATH + (f"?left={quote(vendor)}" if vendor else "")
    label = "Compare with…" if vendor else "Compare vendors"
    return f'<a class="btn pair-trigger" href="{href}">{_COMPARE}{label}</a>'


def _compare_button(board: bp.Board) -> str:
    context = _board_href(board.slug, board.input_slug)
    return (f'<button class="btn pair-trigger" type="button" hidden aria-controls="pair" aria-expanded="false" '
            f'data-board="{e(context)}"><span>{_COMPARE}Compare</span><span>{_CLOSE}Cancel</span></button>')


def _shell(*, title: str, description: str, path: str, body: str, ld: list[dict], ref: str,
           share_path: str = "", image_path: str = "") -> str:
    base = _base()
    url = e(base + path)
    og_url, og_alt = (e(x) for x in og_image(base, path, title))
    if image_path:
        og_url, og_alt = e(base + image_path), e(title)
    blocks = "\n".join('<script type="application/ld+json">'
                       + json.dumps(b, separators=(",", ":")).replace("<", "\\u003c") + "</script>" for b in ld)
    tests = "".join(
        f'<a href="/benchmark/{slug}"{" aria-current=page" if path == f"/benchmark/{slug}" else ""}>'
        f'{e(bp.board(slug).name)}</a>' for slug in bp.BOARDS)
    # Opt in before external stylesheets load, so a switch can start on first paint.
    is_board = path.removeprefix("/benchmark/") in bp.BOARDS
    board_assets = ""
    if path == bc.PATH:
        board_assets = ('<link rel="stylesheet" href="/media/benchmark/scoreboard.css">'
                        '<script src="/media/benchmark/scoreboard.js" defer></script>')
    elif is_board:
        board_assets = ('<style>@media (prefers-reduced-motion:no-preference){@view-transition{navigation:auto}}</style>'
                        '<link rel="stylesheet" href="/media/benchmark/board.css">'
                        '<script src="/media/benchmark/board.js" defer></script>')
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(description)}">
<meta name="robots" content="index, follow, max-image-preview:large, max-snippet:-1"/>
<link rel="canonical" href="{url}"/>
<meta property="og:type" content="website"/>
<meta property="og:site_name" content="treg"/>
<meta property="og:url" content="{e(base + share_path) if share_path else url}"/>
<meta property="og:title" content="{e(title)}"/>
<meta property="og:description" content="{e(description)}"/>
<meta property="og:image" content="{og_url}"/>
<meta property="og:image:width" content="1200"/>
<meta property="og:image:height" content="630"/>
<meta property="og:image:alt" content="{og_alt}"/>
<meta name="twitter:card" content="summary_large_image"/>
<meta name="twitter:site" content="@treg_ai"/>
<meta name="twitter:title" content="{e(title)}"/>
<meta name="twitter:description" content="{e(description)}"/>
<meta name="twitter:image" content="{og_url}"/>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{_FONTS}">
<link rel="preload" href="/media/home-v2/fonts/GeistPixel-400.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="/media/home-v2/site-footer.css">
<link rel="stylesheet" href="/media/benchmark/page.css">
<link rel="stylesheet" href="/media/benchmark/compare.css">
{board_assets}
{blocks}
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<nav class="nav" aria-label="Primary"><div class="nav-in">
  <a class="brand" href="/" aria-label="treg home">{_MARK}treg</a>
  <a class="section-name" href="/benchmark"{" aria-current=page" if path == "/benchmark" else ""}>Benchmark</a>
  <div class="nav-r">
    <details class="jump"><summary>Tests {_DOWN}</summary><div>
      <a href="/benchmark#leaders">All tests {_ARROW}</a>{tests}
    </div></details>
    <a class="catalog" href="/catalog">Catalog</a>
    <a class="btn dk" href="/app?ref={e(ref)}">Setup {_ARROW}</a>
  </div>
</div></nav>
<main class="wrap" id="main">
{body}
  <div class="round"><span>{e(bp.month())} round · Real agent questions, graded the same way for every vendor.</span>
    <a href="/benchmark#leaders">All tests</a><a href="mailto:{CONTACT}">Contact {_UP_RIGHT}</a></div>
</main>
{_site_footer("benchmark-footer")}
{_comparison_tray() if is_board else ""}
<script src="/media/benchmark/page.js" defer></script>
{'<script src="/media/benchmark/compare.js" defer></script>' if is_board else ''}
<script src="/sitetrack.js"></script>
<script src="/click-id.js"></script>
</body>
</html>"""


def _crumbs(trail: list[tuple[str, str]]) -> dict:
    base = _base()
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": n, "item": base + p} for i, (n, p) in enumerate(trail, 1)]}


# ---------------------------------------------------------------- overview

# Fictional examples only. Each group holds the vendors that returned the same answer.
_EXAMPLES = {
    "work-email": ("Find Maya Ortiz’s email at northwind.io",
                   ("ABE", "maya.ortiz@northwind.io"), ("C", "mortiz@northwind.io"), ("D", "No email found")),
    "personal-email": ("Find Maya Ortiz’s personal email",
                       ("BD", "maya.ortiz@example.com"), ("A", "m.ortiz@example.com"), ("CE", "No email found")),
    "phone": ("Find Maya Ortiz’s mobile number",
              ("AC", "+1 (415) 555-0142"), ("E", "+1 (415) 555-0116"), ("BD", "No number found")),
    "people-search": ("Who leads design at Northwind?",
                      ("BCE", "Maya Ortiz"), ("D", "Leo Chen"), ("A", "No match found")),
    "people-enrich": ("What’s Maya Ortiz’s job title?",
                      ("ACD", "Head of Design"), ("B", "Product Designer"), ("E", "No title found")),
    "company-search": ("Find a cloud hosting company in Seattle",
                       ("DE", "Northwind · Seattle"), ("AC", "Hilltop · Austin"), ("B", "No match found")),
    "company-enrich": ("Where is northwind.io based?",
                       ("ABD", "Seattle, WA"), ("E", "Portland, OR"), ("C", "No location found")),
}


def _grading_example() -> str:
    # Stack the prompts so the longest one sets the height even on narrow screens.
    prompts, steps = [], []
    for i, (slug, (question, *groups)) in enumerate(_EXAMPLES.items()):
        name = bp.board(slug).name
        prompts.append(f"""<div class="question" data-groups="{e(json.dumps(groups))}" aria-hidden="{'true' if i else 'false'}">
          {bb.test_icon(slug, 44)}
          <div><span class="mono">Example · {e(name)}</span><strong>{e(question)}</strong></div>
        </div>""")
        steps.append(f'<button class="example-step" aria-label="Show {e(name)} example" '
                     f'title="{e(name)}" aria-current="{"false" if i else "true"}"><i></i></button>')

    # The first view is fully graded without JS. All seven examples share one set of controls.
    _, *first = _EXAMPLES["work-email"]
    grades = {
        "right": ("+1", "M1 6h2v2h2v2h2V8h2V6h2V4h2V2h2v4h-2v2h-2v2H9v2H7v2H5v-2H3v-2H1z"),
        "wrong": ("−1", "M2 2h3v2h2v2h2V4h2V2h3v3h-2v2h-2v2h2v2h2v3h-3v-2H9v-2H7v2H5v2H2v-3h2V9h2V7H4V5H2z"),
        "miss": ("0", "M2 7h12v3H2z"),
    }
    traces = [
        "M230 0V8Q230 20 218 20H66Q50 20 50 36V64",
        "M240 0V17Q240 33 224 33H166Q150 33 150 49V64",
        "M250 0V64",
        "M260 0V17Q260 33 276 33H334Q350 33 350 49V64",
        "M270 0V8Q270 20 282 20H434Q450 20 450 36V64",
    ]
    marks = "".join(f'<path id="mark-{grade}" d="{glyph}"/>' for grade, (_, glyph) in grades.items())
    wires, keys, answers = [], [], []
    for name, wire in zip("ABCDE", traces, strict=True):
        grade = next(g for g, (names, _) in zip(grades, first, strict=True) if name in names)
        points, _ = grades[grade]
        wires.append(f'<path d="{wire}"/><path class="signal {grade}" pathLength="1" d="{wire}"/>')
        keys.append(f"""<button class="vendor-key {grade}" disabled aria-pressed="false"
            aria-label="Vendor {name}, {points} {'points' if points == '0' else 'point'}"
            aria-controls="answer-{grade}" aria-describedby="answer-{grade}">
          <span class="cap"><span class="cap-face"><span class="vendor-letter">{name}</span><i></i>
            <svg viewBox="0 0 16 16" aria-hidden="true"><use href="#mark-{grade}"/></svg>
          </span></span>
          <span class="points">{points}</span>
        </button>""")
    for grade, (names, answer) in zip(grades, first, strict=True):
        label = "no answer" if grade == "miss" else grade
        strike = '<i class="strike"></i>' if grade == "wrong" else ""
        answers.append(f"""<div class="answer {grade}" id="answer-{grade}" data-grade="{grade}" data-points="{grades[grade][0]}">
          <span class="respondents" aria-hidden="true">{' '.join(names)}</span>
          <span class="reply"><span>{e(answer)}</span>{strike}</span>
          <span class="verdict">{len(names)} {label}</span></div>""")
    return f"""<div class="exam" role="group" aria-label="An example question, graded">
    <div class="qcard">
      {''.join(prompts)}
      <button class="replay" hidden aria-label="Replay grading" title="Replay grading">{_REPLAY}</button>
    </div>
    <svg class="traces" viewBox="0 0 500 64" preserveAspectRatio="none" aria-hidden="true"><defs>{marks}</defs>{''.join(wires)}</svg>
    <div class="keys">{''.join(keys)}</div>
    <div class="answers">{''.join(answers)}</div>
    <div class="example-controls" role="group" aria-label="Grading examples" hidden>
      {''.join(steps)}
      <button class="autoplay" aria-label="Pause examples" title="Pause examples">
        <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true" fill="currentColor">
          <path class="pause-icon" d="M4 2h3v12H4zm5 0h3v12H9z"/>
          <path class="play-icon" d="M4 2l10 6-10 6z"/>
        </svg>
      </button>
    </div>
  </div>"""


def _trophy(place: str, size: int = 20) -> str:
    if place not in (bp.WIN, bp.TIED):
        return ""
    muted = " muted" if place == bp.TIED else ""
    return (f'<img class="pixel-cup{muted}" src="/media/benchmark/podium-cup.svg" '
            f'width="{size}" height="{size}" alt="">')


def _podium_step(top: list[bp.Row], i: int) -> str:
    row = top[i]
    name = bp.name(row.vendor)
    rank = row.rank_num or i + 1
    shared = rank == 1 and row.joint
    place = bp.ordinal(rank)
    label = f"Tied {place}" if row.joint else place
    # Use the displayed precision for both the gap and the rank.
    if shared:
        margin = "Same top score"
        place = ""  # One label bridges the winners.
    elif len(top) == 1:
        margin = "Only vendor tested"
    else:
        other = top[1] if i == 0 else row
        delta = round(top[0].net, 1) - round(other.net, 1)
        points = f"{delta:.1f} {'point' if round(delta, 1) == 1 else 'points'}"
        margin = f"Leads by {points}" if i == 0 else f"{points} behind 1st"
        if row.joint:
            place = f'<span class="tie-label">Tied </span>{place}'
    award = f'<span class="cup">{_trophy(bp.WIN)}</span>' if rank == 1 and not shared else ""
    return f"""<a class="step{' t' if shared else ''} p{rank}" href="/benchmark/vendors/{e(row.vendor)}"
        aria-label="{e(name)}, {label}, {row.net:.1f} net. {margin}">
      <span class="tile">{_logo(row.vendor, 'pl')}{award}</span>
      <small>{e(name)}</small><b>{row.net:.1f}</b>
      <span class="blk"><span>{place}</span></span>
      <span class="gap-note" aria-hidden="true">{margin}</span>
    </a>"""


def _podium(slug: str) -> str:
    b = bp.board(slug)
    rows = bp.best_rows(b)
    top = rows[:3]
    order = [1, 0, 2] if len(top) == 3 else range(len(top))
    steps = "".join(_podium_step(top, i) for i in order)
    tied = sum(r.rank_num == 1 and r.joint for r in top)
    if tied > 1:
        steps += (f'<span class="bridge blk" style="grid-column:1/span {tied}">'
                  f'{_trophy(bp.TIED)} Tied for 1st place</span>')
    return f"""<article class="bd">
      <h3><a href="/benchmark/{slug}">{e(b.name)}{bb.test_icon(slug, 32)}</a></h3>
      <span class="input-name">{e(b.input_label)}</span>
      <div class="podium">{steps}</div>
      <div class="board-foot">
        <span class="mono">{b.cases or 0:,} questions · {len(rows)} vendors</span>
        <span class="compare" aria-hidden="true">Rankings {_ARROW}</span>
      </div>
    </article>"""


def _vendor_finder() -> str:
    links = "".join(
        f'<a href="/benchmark/vendors/{e(v)}" data-name="{e(v)}">{_logo(v)}{e(bp.name(v))}{_UP_RIGHT}</a>'
        for v in sorted(bp.vendors(), key=lambda v: bp.name(v).casefold()))
    return f"""<div class="finder" hidden>
  <label class="search">{_SEARCH}<input type="search" placeholder="Find a vendor" aria-label="Find a vendor"
    aria-controls="vendors" autocomplete="off"></label>
  <nav id="vendors" aria-label="Vendor results" hidden>{links}<p role="status" hidden>No matching vendor</p></nav>
</div>"""


def _scoring_example() -> str:
    right, wrong = 72, 12
    grades = (
        ("right", "Right", right, "Each right answer earns 1 point."),
        ("wrong", "Wrong", wrong, "Each wrong answer costs 1 point."),
        ("miss", "No answer", 100 - right - wrong, "Unanswered questions score zero."),
    )
    legend = "".join(f"""<button disabled aria-pressed="false" aria-controls="sample-grid"
          data-grade="{grade}" data-rule="{rule}" aria-label="{label}. Highlight {count} questions. {rule}">
        <svg viewBox="0 0 16 16" aria-hidden="true"><use href="#mark-{grade}"/></svg>
        {label}<b>{count}</b>
      </button>""" for grade, label, count, rule in grades)
    return f"""<div class="scorecard" role="group" aria-label="Example score for one vendor">
    <div class="score-head mono"><span><i class="pixel-mark"></i>Example · 100 questions</span>
      <button class="replay" hidden aria-label="Replay scoring example" title="Replay scoring example">{_REPLAY}</button>
    </div>
    <div class="score-body">
      <div id="sample-grid">{_cells(right, wrong, 'score-grid')}</div>
      <div class="score-key">{legend}</div>
    </div>
    <div class="score-total">
      <div>Net score <span class="equation"><span>{right}</span> − <span>{wrong}</span> = <strong>{right - wrong}</strong></span></div>
      <p>Equal scores share a rank, such as =3.</p>
    </div>
  </div>"""


def _how_we_test() -> str:
    return f"""<section class="how" id="how" aria-labelledby="how-title">
  <div class="method-copy">
    <h2 id="how-title">How we test</h2>
    <ol class="steps">
      <li>
        <svg viewBox="0 0 24 24" aria-hidden="true" shape-rendering="crispEdges">
          <path fill="#162b21" d="M2 5h4V1h12v2h2v2h2v14h-4v4H2z"/>
          <path fill="#fff" d="M8 3h8v4h4v10h-2V5H8zM4 7h12v14H4z"/>
          <path fill="#bdebcf" d="M4 7h12v2H4zm0 12h12v2H4z"/>
          <path fill="#118453" d="M6 11h8v2H6zm0 4h6v2H6z"/>
        </svg>
        <div><b>Real agent questions</b>We sample calls through treg under our <a href="/privacy">privacy policy</a>. Test sets stay private.</div>
      </li>
      <li>
        <svg viewBox="0 0 24 24" aria-hidden="true" shape-rendering="crispEdges">
          <path fill="#162b21" d="M1 3h4V1h2v2h8V1h2v2h4v18H1z"/>
          <path fill="#fff" d="M3 9h16v10H3z"/>
          <path fill="#81d7aa" d="M3 5h16v2H3zM5 11h2v2H5zm4 0h2v2H9zm-4 4h2v2H5zm4 0h2v2H9z"/>
          <path fill="#118453" d="M15 11h6v2h2v8h-2v2h-8v-2h-2v-6h2v-2h2z"/>
          <path fill="#fff" d="M16 13h2v4h3v2h-5z"/>
        </svg>
        <div><b>Same questions, same day</b>We send every question to each vendor’s live API.</div>
      </li>
      <li>
        <svg viewBox="0 0 24 24" aria-hidden="true" shape-rendering="crispEdges">
          <path fill="#162b21" d="M5 1h10v2h2v2h2v10h-2v2h2v2h2v2h2v2h-4v-2h-2v-2h-2v-2h-2v2H5v-2H3v-2H1V5h2V3h2z"/>
          <path fill="#caf2da" d="M5 3h10v2h2v10h-2v2H5v-2H3V5h2z"/>
          <path fill="#fff" d="M5 3h10v2H5v10H3V5h2z"/>
          <path fill="#118453" d="M5 9h2v2h2V9h2V7h2V5h2v4h-2v2h-2v2H9v2H7v-2H5z"/>
        </svg>
        <div><b>Checked answers</b>We verify answers against known facts. Missing or uncertain answers score zero.</div>
      </li>
    </ol>
  </div>
  {_scoring_example()}
</section>"""


def home_body() -> str:
    cards = "".join(_podium(s) for s in bp.BOARDS)
    return f"""<section class="hero">
  <div class="intro">
    <div class="eyebrow"><i class="pixel-mark"></i>Data API benchmark</div>
    <h1>Same questions.<br>Every vendor.<br>Every answer <em>checked.</em></h1>
    <p class="lede">Every vendor gets the same real agent questions on the same day.
    A correct answer earns a point. A wrong one costs a point. No answer scores zero.</p>
    <div class="stats"><span><b>{len(bp.vendors())}</b> vendors</span><span><b>{len(bp.BOARDS)}</b> tests</span>
      <span>{e(bp.month())} round</span></div>
  </div>
  {_grading_example()}
</section>
<section class="leaders" id="leaders">
  <div class="rh"><h2>The leaders, test by test</h2>
    <div class="vendor-tools">{_vendor_finder()}{_compare_link()}</div></div>
  <div class="explain"><span>Net score is right minus wrong per 100 questions.</span>
    <span>{_trophy(bp.WIN)} Highest net score</span><span>{_trophy(bp.TIED)} Tied for the same top score</span></div>
  <div class="boards">{cards}
    {_how_we_test()}
  </div>
</section>"""


# ---------------------------------------------------------------- one test

def _awards(b: bp.Board) -> str:
    a = bp.awards(b)
    cost = b.cost_label.removeprefix("treg price ").removeprefix("Cost ")
    tiles = [("quality", "Best quality", lambda r: f"{r.net:.1f} net", " q"),
             ("cheapest", f"Lowest cost {cost}", lambda r: money(r.cost), ""),
             ("fastest", "Fastest median time", lambda r: secs(r.latency), "")]
    out = []
    for key, label, val, cls in tiles:
        r = a[key]
        if r is None:
            continue
        out.append(f'<a class="aw{cls}" href="/benchmark/vendors/{e(r.vendor)}">{_logo(r.vendor, "al")}'
                   f'<small>{e(label)}</small><strong>{e(bp.name(r.vendor))}</strong>'
                   f'<span class="metric">{e(val(r))}</span></a>')
    return f'<div class="awards">{"".join(out)}</div>'


def _row(r: bp.Row, dup: set[str]) -> str:
    note = (f'<span class="ep mono">{e(r.endpoint.split(".", 1)[-1])}</span>' if r.vendor in dup else "")
    top = " top" if (r.rank_num or 99) <= 3 else ""
    grid = _cells(r.right, r.wrong, "strip", tip_vendor=r.vendor)
    return (f'<div class="row{top}" data-v="{e(bp.name(r.vendor).lower())}" data-slug="{e(r.vendor)}"><span class="rk">{_rank(r)}</span>'
            f'<a class="vn" href="/benchmark/vendors/{e(r.vendor)}">{_logo(r.vendor)}<span>{e(bp.name(r.vendor))}{note}</span></a>'
            f'<span class="sc">{r.net:.1f}</span>{grid}'
            f'<span class="c num">{e(money(r.cost))}</span><span class="t num">{e(secs(r.latency))}</span></div>')


_PLATFORM_LOGOS = {"Apollo": "/logos/apollo.svg", "Clay": "/media/home-v2/v/clay.png",
                   "Composio": "/media/home-v2/b/composio.png", "Deepline": "/media/home-v2/b/deepline.png",
                   "Exa": "/logos/exa.svg", "Firecrawl": "/logos/firecrawl.svg",
                   "FullEnrich": "/media/treg-router/fullenrich.svg"}


def _platform_logo(name: str) -> str:
    src = _PLATFORM_LOGOS.get(name)
    return (f'<img class="lg" src="{src}" alt="" width="20" height="20" loading="lazy" decoding="async">'
            if src else '<span class="lg"></span>')


def _platforms(b: bp.Board) -> str:
    p = bp.platforms(b.slug, b.input_label)
    if not p or b.segment:
        return ""
    rows = sorted(p["rows"], key=lambda r: -r["s"])
    body = "".join(
        f'<div class="row{" me" if r["treg"] else ""}{" pro" if r["name"] == "treg Router Pro" else ""}"><span class="vn">'
        f'{"<span class=mk>" + _MARK + "</span>" if r["treg"] else _platform_logo(r["name"])}<span>{e("treg, default route" if r["treg"] and not r["name"].startswith("treg Router") else r["name"])}'
        f'{"<span class=ep>" + e(r["sub"]) + "</span>" if r.get("sub") else ""}</span></span>'
        f'<span class="sc">{r["s"]:.1f}</span><span class="c num">{e(money(r["c"]))} <span class="mono">{e(p["unit"])}</span></span>'
        '</div>' for r in rows)
    n = max((r["n"] or 0) for r in rows) if rows else 0
    ref = ""
    if p.get("ref"):
        leader, score, total = p["ref"]
        ref = (f'<p class="mono">These platforms ran on {n:,} of this test\'s {total:,} questions. On the same '
               f'{n:,}, the board leader, {e(leader)}, scores {score:.1f}.</p>')
    return f"""<section class="plat">
  <h2>Data platforms on the same questions</h2>
  <p class="mono">Same questions, same judge, each platform set up the way it recommends. Compared here,
  not ranked with the vendors above.</p>{ref}
  <div class="comparisons"><div class="row hd"><span>Platform</span><span>Net</span><span>Cost</span></div>
  {body}</div>
</section>"""


_BRIEFCASE = _ICON.format('<rect x="1.5" y="5" width="13" height="9" rx="2"/><path d="M6 5V2h4v3M2 9h12M8 9v1"/>')
_INPUT_ICONS = {
    "linkedin-url": _ICON.format('<path d="M6 10l4-4M7 4l1.5-1.5a3.5 3.5 0 0 1 5 5L12 9M9 12l-1.5 1.5a3.5 3.5 0 0 1-5-5L4 7"/>'),
    "name-company-domain": _ICON.format('<circle cx="8" cy="5" r="3"/><path d="M2.5 14a5.5 4.5 0 0 1 11 0"/>'),
    "job-title-company-domain": _BRIEFCASE,
    "job-title-no-company": _ICON.format('<path d="M3 4h10M3 8h10M3 12h6"/>'),
    "search-description": _SEARCH,
    "company-domain": _ICON.format('<path d="M2 14h12M3 14V2h7v12M10 6h3v8M6 5h1M6 8h1M6 11h1"/>'),
    "work-email": _BRIEFCASE,
    "personal-email": _ICON.format('<rect x="1.5" y="3" width="13" height="10" rx="2"/><path d="M2 4l6 5 6-5"/>'),
    "structured-filters": _ICON.format('<path d="M2 5h3m3 0h6M2 11h6m3 0h3"/><circle cx="6" cy="5" r="1.5"/><circle cx="10" cy="11" r="1.5"/>'),
}


def _input_selector(board: bp.Board, options: list[bp.Board]) -> str:
    if len(options) == 1:
        return f'<span class="only-input">{_INPUT_ICONS[board.input_slug]}{e(board.input_label)}</span>'
    choices = []
    for i, option in enumerate(options):
        href = _board_href(board.slug, option.input_slug if i else None)
        current = ' aria-current="true"' if option.input_slug == board.input_slug else ""
        thumb = '<i aria-hidden="true"></i>' if current else ""
        choices.append(f'<span class="input-choice">{thumb}<a href="{href}"{current}>'
                       f'{e(option.input_label)}{_INPUT_ICONS[option.input_slug]}</a></span>')
    return f'<nav class="seg" aria-label="Input">{"".join(choices)}</nav>'


def board_body(b: bp.Board) -> str:
    inputs = bp.boards(b.slug)
    selector = _input_selector(b, inputs)
    segs = bp.segments(b.slug, b.input_slug)
    seg_links = ""
    if segs:
        inp = None if b.input_slug == inputs[0].input_slug else b.input_slug
        items = [f'<a href="{_board_href(b.slug, inp)}"{" aria-current=" + chr(34) + "true" + chr(34) if not b.segment else ""}>All</a>']
        items += [f'<a href="{_board_href(b.slug, inp, bp.slugify(s.segment))}"'
                  f'{" aria-current=" + chr(34) + "true" + chr(34) if s.segment == b.segment else ""}>{e(s.segment)}</a>'
                  for s in segs]
        seg_links = f'<details class="segs"{" open" if b.segment else ""}><summary>Segment: {e(b.segment or "all")}</summary><nav>{"".join(items)}</nav></details>'
    rows = list(b.rows)
    names = [r.vendor for r in rows]
    dup = {v for v in names if names.count(v) > 1}
    shown = "".join(_row(r, dup) for r in rows[:TOP])
    rest = "".join(_row(r, dup) for r in rows[TOP:])
    more = (f'<details class="rest"><summary><span>Show all {len(rows)} results</span>'
            f'<span>Show top {TOP}</span>{_DOWN}</summary>{rest}</details>' if rest else "")
    csv = json.dumps([{"rank": r.rank_label, "vendor": bp.name(r.vendor), "endpoint": r.endpoint, "net": r.net,
                       "right_pct": r.right, "wrong_pct": r.wrong, "cost_per_right": r.cost,
                       "median_s": r.latency, "questions": r.cases} for r in rows]).replace("<", "\\u003c")
    cost = b.cost_label.replace("treg price ", "Price ")
    pricing = ("Prices are treg rates per 10 companies." if b.cost_label.startswith("treg price ") else
               f"{cost} at each vendor's list price includes paid misses.")
    demo = heroes.example(b, _EXAMPLES[b.slug][1][1], _REPLAY)
    return f"""<div class="board-intro"><div>
<header class="bhead">
  <div><span class="eyebrow"><i class="pixel-mark"></i>{b.cases or 0:,} questions · {len(set(names))} vendors{(" · " + e(b.segment)) if b.segment else ""}</span>
    <h1>{e(b.name)}</h1><p class="lede">{e(heroes.question(b))}</p></div>
  <div class="acts"><a class="btn" href="#method">{_INFO}Method</a></div>
</header>
<div class="input-bar"><span class="mono">Input</span>
  {selector}{seg_links}</div>
</div>{demo}</div>
{_awards(b)}
<div class="tbl">
  <div class="tools"><label class="search">{_SEARCH}<input type="search" placeholder="Find a vendor" aria-label="Find a vendor" data-find></label>
  {_compare_button(b)}
  <button class="btn" data-csv="{e(b.slug)}" aria-label="Download CSV">{_DOWNLOAD}CSV</button>
  <span class="key"><span><i class="r"></i>Right</span><span><i class="w"></i>Wrong</span><span><i></i>No answer</span></span></div>
  <div class="row hd"><span>#</span><span>Vendor</span><span>Net</span><span>Per 100 questions</span>
  <span><span class="cost-label">{e(cost)}</span><span class="cost-short">Cost / time</span></span><span>Time</span></div>
  {shown}{more}
  <p class="none" data-none hidden>No vendor matches <q data-q></q>.</p>
  <p class="score-note">Net score is right minus wrong per 100 questions. {e(cost)} is in USD. Time is the median response time.</p>
</div>
<script type="application/json" id="csv-data">{csv}</script>
{_platforms(b)}
<section class="how" id="method">
  <h2>How this test works</h2>
  <p>{e(b.desc)}. {e(b.win)}.</p>
  <p>{e(pricing)} Current prices may differ.
  Vendors on the same score share a rank, shown with =.</p>
</section>"""


def _local(url: str) -> str:
    """A badge URL for this site's own page: same host, and versioned past the browser cache."""
    path = url.removeprefix(_base())
    return e(f"{path}{'&' if '?' in path else '?'}v={bp.version()}")


# ---------------------------------------------------------------- vendor

def _share_id(badge: bp.Badge) -> str:
    return f"share-{badge.board.slug}-{badge.board.input_slug}"


def _share(vendor: str, badge: bp.Badge) -> str:
    b = badge.board
    page = f"{_base()}/benchmark/vendors/{quote(vendor)}"
    light, dark, strip = _badge_url(vendor, b), _badge_url(vendor, b, "dark"), _badge_url(vendor, b, style="strip")
    alt = bb.describe(badge)
    html_code = f'<a href="{page}">\n  <img src="{light}"\n       alt="{alt}" width="{bb.CARD_SIZE[0]}">\n</a>'
    md_code = f"[![{alt}]({light})]({page})"
    strip_dark = _badge_url(vendor, b, "dark", style="strip")
    html_strip = f'<a href="{page}">\n  <img src="{strip}"\n       alt="{alt}" width="{bb.STRIP_SIZE[0]}">\n</a>'
    md_strip = f"[![{alt}]({strip})]({page})"
    claim = {"rank": _post_claim(badge),
             "award": f"We won {badge.headline.lower()} on treg's {b.name_in_sentence} benchmark"}.get(
        badge.kind, f"We were tested on treg's {b.name_in_sentence} benchmark")
    post = f"{claim} via {b.input_label}. {b.cases or 0:,} real questions, every answer checked."
    x = "https://x.com/intent/tweet?" + urlencode({"text": post, "url": page})
    li = "https://www.linkedin.com/sharing/share-offsite/?" + urlencode({"url": page})
    r, w = bp.grid(badge.row.right, badge.row.wrong)
    return f"""<dialog class="share" id="{_share_id(badge)}" aria-labelledby="{_share_id(badge)}-t">
<div class="sh-top"><h3 id="{_share_id(badge)}-t">Share {e(b.name)} <span class="mono">{e(b.input_label)} · {e(badge.headline)}</span></h3>
<form method="dialog"><button class="x" aria-label="Close">{_CLOSE}</button></form></div>
<div class="share-in">
  <div class="stage">
    <div class="preview"><img class="badge-img" src="{_local(light)}" data-light="{light}" data-dark="{dark}" alt="{e(alt)}" width="{bb.CARD_SIZE[0]}" height="{bb.CARD_SIZE[1]}" loading="lazy">
    <img class="strip-img" hidden src="{_local(strip)}" data-light="{strip}" data-dark="{strip_dark}" alt="{e(alt)}" width="{bb.STRIP_SIZE[0]}" height="{bb.STRIP_SIZE[1]}" loading="lazy"></div>
    <div class="options"><div class="seg small" role="group" aria-label="Badge style">
    <button aria-pressed="true" data-style="card">{_PLAQUE}Plaque</button>
    <button aria-pressed="false" data-style="strip">{_TICKET}Ticket</button></div>
    <div class="seg small" role="group" aria-label="Badge colour"><button aria-pressed="true" data-theme="light">Light</button>
    <button aria-pressed="false" data-theme="dark">Dark</button></div></div>
    <button class="btn" aria-live="polite" data-png="{e(vendor)}-{b.slug}">{_DOWNLOAD}Download PNG</button>
  </div>
  <div class="code-col">
    <div class="seg small" role="group" aria-label="Share format"><button aria-pressed="true" data-tab="html">Website</button>
    <button aria-pressed="false" data-tab="md">README</button><button aria-pressed="false" data-tab="post">Social</button></div>
    <pre class="code" data-pane="html" data-strip="{e(html_strip)}">{e(html_code)}</pre><pre class="code" data-pane="md" data-strip="{e(md_strip)}" hidden>{e(md_code)}</pre>
    <pre class="code" data-pane="post" hidden>{e(post + " " + page)}</pre>
    <div class="post" data-only="post"><div class="by">{_logo(vendor, "pv")}<div><b>{e(bp.name(vendor))}</b>
      <div class="mono">Post preview</div></div></div><p>{e(post)}</p>
      <div class="og"><div><b>{e(bp.claim(badge))}</b><span class="mono">{e(bp.name(vendor))} · treg benchmark · {e(bp.badge_month(badge))}</span></div>
      {_cells(badge.row.right, badge.row.wrong, "matrix")}</div></div>
    <div class="btns"><button class="btn dk" aria-live="polite" data-copy-code><span>Copy code</span></button>
      <a class="btn" data-only="post" href="{e(x)}" target="_blank" rel="noopener">Post on X</a>
      <a class="btn" data-only="post" href="{e(li)}" target="_blank" rel="noopener">Post on LinkedIn</a></div>
    <p class="mono">Embedded badges update each round. {r} right and {w} wrong per 100 questions.</p>
  </div>
</div>
</dialog>"""


def _post_claim(badge: bp.Badge) -> str:
    test = f"treg's {badge.board.name_in_sentence} benchmark"
    n = bp.badge_place(badge)[1]
    if badge.headline == bp.WIN:
        return f"We came 1st of {n} vendors on {test}"
    if badge.headline == bp.TIED:
        return f"We tied for 1st place on {test}"
    return f"We came {badge.headline} of {n} vendors on {test}"


def _place(b: bp.Board, r: bp.Row) -> str:
    pos, n = bp.place(b, r)
    if r.rank_num == 1:
        return bp.TIED if r.joint or pos > 1 else bp.WIN
    return f"{bp.ordinal(pos)} of {n} vendors"


def _badge_place(x: bp.Badge) -> str:
    if x.kind == "rank" and x.headline in (bp.WIN, bp.TIED):
        return x.headline
    pos, n = bp.badge_place(x)
    return f"{bp.ordinal(pos)} of {n} vendors"


def _result_context(badge: bp.Badge) -> str:
    row = badge.row
    if badge.headline == "Cheapest":
        return f"{money(row.cost)} {badge.board.cost_label.lower().removeprefix('cost ')}"
    if badge.headline == "Fastest":
        return f"{secs(row.latency)} median response time"
    if badge.headline == bp.TIED:
        others = [r.vendor for r in bp.best_rows(badge.board) if r.vendor != row.vendor and r.rank_num == 1]
        if len(others) == 1:
            return f"Tied with {bp.name(others[0])}"
        return f"Tied with {bp.others(len(others))}" if others else "Shared first place"
    if badge.kind == "rank" and not badge.month:
        scores = [round(r.net, 1) for r in bp.best_rows(badge.board) if r.vendor != row.vendor]
        if scores:
            gap = round(abs(round(row.net, 1) - max(scores)), 1)
            direction = "ahead of 2nd" if badge.headline == bp.WIN else "behind 1st"
            return f"{gap:.1f} {'point' if gap == 1 else 'points'} {direction}"
    pos, field = bp.badge_place(badge)
    return f"{bp.ordinal(pos)} of {field} vendors"


def _when(x: bp.Badge) -> str:
    return f" · {x.month} round" if x.month else ""


def _href(b: bp.Board) -> str:
    first = bp.board(b.slug)
    if first is None:
        return "/benchmark"
    if bp.board(b.slug, b.input_slug) is None or first.input_slug == b.input_slug:
        return _board_href(b.slug)
    return _board_href(b.slug, b.input_slug)


def _vendor_header(vendor: str, badges: list[bp.Badge]) -> str:
    active = [x for x in badges if not x.month]
    current = len({x.board.slug for x in active})
    date = f"{bp.month()} round"
    if not current and badges:
        date = f"Last tested {bp.badge_month(badges[0])}"
    wins = {x.board.slug for x in active if x.headline == bp.WIN}
    ties = {x.board.slug for x in active if x.headline == bp.TIED}
    earned = sum(x.kind == "rank" for x in active)
    stats = []
    if earned:
        stats.append(f"<span><b>{current}<small>/{len(bp.BOARDS)}</small></b> tests taken</span>")
    elif current:
        date = f"{current} of {len(bp.BOARDS)} tests · {date}"
    if wins:
        stats.append(f'<span title="Highest net score outright on at least one input per test">'
                     f"<b>{len(wins)}</b> {'test' if len(wins) == 1 else 'tests'} led</span>")
    elif ties:
        stats.append(f"<span><b>{len(ties)}</b> shared {'lead' if len(ties) == 1 else 'leads'}</span>")
    if earned:
        stats.append(f'<span title="One badge for each qualifying test and input">'
                     f"<b>{earned}</b> {'badge' if earned == 1 else 'badges'} earned</span>")
    summary = f'<div class="vendor-stats">{"".join(stats)}</div>' if stats else ""
    return f"""<header class="vtop">{_logo(vendor, "vl")}<div><h1>{e(bp.name(vendor))}</h1>
<div class="vendor-meta"><span class="mono">{e(date)}</span>{_compare_link(vendor) if current else ""}</div></div>
{summary}</header>"""


def _showcase_card(badge: bp.Badge, index: int) -> str:
    board = badge.board
    winner = badge.headline in (bp.WIN, bp.TIED)
    emblem = _trophy(badge.headline, 40) if winner else bb.test_icon(board.slug, 40)
    caption = bb.caption(badge)
    variant = "tied" if badge.headline == bp.TIED else "won" if winner else badge.kind
    return f"""<div class="plaque {variant}"{' hidden' if index else ''}>
  <div class="seal"><div class="emblem">{emblem}</div>
    <b>{e(badge.headline)}</b><small>{e(caption)}</small></div>
  <div class="inscription">
    <div class="recipient">{_logo(badge.vendor)}{e(bp.name(badge.vendor))}</div>
    <strong>{e(board.name)}</strong>
    <span class="badge-input"><span class="via">via</span> {e(board.input_label)}</span>
    <div class="issuer">{_MARK}treg<time>{e(bp.badge_month(badge))}</time></div>
  </div>
</div>"""


def _vendor_hero(badges: list[bp.Badge]) -> str:
    if not badges:
        return ""
    top = badges[0]
    ranked = top.kind == "rank"
    featured = ([b for b in badges if b.kind == "rank" and b.month == top.month] if ranked else [top])
    details, cards = [], []
    for i, badge in enumerate(featured):
        b = badge.board
        label = "Earned badge" if i else "Test result" if badge.kind == "tested" else "Best result"
        unit = "net field score" if b.slug in ("people-enrich", "company-enrich") else "net score"
        cases = f" · {b.cases:,} questions" if b.cases else ""
        field = bp.badge_place(badge)[1]
        claim = bp.claim(badge)
        title = f"{claim} out of {field} vendors" if ranked else claim
        details.append(f"""<div class="highlight" data-share="{_share_id(badge) if ranked else ''}"
    data-rankings="{_href(b)}" aria-hidden="{'true' if i else 'false'}">
  <span class="eyebrow"><i class="pixel-mark"></i>{label}</span>
  <h2 aria-label="{e(title)}">{e(claim)}</h2>
  <p class="note">{e(b.input_label)}{cases}{e(_when(badge))}</p>
  <div class="breakdown"><span><b>{badge.row.net:.1f}</b> {unit}</span><span>{e(_result_context(badge))}</span></div>
</div>""")
        cards.append(_showcase_card(badge, i))
    share = (f'<button class="btn dk" type="button" data-open="{_share_id(top)}">{_SHARE}Share this badge</button>'
             if ranked else "")
    controls = ""
    if len(featured) > 1:
        controls = f"""<div class="badge-controls" role="group" aria-label="Browse earned badges" hidden>
  <button type="button" aria-label="Previous badge">{_ARROW}</button>
  <span><b>1</b> / {len(featured)}</span>
  <button type="button" aria-label="Next badge">{_ARROW}</button>
</div>"""
    return f"""<section class="best" aria-label="Featured result">
<div class="result">
  <div class="highlights" aria-live="polite" aria-atomic="true">{''.join(details)}</div>
  <div class="btns">{share}<a class="btn" href="{_href(top.board)}">View rankings {_ARROW}</a></div>
</div>
<div class="cabinet">
  <div class="badge-stack" aria-hidden="true">{''.join(cards)}</div>{controls}
</div></section>"""


def vendor_body(vendor: str) -> str:
    res = bp.vendor_results(vendor)
    badges = bp.vendor_badges(vendor)
    best_per_test: dict[str, bp.Badge] = {}
    for badge in badges:
        best_per_test.setdefault(badge.board.slug, badge)
    shareable = {(x.board.slug, x.board.input_slug): x for x in badges if x.kind == "rank"}

    def tr(b: bp.Board, r: bp.Row, place: str, green: bool, lead: bool, when: str = "") -> str:
        x = shareable.get((b.slug, b.input_slug))
        share = (f'<button class="btn sh" type="button" aria-label="Share {e(b.name)} badge for {e(b.input_label)}" data-open="{_share_id(x)}">{_SHARE}Share</button>'
                 if x is not None and x.row == r else "<span></span>")
        return (f'<div class="tr{"" if lead else " x"}"><span><a class="go" href="{_href(b)}"><strong>{e(b.name)}</strong></a>'
                f'<span class="mono">{e(b.input_label)}{e(when)}'
                f'<span class="ep"> · {e(r.endpoint.split(".", 1)[-1])}</span></span></span>'
                f'<span class="pl{" g" if green else ""}">{_trophy(place)}{e(place)}</span>'
                f'<span class="nt">{r.net:.1f}</span>{_cells(r.right, r.wrong, "matrix sm", tip_vendor=vendor)}{share}</div>')

    rows = []
    for x in best_per_test.values():
        rows.append(tr(x.board, x.row, _badge_place(x), x.kind == "rank", True, _when(x)))
        rows += [tr(b, r, _place(b, r), bp.good_place(*bp.place(b, r)), False) for b, r in res
                 if b.slug == x.board.slug and not (b.input_slug == x.board.input_slug and r == x.row)]
    shares = [_share(vendor, x) for x in shareable.values()]
    subject = quote(f"Benchmark details for {bp.name(vendor)}")
    return f"""{_vendor_header(vendor, badges)}
{_vendor_hero(badges)}
<div class="rh"><h2>Results by test</h2>
<div class="seg small rows"><button type="button" data-rows="best" aria-pressed="true">Best per test</button><button type="button" data-rows="all" aria-pressed="false">All results ({len(rows)})</button></div></div>
<div class="tests" data-rows><div class="th mono"><span>Test</span><span>Place</span><span>Net</span><span>Answers</span><span></span></div>{"".join(rows)}</div>
<p class="mono legend"><span>{_trophy(bp.WIN)} 1st has the highest net score.</span><span>{_trophy(bp.TIED)} Tied 1st shares the top score.</span></p>
{"".join(shares)}
<div class="mail"><span>Want to see the questions you missed?</span>
<a class="btn" href="mailto:{CONTACT}?subject={subject}">Email the benchmark team {_UP_RIGHT}</a></div>"""


# ---------------------------------------------------------------- comparison

_MEASURES = {
    "quality": _ICON.format('<path d="m2.5 8.5 3.4 3.3 7.7-8"/>'),
    "cost": _ICON.format('<circle cx="8" cy="8" r="6.5"/><path d="M10 5.5H7.2a1.3 1.3 0 0 0 0 2.6h1.6a1.3 1.3 0 0 1 0 2.6H6M8 4v1.5M8 11v1"/>'),
    "speed": _ICON.format('<path d="M2.4 12.5a6.5 6.5 0 1 1 11.2 0M8 9l3-3"/><circle cx="8" cy="9" r=".75"/>'),
}


def _selector(score: bc.Score, side: int) -> str:
    vendor, other = score.pair[side], score.pair[1 - side]
    names = bc.vendors()
    name = e(names[vendor]) if vendor else "Add vendor"
    label = f"Change {name}" if vendor else "Add vendor"
    placeholder = f"Compare with {e(names[other])}" if other else "Find a vendor"
    if vendor:
        pin = f'<span class="winner-pin"{" hidden" if score.leader != side else ""}>{_trophy(bp.WIN, 26)}</span>'
        cap = f'<span class="keycap">{_logo(vendor, "vl")}{pin}</span>'
    else:
        cap = ('<span class="keycap empty-cap" aria-hidden="true">'
               '<svg viewBox="0 0 20 20" shape-rendering="crispEdges" fill="currentColor">'
               '<path d="M8 2h4v6h6v4h-6v6H8v-6H2V8h6Z"/></svg></span>')
    options = []
    for slug, n in bc.opponents(other):
        pair = (other, slug) if side else (slug, other)
        active = ' aria-current="true"' if slug == vendor else ""
        count = f'{n} {"shared " if other else ""}test{"s" if n != 1 else ""}'
        options.append(f'<a class="pair-option" href="{e(bc.href(*pair, score.metric))}" data-id="{e(slug)}"{active}>'
                       f'{_logo(slug, "pair-logo")}<span>{e(names[slug])}</span>'
                       f'<small class="mono">{count}</small></a>')
    return f"""<div class="contender" data-side="{side}">
  <button type="button" class="switch-vendor" popovertarget="choices-{side}" aria-label="{label}">
    {cap}
    <span class="contender-name">{name} {_DOWN}</span>
  </button>
  <div id="choices-{side}" popover class="choices" aria-label="Choose a vendor">
    <label class="pair-search">{_SEARCH}<input type="search" placeholder="{placeholder}"
      aria-label="{placeholder}" autocomplete="off" autofocus></label>
    <div class="candidates">{"".join(options)}</div>
    <p class="pair-empty" role="status" hidden>No matching vendors</p>
  </div>
</div>"""


def _measure(metric: str, value: float | None) -> str:
    if value is None:
        return "–"
    if metric == "cost":
        return f"${value:.5f}".rstrip("0").rstrip(".")
    return f"{value:.1f} s" if metric == "speed" else f"{value:.1f}"


def _measure_name(metric: str, board: bp.Board) -> str:
    return {"quality": "Net score", "cost": board.cost_label.replace("treg price ", "Price "),
            "speed": "Median response time"}[metric]


def _match_key(score: bc.Score, match: bc.Match) -> str:
    b = match.board
    unit = _measure_name(score.metric, b)
    values = [_measure(score.metric, v) for v in match.values]
    outcome = "unscored" if None in match.values else "tie"
    if match.winner is not None:
        outcome = "right" if match.winner else "left"
    rows = "".join(f'<span class="reading{" better" if match.winner == i else ""}">{_logo(v, "pair-logo")}'
                   f'{e(bc.vendors()[v])}<b>{e(values[i])}</b></span>' for i, v in enumerate(score.pair))
    summary = ", ".join([b.name, b.input_label, unit, *(f"{bc.vendors()[v]} {values[i]}" for i, v in enumerate(score.pair))])
    return f"""<button type="button" class="match-key {outcome}" aria-label="{e(summary)}"
      aria-controls="result-{b.slug}-{b.input_slug}">
    <span class="match-tip" role="tooltip">
      <strong>{e(b.name)}</strong><small>{e(b.input_label)}</small>
      <small class="mono">{e(unit)}</small>{rows}
    </span>
  </button>"""


def _score_face(score: bc.Score) -> str:
    cards = []
    for i, count in enumerate(score.wins):
        value = count if score.total else "–"
        cards.append(f'<span class="flap{" ahead" if score.leader == i else ""}">'
                     f'<span class="face{" double" if count >= 10 else ""}">{value}</span></span>')
    digits = f"{cards[0]}<i></i>{cards[1]}"
    if not score.pair[1]:
        return f"""<div class="score-face" data-metric="{score.metric}">
    <div class="digits" aria-hidden="true">{digits}</div>
    <div class="outcome"><p>Choose a second vendor to compare results.</p></div>
  </div>"""
    left, right = (bc.vendors()[v] for v in score.pair)
    label = f"{left} {score.wins[0]}, {right} {score.wins[1]}" if score.total else score.verdict
    keys = "".join(_match_key(score, m) for m in score.matches)
    ties = score.total - sum(score.wins)
    missing = len(score.matches) - score.total
    notes = [f"{bc.METRICS[score.metric]} wins"] if score.total else ["Both vendors need a measurement"]
    if ties:
        notes.append(f"{ties} tie{'s' if ties != 1 else ''}")
    if missing:
        notes.append(f"{missing} unscored")
    return f"""<div class="score-face" data-metric="{score.metric}" data-leader="{score.leader}">
    <div class="digits" role="img" aria-label="{e(label)}">{digits}</div>
    <div class="outcome">
      <h2>{e(score.verdict)}</h2>
      <p>{" · ".join(notes)}</p>
    </div>
    <div class="match-keys" style="--columns:{(len(score.matches) + 1) // 2}" role="group" aria-label="Results by test and input">{keys}</div>
  </div>"""


def _duel_values(score: bc.Score, match: bc.Match) -> str:
    metric = score.metric
    values = []
    for side, value in enumerate(match.values):
        name = bc.vendors()[score.pair[side]]
        reading = _measure(metric, value)
        label = f"{name}, {reading if value is not None else 'unavailable'}"
        if match.winner == side:
            label += ", winner"
        state = " better" if match.winner == side else ""
        values.append(f'<span class="duel-value{state}"><span class="pair-status">{e(label)}</span>'
                      f'<span aria-hidden="true">{e(reading)}</span></span>')
    if match.winner is None:
        gap = "Unscored" if match.gap is None else "Tie"
        width = 0
    else:
        gap = _measure(metric, match.gap)
        if metric == "quality":
            gap += " pt" if gap == "1.0" else " pts"
        scale = (max(m.gap or 0 for m in score.matches) if metric == "quality" else max(match.values))
        width = round(100 * match.gap / scale, 2)
    return f"""<span class="duel-values" data-measure="{metric}">
      {values[0]}
      <span class="margin-bar" aria-hidden="true" style="--fill:{width}%"><i></i><i></i></span>
      {values[1]}
      <span class="duel-gap">{gap}</span>
    </span>"""


def _duel_detail(matches: dict[str, bc.Match]) -> str:
    b = matches["quality"].board
    grids = []
    for row in matches["quality"].rows:
        if row.right is None or row.wrong is None:
            grids.append("<span>Unavailable</span>")
            continue
        r, w = bp.grid(row.right, row.wrong)
        grids.append(f"""<div class="answer-split" role="group" aria-label="{e(bc.vendors()[row.vendor])}">
        {_cells(row.right, row.wrong, "matrix")}
        <div class="key" aria-hidden="true"><span><i class="r"></i>{r} right</span>
          <span><i class="w"></i>{w} wrong</span><span><i></i>{100 - r - w} no answer</span></div>
      </div>""")
    measures = []
    for metric, match in matches.items():
        values = "".join(f'<span class="num{" better" if match.winner == i else ""}">'
                         f'<span class="pair-status">{e(bc.vendors()[match.rows[i].vendor])} </span>{_measure(metric, v)}</span>'
                         for i, v in enumerate(match.values))
        measures.append(f'<div class="spec"><span>{e(_measure_name(metric, b))}</span>{values}</div>')
    return f"""<div class="duel-detail">
    <div class="spec answers-per"><span>Answers per 100</span>{"".join(grids)}</div>
    {"".join(measures)}
    <div class="duel-foot">
      <span class="mono">{b.cases or 0:,} questions</span>
      <a href="{e(_board_href(b.slug, b.input_slug))}">View rankings {_ARROW}</a>
    </div>
  </div>"""


def _duel(scores: dict[str, bc.Score], index: int) -> str:
    matches = {metric: score.matches[index] for metric, score in scores.items()}
    b = matches["quality"].board
    values = "".join(_duel_values(scores[metric], match) for metric, match in matches.items())
    return f"""<details class="duel" id="result-{b.slug}-{b.input_slug}">
  <summary class="duel-line">
    <span class="duel-test">{bb.test_icon(b.slug, 26)}
      <span>{e(b.name)}<small>{e(b.input_label)}</small>
      <small data-measure="cost">{e(_measure_name("cost", b))}</small></span>
    </span>
    {values}
    {_DOWN}
  </summary>
  {_duel_detail(matches)}
</details>"""


def _coverage(pair: tuple[str, str]) -> str:
    groups = []
    for i, vendor in enumerate(pair):
        boards = bc.exclusive_inputs(vendor, pair[1 - i])
        if not boards:
            continue
        links = "".join(f'<a href="{e(_board_href(b.slug, b.input_slug))}">{bb.test_icon(b.slug, 20)}'
                        f'<span>{e(b.name)} <small>{e(b.input_label)}</small></span>{_ARROW}</a>' for b in boards)
        groups.append(f"""<details>
      <summary>{_logo(vendor, "pair-logo")}{e(bc.vendors()[vendor])} only
        <span class="mono">{len(boards)} input{"s" if len(boards) != 1 else ""}</span>{_DOWN}</summary>
      <div>{links}</div>
    </details>""")
    if not groups:
        return ""
    return f"""<section class="coverage">
    <h3>Additional coverage</h3>
    <p>Only one vendor was tested on these inputs. They don’t count toward the score.</p>
    <div class="coverage-groups">{"".join(groups)}</div>
  </section>"""


def _breakdown(score: bc.Score, scores: dict[str, bc.Score]) -> str:
    vendors = [f'<a class="duel-vendor" href="/benchmark/vendors/{e(v)}">{_logo(v, "pair-logo")}'
               f'{e(bc.vendors()[v])}</a>' for v in score.pair]
    rows = "".join(_duel(scores, i) for i in range(len(score.matches)))
    tests = len({m.board.slug for m in score.matches})
    count = len(score.matches)
    return f"""<section id="head-to-head" class="leaders head-to-head" data-metric="{score.metric}" aria-label="Head to head">
  <div class="rh">
    <div><h2>Head to head</h2>
      <p>{count} comparison{"s" if count != 1 else ""} across {tests} shared test{"s" if tests != 1 else ""}</p>
    </div>
    <button class="btn expand-duels" type="button" hidden><span>Expand all</span>{_DOWN}</button>
  </div>
  <div class="duels">
    <div class="duel-line duel-head">
      <span>Test and input</span>{vendors[0]}
      <span class="duel-unit"><span data-measure="quality">Net score</span><span data-measure="cost">Cost</span>
        <span data-measure="speed">Median time</span></span>
      {vendors[1]}<span>Gap</span>
    </div>
    {rows}
  </div>
  <p class="duel-note">Bars point toward the winner.
    <span data-measure="quality">The longest bar marks the largest net score gap.</span>
    <span data-measure="cost">Length shows the percentage saved against the higher price.</span>
    <span data-measure="speed">Length shows the percentage of time saved against the slower response.</span>
  </p>
  {_coverage(score.pair)}
</section>"""


def _comparison(score: bc.Score) -> str:
    tabs = "".join(f'<a href="{e(bc.href(*score.pair, m))}" data-metric="{m}"'
                   f'{" aria-current=true" if score.metric == m else ""}>{_MEASURES[m]}{m.title()}</a>'
                   for m in bc.METRICS)
    scores = {m: score if m == score.metric else bc.score(*score.pair, m) for m in bc.METRICS}
    others = "".join(f'<template>{_score_face(s)}</template>' for s in scores.values() if s is not score)
    note = '<p class="match-note">Select a square to jump to its test and input.</p>'
    return f"""<section class="match" data-left="{e(score.pair[0])}" data-right="{e(score.pair[1])}">
  <div class="match-head">
    <h1 class="eyebrow"><i class="pixel-mark"></i>Vendor comparison · {e(bp.month())} <span>round</span></h1>
    <button class="copy-match btn" type="button" hidden>{_SHARE}<span>Copy link</span></button>
  </div>
  <nav class="seg metrics" aria-label="Compare by">{tabs}</nav>
  <div class="stage">
    {_selector(score, 0)}
    {_score_face(score)}
    {_selector(score, 1)}
  </div>
  {note if score.pair[1] else ""}
  <div role="status" class="announcement"></div>
  {others}
</section>
{_breakdown(score, scores) if score.pair[1] else ""}"""


# ---------------------------------------------------------------- routes

def _need_hosted() -> None:
    if not _hosted():
        raise HTTPException(status_code=404, detail="not found")


@lru_cache(maxsize=512)
def _render(kind: str, a: str = "", b: str = "", c: str = "") -> str | None:
    base = _base()
    if kind == "compare":
        score = bc.score(a, b, c) if a else bc.score(*bc.default_pair(), "quality")
        ld = [_crumbs([("treg", "/"), ("Benchmark", "/benchmark"), ("Compare vendors", bc.PATH)])]
        query = bc.href(a, b, c) if a else bc.PATH
        desc = f"Compare quality, cost and speed on the same inputs in treg’s {bp.month()} benchmark."
        if not a:
            title = "Compare data APIs head to head | treg benchmark"
            image = ""
        elif b:
            title = f"{bc.vendors()[a]} vs {bc.vendors()[b]} · {c.title()} | treg"
            desc = f"{score.verdict}. {desc}"
            image = query.replace("?", "/share.jpg?") + "&v=" + bp.version()
        else:
            title = f"Compare {bc.vendors()[a]} with another vendor | treg"
            image = f"/media/og/benchmark/vendors/{a}.jpg"
        return _shell(title=title, description=desc, path=bc.PATH, body=_comparison(score), ld=ld,
                      ref="benchmark-compare", share_path=query, image_path=image)
    if kind == "home":
        title = "Data API benchmark: every vendor, every answer checked"
        desc = ("Independent tests of work email, phone, people and company data APIs. Real questions, asked "
                "to every vendor on the same day, judged the same way.")
        ld = [{"@context": "https://schema.org", "@type": "CollectionPage", "name": title, "url": base + "/benchmark",
               "description": desc, "mainEntity": {"@type": "ItemList", "itemListElement": [
                   {"@type": "ListItem", "position": i, "name": bp.board(s).name, "url": f"{base}/benchmark/{s}"}
                   for i, s in enumerate(bp.BOARDS, 1)]}},
              _crumbs([("treg", "/"), ("Benchmark", "/benchmark")])]
        return _shell(title=title[:65], description=desc, path="/benchmark", body=home_body(), ld=ld, ref="benchmark")
    if kind == "board":
        brd = bp.board(a, b or None)
        if brd is None:
            return None
        if c:
            brd = bp.segment(a, brd.input_slug, c)
            if brd is None:
                return None
        title = f"{brd.name} API benchmark: {len(bp.best_rows(brd))} vendors tested"
        desc = (f"{heroes.question(brd)} {brd.cases or 0:,} real questions, every vendor asked on the same day. "
                f"Ranked by right minus wrong answers.")[:160]
        path = f"/benchmark/{a}"
        ld = [{"@context": "https://schema.org", "@type": "Dataset", "name": f"treg {brd.name} benchmark",
               "description": desc, "url": base + path, "creator": {"@type": "Organization", "name": "treg"},
               "dateModified": bp.built(), "variableMeasured": "Net score: right minus wrong answers per 100"},
              _crumbs([("treg", "/"), ("Benchmark", "/benchmark"), (brd.name, path)])]
        alternate = brd.input_slug != bp.board(a).input_slug
        return _shell(title=title[:65], description=desc, path=path, body=board_body(brd), ld=ld,
                      ref=f"benchmark-{a}", share_path=_board_href(a, brd.input_slug) if alternate else "",
                      image_path=f"/media/og{path}/{brd.input_slug}.jpg" if alternate else "")
    if kind == "vendor":
        if a not in bp.vendors():
            return None
        n = bp.name(a)
        title = f"{n} on the treg data API benchmark"
        desc = f"How {n} scored on treg's independent tests of data APIs, with live badges to share."[:160]
        path = f"/benchmark/vendors/{a}"
        ld = [{"@context": "https://schema.org", "@type": "ProfilePage", "name": title, "url": base + path,
               "about": {"@type": "Organization", "name": n}, "dateModified": bp.built()},
              _crumbs([("treg", "/"), ("Benchmark", "/benchmark"), (n, path)])]
        return _shell(title=title[:65], description=desc, path=path, body=vendor_body(a), ld=ld,
                      ref=f"benchmark-vendor-{a}")
    return None


@router.get("/benchmark", include_in_schema=False)
async def benchmark_home(request: Request):
    _need_hosted()
    return _respond(_render("home"), request)


def _comparison_params(left: str, right: str, metric: str, *, allow_picker: bool = False) -> tuple[str, str, str]:
    if not left and not right:
        left, right = bc.default_pair()
    if metric not in bc.METRICS or left not in bc.vendors():
        raise HTTPException(status_code=404, detail="not found")
    options = dict(bc.opponents(left))
    if right not in options and not (allow_picker and not right and options):
        raise HTTPException(status_code=404, detail="not found")
    return left, right, metric


@router.get("/benchmark/compare", include_in_schema=False)
async def benchmark_compare(request: Request, left: str = "", right: str = "", metric: str = "quality"):
    _need_hosted()
    if not left and not right and "metric" not in request.query_params:
        return _respond(_render("compare"), request)
    return _respond(_render("compare", *_comparison_params(left, right, metric, allow_picker=True)), request)


@router.get("/benchmark/compare/share.jpg", include_in_schema=False)
def benchmark_compare_image(left: str = "", right: str = "", metric: str = "quality"):
    _need_hosted()
    return Response(bc.share_image(*_comparison_params(left, right, metric)), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"})


@router.get("/benchmark/vendors/{vendor}", include_in_schema=False)
async def benchmark_vendor(vendor: str, request: Request):
    _need_hosted()
    html = _render("vendor", vendor)
    if html is None:
        raise HTTPException(status_code=404, detail="not found")
    return _respond(html, request)


@router.get("/benchmark/badge/{vendor}/{badge_file}", include_in_schema=False)
async def benchmark_badge(vendor: str, badge_file: str, input: str | None = None, theme: str = "light",
                          style: str = ""):
    _need_hosted()
    if not badge_file.endswith(".svg"):
        raise HTTPException(status_code=404, detail="not found")
    badge = bp.badge_for(vendor, badge_file.removesuffix(".svg"), input)
    theme = "dark" if theme == "dark" else "light"
    svg = bb.strip_svg(badge, theme) if style == "strip" else bb.card_svg(badge, theme)
    return Response(svg, media_type="image/svg+xml; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff",
                             "Access-Control-Allow-Origin": "*"})


@router.get("/benchmark/{board}", include_in_schema=False)
async def benchmark_board(board: str, request: Request, input: str | None = None, segment: str | None = None):
    _need_hosted()
    if segment and not bp.SEGMENTS:
        target = bp.board(board, input or None)
        if target is None:
            raise HTTPException(status_code=404, detail="not found")
        return RedirectResponse(_board_href(target.slug, target.input_slug if input else None), status_code=302)
    html = _render("board", board, input or "", segment or "")
    if html is None:
        raise HTTPException(status_code=404, detail="not found")
    return _respond(html, request)


def sitemap_paths() -> list[tuple[str, str]]:
    day = bp.built()
    return ([("/benchmark", day), (bc.PATH, day)] + [(f"/benchmark/{s}", day) for s in bp.BOARDS]
            + [(f"/benchmark/vendors/{v}", day) for v in bp.vendors()])
