"""The hand-written playbooks on the /gtm-engineering layout. Each is only useful if every link on it
resolves, it can be measured, its Markdown twin carries every step, the answer under the hero says the
same thing in all three copies, and no real person or data provider is shown on it."""

from __future__ import annotations

import html as _html
import json
import re
from dataclasses import dataclass

import pytest
from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.config import get_settings

RUN = "Run 21 Dec"


@dataclass(frozen=True)
class Playbook:
    path: str
    name: str  # in the H1
    steps: int
    headings: int  # step 0, the steps, the appendices
    question: str
    answer_id: str
    links: tuple[str, ...]  # the related pages it hands the reader to
    title: str | None = None
    badge: str = "Run "
    not_run: tuple[int, ...] = ()  # steps whose badge says Method
    same_text: tuple[str, ...] = ()  # further blocks the twin repeats word for word
    faq: range = range(1, 100)


PLAYBOOKS = [
    Playbook("/ai-ads", "AI ads playbook", 11, 16, "How do you make ads with Claude Code?",
             "how-to-make-ads-with-claude-code",
             ("/ugc", "/use-cases/competitor-ad-research-for-ai-agents"), not_run=(9, 10, 11)),
    Playbook("/ai-seo", "AI SEO playbook", 12, 17, "How do you do SEO with Claude Code?",
             "how-to-do-seo-with-claude-code", ("/aeo", "/use-cases/search-console-queries")),
    Playbook("/ai-recruiting", "AI recruiting playbook", 7, 13, "Can Claude Code be used for recruiting?",
             "can-claude-code-be-used-for-recruiting", ("/recruit",),
             "Claude Code for Recruiting: The 7-Step AI Playbook | treg.to", RUN,
             same_text=("w0", "w1"), faq=range(6, 9)),
    Playbook("/ai-job-search", "job search playbook", 11, 18, "Can Claude Code help with a job search?",
             "can-claude-code-help-with-a-job-search", ("/jobs-api", "/blog/job-hunt-agent"),
             "Claude Code for Job Search: The 11-Step Playbook | treg.to", RUN,
             same_text=("w0", "w1"), faq=range(6, 9)),
    Playbook("/ai-influencer-marketing", "influencer marketing playbook", 9, 15,
             "How do I find influencers for my brand with AI?", "how-to-find-influencers-with-ai",
             ("/social", "/ugc", "/follower-analysis", "/ai-ads", "/workflows/discover-creators-in-a-niche"),
             "Claude for Influencer Marketing: The 9-Step Playbook | treg.to", RUN,
             same_text=("w0",), faq=range(6, 9)),
]
every_playbook = pytest.mark.parametrize("p", PLAYBOOKS, ids=lambda p: p.path[1:])


async def _page(clients: AsyncClient, path: str) -> str:
    return (await clients.get(path)).text


def _ld(page: str) -> list[dict]:
    return [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)]


def _pre(page: str, block: str) -> str:
    return _html.unescape(re.search(rf'<pre id="{block}">(.*?)</pre>', page, re.S).group(1))


def _flat(text: str) -> str:
    """The page lets a prompt wrap to the screen; the twin keeps short lines."""
    return " ".join(text.split())


def _badges(page: str) -> dict[str, str]:
    return dict(re.findall(
        r'id="(ch\d+)" data-ch="\d+">\s*<div class="ch-k">.*?<span class="badge[^"]*">(.*?)</span>', page, re.S))


@every_playbook
async def test_page_is_served_canonical_and_measurable(clients: AsyncClient, p: Playbook):
    r = await clients.get(p.path)
    assert r.status_code == 200
    page = r.text
    assert '<link rel="canonical" href="' in page and f'{p.path}"/>' in page
    assert "{BASE}" not in page and "{ENDPOINTS}" not in page and "{PROVIDERS}" not in page
    # The agent name in the H1 rotates in the browser; what a crawler reads must already be whole.
    assert '<span id="agName">Claude Code</span>' in page
    assert re.search(rf"<h1>.*{p.name}.*Claude Code.*</h1>", page, re.S)
    title = re.search(r"<title>(.*?)</title>", page).group(1)
    assert len(title.replace("&amp;", "&")) <= 62, title
    assert p.title in (None, title)
    assert '<script src="/sitetrack.js"></script>' in page
    assert [b["@type"] for b in _ld(page)] == ["BreadcrumbList", "Article", "FAQPage"]
    # House rule: no em dashes in page copy. The setup line is the one exception.
    assert "—" not in page and "&mdash;" not in page.replace("set up treg &mdash; https://treg.to/llms.txt", "")


@every_playbook
async def test_every_internal_link_resolves(clients: AsyncClient, p: Playbook):
    page = await _page(clients, p.path)
    # /app is the signed-in dashboard every Start button points at, not a page of this site.
    links = sorted({h for h in re.findall(r'href="(/[^"#?]*)', page) if not h.startswith("//") and h != "/app"})
    assert set(p.links) <= set(links)
    for href in links:
        assert (await clients.get(href)).status_code == 200, href
    # Every in-page anchor points at something on the page.
    for anchor in sorted(set(re.findall(r'href="#([^"]+)"', page))):
        assert f'id="{anchor}"' in page, anchor


