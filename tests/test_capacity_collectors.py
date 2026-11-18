"""Balance collectors, read through provider_balance as the sweep reads them.

Each test mocks the upstream API response and verifies that the collector returns the expected
{"value", "unit", "note"} dict. This tests parsing logic without hitting real APIs.
"""

from __future__ import annotations

import json
import math
import re
from datetime import timedelta

import httpx
import pytest

from treg.config import get_settings, platform_setting_name
from treg.domain.capacity import collectors, policy, signatures, sweep
from treg.timeutil import utcnow_naive


async def _balance(monkeypatch, provider, client, key):
    """What the balance sweep reports for `provider` holding `key`, without the provider's name."""
    monkeypatch.setattr(get_settings(), platform_setting_name(provider), key)
    row = await collectors.provider_balance(provider, client)
    assert row.pop("provider") == provider
    return row


def _refused(row, match=""):
    """A balance the collector cannot trust reads as unknown, with the reason, never as a number."""
    assert row["value"] is None and row["note"].startswith("ValueError: "), row
    assert re.search(match, row["note"]), row


async def test_anymailfinder_balance_uses_free_account_route(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.anymailfinder.com/v5.1/account"
        assert request.headers["authorization"] == "test-key"
        return httpx.Response(200, json={"credits_left": 100, "email": "account@example.com"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "anymailfinder", client, "test-key")
    assert row == {"value": 100, "unit": "credits", "note": ""}
    assert policy.default_policy("anymailfinder", has_key=True).capacity_type == "credits"
    assert signatures.classify("anymailfinder", 402, {},
                               b'{"error":"upgrade_needed","message":"You do not have enough credits."}').kind == "balance"


async def test_upcell_balance_reads_the_free_usage_route(monkeypatch):
    def probe(request):
        assert (request.method, str(request.url)) == ("POST", "https://app.upcell.io/v1/enrich/usageStats")
        assert request.headers["authorization"] == "test-key"
        return httpx.Response(200, json={"endpointUsage": [], "creditBalance": "500"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "upcell", client, "test-key")
    assert row == {"value": 500.0, "unit": "credits", "note": ""}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"endpointUsage": [], "creditBalance": "n/a"}))) as client:
        _refused(await _balance(monkeypatch, "upcell", client, "test-key"), "no credit balance")


async def test_surfe_balance_reads_the_mobile_credits(monkeypatch):
    def probe(request):
        assert (request.method, str(request.url)) == ("GET", "https://api.surfe.com/v1/credits")
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"totalEmail": 519, "totalMobile": 6391, "totalSearch": 990})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "surfe", client, "test-key")
    assert row == {"value": 6391, "unit": "credits", "note": "mobile credits"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"totalEmail": 519}))) as client:
        _refused(await _balance(monkeypatch, "surfe", client, "test-key"), "no mobile credit balance")


async def test_leewou_balance_reads_the_free_credits_route(monkeypatch):
    def probe(request):
        assert (request.method, str(request.url)) == ("GET", "https://api.leewou.com/v1/account/credits")
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"charged": True, "balance": 407900, "reserved": 80, "plan": None,
                                         "grants": [{"source": "postpaid", "credits": 408163, "remaining": 407900}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "leewou", client, "test-key")
    assert row == {"value": 407900, "unit": "credits", "note": "80 reserved for running jobs"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"charged": True, "grants": []}))) as client:
        _refused(await _balance(monkeypatch, "leewou", client, "test-key"), "no valid balance")


async def test_descovo_balance_uses_free_credits_route(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.descovo.com/v1/credits"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"data": {"available": 15469, "used": 31, "limit": 15500,
                                                  "resetsOn": "2026-12-23T18:20:49.066Z"},
                                         "credits": {"charged": 0, "available": None}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "descovo", client, "test-key")
    assert row == {"value": 15469, "unit": "credits", "note": "resets 2026-12-23T18:20:49.066Z"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"data": {}}))) as client:
        _refused(await _balance(monkeypatch, "descovo", client, "test-key"), "no credit balance")


async def test_getxapi_balance_uses_free_account_route(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.getxapi.com/account/me"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"credits_remaining": 50.15, "plan_credits_remaining": 299.96,
                                         "plan_credits_expires_at": "2027-01-08", "balance_total": 350.11})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "getxapi", client, "test-key")
    assert row == {"value": 350.11, "unit": "credits",
                   "note": "plan 299.96 (expires 2027-01-08), pay-as-you-go 50.15"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"credits_remaining": 1}))) as client:
        _refused(await _balance(monkeypatch, "getxapi", client, "test-key"), "no credit balance")


async def test_millionphones_balance_uses_free_credits_route(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert str(request.url) == "https://millionphones.com/v1/credits"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"remaining": 3965, "used": 35, "plan": "pro"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "millionphones", client, "test-key")
    assert row == {"value": 3965, "unit": "credits", "note": "plan pro"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"used": 35, "plan": "pro"}))) as client:
        _refused(await _balance(monkeypatch, "millionphones", client, "test-key"), "no credit balance")
    assert signatures.classify("millionphones", 402, {}, b'{"error":"Insufficient credits",'
                               b'"billing_url":"https://millionphones.com/billing"}').kind == "balance"


def test_leadoceans_fair_use_pace_is_its_period_allowance_used_up():
    body = '{"success":false,"error":{"message":"Fair-use pace reached \u2014 this account has received 50,000 search records"}}'
    sig = signatures.classify("leadocean", 429, {}, body)
    assert sig is not None and sig.kind == "quota" and signatures.is_exhausting(sig)
    assert signatures.classify("leadocean", 429, {}, '{"error":"slow down"}').kind != "quota"


@pytest.mark.parametrize("credits", [None, True, -1])
async def test_anymailfinder_balance_rejects_invalid_values(credits, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"credits_left": credits}))) as client:
        _refused(await _balance(monkeypatch, "anymailfinder", client, "test-key"), "invalid credit balance")


@pytest.mark.parametrize("remaining", [3.25, 0])
async def test_vaquill_reads_spendable_credits(monkeypatch, remaining):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.vaquill.ai/api/v1/credits/balance"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"creditsRemaining": remaining, "totalPurchased": 100,
                                         "totalConsumed": 10, "rateLimit": {"perMinute": 60}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "vaquill", client, "test-key")
    assert (row["value"], row["unit"]) == (remaining, "credits")


