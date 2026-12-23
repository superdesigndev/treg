import json
import re

from httpx import AsyncClient

from treg import analytics

V2 = "/media/home-v2/"  # only the v2 page references its own assets


def _posthog(monkeypatch, answer):
    """Analytics on, events dropped, and the `home-v2` flag answering `answer` (None = no answer)."""
    asked = []
    monkeypatch.setattr(analytics, "enabled", lambda: True)
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: None)

    async def flag_variant(key, distinct_id, timeout_s=0.8):
        asked.append((key, distinct_id))
        return answer
    monkeypatch.setattr(analytics, "flag_variant", flag_variant)
    return asked


def _experiment(html):
    m = re.search(r"window.__tregExperiment=(\{.*?\})</script>", html)
    return json.loads(m.group(1)) if m else None


async def test_posthog_picks_the_arm_once_and_the_cookie_keeps_it(clients: AsyncClient, monkeypatch):
    asked = _posthog(monkeypatch, "v2")
    clients.cookies.clear()
    first = await clients.get("/")
    assert V2 in first.text and first.cookies.get("treg_home") == "v2"
    exp = _experiment(first.text)
    assert exp["flag"] == "home-v2" and exp["variant"] == "v2" and asked == [("home-v2", exp["distinct_id"])]
    again = await clients.get("/")  # the cookie answers; PostHog is not asked again
    assert V2 in again.text and len(asked) == 1 and _experiment(again.text) == {"flag": "home-v2", "variant": "v2"}


async def test_the_visitors_posthog_id_is_the_one_bucketed(clients: AsyncClient, monkeypatch):
    from treg.config import get_settings
    asked = _posthog(monkeypatch, "control")
    clients.cookies.clear()
    clients.cookies.set(f"ph_{get_settings().posthog_key}_posthog", json.dumps({"distinct_id": "anon-123"}))
    r = await clients.get("/")
    assert V2 not in r.text and asked == [("home-v2", "anon-123")] and r.cookies.get("treg_home") == "control"


async def test_no_answer_is_control_without_exposure_or_cookie(clients: AsyncClient, monkeypatch):
    asked = _posthog(monkeypatch, None)
    clients.cookies.clear()
    r = await clients.get("/")
    assert V2 not in r.text and _experiment(r.text) is None and "treg_home" not in r.cookies and len(asked) == 1


async def test_crawlers_previews_and_app_links_never_ask_posthog(clients: AsyncClient, monkeypatch):
    asked = _posthog(monkeypatch, "v2")
    clients.cookies.clear()
    bot = await clients.get("/", headers={"user-agent": "Googlebot/2.1"})
    assert V2 not in bot.text and _experiment(bot.text) is None
    preview = await clients.get("/?home=v2")
    assert V2 in preview.text and _experiment(preview.text) is None and "treg_home" not in preview.cookies
    await clients.get("/?team=x")  # a query link goes to the app
    assert asked == []


async def test_analytics_off_serves_control(clients: AsyncClient):
    clients.cookies.clear()
    r = await clients.get("/")
    assert V2 not in r.text and _experiment(r.text) is None


async def test_both_homepages_announce_smart_router_above_navigation(clients: AsyncClient):
    for arm in ("control", "v2"):
        html = (await clients.get(f"/?home={arm}")).text
        assert html.index('<aside class="launch-bar"') < html.index('class="nav"')
        bar = html.split('<aside class="launch-bar"', 1)[1].split("</aside>", 1)[0]
        assert 'href="/smart-router?utm_source=homepage&amp;utm_medium=announcement&amp;utm_campaign=smart_router_launch"' in bar
        assert "Treg Smart Router" in bar
        assert '<button type="button" aria-label="Dismiss announcement"' in bar


async def test_v2_is_filled_and_every_asset_it_names_is_served(clients: AsyncClient):
    html = (await clients.get("/?home=v2")).text
    assert not re.search(r"\{(BASE|SIGNED_IN|START_LABEL|ENDPOINTS|PROVIDERS)\}", html)
    assert 'id="signin-scrim"' in html and "/sitetrack.js" in html and "noindex" not in html
    assert html.count('onclick="openSignin()">Set up treg') == 2 and html.count("Open source</a>") == 2
    control = (await clients.get("/?home=control")).text
    for shared in re.findall(r'href="(/[^"]*)"', control[control.index('<nav class="foot-cols"'):]):
        assert f'href="{shared}"' in html, shared  # the footer links the same site map
    assert 'href="/search?ref=landing-nav"' in html and "Sign in</a>" in html
    for src in sorted(set(re.findall(r'(/media/home-v2/[^"\'`$]+\.(?:svg|png|jpg|js|woff2))', html))):
        assert (await clients.get(src)).status_code == 200, src


async def test_flag_variant_reads_posthogs_answer_and_fails_closed(monkeypatch):
    import httpx
    from treg.config import get_settings
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test")
    answers = iter([
        {"flags": {"home-v2": {"enabled": True, "variant": "v2"}}},
        {"flags": {"home-v2": {"enabled": False, "variant": None}}},
        {"flags": {}},
        httpx.ReadTimeout("slow"),
    ])

    def handler(request):
        assert request.url.path == "/flags/" and json.loads(request.content)["distinct_id"] == "anon-1"
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return httpx.Response(200, json=a)
    real = httpx.AsyncClient
    monkeypatch.setattr(analytics.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert [await analytics.flag_variant("home-v2", "anon-1") for _ in range(4)] == ["v2", None, None, None]
