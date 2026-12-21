"""The job search playbook: a hand-written page on the /gtm-engineering layout. It is only useful
if every link on it resolves, it can be measured, its Markdown twin carries every step, the answer
under the hero says the same thing in all three copies, and no real person is shown on it."""

from __future__ import annotations

import html as _html
import json
import re

from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.config import get_settings

PATH = "/ai-job-search"
STEPS = 11
QUESTION = "Can Claude Code help with a job search?"


def _ld(page: str) -> list[dict]:
    return [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)]


async def test_page_is_served_canonical_and_measurable(clients: AsyncClient):
    r = await clients.get(PATH)
    assert r.status_code == 200
    page = r.text
    assert '<link rel="canonical" href="' in page and f'{PATH}"/>' in page
    assert "{BASE}" not in page and "{ENDPOINTS}" not in page and "{PROVIDERS}" not in page
    # The agent name in the H1 rotates in the browser; what a crawler reads must already be whole.
    assert '<span id="agName">Claude Code</span>' in page
    assert re.search(r"<h1>.*job search playbook.*Claude Code.*</h1>", page, re.S)
    title = re.search(r"<title>(.*?)</title>", page).group(1)
    assert title == "Claude Code for Job Search: The 11-Step Playbook | treg.to"
    assert len(title.replace("&amp;", "&")) <= 62, title
    assert '<script src="/sitetrack.js"></script>' in page
    assert [b["@type"] for b in _ld(page)] == ["BreadcrumbList", "Article", "FAQPage"]
    # House rule: no em dashes in page copy. The setup line is the one exception.
    assert "—" not in page and "&mdash;" not in page.replace("set up treg &mdash; https://treg.to/llms.txt", "")


async def test_every_internal_link_resolves(clients: AsyncClient):
    page = (await clients.get(PATH)).text
    # /app is the signed-in dashboard every Start button points at, not a page of this site.
    links = sorted({h for h in re.findall(r'href="(/[^"#?]*)', page) if not h.startswith("//") and h != "/app"})
    # The related pages this playbook hands the reader to, not a copy of them.
    assert "/jobs-api" in links and "/blog/job-hunt-agent" in links
    for href in links:
        assert (await clients.get(href)).status_code == 200, href
    # Every in-page anchor points at something on the page.
    for anchor in sorted(set(re.findall(r'href="#([^"]+)"', page))):
        assert f'id="{anchor}"' in page, anchor


async def test_every_step_has_a_prompt_and_the_diagnostic_points_at_real_steps(clients: AsyncClient):
    page = (await clients.get(PATH)).text
    steps = re.findall(r'<section class="chapter" id="(ch\d+)" data-ch="\d+"', page)
    assert steps == [f"ch{n}" for n in range(STEPS + 1)]
    for n in range(1, STEPS + 1):
        assert f'<pre id="p{n}">' in page, n
    for chs in re.findall(r'<label class="sym" data-ch="([^"]+)"', page):
        for ch in chs.split(","):
            assert ch in steps, ch
    # Every step was run, and its badge carries the run date.
    badges = dict(re.findall(r'id="(ch\d+)" data-ch="\d+">\s*<div class="ch-k">.*?<span class="badge[^"]*">(.*?)</span>', page, re.S))
    assert all(badges[f"ch{n}"].startswith("Run 21 Dec") for n in range(1, STEPS + 1))
    # Step 6 is the one prompt that differs from what was run: its badge and its text both say so.
    assert "edited since" in badges["ch6"]
    assert [n for n in range(1, STEPS + 1) if "edited" in badges[f"ch{n}"]] == [6]
    p6 = _html.unescape(re.search(r'<pre id="p6">(.*?)</pre>', page, re.S).group(1))
    assert "tell me the price of a work email lookup" in p6 and "only after I confirm I will apply" in p6
    for label in ('"seen at [place]"', '"pattern guess"', '"the tool does not say how it was found"'):
        assert label in p6, label
    assert "the changed prompt was not run again" in page


async def test_page_is_linked_and_listed(clients: AsyncClient):
    for page in ("/resources", "/blog", "/llms.txt"):
        r = await clients.get(page)
        assert r.status_code == 200 and PATH in r.text, page
        assert "hosted-->" not in r.text, page
    assert f"{PATH}<" in (await clients.get("/sitemap.xml")).text


async def test_page_404s_on_a_self_hosted_registry(monkeypatch):
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://registry.example.internal")
    get_settings.cache_clear()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            assert (await c.get(PATH)).status_code == 404
            assert (await c.get(PATH + ".md")).status_code == 404
            assert f"{PATH}<" not in (await c.get("/sitemap.xml")).text
            # Nothing served on a self-hosted registry may send a reader (or an agent) to the 404.
            for page in ("/resources", "/llms.txt"):
                r = await c.get(page)
                assert r.status_code == 200, page
                assert PATH not in r.text, page
    finally:
        get_settings.cache_clear()