@pytest.mark.parametrize("remaining", ["120", "0", None, "-1", "bad"])
async def test_bloomberry_monthly_balance(monkeypatch, remaining):
    def probe(request):
        assert request.url.path == "/vendors/trend.json"
        assert request.url.params["vendor_name"] == "Salesforce CRM"
        assert request.headers["authorization"] == "Bearer test-key"
        headers = {} if remaining is None else {"X-Credits-Month-Remaining": remaining}
        return httpx.Response(200, headers=headers, json={"facets": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "bloomberry", client, "test-key")
    if remaining in ("120", "0"):
        assert row["value"] == int(remaining) and row["unit"] == "API credits"
    else:
        _refused(row, "no valid API credit balance")


async def test_theirstack_balance_subtracts_used_api_credits(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.theirstack.com/v0/billing/credit-balance"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"api_credits": 5200, "used_api_credits": 10})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "theirstack", client, "test-key")
    assert row["value"] == 5190 and row["unit"] == "API credits"
    assert policy.default_policy("theirstack", has_key=True).rate_limit["limit"] == 4


async def test_jobspipe_balance_reads_the_free_export_estimate(monkeypatch):
    def probe(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.jobspipe.dev/v1/jobs/export/estimate"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"rows": 0, "balance": 571})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "jobspipe", client, "test-key")
    assert row["value"] == 571 and row["unit"] == "credits"
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"balance": None}))) as client:
        _refused(await _balance(monkeypatch, "jobspipe", client, "test-key"), "no valid credit balance")


@pytest.mark.parametrize("field,value", [
    ("api_credits", None), ("used_api_credits", True), ("used_api_credits", -1),
])
async def test_theirstack_balance_rejects_invalid_values(field, value, monkeypatch):
    body = {"api_credits": 5200, "used_api_credits": 10}
    body[field] = value
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=body))) as client:
        _refused(await _balance(monkeypatch, "theirstack", client, "test-key"), "no valid API credit balance")


async def test_theirstack_balance_is_zero_when_usage_exceeds_allocation(monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"api_credits": 100, "used_api_credits": 101}))) as client:
        row = await _balance(monkeypatch, "theirstack", client, "test-key")
    assert row["value"] == 0


async def test_blitzapi_key_info_supplies_exact_monthly_balance(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.blitz-api.ai/v2/account/key-info"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"valid": True, "records_remaining": 199982,
                                         "next_reset_at": "2026-11-16T13:40:18Z",
                                         "max_requests_per_seconds": 10})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "blitzapi", client, "test-key")
    assert row["value"] == 199982 and row["unit"] == "records"
    assert "10 requests/s" in row["note"]
    assert policy.default_policy("blitzapi", has_key=True).capacity_type == "monthly_quota"


@pytest.mark.parametrize("body", [
    {"valid": False, "records_remaining": 1},
    {"valid": True, "records_remaining": None},
    {"valid": True, "records_remaining": True},
    {"valid": True, "records_remaining": -1},
])
async def test_blitzapi_key_info_rejects_invalid_balance(body, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=body))) as client:
        _refused(await _balance(monkeypatch, "blitzapi", client, "test-key"), "no valid remaining-record balance")


async def test_sixtyfour_balance_uses_the_free_credit_route(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.sixtyfour.ai/check-balance"
        assert request.headers["x-api-key"] == "test"
        return httpx.Response(200, json={"credits": 12.5})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "sixtyfour", client, "test")
    assert row == {"value": 12.5, "unit": "credits", "note": "Organization credit balance"}


async def test_leadocean_usage_monitors_independent_record_windows_without_blocking_both_pools(monkeypatch):
    def probe(request):
        assert str(request.url) == "https://api.leadocean.io/v1/usage"
        assert request.headers["x-api-key"] == "test"
        return httpx.Response(200, json={"success": True, "data": {"pace": {
            "search": [{"used": 10, "limit": 10}, {"used": 20, "limit": 100}],
            "enrich": [{"used": 2, "limit": 10}, {"used": 4, "limit": 100}],
        }}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "leadocean", client, "test")
    assert row["value"] == 0 and row["informational"] is True
    assert policy.default_policy("leadocean", has_key=True).rate_limit["limit"] == 200


@pytest.mark.parametrize("bad", [None, True, -1])
async def test_leadocean_usage_rejects_invalid_counters(bad, monkeypatch):
    pace = {"search": [{"used": bad, "limit": 10}],
            "enrich": [{"used": 1, "limit": 10}]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"data": {"pace": pace}}))) as client:
        _refused(await _balance(monkeypatch, "leadocean", client, "test"), "invalid pace counter")


@pytest.mark.parametrize("credits", [None, True, float("nan"), -1])
async def test_sixtyfour_balance_rejects_invalid_credit_values(credits, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=b'{"credits": NaN}' if isinstance(credits, float)
                                     and math.isnan(credits) else json.dumps({"credits": credits})))) as client:
        _refused(await _balance(monkeypatch, "sixtyfour", client, "test"), "Sixtyfour returned no valid credit balance")


async def test_spidercloud_balance_converts_api_credits_to_usd(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url.path == "/data/credits"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={"data": {"credits": "250000.000000"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "spidercloud", client, "test")
    assert row["value"] == 25.0
    assert row["unit"] == "USD"


@pytest.mark.parametrize("credits", [True, "NaN", "bad", -1])
async def test_spidercloud_balance_rejects_invalid_api_credits(credits, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"data": {"credits": credits}}))) as client:
        _refused(await _balance(monkeypatch, "spidercloud", client, "test"), "Spider returned no valid credit balance")


async def test_fishaudio_balance_uses_workspace_wallet(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "private-test-key")
    monkeypatch.setenv("TREG_PLATFORM_FISHAUDIO_WORKSPACE_ID", "workspace-test-id")
    collectors.get_settings.cache_clear()
    try:
        def probe(request):
            assert request.method == "GET"
            assert request.url.path == "/wallet/self/api-credit"
            assert request.url.params.get("team_id") == "workspace-test-id"
            assert request.headers["authorization"] == "Bearer private-test-key"
            return httpx.Response(200, json={"credit": "99.957540"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
            row = await collectors.provider_balance("fishaudio", client)
    finally:
        collectors.get_settings.cache_clear()
    assert row["value"] == 99.95754
    assert row["unit"] == "USD"


async def test_fishaudio_balance_is_unknown_without_workspace_and_skips_request(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "private-test-key")
    monkeypatch.setenv("TREG_PLATFORM_FISHAUDIO_WORKSPACE_ID", "")
    collectors.get_settings.cache_clear()
    try:
        def probe(_request):
            pytest.fail("missing workspace ID must not call Fish's unscoped personal wallet")

        async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
            row = await collectors.provider_balance("fishaudio", client)
    finally:
        collectors.get_settings.cache_clear()
    assert row["value"] is None
    assert row["unit"] == "USD"
    assert "not configured" in row["note"]


@pytest.mark.parametrize("credit", [True, "not-a-number", "NaN", -1])
async def test_fishaudio_balance_rejects_invalid_credit(monkeypatch, credit):
    monkeypatch.setenv("TREG_PLATFORM_FISHAUDIO_WORKSPACE_ID", "workspace-test-id")
    collectors.get_settings.cache_clear()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _request: httpx.Response(200, json={"credit": credit}))) as client:
            row = await _balance(monkeypatch, "fishaudio", client, "test")
    finally:
        collectors.get_settings.cache_clear()
    assert row["value"] is None


