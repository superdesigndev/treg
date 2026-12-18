"""Build `src/treg/web/media/benchmark/benchmarks.json`, the data behind the /benchmark pages.

The boards come from the benchmark team's public export, which reads the published rankings site
and copies its numbers (none are computed). This script adds what the pages need on top of it, all
copied from the same site file: each test's sampling sentence and cost label, and the data platforms
measured on the same questions. Only allowlisted fields leave; call volumes, paid rates, tokens and
test cases stay behind.

    account.sh pull <site-slug> <site-dir>                      # a fresh copy of the site
    python3 -I <export.py> <site-dir> <site-dir>/base.json      # the benchmark team's export
    uv run --frozen python scripts/benchmark_export.py <site-dir> <site-dir>/base.json \
        src/treg/web/media/benchmark/benchmarks.json [--drop-platform=<name> ...]

The treg rows of the comparison blocks come from the router page's file
(`src/treg/web/media/treg-router/benchmarks.json`) wherever it measured the same block, so the two
pages agree. `--drop-platform` leaves a data platform's rows out of the comparison blocks. The file it replaces
supplies `past`: the last result of every vendor the new round no longer lists, so embedded badges
keep working.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

# The page's names for the site's input labels: the same map as the benchmark team's export.
LABELS = {
    "people.email.find": {"Name + domain": "Name + company domain", "LinkedIn": "LinkedIn URL"},
    "people.email.find.personal": {"": "LinkedIn URL"},
    "people.phone.find": {"Name + domain": "Name + company domain", "LinkedIn": "LinkedIn URL"},
    "people.search": {"Job titles at a company": "Job title + company domain", "Anyone at a company": "Company domain",
                      "Job titles, no company": "Job title, no company", "Plain sentence": "Search description"},
    "people.enrich": {"Name + domain": "Name + company domain"},
    "companies.search": {"": "Structured filters"},
    "companies.enrich": {"": "Company domain"},
}
UNITS = {"people.search": "per right person", "companies.enrich": "per right company"}


def _label(cap: str, inp: str) -> str:
    return LABELS.get(cap, {}).get(inp or "", inp or "")


def _platform_row(r: dict) -> dict:
    lat = r.get("lat")
    return {"name": r["name"], "treg": bool(r.get("treg")), "s": r["q"], "ci": r.get("ci"), "n": r.get("n"),
            "c": r.get("cost"), "l": lat[0] if lat else None, "sub": r.get("sub")}


def platforms(site: dict, drop: frozenset[str] = frozenset()) -> dict:
    out: dict = {}
    for cap, by_input in (site.get("comp") or {}).items():
        for inp, block in by_input.items():
            src_rows = [r for r in block["rows"] if r["name"].lower() not in drop]
            rows = [_platform_row(r) for r in src_rows]
            for r, src in zip(rows, src_rows):
                assert r["s"] == src["q"] and r["c"] == src.get("cost"), (cap, inp, r)
            out.setdefault(cap, {})[_label(cap, inp)] = {
                "unit": UNITS.get(cap, "per right answer"), "ref": block.get("ref"), "rows": rows}
    return out


# The router page's test ids for the comparison blocks it shares with these pages.
ROUTER_TESTS = {
    "work-domain": ("people.email.find", "Name + company domain"),
    "work-linkedin": ("people.email.find", "LinkedIn URL"),
    "personal-linkedin": ("people.email.find.personal", "LinkedIn URL"),
    "phone-linkedin": ("people.phone.find", "LinkedIn URL"),
    "phone-domain": ("people.phone.find", "Name + company domain"),
    "company-domain": ("companies.enrich", "Company domain"),
}
ROUTER = Path(__file__).resolve().parent.parent / "src" / "treg" / "web" / "media" / "treg-router" / "benchmarks.json"


def _router_row(name: str, result: dict, sub: str) -> dict:
    return {"name": name, "treg": True, "s": result["score"], "ci": None, "n": None, "c": result["cost"],
            "l": None, "sub": sub}


def with_router(plats: dict, router: dict) -> dict:
    """Swap the site's treg row for the router page's two, Pro and Flash, wherever that page measured
    the same block, so both pages show the same treg numbers. The other platforms' rows stay."""
    out = json.loads(json.dumps(plats))
    for c in router.get("comparison") or []:
        cap, label = ROUTER_TESTS.get(c["id"], (None, None))
        block = out.get(cap, {}).get(label)
        if block is None:
            continue
        rows = [_router_row("treg Router Pro", c["best"],
                            "Best route found on these questions: " + " → ".join(c["route"]))]
        if c.get("default"):
            rows.append(_router_row("treg Router Flash", c["default"], " → ".join(c.get("defaultRoute") or [])))
        block["rows"] = sorted(rows + [r for r in block["rows"] if not r["treg"]], key=lambda r: -r["s"])
    return out