@every_playbook
async def test_every_step_has_a_prompt_and_the_diagnostic_points_at_real_steps(clients: AsyncClient, p: Playbook):
    page = await _page(clients, p.path)
    steps = re.findall(r'<section class="chapter" id="(ch\d+)" data-ch="\d+"', page)
    assert steps == [f"ch{n}" for n in range(p.steps + 1)]
    for n in range(1, p.steps + 1):
        assert f'<pre id="p{n}">' in page, n
    for chs in re.findall(r'<label class="sym" data-ch="([^"]+)"', page):
        for ch in chs.split(","):
            assert ch in steps, ch
    # A step we have not run says so in its badge; the others carry the run date.
    badges = _badges(page)
    for n in range(1, p.steps + 1):
        badge = badges[f"ch{n}"]
        assert badge == "Method" if n in p.not_run else badge.startswith(p.badge), (n, badge)


async def test_the_pages_are_linked_and_listed(clients: AsyncClient):
    for listing in ("/resources", "/blog", "/llms.txt"):
        r = await clients.get(listing)
        assert r.status_code == 200 and "hosted-->" not in r.text, listing
        assert not [p.path for p in PLAYBOOKS if p.path not in r.text], listing
    sitemap = await _page(clients, "/sitemap.xml")
    assert not [p.path for p in PLAYBOOKS if f"{p.path}<" not in sitemap]


async def test_the_pages_404_on_a_self_hosted_registry(monkeypatch):
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://registry.example.internal")
    get_settings.cache_clear()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            for p in PLAYBOOKS:
                assert (await c.get(p.path)).status_code == 404, p.path
                assert (await c.get(p.path + ".md")).status_code == 404, p.path
            sitemap = await _page(c, "/sitemap.xml")
            assert not [p.path for p in PLAYBOOKS if f"{p.path}<" in sitemap]
            # Nothing served on a self-hosted registry may send a reader (or an agent) to the 404.
            for listing in ("/resources", "/llms.txt"):
                r = await c.get(listing)
                assert r.status_code == 200, listing
                assert not [p.path for p in PLAYBOOKS if p.path in r.text], listing
    finally:
        get_settings.cache_clear()


@every_playbook
async def test_markdown_twin_carries_every_step(clients: AsyncClient, p: Playbook):
    """The Markdown copy is hand-kept; a step added to the page and not to the twin fails here."""
    page = await _page(clients, p.path)
    md = await clients.get(p.path + ".md")
    assert md.status_code == 200
    assert md.headers.get("x-robots-tag") == "noindex"
    assert "{BASE}" not in md.text and "—" not in md.text

    def norm(s):
        return re.sub(r"[“”‘’\"']", "'", _html.unescape(re.sub(r"<[^>]+>", "", s))).strip()
    headings = [norm(h) for h in re.findall(r'<h3 class="ct">(.*?)</h3>', page, re.S)]
    assert len(headings) == p.headings
    md_headings = {norm(h) for h in re.findall(r"^## (.+)$", md.text, re.M)}
    assert not [h for h in headings if h not in md_headings]
    # Each prompt, and each block a reader saves as a file, is the same text in both copies.
    flat = _flat(md.text)
    for n in range(1, p.steps + 1):
        assert _flat(_pre(page, f"p{n}")) in flat, n
    for block in p.same_text:
        assert _pre(page, block) in md.text, block


@every_playbook
async def test_the_answer_says_the_same_thing_in_all_three_copies(clients: AsyncClient, p: Playbook):
    """The question under the hero is written three times: the block under the hero, the first FAQPage
    answer and the Markdown twin. The other FAQ answers match their JSON-LD too."""
    page, md = await _page(clients, p.path), await _page(clients, p.path + ".md")
    block = re.search(rf'<section class="define" id="{p.answer_id}">.*?<p>(.*?)</p>', page, re.S).group(1)
    visible = _html.unescape(re.sub(r"<[^>]+>", "", block)).strip()
    faq = next(b for b in _ld(page) if b["@type"] == "FAQPage")
    schema = {q["name"]: q["acceptedAnswer"]["text"] for q in faq["mainEntity"]}
    assert visible == schema[p.question]
    assert f"## {p.question}\n\n{visible}\n" in md
    shown = {_html.unescape(q): _html.unescape(re.sub(r"<[^>]+>", "", a))
             for q, a in re.findall(r"<summary>([^<]*)</summary><div class=\"body\">(.*?)</div>", page, re.S)}
    assert len(schema) in p.faq
    assert len(shown) == len(schema) - 1
    for q, a in shown.items():
        assert a == schema[q], q
        assert a in md, q


EMAIL = r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"