async def test_openmart_balance_collector(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v2/credit-balance"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={
            "balance": 4800,
            "period_start": "2026-09-01T00:00:00Z",
            "period_end": "2026-10-01T00:00:00Z",
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "openmart", client, "test")
    assert row == {
        "value": 4800,
        "unit": "credits",
        "note": "Monthly subscription balance; current period ends 2026-10-01T00:00:00Z.",
    }


async def test_openmart_negative_balance_is_exact_and_exhausts(monkeypatch):
    # Openmart refuses with 402 once spent, so past zero is a real, exhausting reading.
    row = await _serve_json(monkeypatch, "openmart", {"balance": -12, "period_end": None})
    assert row["value"] == -12 and not row.get("informational")
    snap = sweep.snapshot_from("openmart", row)
    state = policy.latest_state(policy.default_policy("openmart", has_key=True), snap)
    assert state.health == "exhausted" and state.exhausted_until is not None


async def test_fundable_balance_uses_free_credits_route_and_accepts_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def probe(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url == "https://www.tryfundable.ai/api/v1/credits"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"success": True, "data": {
            "tier": "Free", "is_unlimited": False, "total_available": 0,
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "fundable", client, "test-key")
    assert row == {"value": 0, "unit": "credits", "note": "API credit balance"}
    assert collectors.BALANCE_ROUTES["fundable"] is collectors._fundable
    assert "fundable" not in collectors.NO_BALANCE_API


async def test_fundable_unlimited_account_is_informational(monkeypatch: pytest.MonkeyPatch) -> None:
    row = await _serve_json(monkeypatch, "fundable", {"success": True, "data": {
        "is_unlimited": True, "monthly_remaining": None, "total_available": None,
    }})
    assert row == {"value": None, "unit": "credits", "note": "unlimited API account",
                   "informational": True}


@pytest.mark.parametrize("payload", [
    {"success": False, "data": {"is_unlimited": False, "total_available": 10}},
    {"success": True, "data": {"is_unlimited": "false", "total_available": 10}},
    {"success": True, "data": {"is_unlimited": False, "total_available": True}},
    {"success": True, "data": {"is_unlimited": False, "total_available": -1}},
])
async def test_fundable_rejects_malformed_or_negative_balances(
    payload: dict[str, object], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _refused(await _serve_json(monkeypatch, "fundable", payload), "no valid credit balance")



async def test_tavily_capacity_uses_key_credit_remainder(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.tavily.com/usage"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={
            "key": {"usage": 125, "limit": 1000},
            "account": {"plan_usage": 125, "plan_limit": 1000,
                        "paygo_usage": 0, "paygo_limit": 5000},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "tavily", client, "test")
    assert row == {
        "value": 875,
        "unit": "API credits",
        "note": "key usage 125 of 1000; account pools are informational",
    }


async def test_search1api_capacity_uses_free_usage_balance(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.search1api.com/usage"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={"usage": 20050, "credential_type": "api_key"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "search1api", client, "test")
    assert row == {"value": 20050, "unit": "credits", "note": "prepaid account balance"}


async def test_enrichlayer_capacity_uses_free_credit_balance(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://enrichlayer.com/api/v2/credit-balance"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={"credit_balance": 3870})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "enrichlayer", client, "test")
    assert row == {"value": 3870, "unit": "credits", "note": "pay-as-you-go balance"}


@pytest.mark.parametrize("balance", [None, True, -1])
async def test_enrichlayer_capacity_rejects_invalid_balance(balance, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"credit_balance": balance}))) as client:
        _refused(await _balance(monkeypatch, "enrichlayer", client, "test"), "Enrichlayer returned no valid credit balance")


@pytest.mark.parametrize("balance", [None, True, -1])
async def test_search1api_capacity_rejects_invalid_balance(balance, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"usage": balance}))) as client:
        _refused(await _balance(monkeypatch, "search1api", client, "test"), "Search1API returned no valid credit balance")


async def test_hlrlookup_capacity_sends_the_pair_to_the_free_balance_route(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_HLRLOOKUP_SECRET", "test-secret")
    collectors.get_settings.cache_clear()

    def probe(request):
        assert request.method == "POST"
        assert request.url == "https://api.hlrlookup.com/apiv2/balance"
        assert json.loads(request.content) == {"api_key": "test", "api_secret": "test-secret"}
        return httpx.Response(200, json={"Status": "OK", "Credits": 2499.5})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
            row = await _balance(monkeypatch, "hlrlookup", client, "test")
    finally:
        collectors.get_settings.cache_clear()
    assert row == {"value": 2499.5, "unit": "credits", "note": ""}


@pytest.mark.parametrize("payload", [
    {"Status": "OK", "Credits": True},
    {"Status": "OK", "Credits": "NaN"}, {"Status": "ERROR", "Credits": 10},
])
async def test_hlrlookup_capacity_rejects_uncertain_balances(payload, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=payload))) as client:
        _refused(await _balance(monkeypatch, "hlrlookup", client, "test"), "HLR Lookup balance")


async def test_serper_capacity_uses_free_account_balance(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://google.serper.dev/account"
        assert request.headers["x-api-key"] == "test"
        return httpx.Response(200, json={"balance": 2476, "rateLimit": 50})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "serper", client, "test")
    assert row == {
        "value": 2476.0,
        "unit": "credits",
        "note": "account rate limit 50 queries/s",
    }


async def test_litescrape_capacity_uses_free_key_status(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.litescrape.com/api/keys/status"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={
            "status": "active", "remaining_calls": 75765, "concurrency_limit": 25,
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "litescrape", client, "test")
    assert row == {"value": 75765, "unit": "calls", "note": "concurrency limit 25", "concurrency": 25}
    assert not any(word in row["note"].lower() for word in sweep._FORBIDDEN_IN_NOTE), \
        "the sweep withholds a note that looks like a credential"


