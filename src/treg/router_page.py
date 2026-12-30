"""The parts of /smart-router that are written into the HTML on the server.

The page's charts are drawn by script from `web/media/treg-router/benchmarks.json`, so a reader
that runs no script (most AI answer engines' crawlers) saw no figure at all. This module renders
the same snapshot as plain tables, counts the head-to-head results quoted in the page's text, and
derives the structured data from the page's own visible copy, so none of them can drift from what
the charts show."""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import html
import json
from pathlib import Path
import re

_WEB = Path(__file__).parent / "web"
_PAGE = _WEB / "treg-router.html"
_SNAPSHOT = _WEB / "media" / "treg-router" / "benchmarks.json"
RIVAL = "Clay"
# Named only in the page's offline chart (tests/test_agent_pages.py), so never in the table's text.
CHART_ONLY = {"Monid"}


def _usd(cost: float | None) -> str:
    if cost is None:
        return "n/a"
    return "$" + (f"{cost:.5f}".rstrip("0").rstrip(".") or "0")


def _cell(result: dict | None, name: str = "") -> str:
    if not result:
        return "<td>n/a</td>"
    label = f"{html.escape(name)} " if name else ""
    return f"<td>{label}<b>{result['score']:.1f}</b> · {_usd(result['cost'])}</td>"


def _result_rows(comparison: list[dict]) -> str:
    rows = []
    for row in comparison:
        others = {name: r for name, r in row["competitors"].items() if name != RIVAL and name not in CHART_ONLY}
        top = max(others, key=lambda name: others[name]["score"])
        rows.append(
            f"<tr><th scope=\"row\">{html.escape(row['task'])}</th><td>{html.escape(row['input'])}</td>"
            + _cell(row["best"]) + _cell(row.get("default")) + _cell(row["competitors"][RIVAL])
            + _cell(others[top], top) + "</tr>")
    return "\n".join(rows)


def _leader_rows(snapshot: dict) -> str:
    rows = []
    for job in snapshot["jobs"]:
        for index, board in enumerate(job["boards"]):
            top = board["rows"][0]
            unit = re.sub(r"^(cost|price) ", "", board["cost"], flags=re.I)
            head = ""
            if index == 0:
                head = (f"<th scope=\"rowgroup\" rowspan=\"{len(job['boards'])}\">{html.escape(job['name'])}"
                        f"<small>{html.escape(job['metric'])}</small></th>")
            rows.append(
                f"<tr>{head}<td>{html.escape(board['label'])}</td><td>{board['tested']}</td>"
                f"<td><a href=\"/tools/{html.escape(top['v'])}\">{html.escape(snapshot['names'][top['v']])}</a></td>"
                f"<td><b>{top['s']:.1f}</b></td><td>{_usd(top['c'])} <small>{html.escape(unit)}</small></td>"
                f"<td>{top['n']:,}</td></tr>")
    return "\n".join(rows)


def _text(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", markup)).split())


def _structured_data(page: str, base: str, snapshot: dict) -> str:
    """JSON-LD built from the page's own title, description and visible FAQ."""
    title = _text(re.search(r"<title>(.*?)</title>", page, re.S).group(1))
    description = _text(re.search(r'name="description"\s+content="(.*?)"', page, re.S).group(1))
    faq = page.split('id="faq"', 1)[1].split("</section>", 1)[0]
    url = f"{base}/smart-router"
    dataset = {
        "@type": "Dataset",
        "name": "Treg Smart Router benchmark of people and company data APIs",
        "description": (
            "Quality score and cost per correct result for data providers and platforms on "
            + ", ".join(job["name"].lower() for job in snapshot["jobs"])
            + ". Measured by Treg in an offline replay of recorded provider responses."),
        "url": url,
        "creator": {"@type": "Organization", "name": "Treg", "url": base + "/"},
        "isAccessibleForFree": True,
        "variableMeasured": ["Quality score", "Cost per correct result in US dollars"],
        "distribution": [{
            "@type": "DataDownload", "encodingFormat": "application/json",
            "contentUrl": f"{base}/media/treg-router/benchmarks.json",
        }],
    }
    try:
        dataset["temporalCoverage"] = datetime.strptime(snapshot["jobs"][0]["month"], "%b %Y").strftime("%Y-%m")
    except ValueError:
        pass
    graph = [
        {"@type": "WebPage", "@id": url, "url": url, "name": title, "description": description,
         "isPartOf": {"@type": "WebSite", "name": "treg", "url": base + "/"}},
        {"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "treg", "item": base + "/"},
            {"@type": "ListItem", "position": 2, "name": "Smart Router", "item": url}]},
        dataset,
        {"@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": _text(question),
             "acceptedAnswer": {"@type": "Answer", "text": _text(answer)}}
            for question, answer in re.findall(r"<h3>(.*?)</h3>\s*<p>(.*?)</p>", faq, re.S)]},
    ]
    body = json.dumps({"@context": "https://schema.org", "@graph": graph}, separators=(",", ":"))
    return '<script type="application/ld+json">' + body.replace("<", "\\u003c") + "</script>"


@lru_cache(maxsize=4)
def _fill(base: str, _page_mtime: int, _snapshot_mtime: int) -> dict[str, str]:
    snapshot = json.loads(_SNAPSHOT.read_text(encoding="utf-8"))
    comparison = snapshot["comparison"]
    rival = [(row["best"], row["competitors"][RIVAL]) for row in comparison]
    fill = {
        "{ROUTER_PAIRS}": str(len(comparison)),
        "{ROUTER_HIGHER}": str(sum(ours["score"] > theirs["score"] for ours, theirs in rival)),
        "{ROUTER_TIED}": str(sum(ours["score"] == theirs["score"] for ours, theirs in rival)),
        "{ROUTER_CHEAPER}": str(sum(ours["cost"] < theirs["cost"] for ours, theirs in rival)),
        "{ROUTER_RESULTS}": _result_rows(comparison),
        "{ROUTER_LEADERS}": _leader_rows(snapshot),
    }
    page = _PAGE.read_text(encoding="utf-8").replace("{BASE}", base)
    for old, new in fill.items():
        page = page.replace(old, new)
    fill["{ROUTER_LD}"] = _structured_data(page, base, snapshot)
    return fill


def fill(base: str) -> dict[str, str]:
    """The placeholders of `treg-router.html` this module owns, filled for the host serving it."""
    return _fill(base, _PAGE.stat().st_mtime_ns, _SNAPSHOT.stat().st_mtime_ns)
