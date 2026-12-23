"""Marketing pages that treg.to serves from a separate project, ahead of this server."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient

from treg.config import get_settings


@pytest.mark.parametrize("path", ["/people-search", "/rea-growth.md", "/blog", "/blog/job-hunt-agent", "/start"])
async def test_a_moved_page_leads_to_the_published_one(clients: AsyncClient, path: str):
    for method in (clients.get, clients.head):
        r = await method(f"{path}?utm_source=launch&ref=a%2Bb", follow_redirects=False)
        assert r.status_code == 301
        assert r.headers["location"] == f"https://treg.to{path}?utm_source=launch&ref=a%2Bb"


async def test_a_moved_page_never_redirects_to_itself(clients: AsyncClient):
    r = await clients.get("/people-search", headers={"Host": "treg.to"}, follow_redirects=False)
    assert r.status_code == 404


async def test_older_names_keep_their_campaign_query(clients: AsyncClient):
    for old, new in (("/astra", "/gpt6"), ("/social-search", "/social")):
        for method in (clients.get, clients.head):
            r = await method(f"{old}?utm_source=launch-video&ref=campaign", follow_redirects=False)
            assert r.status_code == 301
            assert r.headers["location"] == f"{new}?utm_source=launch-video&ref=campaign"


async def test_only_the_hosted_service_names_the_second_sitemap(clients: AsyncClient, monkeypatch):
    robots = (await clients.get("/robots.txt")).text
    assert "Sitemap: https://treg.to/sitemap-pages.xml" in robots.splitlines()
    assert "https://treg.to/people-search<" not in (await clients.get("/sitemap.xml")).text
    monkeypatch.setattr(get_settings(), "public_url", "https://registry.example.internal")
    robots = (await clients.get("/robots.txt")).text
    assert "sitemap-pages" not in robots and "hosted" not in robots


def test_the_skill_the_published_job_hunt_guide_installs_is_here():
    assert (Path(__file__).resolve().parent.parent / "examples/skills/job-hunt/SKILL.md").is_file()