@pytest.mark.parametrize("balance", [None, True, -1])
async def test_litescrape_capacity_rejects_invalid_remaining_calls(balance, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"remaining_calls": balance}))) as client:
        _refused(await _balance(monkeypatch, "litescrape", client, "test"), "invalid remaining_calls")


async def test_you_balance_converts_cents_to_usd(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.you.com/v1/billing/account_balance"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"data": {"attributes": {"balance": "9986"}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "you", client, "test-key")
    assert row == {"value": 99.86, "unit": "USD", "note": "prepaid account balance"}


@pytest.mark.parametrize("balance", [True, "bad", "NaN", -1])
async def test_you_balance_rejects_uncertain_values(balance, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"data": {"attributes": {"balance": balance}}}))) as client:
        _refused(await _balance(monkeypatch, "you", client, "test-key"), "valid account balance")


@pytest.mark.parametrize("balance", [True, "bad", "NaN", -1])
async def test_serper_capacity_rejects_invalid_balance(balance, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"balance": balance, "rateLimit": 5}))) as client:
        _refused(await _balance(monkeypatch, "serper", client, "test"), "invalid balance")


async def test_fetchin_capacity_uses_free_subscription_balance(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.fetchin.io/api/v1/subscription"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={
            "plan": "free", "status": "free", "creditsRemaining": 51_000,
            "paygCreditsRemaining": 50_000, "renewalDate": None, "rpsLimit": 5,
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "fetchinio", client, "test-key")
    assert row["value"] == 51_000
    assert row["unit"] == "credits"
    assert "account limit 5 requests/s" in row["note"]


@pytest.mark.parametrize("total", [12.345, 0])
async def test_everyinfra_reads_total_usd_from_free_account_route(monkeypatch, total):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.everyinfra.com/api/v1/account"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={
            "object": "account", "currency": "USD",
            "balance": {"total_usd": total, "paid_usd": 10 if total else 0,
                        "bonus_usd": 2.345 if total else 0, "bonus_expiring": []},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "everyinfra", client, "test-key")
    assert row == {"value": total, "unit": "USD", "note": ""}
    account = policy.default_policy("everyinfra", has_key=True)
    assert (account.capacity_type, account.source) == ("cash", "api")


@pytest.mark.parametrize("balance", [None, "12.345", {"paid_usd": 10}, {"total_usd": False},
                                     {"total_usd": -1}, {"total_usd": "unknown"}])
async def test_everyinfra_invalid_total_is_unknown(monkeypatch, balance):
    def probe(request):
        return httpx.Response(200, json={"object": "account", "currency": "USD", "balance": balance})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        _refused(await _balance(monkeypatch, "everyinfra", client, "test-key"), "EveryInfra")


async def test_orbisearch_capacity_uses_free_credits_route(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.orbisearch.com/v1/credits"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"credits": 1250.5, "user_id": "user_example"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "orbisearch", client, "test-key")
    assert row == {"value": 1250.5, "unit": "credits", "note": "prepaid credit balance"}


@pytest.mark.parametrize("balance", [None, True, -1])
async def test_orbisearch_capacity_rejects_invalid_balance(balance, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"credits": balance})
    )) as client:
        _refused(await _balance(monkeypatch, "orbisearch", client, "test-key"), "valid credit balance")


async def test_scrappa_capacity_uses_free_account_usage(monkeypatch):
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://scrappa.co/api/account/usage"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"balance": 32500, "credits": {"usable": 32500}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await _balance(monkeypatch, "scrappa", client, "test-key")
    assert row == {"value": 32500, "unit": "credits", "note": "usable credit balance"}


@pytest.mark.parametrize("balance", [None, True, -1, "12"])
async def test_scrappa_capacity_rejects_invalid_balance(balance, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"balance": balance})
    )) as client:
        _refused(await _balance(monkeypatch, "scrappa", client, "test-key"), "valid credit balance")


@pytest.mark.parametrize("remaining", [None, True, -1, float("nan")])
async def test_fetchin_capacity_rejects_uncertain_balances(remaining, monkeypatch):
    def probe(_request):
        if isinstance(remaining, float) and math.isnan(remaining):
            return httpx.Response(200, content=b'{"creditsRemaining": NaN}')
        return httpx.Response(200, json={"creditsRemaining": remaining})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        _refused(await _balance(monkeypatch, "fetchinio", client, "test-key"), "remaining-credit")


async def test_tavily_capacity_uses_account_pool_when_key_has_no_limit(monkeypatch):
    payload = {
        "key": {"usage": 0, "limit": None},
        "account": {"plan_usage": 12, "plan_limit": 1000,
                    "paygo_usage": 3, "paygo_limit": 100},
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)
    )) as client:
        row = await _balance(monkeypatch, "tavily", client, "test")
    assert row == {
        "value": 1085,
        "unit": "API credits",
        "note": "key has no finite cap; remaining plan, PAYGO account pool(s)",
    }


@pytest.mark.parametrize("payload", [
    {}, {"key": {"usage": True, "limit": 1000}},
    {"key": {"usage": -1, "limit": 1000}},
])
async def test_tavily_capacity_rejects_uncertain_usage(payload, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)
    )) as client:
        row = await _balance(monkeypatch, "tavily", client, "test")
    assert row["value"] is None
    assert row["unit"] == "API credits"


