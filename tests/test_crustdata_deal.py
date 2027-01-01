from datetime import datetime, timezone
from unittest.mock import patch

from treg.config import Settings, get_settings


async def test_only_signed_in_visitors_see_the_purchase_link(clients, monkeypatch):
    url = "https://app.crustdata.com/test-checkout"
    monkeypatch.setattr(get_settings(), "crustdata_deal_url", url)
    clients.headers.pop("X-Treg-Token")
    clients.cookies.clear()
    response = await clients.get("/crustdata-deal/checkout")
    assert response.status_code == 401
    assert url not in response.text
    page = await clients.get("/crustdata-deal")
    assert page.status_code == 200
    assert url not in page.text
    assert 'name="twitter:card" content="summary_large_image"' in page.text
    assert "/media/og/crustdata-deal.jpg" in page.text
    image = await clients.get("/media/og/crustdata-deal.jpg")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"


async def test_checkout_stops_after_the_last_pacific_minute(clients, monkeypatch):
    url = Settings.model_fields["crustdata_deal_url"].default
    assert url == "https://crustdata.com/offer?utm_source=treg&utm_medium=partner&utm_campaign=treg_eoy_2026"
    path = "/crustdata-deal/checkout"
    with patch("treg.routers.web.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc)
        monkeypatch.setattr(get_settings(), "crustdata_deal_url", "")
        assert (await clients.get(path)).json()["url"] == ""
        monkeypatch.setattr(get_settings(), "crustdata_deal_url", url)
        live = await clients.get(path)
        assert "no-store" in live.headers["cache-control"]
        assert live.json() == {"url": url, "remaining_ms": 1000}
        clock.now.return_value = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
        assert (await clients.get(path)).json() == {"url": "", "remaining_ms": 0}


async def test_checking_a_crustdata_key_does_not_buy_credits(clients, monkeypatch):
    from httpx import Response
    from treg.api import app

    checks = []

    async def probe(method, url, **kwargs):
        checks.append((method, url))
        return Response(401 if len(checks) == 1 else 200, json={"credits": 10})

    monkeypatch.setattr(app.state.http, "request", probe)
    data = {"provider": "crustdata", "token": "test-only-provider-key"}
    assert (await clients.post("/connections/token", json=data)).is_error
    assert not any(c["provider"] == "crustdata" for c in (await clients.get("/connections")).json())
    saved = await clients.post("/connections/token", json=data)
    assert saved.status_code == 200 and data["token"] not in saved.text
    assert any(c["provider"] == "crustdata" for c in (await clients.get("/connections")).json())
    assert checks == [("GET", "https://api.crustdata.com/account/credits")] * 2
