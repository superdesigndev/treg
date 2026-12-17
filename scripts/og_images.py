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
body { background: #fff; }
.frame { padding: 60px 72px; }
.mid { flex-direction: row; align-items: center; justify-content: space-between; gap: 48px; }
.copy { min-width: 0; }
.kick { display: flex; align-items: center; gap: 18px; margin-bottom: 26px; font: 500 30px Inter, sans-serif; color: #3F3D3A; }
.kick .tile { width: 88px; height: 88px; border-radius: 22px; }
h1 { color: #101010; }
h1.g { color: #05764e; }
.sub { font-size: 26px; max-width: 760px; }
.matrix { display: grid; grid-template-columns: repeat(10, 26px); gap: 6px; flex: none; padding: 22px;
  background: #f5f4f1; border-radius: 26px; }
.matrix i { width: 26px; height: 26px; border-radius: 6px; background: #e4e2dd; }
.matrix i.r { background: #05764e; }
.matrix i.w { background: #c4302b; }
.strip { display: flex; gap: 14px; }
.strip .tile { width: 92px; height: 92px; border-radius: 22px; }
.foot b { color: #05764e; }
"""


def _matrix(right: int, wrong: int) -> str:
    cells = ["r"] * right + ["n"] * (100 - right - wrong) + ["w"] * wrong
    return '<div class="matrix">' + "".join(f'<i class="{c}"></i>' for c in cells) + "</div>"


def _bench(card: dict) -> str:
    kick = ""
    if card.get("logo"):
        kick = (f'<div class="kick"><div class="tile pad"><img src="{_logo_uri(card["logo"])}"/></div>'
                f'{html.escape(card.get("kicker", ""))}</div>')
    side = _matrix(*card["grid"]) if card.get("grid") else ""
    if card.get("logos"):
        side = '<div class="strip">' + "".join(
            f'<div class="tile pad"><img src="{_logo_uri(lg)}"/></div>' for lg in card["logos"]) + "</div>"
    body = f"""<div class="frame">
  <div class="top">{TREG_MARK}treg benchmark<span class="path">{html.escape(card["path_label"])}</span></div>
  <div class="mid"><div class="copy">{kick}
    <h1 class="{card.get("tone", "")}" style="font-size:{card.get("size", 96)}px">{html.escape(card["title"])}</h1>
    <p class="sub">{html.escape(card["sub"])}</p></div>{side}
  </div>
  <div class="foot"><b>●</b> {html.escape(card["foot"])}</div>
</div>"""
    return _document(card, body).replace("</style>", BENCH_CSS + "</style>", 1)


LAYOUTS = {"vs": _vs, "page": _page, "brand": _brand, "bench": _bench}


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
    foot = f"Real questions · every answer checked · {bp.month()} round"
    leaders = []
    for slug in bp.BOARDS:
        top = bp.best_rows(bp.board(slug))[0].vendor
        if top not in leaders:
            leaders.append(top)
    cards = [{"path": "/benchmark", "layout": "bench", "size": 84, "path_label": "treg.to/benchmark",
              "title": "Same questions. Every vendor.",
              "sub": f"Independent tests of data APIs: {len(bp.vendors())} vendors, {len(bp.BOARDS)} tests.",
              "logos": [f"/logos/{v}.svg" for v in leaders[:4]], "foot": foot}]
    for slug in bp.BOARDS:
        b = bp.board(slug)
        top = bp.best_rows(b)[0]
        cards.append({"path": f"/benchmark/{slug}", "layout": "bench", "size": 104,
                      "path_label": f"treg.to/benchmark/{slug}", "title": b.name,
                      "sub": f"{len(bp.best_rows(b))} vendors, {b.cases or 0:,} real questions. "
                             f"Leader: {bp.name(top.vendor)}, net {top.net:.1f}.",
                      "logo": f"/logos/{top.vendor}.svg", "kicker": "API benchmark",
                      "grid": bp.grid(top.right, top.wrong), "foot": foot})
    for v in bp.vendors():
        badge = _best_badge(bp, v)
        if badge is None:
            continue
        title = f"{badge.headline} {badge.board.name}" if badge.kind == "rank" else badge.headline
        r, w = bp.grid(badge.row.right, badge.row.wrong)
        cards.append({"path": f"/benchmark/vendors/{v}", "layout": "bench",
                      "path_label": f"treg.to/benchmark/vendors/{v}",
                      "size": 96 if len(title) <= 14 else 76, "title": title,
                      "tone": "g" if badge.kind != "tested" else "",
                      "sub": f"{badge.board.input_label} · net {badge.row.net:.1f} · {r} right, {w} wrong",
                      "logo": f"/logos/{v}.svg", "kicker": bp.name(v),
                      "grid": bp.grid(badge.row.right, badge.row.wrong), "foot": foot})
    return cards


def _best_badge(bp, vendor: str):
    badges = [b for b, _ in bp.vendor_results(vendor)]
    found = [x for x in (bp.badge_for(vendor, b.slug, b.input_slug) for b in badges) if x]
    order = {"rank": 0, "award": 1, "tested": 2}
    return min(found, key=lambda x: (order[x.kind], x.row.rank_num or 99, -x.row.net), default=None)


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
    const broken = await page.locator('img').evaluateAll(imgs => imgs.filter(i => !i.naturalWidth).map(i => i.src));
    if (broken.length) throw new Error('Failed to load card images: ' + broken.join(', '));
    await page.screenshot({ path: j.out, quality: j.out.endsWith('.jpg') ? 88 : undefined });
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
            jobs.append({"html": str(page), "out": str(out), "rel": str(out.relative_to(ROOT))})
        spec = Path(tmp) / "jobs.json"
        spec.write_text(json.dumps(jobs), encoding="utf-8")
        subprocess.run(["node", "-e", _RENDER_JS, str(pw), str(spec)], check=True)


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