@pytest.mark.parametrize("value,expected", [(0, 0), (71, 71), ("5000", 5000)])
async def test_zerobounce_balance_accepts_nonnegative_integer_values(monkeypatch, value, expected):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ZEROBOUNCE", "private-test-key")
    collectors.get_settings.cache_clear()

    def reply(request):
        assert request.url.path == "/v2/getcredits"
        assert request.url.params["api_key"] == "private-test-key"
        return httpx.Response(200, json={"Credits": value})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            row = await collectors.provider_balance("zerobounce", client)
        assert row["value"] == expected
        assert row["unit"] == "credits"
        assert "manual" in row["note"]
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("status,value", [
    (200, -1), (200, True), (200, "bad"), (403, None),
])
async def test_zerobounce_balance_rejects_uncertain_values_without_exposing_key(
    monkeypatch, status, value,
):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ZEROBOUNCE", "private-test-key")
    collectors.get_settings.cache_clear()

    def reply(request):
        return httpx.Response(status, json={"Credits": value}, request=request)

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            row = await collectors.provider_balance("zerobounce", client)
        assert row["value"] is None
        assert row["note"]
        assert "private-test-key" not in str(row)
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("balance", [0, 465])
async def test_millionverifier_balance_uses_query_key_without_double_counting(monkeypatch, balance):
    monkeypatch.setenv("TREG_PLATFORM_KEY_MILLIONVERIFIER", "private-test-key")
    collectors.get_settings.cache_clear()
    def reply(request):
        assert request.url.path == "/api/v3/credits"
        assert request.url.params["api"] == "private-test-key"
        return httpx.Response(200, json={"credits": balance, "bulk_credits": balance})
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            row = await collectors.provider_balance("millionverifier", client)
        assert row == {"provider": "millionverifier", "value": balance, "unit": "credits", "note": ""}
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("balance", [0, 9997, 12.5])
async def test_bounceban_balance_uses_raw_authorization_header(monkeypatch, balance):
    monkeypatch.setenv("TREG_PLATFORM_KEY_BOUNCEBAN", "private-test-key")
    collectors.get_settings.cache_clear()

    def reply(request):
        assert request.url == "https://api.bounceban.com/v1/account"
        assert request.headers["authorization"] == "private-test-key"
        return httpx.Response(200, json={
            "owner_email": "owner@example.com",
            "available_credits": balance,
            "rate_limit": [],
        })

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            row = await collectors.provider_balance("bounceban", client)
        assert row == {"provider": "bounceban", "value": balance,
                       "unit": "verification credits", "note": ""}
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("balance", [0, 4045])
async def test_dropcontact_balance_uses_free_empty_submission(monkeypatch, balance):
    monkeypatch.setenv("TREG_PLATFORM_KEY_DROPCONTACT", "private-test-key")
    collectors.get_settings.cache_clear()

    def reply(request):
        assert request.method == "POST"
        assert request.url == "https://api.dropcontact.com/v1/enrich/all"
        assert request.headers["x-access-token"] == "private-test-key"
        assert request.content == b'{"data":[{}]}'
        return httpx.Response(200, json={"credits_left": balance})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            row = await collectors.provider_balance("dropcontact", client)
        assert row == {"provider": "dropcontact", "value": balance, "unit": "credits", "note": ""}
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("balance", [None, -1, True, float("inf")])
async def test_dropcontact_balance_rejects_uncertain_values(monkeypatch, balance):
    monkeypatch.setenv("TREG_PLATFORM_KEY_DROPCONTACT", "private-test-key")
    collectors.get_settings.cache_clear()

    def reply(_request):
        if balance == float("inf"):
            return httpx.Response(200, content=b'{"credits_left": Infinity}')
        return httpx.Response(200, json={"credits_left": balance})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            row = await collectors.provider_balance("dropcontact", client)
        assert row["value"] is None
        assert "no valid credit balance" in row["note"]
        assert "private-test-key" not in str(row)
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("balance", [None, -1, True, float("inf")])
async def test_bounceban_balance_rejects_uncertain_values_without_exposing_key(monkeypatch, balance):
    def probe(_request):
        if balance == float("inf"):
            return httpx.Response(200, content=b'{"available_credits": Infinity}')
        return httpx.Response(200, json={"available_credits": balance})

    monkeypatch.setenv("TREG_PLATFORM_KEY_BOUNCEBAN", "private-test-key")
    collectors.get_settings.cache_clear()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
            row = await collectors.provider_balance("bounceban", client)
        assert row["value"] is None
        assert "valid verification-credit balance" in row["note"]
        assert "private-test-key" not in str(row)
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("status,body", [(200, {"error": "apikey_not_found"}), (401, {}), (200, {})])
async def test_millionverifier_balance_errors_do_not_expose_key(monkeypatch, status, body):
    monkeypatch.setenv("TREG_PLATFORM_KEY_MILLIONVERIFIER", "private-test-key")
    collectors.get_settings.cache_clear()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(status, json=body))) as client:
            row = await collectors.provider_balance("millionverifier", client)
        assert row["value"] is None
        assert row["note"]
        assert "private-test-key" not in str(row)
    finally:
        collectors.get_settings.cache_clear()


class MockResponse:
    """A minimal httpx.Response stand-in for collector tests."""

    def __init__(self, json_data: dict, status_code: int = 200, headers: dict | None = None):
        self._json = json_data
        self.status_code = status_code
        self.headers = headers or {}

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=None, response=self  # type: ignore[arg-type]
            )


class MockClient:
    """A minimal httpx.AsyncClient stand-in that returns preset responses."""

    def __init__(self, get_response: MockResponse | None = None, post_response: MockResponse | None = None):
        self._get_response = get_response
        self._post_response = post_response

    async def get(self, url, **kwargs):
        return self._get_response

    async def post(self, url, **kwargs):
        return self._post_response


# ---- brightdata -------------------------------------------------------------------------

async def test_brightdata_collector_parses_balance_and_pending(monkeypatch):
    resp = MockResponse({"balance": 456.78, "credit": 0, "prepayment": 0, "pending_costs": 12.34})
    client = MockClient(get_response=resp)
    result = await _balance(monkeypatch, "brightdata", client, "test-key")
    assert result["value"] == 456.78
    assert result["unit"] == "USD"
    assert "pending $12.34" in result["note"]


# ---- crustdata --------------------------------------------------------------------------

async def test_crustdata_collector_parses_credits_and_recurring(monkeypatch):
    resp = MockResponse({
        "account": {
            "credits": 5000.5,
            "recurring_credits": 2000,
            "recurring_credits_frequency": "monthly",
            "recurring_credits_refresh_date": "2026-09-01T00:00:00Z"
        }
    })
    client = MockClient(get_response=resp)
    result = await _balance(monkeypatch, "crustdata", client, "test-key")
    assert result["value"] == 5000.5
    assert result["unit"] == "credits"
    assert "recurring 2000 monthly" in result["note"]
    assert "2026-09-01" in result["note"]


# ---- akta -------------------------------------------------------------------------------

async def test_akta_collector_parses_credits_and_tier(monkeypatch):
    resp = MockResponse({
        "credit_balance": 9500.0,
        "balance_amount": 0.0,
        "currency": "USD",
        "package_type": "premium",
        "is_enterprise": False,
        "lifetime_consumed_credits": 100.0
    })
    client = MockClient(get_response=resp)
    result = await _balance(monkeypatch, "akta", client, "test-key")
    assert result["value"] == 9500.0
    assert result["unit"] == "credits"
    assert "tier premium" in result["note"]
    assert "(enterprise)" not in result["note"]
    assert "lifetime 100.0 used" in result["note"]


