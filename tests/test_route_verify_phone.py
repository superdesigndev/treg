"""`X-Treg-Route-Verify` on a phone find: HLR's live check (`hlrlookup.people.phone.verify`).

The check is a direct linked child `:v` built by the `people.phone.live` adapter; its hold closes
with the find's. A number not written internationally is never sent: HLR would read its first
digits as a country code."""

from __future__ import annotations

import json

import httpx
import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg import audit
from treg.api import app
from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import paths as P
from treg.infra.db import session_maker
from treg.models import CallRecord, Hold, LedgerEntry

from test_marketplace_call import _balance, platform_on  # noqa: F401

FIND = "treg.people.phone.find"
HLR = "hlrlookup.people.phone.verify"
ASK = {"email": "patrick@stripe.com"}
ON = {"X-Treg-Route-Verify": "true"}


def _tomba(phone: str) -> tuple[int, dict]:
    return 200, {"data": {"email": "patrick@stripe.com", "e164_format": phone, "country_code": "US", "line_type": "MOBILE"}}


def _hlr(live_status: str, credits: float = 1, error: str = "NONE") -> tuple[int, dict]:
    return 200, {"results": [{"error": error, "credits_spent": credits, "live_status": live_status,
                              "detected_telephone_number": "14155550142", "telephone_number_type": "MOBILE",
                              "current_network_details": {"name": "Example Wireless"}, "is_ported": "NO"}]}


@pytest.fixture
def phone_on(monkeypatch, platform_on):
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA", "PLATFORM-TOMBA-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA_SECRET", "PLATFORM-TOMBA-SECRET")
    monkeypatch.setenv("TREG_PLATFORM_KEY_HLRLOOKUP", "PLATFORM-HLR-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_HLRLOOKUP_SECRET", "PLATFORM-HLR-SECRET")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tomba,hlrlookup")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


tools: list[tuple[str, str]] = []


@pytest.fixture
def quickenrich_on(monkeypatch, platform_on):
    monkeypatch.setenv("TREG_PLATFORM_KEY_QUICKENRICH", "PLATFORM-QUICKENRICH-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_HLRLOOKUP", "PLATFORM-HLR-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_HLRLOOKUP_SECRET", "PLATFORM-HLR-SECRET")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "quickenrich,hlrlookup")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _quickenrich(phone, country) -> tuple[int, dict]:
    return 200, {"success": True, "message": "Phone found", "code": 200,
                 "data": {"employee_phone": phone, "employee_phone_type": "mobile", "country_code": country},
                 "meta": {"credits_used": 1}}


def _relay(answers: dict[str, list[tuple[int, dict]]], seen: list):
    async def relay(request, upstream_url, tool, secrets, client, **kwargs):
        provider = next((p for p in ("hlrlookup", "quickenrich", "limadata") if p in upstream_url), "tomba")
        tools.append((provider, tool.name))
        body = b""
        async for chunk in request.body_stream():
            body += chunk
        seen.append((provider, json.loads(body) if body else None))
        status, doc = answers[provider].pop(0)
        payload = json.dumps(doc).encode()

        async def stream():
            yield payload

        async def close():
            return None
        return UpstreamResponse(status, ((b"content-type", b"application/json"),), stream(), close)
    return relay


