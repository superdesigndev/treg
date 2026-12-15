#!/usr/bin/env python3
"""Agent search bench - scores the job-first answer (what MCP `catalog_search` serves while v2 runs)
against searches agents made and what they called next, beside the lexical page.

    uv run --frozen python scripts/search_agent_bench.py --cases <agent.jsonl> --cache <dir> \\
        [--limit 8] [--out <run.json>] [--baseline <run.json>]

A case is one JSON object per line, extracted from the search log outside this repository:

    id, q                      the search
    called                     the endpoint the same caller went on to call, or null

The label is behaviour: `called`. It can only name what the caller was shown, so it favours the
page that was served then; the numbers here are a lower bound for any page that differs from it.
Each case is scored on two pages, both built here: v2's, and the lexical one (`lexical`, the
shipped ranker with no hub rows and no evidence), which is also what a keyword verdict serves.

  - job-hit: the called endpoint does a job the page shows (its capability is among the page's rows'),
    or is on the page itself. The main number: a v2 page lists a job's vendors by measured success
    and sends the agent to the rest through catalog_get, so the vendor it shows first is not the point.
  - hit@limit: the called endpoint is among the page's first `limit` rows.
  - false-none: v2 answered a gap (an empty page) where the caller did call something.

Strata: `empty` where the lexical page is empty, `nonempty` where it is not.
Every case counts toward the verdict distribution, the keyword fallbacks (not a task, abstained),
tokens and latency. The judge's answers and the queries' vectors are cached on disk and the card
vectors under `<cache>/find-vectors/`, as the find bench does (`find_bench.cached_apis`, `warm_semantic`).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.find_bench import _frac, _provider_display, cached_apis, judge_cost, warm_semantic
from treg.application import catalog_find, catalog_search
from treg.config import get_settings
from treg.domain.catalog import store

PAGES = ("v2", "lexical")


@dataclass(frozen=True)
class Case:
    id: str
    q: str
    called: str | None


@dataclass
class Answer:
    verdict: str
    reason: str
    rows: list[str]                      # the page served, endpoint ids in order
    jobs: list[str]                      # the jobs on it
    lexical: list[str]                   # the lexical page, endpoint ids in order
    tokens_in: int | None = None
    judge_ms: int | None = None
    error: str | None = None
    embed_error: str | None = None
    kept: list[tuple[str, float]] = field(default_factory=list)


def load_cases(path: Path) -> list[Case]:
    out = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        out.append(Case(id=str(r["id"]), q=r["q"], called=r.get("called") or None))
    return out


async def _no_evidence(ids: list[str]) -> dict[str, dict]:
    return {}


async def answer(case: Case, cat: store.Catalog, limit: int) -> Answer:
    """One search as v2 serves it: recall by job and meaning, the judge under the agent's budget,
    the page `catalog_search.serve` lays out (no hub rows, routed discovery on, no evidence), the
    lexical page under a keyword verdict."""
    lexical = await catalog_search.lexical(case.q, cat, limit, observed=_no_evidence, hub=([], {}))
    lexical_ids = [ep["id"] for ep, _ in lexical.rows]
    r = await catalog_find.recall_with_meaning(case.q, cat, _provider_display)
    found = await catalog_find.answer_v2(case.q, r.cands, cat, _provider_display,
                                         timeout_s=float(get_settings().typesafe_timeout_s),
                                         not_task=catalog_find.KEYWORD, keyword_rows=False, focus=r.focus)
    served = catalog_search.serve(found, cat, limit, hub=[], steer=True)
    if served is None:
        rows, jobs = list(lexical_ids), []
    else:
        rows, jobs = [row["ep"]["id"] for row in served[0]], [j.capability for j in served[2]]
    j = found.judgement
    return Answer(found.verdict, found.reason, rows, jobs, lexical_ids, tokens_in=j.tokens_in, judge_ms=j.ms, error=j.error,
                  embed_error=r.embed.error, kept=[(c.unit.id, round(p, 3)) for c, p in found.kept])


def jobs_of(ids: list[str] | tuple[str, ...], cat: store.Catalog) -> set[str]:
    return {cap for i in ids if (cap := (cat.by_id.get(i) or {}).get("capability"))}


def job_hit(called: str, rows: list[str] | tuple[str, ...], cat: store.Catalog) -> bool:
    cap = (cat.by_id.get(called) or {}).get("capability")
    return called in rows or bool(cap and cap in jobs_of(rows, cat))


def summarize(cases: list[Case], answers: dict[str, Answer], cat: store.Catalog, limit: int) -> dict:
    out: dict = {"n": len(cases), "limit": limit}
    out["verdicts"] = dict(sorted(Counter(catalog_find.verdict_label(a.verdict, a.reason) for a in answers.values()).items()))
    labeled = [c for c in cases if c.called and c.called in cat.by_id]
    out["labeled"] = len(labeled)
    pages = {"v2": lambda c: answers[c.id].rows, "lexical": lambda c: answers[c.id].lexical}
    for stratum, subset in (("all", labeled), ("empty", [c for c in labeled if not answers[c.id].lexical]),
                            ("nonempty", [c for c in labeled if answers[c.id].lexical])):
        if not subset:
            continue
        out[f"job_hit_{stratum}"] = {p: [sum(job_hit(c.called, rows(c), cat) for c in subset), len(subset)]
                                     for p, rows in pages.items()}
        out[f"hit_{stratum}"] = {p: [sum(c.called in rows(c)[:limit] for c in subset), len(subset)]
                                 for p, rows in pages.items()}
    out["false_none"] = [sum(answers[c.id].verdict == catalog_find.NONE for c in labeled), len(labeled)]
    out.update(judge_cost(answers.values()))
    out["embed_off"] = sum(1 for a in answers.values() if a.embed_error)
    return out


def report(run: dict, baseline: dict | None) -> None:
    s, meta = run["summary"], run["meta"]
    print(f"\nagent search bench  cases={s['n']}  labeled={s['labeled']}  limit={s['limit']}  catalog={meta['catalog']}")
    if meta.get("semantic"):
        print("  semantic channel   " + "  ".join(f"{k}={v}" for k, v in meta["semantic"].items()))
    print("  verdicts           " + "  ".join(f"{k} {v}" for k, v in s["verdicts"].items()))
    for stratum in ("all", "empty", "nonempty"):
        jh = s.get(f"job_hit_{stratum}")
        if not jh:
            continue
        h = s[f"hit_{stratum}"]
        print(f"  {stratum:<9}job-hit  " + "  ".join(f"{p} {_frac(jh[p])}" for p in PAGES))
        print(f"  {stratum:<9}hit@{s['limit']:<4} " + "  ".join(f"{p} {_frac(h[p])}" for p in PAGES))
    print(f"  false-none         {_frac(s['false_none'])}")
    print(f"  tokens in p50/p95  {s['tokens_in']['p50']}/{s['tokens_in']['p95']}   "
          f"judge ms p50/p95 {s['judge_ms']['p50']}/{s['judge_ms']['p95']}   "
          f"abstained {s['abstained']}   embed off {s['embed_off']}")
    if baseline:
        _diff(run, baseline)


def _diff(run: dict, baseline: dict) -> None:
    print(f"\npaired diff vs {baseline['meta']['when']}:")
    flips = []
    for cid, row in run["cases"].items():
        old = baseline["cases"].get(cid)
        if old is None:
            continue
        if (old["verdict"], old.get("job_hit")) != (row["verdict"], row.get("job_hit")):
            flips.append((cid, row, old))
    for _cid, row, old in sorted(flips, key=lambda t: t[1]["q"]):
        what = ("FIXED" if row.get("job_hit") and not old.get("job_hit") else
                "BROKE" if old.get("job_hit") and not row.get("job_hit") else "MOVED")
        print(f"  {what} {row['q'][:60]!r:<64} {old['verdict']:<9} -> {row['verdict']}")
    if not flips:
        print("  (no case changed)")


async def run_all(cases: list[Case], cat: store.Catalog, limit: int, concurrency: int, cache: Path | None):
    embed = await warm_semantic(cat, cache)
    sem = asyncio.Semaphore(concurrency)

    async def one(c: Case) -> tuple[str, Answer]:
        async with sem:
            return c.id, await answer(c, cat, limit)
    return dict(await asyncio.gather(*(one(c) for c in cases))), embed


def bench(cases: list[Case], *, limit: int = 8, cache: Path | None = None, concurrency: int = 6) -> dict:
    cat = store.load()
    s = get_settings()
    with cached_apis(cache) as disk:
        answers, embed = asyncio.run(run_all(cases, cat, limit, concurrency, cache))
    rows = {}
    for c in cases:
        a = answers[c.id]
        row = {"q": c.q, "called": c.called, **asdict(a)}
        if c.called and c.called in cat.by_id:
            row["job_hit"] = job_hit(c.called, a.rows, cat)
            row["hit"] = c.called in a.rows[:limit]
        rows[c.id] = row
    meta = {"tier": "agent", "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "catalog": f"{len(cat.capabilities)} jobs, {len([e for e in cat.endpoints if store.browsable(e)])} endpoints",
            "keep": float(s.search_judge_keep), "high": float(s.search_judge_high), "model": s.typesafe_model,
            "judge_cache": {"hits": disk.hits, "misses": disk.misses}, "semantic": embed}
    return {"meta": meta, "summary": summarize(cases, answers, cat, limit), "cases": rows}


def main(argv: list[str] | None = None) -> None:
    from treg import bootstrap
    bootstrap.configure_provider_labels()   # provider display names, as the server wires them
    bootstrap.configure_table_price()      # table quotes, as the server wires them
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cases", type=Path, required=True, help="JSONL of agent searches with what they called")
    ap.add_argument("--limit", type=int, default=8, help="the page size scored (MCP's default is 8)")
    ap.add_argument("--baseline", type=Path, help="an earlier run file to diff against")
    ap.add_argument("--cache", type=Path, help="directory for cached judge answers and card vectors")
    ap.add_argument("--out", type=Path, help="where to write this run (default: <cache>/run-agent.json)")
    ap.add_argument("--concurrency", type=int, default=6)
    args = ap.parse_args(argv)
    baseline = json.loads(args.baseline.read_text()) if args.baseline else None
    run = bench(load_cases(args.cases), limit=args.limit, cache=args.cache, concurrency=args.concurrency)
    report(run, baseline)
    out = args.out or (args.cache / "run-agent.json" if args.cache else None)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(run, ensure_ascii=False, indent=1))
        print(f"\nrun written to {out}")


if __name__ == "__main__":
    main()