# ---- NO_BALANCE_API / BALANCE_ROUTES registration ---------------------------------------

async def test_olostep_balance(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_OLOSTEP", "test-key")
    collectors.get_settings.cache_clear()
    try:
        def probe(request):
            assert request.method == "GET"
            assert request.url.path == "/user/credits/info"
            assert request.headers["authorization"] == "Bearer test-key"
            return httpx.Response(200, json={
                "credits": 4321,
                "active_subscription": {"display_name": "Free"},
                "allow_usage": True,
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
            row = await collectors.provider_balance("olostep", client)
        assert row == {
            "provider": "olostep",
            "value": 4321,
            "unit": "credits",
            "note": "plan Free; usage allowed",
        }
    finally:
        collectors.get_settings.cache_clear()


async def test_firecrawl_balance_uses_free_credit_usage_endpoint(monkeypatch):
    def probe(request):
        assert str(request.url) == "https://api.firecrawl.dev/v2/team/credit-usage"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"success": True, "data": {
            "remainingCredits": 314, "billingPeriodEnd": "2026-10-28T00:00:00Z",
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        assert await _balance(monkeypatch, "firecrawl", client, "test-key") == {
            "value": 314, "unit": "credits",
            "note": "billing period ends 2026-10-28T00:00:00Z",
        }

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"success": True, "data": {"remainingCredits": None}})
    )) as client:
        _refused(await _balance(monkeypatch, "firecrawl", client, "test-key"), "remaining-credit")


async def test_linkup_balance_uses_free_credit_route_and_rejects_invalid_values(monkeypatch):
    def probe(request):
        assert str(request.url) == "https://api.linkup.so/v1/credits/balance"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"balance": 12.34})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        assert await _balance(monkeypatch, "linkup", client, "test-key") == {
            "value": 12.34, "unit": "USD", "note": "prepaid credit balance",
        }

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"balance": True})
    )) as client:
        _refused(await _balance(monkeypatch, "linkup", client, "test-key"), "valid USD balance")


async def test_scrapegraphai_balance(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_SCRAPEGRAPHAI", "test-key")
    collectors.get_settings.cache_clear()
    try:
        def probe(request):
            assert request.method == "GET"
            assert request.url == "https://v2-api.scrapegraphai.com/api/credits"
            assert request.headers["SGAI-APIKEY"] == "test-key"
            return httpx.Response(200, json={
                "remaining": 475,
                "used": 25,
                "plan": "Free Plan",
                "jobs": {
                    "crawl": {"used": 0, "limit": 1},
                    "monitor": {"used": 0, "limit": 1},
                },
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
            row = await collectors.provider_balance("scrapegraphai", client)
        assert row == {
            "provider": "scrapegraphai",
            "value": 475,
            "unit": "credits",
            "note": "plan Free Plan; used 25; crawl jobs 0/1; monitors 0/1",
        }
    finally:
        collectors.get_settings.cache_clear()


@pytest.mark.parametrize("remaining", [None, True, -1, float("nan")])
async def test_scrapegraphai_balance_rejects_uncertain_values(remaining, monkeypatch):
    def probe(_request):
        if isinstance(remaining, float) and math.isnan(remaining):
            return httpx.Response(200, content=b'{"remaining": NaN}')
        return httpx.Response(200, json={"remaining": remaining})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        _refused(await _balance(monkeypatch, "scrapegraphai", client, "test"), "remaining-credit")


def test_implemented_collectors_are_registered_and_do_not_overlap_absent_list():
    """A collector that parses a vendor must be on BALANCE_ROUTES, and a provider
    cannot be both 'we collect' and 'there is no balance API'."""
    for provider in ("aiark", "akta", "brightdata", "crustdata", "dropleads", "getleadsio", "prospeo", "wiza"):
        assert provider in collectors.BALANCE_ROUTES
        assert provider not in collectors.NO_BALANCE_API
    overlap = set(collectors.BALANCE_ROUTES.keys()) & set(collectors.NO_BALANCE_API.keys())
    assert not overlap, f"Providers in both maps: {overlap}"


def test_every_platform_key_has_a_balance_decision():
    """A new platform-key slot ships with a collector or a recorded reason there is none, so no
    provider's balance goes unwatched without anyone deciding it. Names are slot spellings
    (`fiber_ai`, not `fiber-ai`); a hyphenated entry would never match a sweep row."""
    slots = set(collectors.all_platform_providers())
    decided = set(collectors.BALANCE_ROUTES) | set(collectors.NO_BALANCE_API)
    assert not slots - decided, (
        f"add a collector to BALANCE_ROUTES or a reason to NO_BALANCE_API for: {sorted(slots - decided)}")
    assert not decided - slots, f"entries with no platform-key slot: {sorted(decided - slots)}"


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"success": True, "credits": {"totalAvailable": 94.6, "subscription": 0,
                                         "payg": 94.6, "usePayg": True}}, 94.6),
        ({"success": True, "credits": {"totalAvailable": 0}}, 0),
        ({"success": True, "credits": {"totalAvailable": -1}}, None),
        ({"success": True, "credits": {"totalAvailable": True}}, None),
        ({"success": False, "credits": {"totalAvailable": 10}}, None),
    ],
)
async def test_dropleads_balance_collector_uses_total_available(payload, expected, monkeypatch):
    def serve(request):
        assert request.url.path == "/api/v2/prime-db/credits/balance"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        row = await _balance(monkeypatch, "dropleads", upstream, "test-key")
    assert row["value"] == expected
    assert row["unit"] == "credits"


