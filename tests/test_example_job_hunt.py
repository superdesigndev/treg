"""The blog's How-to section and its first guide. How-to is its own section, not a relabelled
launch; the guide gives the reader one setup to copy instead of a prompt per step, and it is a
dated, bylined article like the posts."""

from __future__ import annotations

import json
import re
from pathlib import Path

from httpx import AsyncClient

PATH = "/blog/job-hunt-agent"


def _section(html: str, name: str) -> str:
    return html.split(f"<h2>{name}</h2>", 1)[1].split("</section>", 1)[0]


async def test_how_to_sits_between_posts_and_launches_and_takes_no_launch(clients: AsyncClient):
    html = (await clients.get("/blog")).text
    assert re.findall(r"<h2>([^<]*)</h2>", html)[:3] == ["Posts", "How-to", "Launches"]
    assert f'href="{PATH}"' in _section(html, "How-to")
    # launches stay launches: the step-by-step launch pages were never moved under How-to
    howto, launches = _section(html, "How-to"), _section(html, "Launches")
    for launch in ("/aeo", "/jev", "/ai-seo", "/ai-ads", "/gtm-engineering", "/ugc"):
        assert f'href="{launch}"' in launches and f'href="{launch}"' not in howto


async def test_the_guide_ends_in_one_setup_to_copy_not_a_prompt_per_step(clients: AsyncClient):
    r = await clients.get(PATH)
    assert r.status_code == 200
    html = r.text
    assert html.count("<pre") == 1 and html.count("data-copy=") == 1
    (setup,) = re.findall(r'<pre id="setup-all">(.*?)</pre>', html, re.S)
    assert "https://treg.to/llms.txt" in setup and "examples/skills/job-hunt" in setup
    assert "/job-hunt" in setup
    # the skill the setup installs ships in this repository
    skill = Path(__file__).resolve().parent.parent / "examples" / "skills" / "job-hunt"
    assert (skill / "SKILL.md").is_file()


async def test_the_guide_is_a_dated_article(clients: AsyncClient):
    html = (await clients.get(PATH)).text
    blocks = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
    flat = [d for b in blocks for d in (b if isinstance(b, list) else [b])]
    (post,) = [d for d in flat if d.get("@type") == "BlogPosting"]
    assert post["url"].endswith(PATH) and post["datePublished"]
    # the guide is bylined to the person who wrote it, not the house byline of the posts
    assert post["author"] == {"@type": "Person", "name": "Chia", "url": "https://x.com/withchiay"}
