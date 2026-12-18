"""Every `/call/` refusal leaves a CallRecord stamped `refused_by` — the funnel's early friction.

Before this, a call treg refused BEFORE the relay fell into two buckets: money refusals were
audited (but indistinguishable from a provider's own 402), and everything earlier — bad token,
unknown tool, ACL, deny rule — left no row at all. The 2026-08-12 Hunter incident is the motivating
case: 309 pre-relay refusals read as "Hunter is failing" until the rows were re-derived from
`duration_ms IS NULL`. `refused_by` makes that distinction a column instead of a forensic exercise.
"""

from __future__ import annotations

from httpx import AsyncClient
import pytest
from sqlmodel import select

from treg import api as A
from treg.application.call import resolve, service as call_service
from treg.infra.upstream.relay import relay as upstream_relay
from treg import audit
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import CallRecord


async def _rows() -> list[CallRecord]:
    await audit.drain()  # flush the fire-and-forget writes before reading
    async with session_maker() as db:
        return (await db.execute(select(CallRecord).order_by(CallRecord.id))).scalars().all()


async def _make_echo_tool(clients: AsyncClient, name: str = "echo-tool") -> None:
    s = await clients.post("/secrets", json={"name": f"k-{name}", "value": "sek"})
    await clients.post("/tools", json={"name": name, "base_url": "http://upstream",
                                       "secret_id": s.json()["id"]})


async def test_unknown_tool_is_recorded_as_a_resolution_refusal(clients: AsyncClient):
    """The pre-refused_by blind spot: a 404 for a tool nobody registered raised before the
    handler's own audit and vanished. The fallback in the exception handler records it."""
    r = await clients.get("/call/no-such-tool/whatever")
    assert r.status_code == 404
    (rec,) = await _rows()
    assert rec.refused_by == "resolution"
    assert rec.tool_name == "no-such-tool"
    assert rec.user_email == "tim@superdesign.dev"  # identity was known — the token was fine
    assert rec.org_id is not None


async def test_catalog_shaped_miss_suggests_the_orgs_own_tool_and_is_audited(
    clients: AsyncClient,
):
    await _make_echo_tool(clients, "google-analytics")

    plain = await clients.get("/call/google-analytics.unknown/reports")
    assert plain.status_code == 404, plain.text
    assert plain.json()["detail"] == {
        "error": "no tool 'google-analytics.unknown' in this org",
        "hint": "your org has tool 'google-analytics' — call /call/google-analytics/<path>",
        "did_you_mean": ["google-analytics"],
    }

    # This is a real catalog id, so the named miss falls through to the marketplace ladder. The
    # manually registered own tool is on another host and has no provider-attributed credential,
    # making the ladder dead-end; that must not erase the own-tool route discovered on the first miss.
    response = await clients.post(
        "/call/google-analytics.report", params={"property_id": "123456789"})

    assert response.status_code == 404, response.text
    detail = response.json()["detail"]
    assert detail["hint"] == (
        "your org has tool 'google-analytics' — call /call/google-analytics/<path>")
    assert detail["did_you_mean"] == ["google-analytics"]
    records = await _rows()
    assert [record.refused_by for record in records] == ["resolution", "resolution"]
    assert [record.tool_name for record in records] == [
        "google-analytics.unknown", "google-analytics.report"]


async def test_bad_token_is_recorded_anonymously_as_an_auth_refusal(clients: AsyncClient):
    """No Caller ever existed, so the row cannot say who — but an anonymous row is still the
    fact that someone knocked with a dead token, which zero rows could never say."""
    r = await clients.get("/call/echo-tool/echo", headers={"X-Treg-Token": "garbage"})
    assert r.status_code == 401
    (rec,) = await _rows()
    assert rec.refused_by == "auth"
    assert rec.org_id is None and rec.user_email == ""
    assert rec.api_key_prefix == "unrecognized"


async def test_a_refused_token_leaves_only_the_label_that_names_its_owner(clients: AsyncClient):
    """A dead treg key keeps the `safe_prefix` its key row shows, and a signed one the user and
    team it names; the secret part of either never reaches the row, and no token leaves none."""
    from treg.domain.identity import session as identity_session

    managed = "treg_" + "x" * 40
    signed = identity_session.make_identity(987654, 3, org="gone-team")
    for token in (managed, signed):
        r = await clients.get("/call/echo-tool/echo", headers={"X-Treg-Token": token})
        assert r.status_code == 401
    clients.headers.pop("X-Treg-Token", None)
    clients.cookies.clear()
    r = await clients.get("/call/echo-tool/echo")
    assert r.status_code == 401
    rows = await _rows()
    assert [row.api_key_prefix for row in rows] == ["treg_xxxxxxx", "uid:987654 org:gone-team", None]
    assert all(row.org_id is None and row.refused_by == "auth" for row in rows)
    assert not any(signed.split(".", 1)[1] in (row.api_key_prefix or "") for row in rows)


