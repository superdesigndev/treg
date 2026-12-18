"""Render the site-wide PNG and page-specific JPEG share images at 1200x630.

A page gets its own card when this script has written `src/treg/web/media/og/<path>.jpg`;
`og_image` in routers/web.py then selects it, and every other page keeps the site-wide
`/media/og.png`. Run it again after a page's headline or subtitle changes.

    uv run --frozen python scripts/og_images.py /                       # default site-wide PNG
    uv run --frozen python scripts/og_images.py /compare/treg-vs-clay   # one page
    uv run --frozen python scripts/og_images.py --group compare         # one group
    uv run --frozen python scripts/og_images.py --all                   # every page it knows
    uv run --frozen python scripts/og_images.py --all --dry-run         # list, write nothing
    uv run --frozen python scripts/og_images.py --list                  # pages, groups, layouts

The "vs" and "page" layouts share a document shell. The "brand" layout uses assets/brand/og-card.html.
A new look is one more template; a new group of pages is one more function in `GROUPS`.
Rendering uses the Playwright Chromium that `frontend/` installs (`npm --prefix frontend ci`),
and loads the site's Google fonts, so it needs the network.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

WEB = ROOT / "src" / "treg" / "web"
OUT = WEB / "media" / "og"

TREG_MARK = ('<svg viewBox="0 0 512 512"><rect width="512" height="512" rx="112" fill="#101010"/>'
             '<rect x="111" y="111" width="140.5" height="140.5" rx="20" fill="#fff"/>'
             '<rect x="260.5" y="260.5" width="140.5" height="140.5" rx="20" fill="#fff"/></svg>')

FONTS = ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter+Tight:wght@500;600'
         '&family=Inter:wght@400;500&family=Geist+Mono:wght@400&family=Geist+Pixel&display=block">')

BASE_CSS = """
* { box-sizing: border-box; margin: 0; }
html, body { width: 1200px; height: 630px; }
body { position: relative; overflow: hidden; background: #FDFCFB; color: #101010;
  font-family: Inter, system-ui, sans-serif; -webkit-font-smoothing: antialiased; }
.glow { position: absolute; inset: 0; z-index: 0;
  background: radial-gradient(38% 60% at 16% 30%, rgba(17,132,83,.18), transparent 70%),
              radial-gradient(38% 60% at 86% 26%, var(--them), transparent 70%),
              radial-gradient(60% 50% at 50% 110%, rgba(232,200,150,.22), transparent 70%); }
