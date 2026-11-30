"""Every HTML page carries a report-only Content-Security-Policy; nothing else gains one."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.config import get_settings

REPORT_ONLY = "content-security-policy-report-only"


@pytest.fixture
async def site():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client


@pytest.fixture
def reporting(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "posthog_key", "phc_public_key")
    monkeypatch.setattr(settings, "posthog_browser_host", "https://e.example.test")
    monkeypatch.setattr(settings, "csp_report_sample_rate", 0.25)


def _directives(policy: str) -> dict[str, list[str]]:
    return {d.split()[0]: d.split()[1:] for d in (p.strip() for p in policy.split(";")) if d}


@pytest.mark.parametrize("path", ["/catalog", "/docs/api", "/app", "/"])
async def test_html_pages_carry_a_report_only_policy(site, reporting, path):
    r = await site.get(path)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    policy = _directives(r.headers[REPORT_ONLY])
    assert "content-security-policy" not in r.headers  # observing, not enforcing
    assert policy["default-src"] == ["'self'"]
    assert "'unsafe-inline'" not in policy["script-src"] and "'unsafe-eval'" not in policy["script-src"]
    assert policy["object-src"] == ["'none'"] and policy["base-uri"] == ["'self'"]
    assert policy["frame-ancestors"] == ["'none'"]
    assert "https://e.example.test" in policy["script-src"] and "https://e.example.test" in policy["connect-src"]
    url = "https://e.example.test/report/?token=phc_public_key&sample_rate=0.25&v=1"
    assert policy["report-uri"] == [url] and policy["report-to"] == ["csp"]
    assert r.headers["reporting-endpoints"] == f'csp="{url}"'


async def test_without_analytics_the_policy_reports_nowhere(site, monkeypatch):
    monkeypatch.setattr(get_settings(), "posthog_key", "")
    r = await site.get("/catalog")
    policy = _directives(r.headers[REPORT_ONLY])
    assert "report-uri" not in policy and "report-to" not in policy
    assert "reporting-endpoints" not in r.headers


async def test_json_and_relayed_answers_gain_no_policy(clients, reporting):
    assert REPORT_ONLY not in (await clients.get("/orgs")).headers
    assert (await clients.post("/tools", json={"name": "echo", "base_url": "http://upstream"})).status_code == 200
    relayed = await clients.get("/call/echo/page")
    assert relayed.headers["content-security-policy"] == "sandbox"
    assert REPORT_ONLY not in relayed.headers