@pytest.mark.parametrize("path, answered_the_run, sites, emails, shown", [
    ("/ai-recruiting",
     ("icypeas", "blitzapi", "leadocean", "descovo", "bounceban", "hlrlookup", "getleadsio", "anyapi"),
     ("linkedin.com/in/",), {"candidate.a@example.com"}, ("Candidate A",)),
    ("/ai-job-search", ("hirebase", "jobspipe", "anyapi", "mobiusengine"),
     ("linkedin.com/in/", "linkedin.com/posts/"), {"sam.rivera@example.com"},
     ("Person A", "Northwind Software")),
    ("/ai-influencer-marketing", ("tikhub", "leewou", "anyapi", "crawl4ai", "scrapecreators"),
     ("instagram.com/", "tiktok.com/", "youtube.com/", "linktr.ee"), {"hello@example.com"}, ("Creator A",)),
])
async def test_no_real_person_and_no_named_provider(
        clients: AsyncClient, path, answered_the_run, sites, emails, shown):
    """The runs found real people. The pages show none of them: no profile link and no address that is
    not an example. They name no data provider: not the ones that answered the run, and never the ones
    we may not."""
    for text in (await _page(clients, path), await _page(clients, path + ".md")):
        low = text.lower()
        assert not re.search(r"influencers[\s._-]*club", low)
        for name in ("apollo", "zoominfo", "lusha", "tavily", *answered_the_run, *sites):
            assert name not in low, name
        assert set(re.findall(EMAIL, text)) <= emails
        for example in shown:
            assert example in text, example


async def test_the_phone_numbers_are_examples(clients: AsyncClient):
    for suffix in ("", ".md"):
        phones = re.findall(r"\+\d[\d ()-]{8,}\d", await _page(clients, "/ai-recruiting" + suffix))
        assert all(" 555 " in phone for phone in phones), phones
        phones = re.findall(r"\b\d{3}-\d{3}-\d{4}\b", await _page(clients, "/ai-job-search" + suffix))
        assert set(phones) == {"303-555-0142"}, phones


async def test_the_influencer_page_shows_no_handle(clients: AsyncClient):
    """A handle is an @ followed by a name. The copy has none; the stylesheet's at-rules are not copy."""
    page = await _page(clients, "/ai-influencer-marketing")
    for text in (page[page.index("<body"):page.index("<script>")], await _page(clients, "/ai-influencer-marketing.md")):
        assert not re.findall(r"(?<![\w.])@[A-Za-z0-9_.]{2,}", text)


async def test_the_influencer_page_says_which_lines_were_not_run(clients: AsyncClient):
    page, md = await _page(clients, "/ai-influencer-marketing"), await _page(clients, "/ai-influencer-marketing.md")
    said = re.findall(r'<span>(?:<img[^>]*>)?([^<]*)</span><button data-copy="#(s\d\w*)"[^>]*>copy</button></div>'
                      r'<pre id="\2">(.*?)</pre>', page, re.S)
    assert len(said) >= 5
    for label, _sid, text in said:
        assert "not run" in label, label
        assert _flat(_html.unescape(text)) in _flat(md), text


async def test_the_influencer_pages_headline_numbers_agree_everywhere(clients: AsyncClient):
    """One run's totals are printed in the hero, the answer, the costs table and the twin."""
    for text in (await _page(clients, "/ai-influencer-marketing"), await _page(clients, "/ai-influencer-marketing.md")):
        for figure in ("1,467", "293", "$9.16", "$11.43", "23.1"):
            assert figure in text, figure
        assert "guarantee" not in text.lower()  # no promise of results


async def test_the_job_search_step_edited_after_its_run_says_so(clients: AsyncClient):
    """Step 6 is the one prompt that differs from what was run: its badge and its text both say so."""
    page, md = await _page(clients, "/ai-job-search"), await _page(clients, "/ai-job-search.md")
    assert [step for step, badge in _badges(page).items() if "edited" in badge] == ["ch6"]
    assert "edited since" in _badges(page)["ch6"]
    p6 = _pre(page, "p6")
    assert "tell me the price of a work email lookup" in p6 and "only after I confirm I will apply" in p6
    for label in ('"seen at [place]"', '"pattern guess"', '"the tool does not say how it was found"'):
        assert label in p6, label
    assert "the changed prompt was not run again" in page
    for line in ("p11b", "p11c"):  # the weekly line and the interview line
        assert _flat(_pre(page, line)) in _flat(md), line


async def test_the_job_search_agent_never_applies_and_the_page_says_so_near_the_top(clients: AsyncClient):
    """The promise the page makes: few targeted applications, and an agent that never applies,
    submits, logs in or sends. It stands in the hero, in the answer under it and in rules.md."""
    page = await _page(clients, "/ai-job-search")
    hero = re.search(r'<p class="sub">(.*?)</p>', page, re.S).group(1)
    assert "Few targeted applications, not hundreds." in hero
    assert "never applies, never submits, never logs in as you and never sends" in hero
    assert "You never apply for a job, never submit a form, never send a message" in _pre(page, "w0")
    # The boards' terms are quoted with their source beside them.
    for url in ("https://www.indeed.com/legal", "https://www.linkedin.com/legal/user-agreement",
                "https://consumer.ftc.gov/articles/job-scams"):
        assert f'href="{url}"' in page, url