async def test_markdown_twin_carries_every_step(clients: AsyncClient):
    """The Markdown copy is hand-kept; a step added to the page and not to the twin fails here."""
    page = (await clients.get(PATH)).text
    md = await clients.get(PATH + ".md")
    assert md.status_code == 200
    assert md.headers.get("x-robots-tag") == "noindex"
    assert "{BASE}" not in md.text and "—" not in md.text

    def norm(s):
        return re.sub(r"[“”‘’\"']", "'", _html.unescape(re.sub(r"<[^>]+>", "", s))).strip()
    headings = [norm(h) for h in re.findall(r'<h3 class="ct">(.*?)</h3>', page, re.S)]
    assert len(headings) == 1 + STEPS + 1 + 5  # why not auto-apply, step 0, the steps, five appendices
    md_headings = {norm(h) for h in re.findall(r"^## (.+)$", md.text, re.M)}
    assert not [h for h in headings if h not in md_headings]
    # Each prompt is the same text in both copies: the eleven steps, the weekly line, the interview line.
    for pid in [f"p{n}" for n in range(1, STEPS + 1)] + ["p11b", "p11c"]:
        prompt = _html.unescape(re.search(rf'<pre id="{pid}">(.*?)</pre>', page, re.S).group(1))
        # The page lets a prompt wrap to the screen; the twin keeps short lines.
        assert " ".join(prompt.split()) in " ".join(md.text.split()), pid
    # The two files a reader saves before step 1, rules.md and me.md, are the same text in both copies too.
    for wid in ("w0", "w1"):
        block = _html.unescape(re.search(rf'<pre id="{wid}">(.*?)</pre>', page, re.S).group(1))
        assert block in md.text, wid


async def test_the_answer_says_the_same_thing_in_all_three_copies(clients: AsyncClient):
    """The question under the hero is written three times: the block under the hero, the first
    FAQPage answer and the Markdown twin. The other FAQ answers match their JSON-LD too."""
    page = (await clients.get(PATH)).text
    block = re.search(r'<section class="define" id="can-claude-code-help-with-a-job-search">.*?<p>(.*?)</p>', page, re.S).group(1)
    visible = _html.unescape(re.sub(r"<[^>]+>", "", block)).strip()
    faq = next(b for b in _ld(page) if b["@type"] == "FAQPage")
    schema = {q["name"]: q["acceptedAnswer"]["text"] for q in faq["mainEntity"]}
    md = (await clients.get(PATH + ".md")).text
    assert visible == schema[QUESTION]
    assert f"## {QUESTION}\n\n" + visible + "\n" in md
    shown = {_html.unescape(q): _html.unescape(re.sub(r"<[^>]+>", "", a))
             for q, a in re.findall(r"<summary>([^<]*)</summary><div class=\"body\">(.*?)</div>", page, re.S)}
    assert 6 <= len(schema) <= 8
    assert len(shown) == len(schema) - 1
    for q, a in shown.items():
        assert a == schema[q], q
        assert a in md, q


async def test_the_agent_never_applies_and_the_page_says_so_near_the_top(clients: AsyncClient):
    """The promise the page makes: few targeted applications, and an agent that never applies,
    submits, logs in or sends. It stands in the hero, in the answer under it and in rules.md."""
    page = (await clients.get(PATH)).text
    hero = re.search(r'<p class="sub">(.*?)</p>', page, re.S).group(1)
    assert "Few targeted applications, not hundreds." in hero
    assert "never applies, never submits, never logs in as you and never sends" in hero
    rules = _html.unescape(re.search(r'<pre id="w0">(.*?)</pre>', page, re.S).group(1))
    assert "You never apply for a job, never submit a form, never send a message" in rules
    # The boards' terms are quoted with their source beside them.
    for url in ("https://www.indeed.com/legal", "https://www.linkedin.com/legal/user-agreement",
                "https://consumer.ftc.gov/articles/job-scams"):
        assert f'href="{url}"' in page, url


async def test_no_real_person_and_no_named_provider(clients: AsyncClient):
    """The run found real people and real postings. The page shows none of them: no profile link,
    and no address or phone number that is not the made-up job seeker's. It names no data provider,
    and never the ones we may not."""
    page = (await clients.get(PATH)).text
    md = (await clients.get(PATH + ".md")).text
    for text in (page, md):
        assert "Apollo" not in text and "apollo" not in text.lower()
        for name in ("zoominfo", "lusha", "tavily", "influencers club", "influencersclub"):
            assert name not in text.lower(), name
        # The job sources that answered the run: the page says what kind each is, never which.
        for name in ("hirebase", "jobspipe", "anyapi", "mobiusengine"):
            assert name not in text.lower(), name
        assert "linkedin.com/in/" not in text and "linkedin.com/posts/" not in text
        emails = {e.rstrip(".") for e in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)}
        assert emails <= {"sam.rivera@example.com"}, emails
        phones = set(re.findall(r"\b\d{3}-\d{3}-\d{4}\b", text))
        assert phones == {"303-555-0142"}, phones
        assert "Person A" in text and "Northwind Software" in text
