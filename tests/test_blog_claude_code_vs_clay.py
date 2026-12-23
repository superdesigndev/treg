"""The Claude Code vs Clay post repeats figures from the work-email bench and adds none of its own:
if the bench post's numbers change, this page has to change with them."""

from __future__ import annotations

import json
import re

from httpx import AsyncClient

PATH = "/blog/claude-code-vs-clay"


async def test_post_is_served_listed_and_linked(clients: AsyncClient):
    r = await clients.get(PATH)
    assert r.status_code == 200
    html = r.text
    assert "\u2014" not in html
    assert f'{PATH}"/>' in html and "<h1>Claude Code vs Clay for GTM engineering" in html
    kinds = [json.loads(b)["@type"] for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
    assert kinds == ["BlogPosting", "FAQPage", "BreadcrumbList"]
    for page in ("/blog", "/gtm-engineering"):
        assert f'href="{PATH}"' in (await clients.get(page)).text, page
    assert f"{PATH}<" in (await clients.get("/sitemap.xml")).text
    for href in sorted(set(re.findall(r'<main.*</main>', html, re.S)[0].split('href="')[1:])):
        target = href.split('"')[0].split("#")[0]
        assert (await clients.get(target)).status_code == 200, target


async def test_figures_match_the_bench_post(clients: AsyncClient):
    post = (await clients.get(PATH)).text
    bench = (await clients.get("/blog/work-email-finding-bench")).text
    for figure in ("$0.0395", "$0.0056", "89.7%", "90.4%"):
        assert figure in post and figure in bench, figure