.frame { position: relative; z-index: 1; height: 100%; padding: 56px 72px; display: flex; flex-direction: column; }
.top { display: flex; align-items: center; gap: 14px; font: 600 26px "Inter Tight", Inter, sans-serif; }
.top svg { width: 40px; height: 40px; }
.top .path { margin-left: auto; font: 400 20px "Geist Mono", monospace; color: #8A8885; }
.mid { flex: 1; display: flex; flex-direction: column; justify-content: center; }
h1 { font-family: "Geist Pixel", "Geist Mono", monospace; font-weight: 400; letter-spacing: -.02em; line-height: 1.02; }
h1 .vs { color: #8A8885; font-size: .55em; margin: 0 .14em; vertical-align: .16em; }
.sub { margin-top: 22px; font-size: 30px; line-height: 1.35; color: #3F3D3A; max-width: 980px; }
.foot { display: flex; gap: 12px; align-items: center; font: 400 20px "Geist Mono", monospace; color: #6B6966; }
.foot b { color: #118453; font-weight: 400; }
.tile { width: 112px; height: 112px; border-radius: 28px; background: #fff; border: 1px solid #E8E5DF;
  box-shadow: 0 18px 40px -24px rgba(20,18,12,.35); display: grid; place-items: center; overflow: hidden; flex: none; }
.tile img, .tile svg { width: 100%; height: 100%; object-fit: contain; }
.tile.pad img { width: 72%; height: 72%; }
.logos { display: flex; align-items: center; gap: 22px; margin-bottom: 34px; }
.medal { width: 64px; height: 64px; border-radius: 50%; background: #101010; color: #fff; display: grid;
  place-items: center; font: 400 24px "Geist Pixel", monospace; }
"""


def _logo_uri(web_path: str) -> str:
    """A logo the page serves at `/media/...` or `/logos/...`, inlined as a data URI."""
    rel = web_path.removeprefix("/")
    f = WEB / rel
    mime = {"svg": "image/svg+xml", "png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[f.suffix[1:]]
    return f"data:{mime};base64," + base64.b64encode(f.read_bytes()).decode()


def _document(card: dict, body: str) -> str:
    return (f'<!doctype html><html><head><meta charset="utf-8">{FONTS}<style>{BASE_CSS}'
            f':root{{--them:{card.get("them", "rgba(99,102,241,.14)")}}}</style></head><body>{body}</body></html>')


def _vs(card: dict) -> str:
    them = (f'<div class="tile{"" if card["logo_fills"] else " pad"}"><img src="{_logo_uri(card["logo"])}"/></div>'
            if card.get("logo") else "")
    size = 112 if len(card["name"]) <= 10 else 92 if len(card["name"]) <= 16 else 76
    return _document(card, f"""<div class="glow"></div><div class="frame">
  <div class="top">{TREG_MARK}treg<span class="path">{html.escape(card["path_label"])}</span></div>
  <div class="mid">
    <div class="logos"><div class="tile">{TREG_MARK}</div><div class="medal">vs</div>{them}</div>
    <h1 style="font-size:{size}px">treg<span class="vs">vs</span>{html.escape(card["name"])}</h1>
    <p class="sub">{html.escape(card["sub"])}</p>
  </div>
  <div class="foot"><b>●</b> 0% markup · one key for paid tools · treg.to</div>
</div>""")


def _page(card: dict) -> str:
    return _document(card, f"""<div class="glow"></div><div class="frame">
  <div class="top">{TREG_MARK}treg<span class="path">{html.escape(card["path_label"])}</span></div>
  <div class="mid">
    <h1 style="font-size:{card.get("size", 96)}px">{html.escape(card["title"])}</h1>
    <p class="sub">{html.escape(card["sub"])}</p>
  </div>
  <div class="foot"><b>●</b> 0% markup · one key for paid tools · treg.to</div>
</div>""")


def _brand(_card: dict) -> str:
    from treg.domain.catalog import store as catalog_store
    endpoints, _ = catalog_store.headline_counts(catalog_store.load())
    template = (ROOT / "assets" / "brand" / "og-card.html").read_text(encoding="utf-8")
    return template.replace("{ENDPOINTS}", endpoints)


BENCH_CSS = """
@font-face { font-family: TregPixel; src: url('PIXEL_URL') format('woff2'); }
body { background: #fbfbf8; color: #10110f; font-family: Geist, Inter, sans-serif; }
.frame { padding: 50px 64px 46px; }
.top { font: 600 28px Geist, Inter, sans-serif; letter-spacing: -.045em; }
.top .path, .foot { font: 400 22px "Geist Mono", monospace; color: #636560; letter-spacing: -.025em; }
.mid { display: grid; grid-template-columns: minmax(0,1fr) 360px; gap: 36px; align-items: center; }
.copy { min-width: 0; }
.copy, .foot, .result { white-space: nowrap; }
h1 { font: 500 86px/1.08 Geist, Inter, sans-serif; letter-spacing: -.061em; }
.pixel { color: #087345; font: 400 1em/1 TregPixel; letter-spacing: -.045em; }
.home h1 { font-size: 69px; line-height: 1.09; }
.home h1 .pixel { color: #118453; letter-spacing: -.06em; }
.recipient, .byline, .place, .source, .result, .stats { display: flex; align-items: center; }
.recipient { gap: 26px; font-size: 72px; margin-bottom: 44px; }
.logo {
  display: grid; place-items: center; flex: none; width: 84px; height: 84px;
  border: 1px solid #d1d4cb; border-radius: 24%; background: linear-gradient(white 55%, #f6f7f3);
  box-shadow: inset 0 -2px 2px white, 0 3px 0 #efefeb, 0 5px 0 #d4d6ce, 0 8px 7px #10110f12, 0 16px 24px -14px #29382442;
}
.logo img { object-fit: contain; width: 70%; height: 70%; border-radius: 19%; }
.source { gap: 14px; margin-top: 18px; color: #414540; font-size: 31px; line-height: 1.25; letter-spacing: -.025em; }
.source span { padding: 5px 10px; border-radius: 8px; font: 400 23px/1 "Geist Mono", monospace; color: #086a43; background: #e0f2e7; }
.byline { margin-top: 48px; gap: 19px; font-size: 36px; font-weight: 500; letter-spacing: -.04em; }
.byline .logo, .strip .logo { width: 68px; height: 68px; }
.byline .place { margin-left: 6px; gap: 11px; font-size: 38px; }
.byline .place::before { content: ""; margin-right: 13px; width: 1px; height: 34px; background: #d9dbd5; }
.place { gap: 16px; font-size: 47px; font-weight: 500; letter-spacing: -.044em; line-height: 1.1; }
.place .pixel { font-size: 1.04em; }
.place .cup { width: 1em; height: 1em; }
.tied { filter: saturate(.38); }
.display { position: relative; isolation: isolate; display: grid; place-items: center; }
.display::before {
  content: ""; position: absolute; z-index: -1; inset: -38px -60px;
  background: radial-gradient(#11845347 1.45px, transparent 1.7px) center / 17px 17px;
  mask-image: radial-gradient(ellipse, black 28%, transparent 73%);
}
.slip {
  width: 280px; padding: 21px; border-radius: 22px; border: 1px solid #d7dad2; background: white;
  box-shadow: 0 3px 0 #eeefe9, 0 4px 0 #d8dad4, 0 6px 10px #10110f08, 0 22px 44px -20px #1b341d33;
}
.matrix { display: grid; grid-template-columns: repeat(10, 20px); gap: 4px; }
.matrix i { aspect-ratio: 1; border-radius: 4px; background: #e6e7e2; }
.stats .r, .matrix .r { background: #118453; }
.stats .w, .matrix .w { background: #e2553f; }
.result { border-top: 2px dashed #e1e3dc; margin-top: 19px; padding-top: 15px; justify-content: space-between;
  font-size: 23px; font-weight: 500; letter-spacing: -.04em; }
.result .pixel { font-size: 42px; }
.foot { justify-content: space-between; border-top: 1px solid #dfe1d9; padding-top: 24px; }
.stats { gap: 24px; min-height: 38px; }
.stats span { display: flex; align-items: center; gap: 10px; }
.stats span + span:has(b)::before { content: ""; width: 1px; height: 25px; margin-right: 14px; background: #d9dbd5; }
.stats b { font: 400 35px/1 TregPixel; color: #10110f; letter-spacing: -.05em; }
.stats i { width: 15px; height: 15px; border-radius: 3px; }
.stats .n { background: #dadcd5; }
.home .display::before { inset-block: -80px; }
.prize { width: 156px; height: 156px; border-radius: 38px; display: grid; place-items: center;
  background: linear-gradient(#eafff1, #bfeacd); border: 1px solid #8cc9a4;
  box-shadow: inset 0 0 0 3px #ffffff99, 0 3px white, 0 8px #b6e0c7, 0 9px #80bb94, 0 15px 25px -8px #182b182e; }
.prize .cup { width: 100px; height: 100px; }
.strip { display: flex; gap: 24px; }
.wiring { z-index: -1; }
.compare h1 { font-size: 76px; line-height: 1.08; }
.compare .pixel { display: block; font-size: 1.16em; margin-top: 5px; color: #118453; }
.measures { display: flex; gap: 20px; align-items: center; margin-top: 34px;
  font-size: 32px; letter-spacing: -.035em; color: #434741; }
.measures i { width: 7px; height: 7px; background: #118453; }
.compare .display::before { inset: -55px -60px; }
.compare .cup { width: 100px; height: 100px; }
.bracket { margin-top: -6px; }
.flags { display: flex; gap: 16px; }
.flag {
  position: relative; display: grid; place-items: center; width: 144px; height: 168px;
  border-radius: 23px; border: 2px solid #8bc4a2; color: #08673e;
  font: 400 132px/1 TregPixel;
  background: linear-gradient(#19312542 2px, #fff9 2px) center / 100% 3px no-repeat,
    linear-gradient(#edfff3, #c7eed5 49.5%, #e6fff0 50%, #bae7ca);
  box-shadow: inset 0 0 0 3px #ffffff99, 0 3px white, 0 8px #b6e0c7, 0 9px #80bb94, 0 20px 26px -15px #15281b40;
  text-shadow: 0 3px #fffa;
}
.flag::before, .flag::after { content: ""; position: absolute; top: calc(50% - 10px); width: 6px; height: 20px;
  border-radius: 2px; background: linear-gradient(#66a782, #ddf4df 44%, #67ac81);
  box-shadow: 0 0 0 1px #142a1630; }
.flag::before { left: -3px; }
.flag::after { right: -3px; }
.sparkles { position: absolute; top: 0; }
"""


def _matrix(right: int, wrong: int) -> str:
    cells = ["r"] * right + ["w"] * wrong + ["n"] * (100 - right - wrong)
    return '<div class="matrix">' + "".join(f'<i class="{c}"></i>' for c in cells) + "</div>"


def _bench(card: dict) -> str:
    from treg import benchmark_badges as bb
    from treg import benchmark_pages as bp

    def logo(slug: str) -> str:
        return f'<div class="logo"><img src="{_logo_uri(f"/logos/{slug}.svg")}"></div>'

    def cup(tied: bool = False) -> str:
        return f'<img class="cup{" tied" if tied else ""}" src="{_logo_uri("/media/benchmark/podium-cup.svg")}">'

    def stat(n: int, label: str) -> str:
        return f'<span><b>{n:,}</b> {label}</span>'

    month = bp.month()
    kind = card["kind"]
    if kind in ("home", "compare"):
        stats = stat(len(bp.vendors()), "vendors") + stat(len(bp.BOARDS), "data API tests")
        path = card["path"]
    if kind == "home":
        copy = ('<h1 data-fit>Same questions.<br>Every vendor.<br>'
                'Every answer <span class="pixel">checked.</span></h1>')
        strip = "".join(logo(v) for v in card["leaders"])
        side = f"""<div class="prize">{cup()}</div>
          <svg class="wiring" width="344" height="72" fill="none" stroke="#a5bcae" stroke-width="2">
            <path d="M148 0v20q0 12-12 12H46q-12 0-12 12v28M164 0v31q0 12-12 12h-14q-12 0-12 12v17
                     M196 0v20q0 12 12 12h90q12 0 12 12v28M180 0v31q0 12 12 12h14q12 0 12 12v17"/>
          </svg><div class="strip">{strip}</div>"""
    elif kind == "compare":
        copy = ('<h1 data-fit>Compare data APIs<span class="pixel">head to head.</span></h1>'
                '<div class="measures">Quality<i></i>Cost<i></i>Speed</div>')
        side = f"""{cup()}
          <svg class="sparkles" width="272" height="100" fill="#118453" shape-rendering="crispEdges">
            <path id="spark" d="M0 -16h6v10h5v4h8v6h-8v4H6v10H0V8h-5V4h-8v-6h8v-4h5Z" transform="translate(51 48)"/>
            <use href="#spark" transform="translate(247 48) scale(-.65 .65)"/>
            <path fill="#7dc69c" d="M7 74h8v8H7zm237-58h10v10h-10z"/>
          </svg>
          <svg class="wiring bracket" width="304" height="42" fill="none" stroke="#8fb5a0" stroke-width="2">
            <path d="M152 0v18M72 42V30q0-12 12-12h136q12 0 12 12v12"/>
            <path fill="#118453" stroke="none" d="M148 14h8v8h-8z"/>
          </svg>
          <div class="flags"><span class="flag">V</span><span class="flag">S</span></div>"""
    else:
        badge = card["badge"]
        b, row = badge.board, badge.row
        month = bp.badge_month(badge)
        title = html.escape(b.name)
        vendor = html.escape(bp.name(row.vendor))
        via = f'<div class="source"><span>via</span>{html.escape(b.input_label)}</div>'
        rank = badge.headline
        icon = cup(rank == bp.TIED) if rank in (bp.WIN, bp.TIED) else bb.test_icon(b.slug, 44)
        label = "Tested" if badge.kind == "tested" else html.escape(rank)
        place = f'{icon}<span class="pixel">{label}</span>'
        if kind == "test":
            copy = f"""<h1 data-fit>{title}</h1>{via}
              <div class="byline" data-fit>{logo(row.vendor)}{vendor}<div class="place">{place}</div></div>"""
            stats = stat(b.cases or 0, "questions") + stat(len(bp.best_rows(b)), "vendors")
            path = f"/benchmark/{b.slug}"
        else:
            copy = f"""<h1 class="recipient" data-fit>{logo(row.vendor)}{vendor}</h1>
              <div class="place" data-fit>{place} in {title}</div>{via}"""
            right, wrong = bp.grid(row.right, row.wrong)
            stats = "".join(f'<span><i class="{c}"></i>{n} {text}</span>' for c, n, text in
                            [("r", right, "right"), ("w", wrong, "wrong"), ("n", 100 - right - wrong, "unanswered")])
            path = card["path"]
        measure = "Net field score" if b.slug in ("people-enrich", "company-enrich") else "Net score"
        side = f"""<div class="slip">{_matrix(*bp.grid(row.right, row.wrong))}
          <div class="result">{measure}<span class="pixel">{row.net:.1f}</span></div></div>"""
    body = f"""<div class="frame {kind}">
      <div class="top">{TREG_MARK}treg benchmark<span class="path">{html.escape(month)} round</span></div>
      <div class="mid"><div class="copy">{copy}</div><div class="display">{side}</div></div>
      <div class="foot"><div class="stats">{stats}</div>treg.to{html.escape(path)}</div>
    </div>"""
    css = BENCH_CSS.replace("PIXEL_URL", (WEB / "media/home-v2/fonts/GeistPixel-400.woff2").as_uri())
    fonts = ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600'
             '&family=Geist+Mono:wght@400&display=block">')
    return _document(card, body).replace(FONTS, fonts).replace("</style>", css + "</style>", 1)


def _score_parts(card: dict) -> str:
    from treg import benchmark_compare as bc
    from treg import benchmark_pages as bp

    assets = WEB / "media" / "benchmark"
    css = (assets / "page.css").read_text() + (assets / "scoreboard.css").read_text()
    css = css.replace("url(/media/", f"url({WEB.as_uri()}/media/")
    pieces = [f"""<div data-part="frame"><div class="top">{TREG_MARK}treg benchmark
      <span class="path">{html.escape(bp.month())} round</span></div><div class="digits"><i></i></div></div>"""]
    for key, text in bc.METRICS.items():
        pieces.append(f'<div data-part="{key}" class="unit">{key.title()} <span>· {text} wins</span></div>')
    for slug, name in bc.vendors().items():
        logo = _logo_uri(f"/logos/{slug}.svg")
        pieces.append(f'<div data-part="vendor-{slug}" class="team"><span class="keycap"><img class="vl" src="{logo}"></span>'
                      f'<b style="font-size:{min(36, 530 // len(name))}px">{html.escape(name)}</b></div>')
    for color in ("mint", "paper"):
        for i in range(-1, len(bc.boards()) + 1):
            pieces.append(f'<div class="counter" data-part="{color}{i if i >= 0 else "none"}">'
                          f'<span class="flap{" ahead" if color == "mint" else ""}">'
                          f'<span class="face{" double" if i >= 10 else ""}">{i if i >= 0 else "–"}</span></span></div>')
    return _document(card, f"""<style>{css}
      html, body {{ height:auto; overflow:visible; background:var(--paper) }}
      body {{ display:flex; flex-wrap:wrap; --tile:166px; --cap:128px; --edge:#d1d3ca }}
      [data-part] {{ display:grid; place-items:center; align-content:center; width:1200px; height:104px; }}
      [data-part=frame] {{ position:relative; height:630px }}
      .top {{ position:absolute; top:50px; left:64px; right:64px }}
      .top .path {{ font-size:24px; color:var(--mut) }}
      .digits {{ position:absolute; grid-area:auto; top:311px; left:0; width:100% }}
      .counter {{ width:200px; height:270px }}
      .team {{ width:340px; height:270px; gap:28px; text-align:center; line-height:1.15 }}
      .team b {{ font-weight:550; letter-spacing:-.045em }}
      .unit {{ display:flex; align-items:center; justify-content:center; gap:12px; font-size:34px; font-weight:550; letter-spacing:-.04em }}
      .unit span {{ color:var(--mut); font-weight:400 }}
    </style>{"".join(pieces)}""")


LAYOUTS = {"vs": _vs, "page": _page, "brand": _brand, "bench": _bench, "score": _score_parts}


def _compare_cards() -> list[dict]:
    from treg import compare_pages as cp
    cards = [{"path": "/compare", "layout": "page", "title": "How treg compares", "size": 104,
              "sub": "treg is like OpenRouter for tools. Honest, side-by-side comparisons with the other "
                     "ways an agent gets paid tools and data.",
              "them": "rgba(99,102,241,.14)", "path_label": "treg.to/compare"}]
    for key, c in cp.COMPETITORS.items():
        slug = cp.page_slug(key)
        cards.append({"path": f"/compare/{slug}", "layout": "vs", "name": cp.short(key), "sub": c["sub"],
                      "logo": c.get("logo"), "logo_fills": c.get("logo_fills", True),
                      "them": _soft(c.get("mono", "#6366F1")), "path_label": f"treg.to/compare/{slug}"})
    return cards


def _soft(hex_color: str, alpha: float = .16) -> str:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return f"rgba({r},{g},{b},{alpha})"


def _launch_cards() -> list[dict]:
    return [{"path": "/aigc", "layout": "page", "title": "AI video for your agent", "size": 96,
             "sub": "Seedance, Veo, Wan, Hailuo and Kling with one token. Pay per finished clip.",
             "them": "rgba(17,132,83,.14)", "path_label": "treg.to/aigc"}]


def _benchmark_cards() -> list[dict]:
    from treg import benchmark_pages as bp
    leaders = list(dict.fromkeys(bp.best_rows(bp.board(slug))[0].vendor for slug in bp.BOARDS))
    cards = [{"path": "/benchmark", "layout": "bench", "kind": "home", "leaders": leaders[:4]},
             {"path": "/benchmark/compare", "layout": "bench", "kind": "compare"},
             {"path": "/benchmark/compare/share.jpg", "layout": "score"}]
    for slug in bp.BOARDS:
        for i, b in enumerate(bp.boards(slug)):
            path = f"/benchmark/{slug}" + (f"/{b.input_slug}" if i else "")
            winner = bp.best_rows(b)[0]
            cards.append({"path": path, "layout": "bench", "kind": "test",
                          "badge": bp.badge_for(winner.vendor, slug, b.input_slug)})
    for v in bp.vendors():
        badges = bp.vendor_badges(v)
        if badges:
            cards.append({"path": f"/benchmark/vendors/{v}", "layout": "bench", "kind": "vendor", "badge": badges[0]})
    return cards


# Each group lists its pages; add a function here to give another set of pages its own cards.
GROUPS = {
    "benchmark": _benchmark_cards,
    "compare": _compare_cards,
    "launches": _launch_cards,
    "site": lambda: [{"path": "/", "layout": "brand"}],
}


def out_file(path: str) -> Path:
    if path == "/":
        return WEB / "media" / "og.png"
    if path == "/benchmark/compare/share.jpg":
        from treg import benchmark_compare as bc

        return bc.PARTS
    return OUT / ((path.strip("/") or "index") + ".jpg")


_RENDER_JS = r"""
const { chromium } = require(process.argv[1]);
const jobs = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1200, height: 630 }, deviceScaleFactor: 1 });
  for (const j of jobs) {
    await page.goto('file://' + j.html, { waitUntil: 'networkidle' });
    await page.evaluate(() => document.fonts.ready);
    await page.locator('[data-fit]').evaluateAll(lines => {
      for (const line of lines) {
        let size = parseFloat(getComputedStyle(line).fontSize);
        while (line.scrollWidth > line.clientWidth && size > 30) line.style.fontSize = --size + 'px';
      }
      if (!lines.length) return;
      for (const el of document.querySelectorAll('.copy, .foot, .top, .result')) {
        if (el.scrollWidth > el.clientWidth + 1)
          throw new Error('Overflow in ' + el.className + ' on ' + location.pathname + ': ' + el.scrollWidth + ' > ' + el.clientWidth);
      }
      const main = document.querySelector('.mid').getBoundingClientRect();
      if (document.querySelector('.foot').getBoundingClientRect().bottom > innerHeight - 40 ||
          document.querySelector('.copy').getBoundingClientRect().height > main.height - 40)
        throw new Error('Insufficient space for the benchmark on ' + location.pathname);
    });
    const broken = await page.locator('img').evaluateAll(imgs => imgs.filter(i => !i.naturalWidth).map(i => i.src));
    if (broken.length) throw new Error('Failed to load card images: ' + broken.join(', '));
    if (j.parts) {
      const boxes = await page.locator('[data-part]').evaluateAll(parts => Object.fromEntries(parts.map(el => {
        const { left, top, right, bottom } = el.getBoundingClientRect();
        return [el.dataset.part, [left, top, right, bottom]];
      })));
      require('fs').writeFileSync(j.parts + '.json', JSON.stringify(boxes));
      await page.screenshot({ path: j.parts, fullPage: true });
    } else {
      await page.screenshot({ path: j.out, quality: j.out.endsWith('.jpg') ? 88 : undefined });
    }
    console.log('wrote ' + j.rel);
  }
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
"""


def render(cards: list[dict]) -> None:
    pw = ROOT / "frontend" / "node_modules" / "playwright"
    if not pw.exists():
        sys.exit("Playwright is missing: run `npm --prefix frontend ci` first.")
    with tempfile.TemporaryDirectory() as tmp:
        jobs = []
        for i, card in enumerate(cards):
            page = Path(tmp) / f"{i}.html"
            page.write_text(LAYOUTS[card["layout"]](card), encoding="utf-8")
            out = out_file(card["path"])
            out.parent.mkdir(parents=True, exist_ok=True)
            job = {"html": str(page), "out": str(out), "rel": str(out.relative_to(ROOT))}
            if card["layout"] == "score":
                job["parts"] = str(Path(tmp) / "parts.png")
            jobs.append(job)
        spec = Path(tmp) / "jobs.json"
        spec.write_text(json.dumps(jobs), encoding="utf-8")
        subprocess.run(["node", "-e", _RENDER_JS, str(pw), str(spec)], check=True)
        for job in jobs:
            if "parts" in job:
                from PIL import Image, PngImagePlugin

                info = PngImagePlugin.PngInfo()
                info.add_text("boxes", Path(job["parts"] + ".json").read_text())
                with Image.open(job["parts"]) as parts:
                    parts.save(job["out"], pnginfo=info, optimize=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="*", help="page paths, e.g. /compare/treg-vs-clay")
    ap.add_argument("--group", action="append", choices=sorted(GROUPS), help="every page in a group")
    ap.add_argument("--all", action="store_true", help="every page in every group")
    ap.add_argument("--dry-run", action="store_true", help="list what would be written")
    ap.add_argument("--list", action="store_true", help="list groups, layouts and pages")
    a = ap.parse_args()

    known = {g: fn() for g, fn in GROUPS.items()}
    if a.list:
        print("layouts:", ", ".join(LAYOUTS))
        for g, cards in known.items():
            print(f"{g}:", *(c["path"] for c in cards), sep="\n  ")
        return
    groups = list(GROUPS) if a.all else (a.group or [])
    picked = [c for g in groups for c in known[g]]
    by_path = {c["path"]: c for cards in known.values() for c in cards}
    for p in a.paths:
        if p not in by_path:
            sys.exit(f"{p}: no group lists this page. Add it to a group in GROUPS first.")
        picked.append(by_path[p])
    if not picked:
        ap.error("name a page, --group or --all")
    picked = list({c["path"]: c for c in picked}.values())
    if a.dry_run:
        for c in picked:
            print(f'{c["path"]} -> {out_file(c["path"]).relative_to(ROOT)} ({c["layout"]})')
        return
    render(picked)


if __name__ == "__main__":
    main()