async def test_a_us_hit_is_checked_live_with_usa_status_and_charged_two_credits(clients: AsyncClient, phone_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba": [_tomba("+14155550142")], "hlrlookup": [_hlr("LIVE", 2)]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=ON)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["output"]["phone"] == "+14155550142"
    hlr_body = seen[1][1]
    assert hlr_body["telephone_number"] == "14155550142" and hlr_body["usa_status"] == "YES"
    assert {k: hlr_body[k] for k in ("save_to_cache", "cache_days_global", "cache_days_private")} == {
        "save_to_cache": "PRIVATE", "cache_days_global": 0, "cache_days_private": 0}
    assert not {"get_landline_status", "get_ported_date", "get_imsi_hash"} & set(hlr_body)
    v = d["_treg"]["verification"]
    assert v["verdict"] == "live" and v["checked"] is True and v["served_by"] == HLR and v["cost_micro"] > 0
    assert "verified" not in json.dumps(v), "a phone is live or dead, never verified"
    assert "advice" not in d["_treg"]
    total = int(r.headers["X-Treg-Cost-Micro"])
    assert total == d["_treg"]["charged_micro"] == before - await _balance(clients)
    assert total - v["cost_micro"] == sum(t["charged_micro"] for t in d["_treg"]["tried"])
    call_id = r.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
        settled = {e.call_id for e in (await db.execute(select(LedgerEntry))).scalars() if e.kind == "settle"}
    assert settled == {f"{call_id}:r0", f"{call_id}:v"}
    await audit.drain()
    async with session_maker() as db:
        row = (await db.execute(select(CallRecord).where(CallRecord.call_ref == f"{call_id}:v"))).scalar_one()
    assert row.endpoint_id == HLR and row.verdict == "live"


async def test_a_non_us_hit_sends_no_usa_status(clients: AsyncClient, phone_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba": [_tomba("+447540822872")], "hlrlookup": [_hlr("DEAD")]}, seen))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=ON)
    assert r.status_code == 200, r.text
    assert seen[1][1]["telephone_number"] == "447540822872" and seen[1][1]["usa_status"] == "NO"
    assert r.json()["_treg"]["verification"]["verdict"] == "dead"
    assert r.json()["output"]["phone"] == "+447540822872", "a dead number is still returned"


@pytest.mark.parametrize("live_status,word,credits", [
    ("LIVE", "live", 1), ("DEAD", "dead", 1), ("ABSENT_SUBSCRIBER", "unknown", 1), ("NO_COVERAGE", "unknown", 0),
])
async def test_every_hlr_live_status_maps_to_a_word(clients: AsyncClient, phone_on, monkeypatch, live_status, word, credits):
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba": [_tomba("+447540822872")], "hlrlookup": [_hlr(live_status, credits)]}, []))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=ON)
    v = r.json()["_treg"]["verification"]
    assert v["verdict"] == word and v["checked"] is True
    assert (v["cost_micro"] == 0) is (credits == 0), "a free answer costs nothing"


async def test_an_hlr_error_is_no_check_and_costs_nothing(clients: AsyncClient, phone_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba": [_tomba("+447540822872")], "hlrlookup": [_hlr("", 0, error="INSUFFICIENT_CREDIT")]}, []))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=ON)
    assert r.json()["_treg"]["verification"] == {
        "verdict": "unknown", "checked": False, "served_by": None, "cost_micro": 0, "reason": "checker_failed"}
    assert "advice" in r.json()["_treg"], "no check ran: the advice stays"
    assert before - await _balance(clients) == int(r.headers["X-Treg-Cost-Micro"]) == r.json()["_treg"]["tried"][0]["charged_micro"]


@pytest.mark.parametrize("phone", ["(415) 555-0142", "14155550142"])
async def test_a_number_not_written_internationally_is_never_sent(phone):
    async def never(child, client):
        raise AssertionError("no call may be made")
    parent = type("P", (), {})()
    parent.call_ref, parent.meta = "c1", None
    parent.input = type("I", (), {"raw_headers": (), "caller": None, "client_ip": "", "catalog_only": False})()
    check = catalog_store.load().contracts["people.phone.find"].check
    v, cost = await call_route._run_check(parent, check, {"phone": phone}, None, [], never, None)
    assert v == {"verdict": "unknown", "checked": False, "served_by": None, "cost_micro": 0,
                 "reason": "not_international"} and cost == 0


@pytest.mark.parametrize("raw,digits", [
    ("+14155550142", "14155550142"), ("+44 7790 606023", "447790606023"), ("+1 (415) 555-0142", "14155550142"),
    ("0044 7790 606023", "447790606023"), ("07790606023", None), ("4155550142", None), ("+12", None), (None, None),
])
def test_e164_digits_trusts_only_an_international_number(raw, digits):
    assert P.e164_digits(raw) == digits


@pytest.mark.parametrize("phone,country,out", [
    ("4155550142", "US", "+14155550142"), ("6135550142", "CA", "+16135550142"), (" 4155550142 ", "us", "+14155550142"),
    ("4155550142", "GB", "4155550142"), ("4155550142", None, "4155550142"),
    ("415555014", "US", "415555014"), ("14155550142", "US", "14155550142"), ("+14155550142", "US", "+14155550142"),
    ("0155550142", "US", "0155550142"), ("(415) 555-0142", "US", "+14155550142"),
    ("415-555-01AB", "US", "415-555-01AB"), (None, "US", None),
])
def test_with_country_code_adds_only_a_plan_it_fits(phone, country, out):
    assert P.with_country_code(phone, country) == out


@pytest.mark.parametrize("phone,country,out", [
    ("4155550142", "US", "+14155550142"), ("4155550142", "MX", "4155550142"),
])
def test_quickenrich_output_gets_plus_one_and_raw_stays(phone, country, out):
    adapter = catalog_store.load().adapters["quickenrich.people.phone.find"]
    doc = _quickenrich(phone, country)[1]
    assert adapter.from_upstream(doc)["phone"] == out
    assert doc["data"]["employee_phone"] == phone, "raw is what QuickEnrich sent"


@pytest.mark.parametrize("phone,country,off", [
    ("+1 514 555 5555", None, True), ("+15145551212", None, True), ("+16650547370", None, True),
    ("+1665054737", None, True), ("+166505473701", None, True), ("+11234567890", None, True),
    ("+12025550100", None, False), ("+1-202-555-0199", None, False), ("+14155238886", None, False),
    # Bare digits are another country's unless the provider says US or CA: an Indian mobile stays.
    ("9875551234", None, False), ("9875551234", "IN", False), ("5145555555", None, False),
    ("5145555555", "CA", True), ("(514) 555-5555", "us", True), ("2025550142", "US", False),
    ("415523888", "US", True), ("4155238886", "US", False), ("415-523-88AB", "US", False),
    # Toll-free area codes carry working 555 numbers.
    ("+18005551234", None, False), ("+18885552368", None, False), ("8445551234", "US", False),
    # An extension is not part of the number.
    ("+1 415 523 8886 x123", None, False), ("+1 (415) 523-8886 ext. 42", None, False), ("+14155238886#7", None, False),
    ("+1 514 555 5555 x9", None, True),
    ("0612345678", None, False), ("+447790606023", None, False), ("+33612345678", None, False), ("", None, False), (None, None, False),
])
def test_off_plan_is_a_north_american_number_no_subscriber_can_hold(phone, country, off):
    assert P.off_plan(phone, country) is off


def test_a_number_nobody_can_dial_is_a_miss_on_the_rows_that_returned_one():
    adapters = catalog_store.load().adapters
    aviato, leadocean = adapters["aviato.people.phone.find"], adapters["leadocean.people.phone.find"]
    assert aviato.is_miss({"phones": [{"phoneNumber": "+15145555555", "score": 0.9}]})
    assert aviato.is_miss({"phones": []})
    assert not aviato.is_miss({"phones": [{"phoneNumber": "+15145238886", "score": 0.9}]})
    assert not aviato.is_miss({"phones": [{"phoneNumber": "+44 7790 606023"}]})
    assert not aviato.is_miss({"phones": [{"phoneNumber": "9875551234"}]}), "bare digits with no country are not judged"
    assert leadocean.is_miss({"data": {"best": {"phone": "+16650547370", "type": "mobile"}}})
    assert leadocean.is_miss({"data": {"best": {"phone": None}}})
    assert not leadocean.is_miss({"data": {"best": {"phone": "+14155238886", "type": "mobile"}}})
    assert not leadocean.is_miss({"data": {"best": {"phone": "+447790606023", "type": "mobile"}}})


def test_aviato_answers_with_its_first_number_that_can_be_dialled():
    adapter = catalog_store.load().adapters["aviato.people.phone.find"]
    doc = {"phones": [{"phoneNumber": "+15145555555", "score": 0.99}, {"phoneNumber": "+15145238886", "score": 0.95}]}
    assert not adapter.is_miss(doc)
    assert adapter.from_upstream(doc)["phone"] == "+15145238886"
    assert adapter.from_upstream({"phones": [{"phoneNumber": "+1-202-555-0100"}, {"phoneNumber": "+15145238886"}]})["phone"] == "+1-202-555-0100"
    none = {"phones": [{"phoneNumber": "+15145555555"}, {"phoneNumber": None}, {}]}
    assert adapter.is_miss(none) and adapter.from_upstream(none)["phone"] is None


@pytest.mark.parametrize("raw,out", [
    ("+330612345678", "+33612345678"), ("+33 06 12 34 56 78", "+33612345678"), ("+91 09876543210", "+919876543210"),
    ("+3530871234567", "+353871234567"), ("+44 (0)20 7946 0000", "+442079460000"), ("0033 06 12 34 56 78", "+33612345678"),
    ("+33 6 12 34 56 78", "+33 6 12 34 56 78"), ("+390612345678", "+390612345678"), ("+14155550142", "+14155550142"),
    ("0612345678", "0612345678"), ("", ""), (None, None),
])
def test_drop_trunk_zero_rewrites_only_a_zero_the_country_code_never_keeps(raw, out):
    assert P.drop_trunk_zero(raw) == out


def test_aiark_output_drops_the_trunk_zero_and_raw_stays():
    adapter = catalog_store.load().adapters["aiark.people.phone.find"]
    doc = {"status": 200, "error": None, "data": {"id": "1", "linkedin": "https://www.linkedin.com/in/example",
                                                  "data": [["+330612345678"]]}}
    phone = adapter.from_upstream(doc)["phone"]
    assert phone == "+33612345678" and not adapter.is_miss(doc)
    assert doc["data"]["data"] == [["+330612345678"]], "raw is what AI Ark sent"


async def test_a_quickenrich_us_hit_is_now_checked_live(clients: AsyncClient, quickenrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay(
        {"quickenrich": [_quickenrich("4155550142", "US")], "hlrlookup": [_hlr("LIVE", 2)]}, seen))
    r = await clients.post(f"/call/{FIND}", json={"linkedin_url": "https://www.linkedin.com/in/example"}, headers=ON)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["output"]["phone"] == "+14155550142"
    assert d["raw"]["data"]["employee_phone"] == "4155550142", "raw is relayed as QuickEnrich sent it"
    assert seen[1][1]["telephone_number"] == "14155550142" and seen[1][1]["usa_status"] == "YES"
    assert d["_treg"]["verification"]["verdict"] == "live" and d["_treg"]["verification"]["checked"] is True


async def test_a_skipped_check_says_why_instead_of_asking_for_the_header(clients: AsyncClient, quickenrich_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay({"quickenrich": [_quickenrich("4155550142", "GB")]}, []))
    r = await clients.post(f"/call/{FIND}", json={"linkedin_url": "https://www.linkedin.com/in/example"}, headers=ON)
    d = r.json()
    assert d["_treg"]["verification"]["reason"] == "not_international"
    advice = catalog_store.load().contracts["people.phone.find"].check.skip_advice
    assert d["_treg"]["advice"] == advice
    assert "X-Treg-Route-Verify" not in advice and "input_format" in advice


async def test_without_the_header_the_find_keeps_its_advice(clients: AsyncClient, quickenrich_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay({"quickenrich": [_quickenrich("4155550142", "GB")]}, []))
    r = await clients.post(f"/call/{FIND}", json={"linkedin_url": "https://www.linkedin.com/in/example"})
    d = r.json()
    assert "verification" not in d["_treg"]
    assert d["_treg"]["advice"] == catalog_store.load().contracts["people.phone.find"].advice_unverified


def test_skip_advice_needs_a_when():
    from treg.domain.catalog.routing.contracts import _parse_check
    with pytest.raises(ValueError, match="skip_advice"):
        _parse_check("x", {"endpoint": "e", "field": "phone", "skip_advice": "tip"}, {"phone": {}})


async def test_the_teams_own_hlr_key_serves_the_check_unmetered(clients: AsyncClient, phone_on, monkeypatch):
    def probe(request):
        sent = json.loads(request.content)
        if "api_secret" in sent:
            return httpx.Response(200, json={"Status": "OK", "Credits": 10})
        return httpx.Response(400, json={"error": "BAD_REQUEST"})
    async with AsyncClient(transport=httpx.MockTransport(probe)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        conn = (await clients.post("/connections/token", json={"provider": "hlrlookup", "token": "own-key"})).json()
        assert (await clients.post(f"/connections/{conn['id']}/extra-credential",
                                   json={"value": "own-secret"})).status_code == 200
    seen = []
    tools.clear()
    monkeypatch.setattr(call_service, "relay", _relay({"tomba": [_tomba("+447540822872")], "hlrlookup": [_hlr("LIVE")]}, seen))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=ON)
    assert r.status_code == 200, r.text
    v = r.json()["_treg"]["verification"]
    assert v["verdict"] == "live" and v["cost_micro"] == 0, "a team's own key is never metered"
    assert tools[-1] == ("hlrlookup", "hlrlookup"), "the team's own HLR tool, not treg's key"
    assert int(r.headers["X-Treg-Cost-Micro"]) == r.json()["_treg"]["tried"][0]["charged_micro"]


@pytest.mark.parametrize("raw,kept", [
    ("+12025550123", "+12025550123"),
    ("+33 1 42 68 55 00", "+33 1 42 68 55 00"),
    ("0044 7790 606023", "0044 7790 606023"),
    ("+683 1234", "+683 1234"),
    ("0142685500", "0142685500"),
    ("(202) 555-0123", "(202) 555-0123"),
    ("9123 4567", "9123 4567"),
    ("5550199", None),
    ("555-0199", None),
    ("123456", None),
    ("+123456", None),
    ("+0123456789", None),
    ("0000000000", None),
    ("1234567890123456", None),
    ("+120255501AB", None),
    ("123+4567890", None),
    ("", None),
    (None, None),
])
def test_dialable_phone_rejects_short_fragments_and_keeps_national_and_e164(raw, kept):
    assert P.dialable_phone(raw) == kept


@pytest.mark.parametrize("body,missed", [
    ({"phone_numbers": [{"number": "5550199"}]}, True),
    ({"phone_numbers": []}, True),
    ({"phone_numbers": [{"number": None}]}, True),
    ({"phone_numbers": [{"number": ""}]}, True),
    ({}, True),
    ({"phone_numbers": [{"number": "+12025550123", "type": "mobile"}]}, False),
    ({"phone_numbers": [{"number": "0142685500"}]}, False),
    ({"phone_numbers": [{"number": "91234567"}]}, False),
])
def test_limadata_phone_miss_rejects_unusable_fragments(body, missed):
    adapter = catalog_store.load().adapters["limadata.people.phone.find"]
    assert adapter.is_miss(body) is missed


async def test_limadata_phone_fragment_is_unbilled_miss_direct_and_routed(clients: AsyncClient, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_LIMADATA", "PLATFORM-LIMADATA-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "limadata")
    get_settings.cache_clear()
    try:
        frag = (200, {"phone_numbers": [{"number": "5550199"}]})
        national = (200, {"phone_numbers": [{"number": "0142685500"}]})
        monkeypatch.setattr(call_service, "relay", _relay({"limadata": [frag, frag, national]}, []))

        # Direct call: 7-digit fragment settles at 0 micro-USD.
        r_direct = await clients.post("/call/limadata.people.phone.find",
                                      json={"linkedin_url": "https://www.linkedin.com/in/example"})
        assert r_direct.status_code == 200, r_direct.text
        assert int(r_direct.headers["X-Treg-Cost-Micro"]) == 0

        # Routed call: 7-digit fragment is a 0-cost miss, not a hit.
        r_routed = await clients.post(f"/call/{FIND}",
                                      json={"linkedin_url": "https://www.linkedin.com/in/example"})
        assert r_routed.status_code == 200, r_routed.text
        d = r_routed.json()
        assert d["output"]["phone"] is None
        assert d["_treg"]["served_by"] is None
        assert d["_treg"]["tried"][0]["outcome"] == "miss"
        assert d["_treg"]["tried"][0]["charged_micro"] == 0
        assert int(r_routed.headers["X-Treg-Cost-Micro"]) == 0

        # Genuine 10-digit national number remains a billed hit.
        r_hit = await clients.post(f"/call/{FIND}",
                                   json={"linkedin_url": "https://www.linkedin.com/in/example"})
        assert r_hit.status_code == 200, r_hit.text
        d_hit = r_hit.json()
        assert d_hit["output"]["phone"] == "0142685500"
        assert d_hit["_treg"]["served_by"] == "limadata.people.phone.find"
        assert int(r_hit.headers["X-Treg-Cost-Micro"]) > 0
    finally:
        get_settings.cache_clear()
