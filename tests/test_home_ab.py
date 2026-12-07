import re

from httpx import AsyncClient

from treg.config import get_settings



async def test_split_is_sticky_and_crawlers_and_previews_stay_out(clients: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "home_v2_percent", 50)
    arms = set()
    for _ in range(40):
        clients.cookies.clear()
        r = await clients.get("/")
        arm = r.cookies.get("treg_home")
        assert arm in {"control", "v2"} and ("/media/home-v2/" in r.text) == (arm == "v2")
        arms.add(arm)
        again = await clients.get("/")  # the cookie keeps the visitor in their arm
        assert "treg_home" not in again.cookies and ("/media/home-v2/" in again.text) == (arm == "v2")
    assert arms == {"control", "v2"}
    clients.cookies.clear()
    bot = await clients.get("/", headers={"user-agent": "Googlebot/2.1"})
    assert "/media/home-v2/" not in bot.text and "treg_home" not in bot.cookies
    preview = await clients.get("/?home=v2")
    assert "/media/home-v2/" in preview.text and "treg_home" not in preview.cookies


async def test_ending_the_test_ignores_kept_arms(clients: AsyncClient, monkeypatch):
    clients.cookies.set("treg_home", "v2")
    monkeypatch.setattr(get_settings(), "home_v2_percent", 0)
    assert "/media/home-v2/" not in (await clients.get("/")).text
    clients.cookies.set("treg_home", "control")
    monkeypatch.setattr(get_settings(), "home_v2_percent", 100)
    assert "/media/home-v2/" in (await clients.get("/")).text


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