@pytest.mark.parametrize("remaining,expected", [(1987, 1987), (0, 0), (-1, None), (True, None)])
async def test_prospeo_balance_collector_uses_remaining_credits(remaining, expected, monkeypatch):
    def serve(request):
        assert request.url.path == "/account-information"
        assert request.headers["x-key"] == "test-key"
        return httpx.Response(200, json={
            "error": False,
            "response": {
                "current_plan": "STARTER",
                "remaining_credits": remaining,
                "used_credits": 13,
                "next_quota_renewal_date": "2026-10-16T00:00:00Z",
            },
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        if expected is None:
            _refused(await _balance(monkeypatch, "prospeo", upstream, "test-key"))
        else:
            row = await _balance(monkeypatch, "prospeo", upstream, "test-key")
            assert row["value"] == expected
            assert row["unit"] == "credits"
            assert "plan STARTER" in row["note"]


@pytest.mark.parametrize(
    "remaining,expected",
    [(15000, 15000), (0, 0), (15000.5, 15000.5), (-1, None), (True, None)],
)
async def test_aiark_balance_collector_uses_total(remaining, expected, monkeypatch):
    def serve(request):
        assert request.url.path == "/api/developer-portal/v1/payments/credits"
        assert request.headers["x-token"] == "test-key"
        return httpx.Response(200, json={"total": remaining})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        if expected is None:
            _refused(await _balance(monkeypatch, "aiark", upstream, "test-key"))
        else:
            row = await _balance(monkeypatch, "aiark", upstream, "test-key")
            assert row["value"] == expected
            assert row["unit"] == "credits"
            assert "roll over" in row["note"]


@pytest.mark.parametrize("remaining,expected", [(997, 997), (0, 0), (-1, None), (True, None)])
async def test_getleadsio_balance_collector_uses_fair_use_credits(remaining, expected, monkeypatch):
    def serve(request):
        assert request.url.path == "/api/v1/usage/fair-use"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"ok": True, "credits_remaining": remaining})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        if expected is None:
            _refused(await _balance(monkeypatch, "getleadsio", upstream, "test-key"))
        else:
            row = await _balance(monkeypatch, "getleadsio", upstream, "test-key")
            assert row["value"] == expected
            assert row["unit"] == "credits"
            assert "Live Leads wallet is not included" in row["note"]


@pytest.mark.parametrize('balance',[0,9.992])
async def test_trykitt_balance_is_usd(monkeypatch,kitt_on,balance):
    def reply(request):
        assert request.headers['x-api-key']=='TEST-KITT-KEY'
        assert request.url.path=='/credit'
        return httpx.Response(200,json={'credits':balance})
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        row=await collectors.provider_balance('trykitt',client)
    assert row['value']==balance and row['unit']=='USD'


# ---- ContactOut ----

async def test_contactout_pool_stats_are_informational_even_when_empty(contactout_platform):
    for extra in ({}, {"remaining": -5, "phone_remaining": 0, "search_remaining": 20}):
        usage = {
            "count": 10,
            "quota": 0,
            "phone_count": 20,
            "phone_quota": 0,
            "search_count": 30,
            "search_quota": 20,
        } | extra
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r, usage=usage: httpx.Response(200, json={"status_code": 200, "usage": usage})
            )
        ) as c:
            row = await collectors.provider_balance("contactout", c)
        snap = sweep.snapshot_from("contactout", row)
        assert not snap.error and snap.remaining is None
        assert "email: used=10, quota=0" in snap.note
        state = policy.latest_state(
            policy.default_policy("contactout", has_key=True), snap
        )
        assert state.confidence == "informational" and state.exhausted_until is None
        old = policy.latest_state(
            policy.default_policy("contactout", has_key=True),
            snap,
            now=utcnow_naive() + timedelta(hours=7),
        )
        assert old.health == "stale" and old.exhausted_until is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"status_code": 401},
        {"status_code": 200, "usage": {}},
        {"status_code": 200, "usage": {"count": True, "quota": 1}},
    ],
)
async def test_contactout_bad_stats_are_not_valid_observations(contactout_platform, payload, monkeypatch):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    ) as c:
        row = await collectors.provider_balance("contactout", c)
    assert row["value"] is None and not row.get("informational")
    assert "PLATFORM-TEST" not in str(row)
    assert sweep.snapshot_from("contactout", row).error


async def _serve_json(monkeypatch, provider, payload):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload))) as upstream:
        return await _balance(monkeypatch, provider, upstream, "test-key")


async def test_fiber_ai_sums_available_across_pools(monkeypatch):
    row = await _serve_json(monkeypatch, "fiber_ai", {"output": [
        {"available": 0, "used": 500, "max": 500, "usagePeriodResetsOn": "2126-01-01T00:00:00Z"},
        {"available": 9378, "used": 622, "max": 10000, "usagePeriodResetsOn": "2026-11-01T00:00:00Z"},
    ]})
    assert row["value"] == 9378
    assert "2 pool(s)" in row["note"]


@pytest.mark.parametrize("output", [[], [{"available": -1}], [{"available": True}]])
async def test_fiber_ai_rejects_uncertain_pools(output, monkeypatch):
    _refused(await _serve_json(monkeypatch, "fiber_ai", {"output": output}))


async def test_spyfu_spent_allowance_is_informational_not_empty(monkeypatch):
    row = await _serve_json(monkeypatch, "spyfu", {"baseUnits": 10000, "unitsUsed": 17114,
                                                "finalCost": 3.56, "requestCount": 40})
    assert row["informational"] is True and row["value"] == -7114
    snap = sweep.snapshot_from("spyfu", row)
    assert snap.confidence == "informational" and not snap.error and snap.remaining == -7114
    state = policy.latest_state(policy.default_policy("spyfu", has_key=True), snap)
    assert state.exhausted_until is None


async def test_spyfu_reports_units_left_under_allowance(monkeypatch):
    row = await _serve_json(monkeypatch, "spyfu", {"baseUnits": 10000, "unitsUsed": 2500})
    assert row["value"] == 7500 and not row.get("informational")


@pytest.mark.parametrize("payload,expected", [
    ({"ok": True, "daily": {"remaining": 400, "cap": 500},
      "monthly": {"remaining": 9000, "cap": 10000}, "binding": "daily"}, 400),
    ({"ok": True, "daily": {"remaining": -3, "cap": 500}}, 0),
    ({"ok": True, "monthly": {"remaining": 120, "cap": 10000}}, 120),
])
async def test_getleadsio_unlimited_plan_uses_tightest_fair_use_window(payload, expected, monkeypatch):
    row = await _serve_json(monkeypatch, "getleadsio", payload)
    assert row["value"] == expected
    assert row["unit"] == "rows (fair-use)"


@pytest.mark.parametrize("payload", [
    {"ok": True}, {"ok": True, "daily": {"remaining": "lots"}}, {"ok": True, "credits_remaining": None},
])
async def test_getleadsio_rejects_payload_without_a_meter(payload, monkeypatch):
    _refused(await _serve_json(monkeypatch, "getleadsio", payload))