async def test_retired_catalog_call_is_actionable_audited_and_does_not_shadow_an_own_tool(
    clients: AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    endpoint = "tikhub.x.linkedin-web-search-people"
    await clients.post("/secrets", json={"name": "tikhub", "value": "provider-key"})

    relayed = False

    async def unexpected_relay(*args, **kwargs):
        nonlocal relayed
        relayed = True
        pytest.fail("a retired catalog row reached the upstream relay")

    real_relay = upstream_relay
    monkeypatch.setattr(call_service, "relay", unexpected_relay)
    response = await clients.get(f"/call/{endpoint}")
    assert response.status_code == 410, response.text
    assert response.headers["X-Treg-Error"] == "1"
    assert "collapsed" in response.json()["detail"]
    # 41 of the 50 retirements have no same-provider successor, so `superseded_by` is silent and a
    # cross-provider sibling is the only migration path left. This is the exact endpoint the org in
    # the report was calling, and the alternative is the one the capability rescue restored.
    assert "another provider serves linkedin.search.people:" in response.json()["detail"]
    assert "justoneapi.linkedin-search-user-v1" in response.json()["detail"]
    assert not relayed
    (record,) = await _rows()
    assert record.status_code == 410
    assert record.tool_name == endpoint
    assert record.refused_by == "retired"

    moved = "tikhub.x.linkedin-web-search-jobs"
    replacement = "tikhub.x.linkedin-web-v2-search-jobs"
    moved_response = await clients.get(f"/call/{moved}")
    assert moved_response.status_code == 410
    assert replacement in moved_response.json()["detail"]
    assert [row.refused_by for row in await _rows()] == ["retired", "retired"]

    access = await clients.get(f"/catalog/endpoints/{endpoint}/access")
    assert access.status_code == 410

    # Tier 1 remains authoritative: a team can deliberately register this exact name, and the
    # initial own-tool resolution succeeds before catalog fallback or its retirement gate exists.
    monkeypatch.setattr(call_service, "relay", real_relay)
    secret = (await clients.post("/secrets", json={"name": "own", "value": "own-key"})).json()
    created = await clients.post("/tools", json={
        "name": endpoint, "base_url": "http://upstream", "secret_id": secret["id"],
    })
    assert created.status_code == 200, created.text
    own = await clients.get(f"/call/{endpoint}")
    assert own.status_code == 200, own.text
    assert own.json()["auth"] == "Bearer own-key"


async def test_a_credential_dead_end_names_a_sibling_treg_can_already_serve(
    clients: AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """The 2026-08-19 report's worst refusal: one org spent 268 calls on
    `meta-ad-library.meta-ads.library.search`, which treg holds no key for, while
    `scrapecreators.…-search-ads` — the SAME capability, on a key treg already has — answered 192
    of 208 calls for fourteen other teams. The refusal knew the capability the whole time and never
    said so. Tier 3 must now name the sibling, and mark whether it is callable or needs a
    credential, so a dead end becomes a choice rather than a wall.
    """
    monkeypatch.setenv("TREG_PLATFORM_KEY_SCRAPECREATORS", "platform-scrapecreators-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "scrapecreators")
    A.get_settings.cache_clear()

    endpoint = "meta-ad-library.meta-ads.library.search"
    sibling = "scrapecreators.x.v1-facebook-adlibrary-search-ads"
    # Required params are validated before the ladder is walked, so send them: this test is about
    # the credential dead end, not about the missing-parameter refusal in front of it.
    query = {"ad_reached_countries": '["US"]', "fields": "id,page_name", "search_terms": "coffee"}

    response = await clients.get(f"/call/{endpoint}", params=query)
    assert response.status_code == 404, response.text
    detail = response.json()["detail"]
    # The original advice survives — the caller may still want their own Meta token.
    assert "no meta-ad-library credential in this org" in detail
    assert "treg connections connect --provider meta-ad-library" in detail
    # ...and the sibling is now offered, flagged as servable, so the caller can act immediately.
    assert "another provider serves meta-ads.library.search:" in detail
    assert sibling in detail
    assert "callable now on treg's key" in detail
    # It COMPARES, never routes: the refusal stands and nothing was silently substituted.
    (record,) = await _rows()
    assert record.status_code == 404 and record.refused_by == "resolution"
    assert record.tool_name == endpoint

    # A provider treg holds no key for is still worth naming, but must not claim to be callable.
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "")
    A.get_settings.cache_clear()
    unkeyed = (await clients.get(f"/call/{endpoint}", params=query)).json()["detail"]
    assert sibling in unkeyed
    assert "callable now on treg's key" not in unkeyed
    assert "needs your own scrapecreators credential" in unkeyed
    A.get_settings.cache_clear()


async def test_a_catalog_id_with_a_url_path_names_the_parameter_slots(clients: AsyncClient):
    """`treg call reapi.tasks.get tasks/<id>` is the own-tool shape applied to a catalog id. The old
    answer, "no tool 'reapi.tasks.get' in this org", described the wrong half of treg; the caller
    had the right id and only needed to know where the parameter goes."""
    r = await clients.get("/call/reapi.tasks.get/tasks/task_01")
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "catalog endpoint" in detail["error"]
    assert detail["parameters"] == ["id"]
    assert "--query" in detail["hint"]


def test_a_routed_alternative_is_callable_when_one_of_its_providers_is(monkeypatch: pytest.MonkeyPatch):
    """A routed row has no key of its own, so it is never said to need a "treg credential"."""
    asked = catalog_store.load().by_id["justoneapi.linkedin-search-user-v1"]
    for providers, offered in (("harvestapi", True), ("", False)):
        monkeypatch.setenv("TREG_PLATFORM_KEY_HARVESTAPI", "platform-harvestapi-key")
        monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", providers)
        A.get_settings.cache_clear()
        routed = [line for line in resolve._capability_alternatives(asked) if "treg.linkedin.search.people" in line]
        assert bool(routed) is offered
        assert all("callable now on treg's key" in line for line in routed)
    A.get_settings.cache_clear()