ROW_KEYS = ("e", "v", "s", "c", "l", "n", "r", "w", "rank")


def _board(b: dict) -> dict:
    return {"label": b["label"], "segment": b.get("segment"), "cases": b.get("cases"),
            "rows": [{k: r.get(k) for k in ROW_KEYS} for r in b["rows"]]}


def _best(rows: list[dict]) -> dict[str, dict]:
    best: dict[str, dict] = {}
    for r in rows:
        if r["v"] not in best or r["s"] > best[r["v"]]["s"]:
            best[r["v"]] = r
    return best


def carry(old: dict | None, new: dict) -> list[dict]:
    """Results of vendors the new round no longer lists, kept with the round they come from, so a
    badge already embedded somewhere keeps its last result instead of breaking."""
    if not old:
        return []
    listed = {(r["v"], j["cap"], b["label"]) for j in new["jobs"] for b in j["boards"] if not b.get("segment")
              for r in b["rows"]}
    out: dict[tuple, dict] = {}
    for j in old["jobs"]:
        for b in j["boards"]:
            if b.get("segment"):
                continue
            best = _best(b["rows"])
            for v, r in best.items():
                if (v, j["cap"], b["label"]) in listed:
                    continue
                ahead = sum(o["s"] > r["s"] for w, o in best.items() if w != v)
                out[(v, j["cap"], b["label"])] = {
                    "v": v, "cap": j["cap"], "test": j["name"], "label": b["label"], "month": old["round"]["month"],
                    "cases": b.get("cases"), "row": {k: r.get(k) for k in ROW_KEYS}, "ahead": ahead,
                    "field": len(best)}
    for p in old.get("past") or []:
        key = (p["v"], p["cap"], p["label"])
        if key not in listed and key not in out:
            out[key] = p
    return list(out.values())


def build(site: dict, base: dict, built: dt.date, drop: frozenset[str] = frozenset()) -> dict:
    jobs = []
    for j in base["jobs"]:
        c = site["caps"][j["cap"]]
        jobs.append({"name": j["name"], "cap": j["cap"], "desc": j["desc"], "win": c.get("win", ""),
                     "costLabel": c.get("cl") or "Cost per right answer",
                     "boards": [_board(b) for b in j["boards"]]})
    names = {str(k): str(v) for k, v in base["names"].items()}
    return {"names": names, "jobs": jobs,
            "round": {"month": built.strftime("%b %Y"), "built": built.isoformat()},
            "platforms": platforms(site, drop)}


def main(site_dir: str, base_path: str, out_path: str, drop: frozenset[str] = frozenset()) -> int:
    site = json.loads((Path(site_dir) / "site.json").read_text())
    base = json.loads(Path(base_path).read_text())
    previous = json.loads(Path(out_path).read_text()) if Path(out_path).exists() else None
    out = build(site, base, dt.date.today(), drop)
    out["platforms"] = with_router(out["platforms"], json.loads(ROUTER.read_text()))
    out["past"] = carry(previous, out)
    for p in out["past"]:
        out["names"].setdefault(p["v"], (previous or {}).get("names", {}).get(p["v"], p["v"]))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(f"{out_path}: {len(out['jobs'])} tests, {sum(len(j['boards']) for j in out['jobs'])} boards, "
          f"{len(out['names'])} vendors, {sum(len(v) for v in out['platforms'].values())} platform blocks")
    return 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--drop-platform=")]
    drops = frozenset(a.split("=", 1)[1].lower() for a in sys.argv[1:] if a.startswith("--drop-platform="))
    if len(args) != 3:
        sys.exit(__doc__)
    raise SystemExit(main(*args, drop=drops))