@pytest.mark.parametrize("provider,payload,value,unit", [
    ("anyapi", {"usd": 12.5}, 12.5, "USD"),
    ("queryingai", {"success": True, "remaining": 3.25, "postpaid": None}, 3.25, "credits"),
    ("queryingai", {"success": True, "remaining": 0, "postpaid": {"monthlyLimit": 100}}, 0, "credits"),
    ("cloro", {"remaining": 48210, "perCycle": 1562500,
                         "cycleResetsAt": "2026-08-10T17:35:27.000Z"}, 48210, "credits"),
    ("reapi", {"balance": 12500}, 12500, "credits"),
    ("piapi", {"data": {"account_id": "a", "equivalent_in_usd": 3.2}}, 3.2, "USD"),
    ("piapi", {"equivalent_in_usd": 0}, 0, "USD"),
    ("enrow", {"credits": 10007.5, "credits_breakdown": {}}, 10007.5, "credits"),
    ("filtrat", {"balance": 9981.0}, 9981.0, "credits"),
])
async def test_documented_balance_collectors(provider, payload, value, unit, monkeypatch):
    row = await _serve_json(monkeypatch, provider, payload)
    assert (row["value"], row["unit"]) == (value, unit)


@pytest.mark.parametrize("provider", ["anyapi", "reapi", "piapi",
                                        "enrow", "filtrat", "vaquill"])
@pytest.mark.parametrize("payload", [{}, {"usd": -1, "balance": -1, "equivalent_in_usd": -1,
                                        "credits": -1, "creditsRemaining": -1}])
async def test_documented_balance_collectors_reject_missing_or_negative(provider, payload, monkeypatch):
    _refused(await _serve_json(monkeypatch, provider, payload))


@pytest.fixture
def platform_env(monkeypatch):
    """Set env vars and drop the cached settings; the cache is dropped again afterwards."""
    def set_env(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        collectors.get_settings.cache_clear()
    yield set_env
    collectors.get_settings.cache_clear()


@pytest.mark.parametrize("provider,body,value", [
    ("cloro", {"remaining": -1200, "perCycle": 50000, "cycleResetsAt": "2026-11-01T00:00:00.000Z"}, -1200),
    ("firecrawl", {"success": True, "data": {"remainingCredits": -250.5}}, -250.5),
    ("hlrlookup", {"Status": "OK", "Credits": "-3.5"}, -3.5),
    ("firecrawl", {"success": True, "data": {"remainingCredits": 0}}, 0),
    ("upcell", {"endpointUsage": [], "creditBalance": "0"}, 0.0),
])
async def test_overdraft_vendors_read_negative_without_refusing_calls(platform_env, provider, body, value):
    platform_env(**{f"TREG_PLATFORM_KEY_{provider.upper()}": "test-key"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json=body))) as client:
        row = await collectors.provider_balance(provider, client)
    assert row["value"] == value and row["informational"] is True and row["overdrawn"] is True
    assert row["note"].endswith("informational: overdrawn, the vendor still serves and bills the overage")
    snap = sweep.snapshot_from(provider, row)
    assert snap.remaining == value and snap.confidence == "informational" and not snap.error
    state = policy.latest_state(policy.default_policy(provider, has_key=True), snap)
    assert state.exhausted_until is None and not state.is_exhausted()


def test_every_overdraft_vendor_has_a_refusal_signature():
    # An overdrawn reading never exhausts, so the vendor's refusal is the only thing that will.
    refusals = {
        "cloro": (403, '{"error": {"code": "INSUFFICIENT_CREDITS"}}'),
        "firecrawl": (402, '{"success": false, "error": "Insufficient credits"}'),
        "hlrlookup": (200, '{"results": [{"error": "INSUFFICIENT_CREDIT"}]}'),
        "upcell": (429, '{"code": 8, "message": "insufficient credits for data enrichment"}'),
    }
    assert set(refusals) == collectors.OVERDRAFT_SERVED
    for provider, (status, body) in refusals.items():
        assert signatures.classify(provider, status, body=body).kind in ("balance", "quota"), provider


async def test_openrouter_reads_credits_with_the_management_key(platform_env):
    platform_env(TREG_PLATFORM_KEY_OPENROUTER="inference-test-key",
                 TREG_PLATFORM_OPENROUTER_MANAGEMENT_KEY="management-test-key")

    def probe(request):
        assert str(request.url) == "https://openrouter.ai/api/v1/credits"
        assert request.headers["authorization"] == "Bearer management-test-key"
        return httpx.Response(200, json={"data": {"total_credits": 100.5, "total_usage": 25.75}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors.provider_balance("openrouter", client)
    assert (row["value"], row["unit"]) == (74.75, "USD")
    assert not sweep.snapshot_from("openrouter", row).error


async def test_openrouter_without_a_management_key_is_no_api_and_skips_request(platform_env):
    platform_env(TREG_PLATFORM_KEY_OPENROUTER="inference-test-key",
                 TREG_PLATFORM_OPENROUTER_MANAGEMENT_KEY="")
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _r: pytest.fail("the inference key must not be sent to /credits"))) as client:
        row = await collectors.provider_balance("openrouter", client)
    snap = sweep.snapshot_from("openrouter", row)
    assert snap.error == "no_balance_api" and snap.remaining is None


async def test_forager_balance_reads_the_free_current_user():
    def probe(request):
        assert str(request.url) == "https://api-v2.forager.ai/api/users/current/"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"accounts": [{"id": 1, "subscription": {
            "is_active": True, "credits_balance": "1502.00", "subscription_tier": {"name": "Starter"}}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors._forager(client, "test-key")
    assert row["value"] == 1502.0 and row["unit"] == "credits"
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"accounts": []}))) as client:
        with pytest.raises(ValueError, match="no credit balance"):
            await collectors._forager(client, "test-key")


async def test_computesdk_balance_reads_the_credit_and_what_running_sandboxes_hold():
    def probe(request):
        assert str(request.url) == "https://platform.computesdk.com/api/v1/billing/balance"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"balanceMicroUsd": 24_500_000, "heldMicroUsd": 170_000, "holds": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors._computesdk(client, "test-key")
    assert row["value"] == 24.5 and row["unit"] == "USD" and "$0.17" in row["note"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"balanceMicroUsd": None}))) as client:
        with pytest.raises(ValueError, match="no valid balance"):
            await collectors._computesdk(client, "test-key")


async def test_queryingai_uncapped_account_has_no_balance_to_exhaust(monkeypatch):
    row = await _serve_json(monkeypatch, "queryingai", {
        "success": True, "remaining": 0, "postpaid": {"monthlyLimit": None},
    })
    assert row["informational"] and row["value"] is None
