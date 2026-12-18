"""An alias (`id_aliases.yaml`) is another name for one tool: every way in accepts it, and every
record, price and limit is the tool's own."""

import json

import pytest
import yaml
from httpx import AsyncClient, MockTransport

from scripts import catalog_ingest as ingest
from scripts import catalog_validate as validator
from tests.test_marketplace_call import (EP_CALL, EP_CALL_MICRO, _balance, _dropleads_response, _entries,
                                         _telemetry, platform_on)  # noqa: F401 - a fixture
from treg import api as A
from treg.config import get_settings
from treg.domain.catalog import schema
from treg.domain.catalog import store as catalog_store
from treg.domain.hub.manifest import ManifestError, _validate_uses
from treg.infra import org_endpoint_quota

ALIAS = "scrapecreators.x.v1-facebook-group"


def test_a_lookup_finds_the_row_by_either_id_and_iteration_lists_it_once():
    by_id = catalog_store.load().by_id
    assert by_id[ALIAS] is by_id.get(ALIAS) is by_id[EP_CALL]
    assert ALIAS in by_id and "scrapecreators.no-such-tool" not in by_id
    assert by_id.get("scrapecreators.no-such-tool") is None and by_id.get(None) is None
    with pytest.raises(KeyError):
        by_id["scrapecreators.no-such-tool"]
    assert ALIAS not in set(by_id) and len(list(by_id)) == len({ep["id"] for ep in by_id.values()})


def test_a_result_stored_under_a_former_id_is_read_by_the_tools_own_adapter():
    cat = catalog_store.load()
    former, tool = "diffbot.x.web-search", "diffbot.web-search"
    assert cat.adapters[former] is cat.adapters.get(former) is cat.adapters[tool]
    assert former in cat.adapters and former not in set(cat.adapters)
    assert ALIAS not in cat.adapters, "an alias of a tool with no adapter has none either"
    assert cat.id_of(former) == cat.id_of(tool) == tool and cat.id_of("no.such.tool") == "no.such.tool"
    assert sorted(cat.recorded_as([tool, "no.such.tool"])) == [tool, former, "no.such.tool"]


@pytest.mark.parametrize("surface", ["call", "catalog/call"])
async def test_a_call_by_alias_is_priced_limited_and_recorded_as_the_tool(
        clients: AsyncClient, monkeypatch, platform_on, surface):
    admitted, paths = [], []

    async def admit(org_id, endpoint_id):
        admitted.append(endpoint_id)
        return "allowed"

    def upstream(request):
        paths.append(request.url.path)
        return _dropleads_response(200, {"success": True, "credits_charged": 1, "name": "g"})
    monkeypatch.setattr(get_settings(), "org_endpoint_quota_enabled", True)
    monkeypatch.setattr(org_endpoint_quota, "admit", admit)
    seen = []
    async with AsyncClient(transport=MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        for i, tool in enumerate((EP_CALL, ALIAS)):
            before = await _balance(clients)
            # a different question each time, so the second is never an archive hit
            response = await clients.get(f"/{surface}/{tool}", params={"group_id": str(366190054572553 + i)})
            assert response.status_code == 200, response.text
            row = await _telemetry(clients)
            seen.append((before - await _balance(clients), row["tool_name"], row["endpoint_id"],
                         row["credential_tier"], [e.get("endpoint_id") for e in (await _entries(clients))[:2]]))
    assert seen[0] == seen[1]
    assert seen[1][:3] == (EP_CALL_MICRO, EP_CALL, EP_CALL)
    assert admitted == [EP_CALL, EP_CALL] and len(set(paths)) == 1


async def test_a_team_tool_named_like_an_alias_still_wins(clients: AsyncClient):
    sid = (await clients.post("/secrets", json={"name": "own-key", "value": "OWN"})).json()["id"]
    await clients.post("/tools", json={"name": ALIAS, "base_url": "http://upstream", "secret_id": sid})
    response = await clients.get(f"/call/{ALIAS}?group_id=1")
    assert response.status_code == 200 and response.json()["auth"] == "Bearer OWN"


async def test_catalog_get_by_alias_answers_as_the_tool(clients: AsyncClient):
    by_id = (await clients.get(f"/catalog/endpoints/{EP_CALL}")).json()
    by_alias = (await clients.get(f"/catalog/endpoints/{ALIAS}")).json()
    assert by_alias["endpoint"]["id"] == EP_CALL
    for answer in (by_id, by_alias):
        answer.pop("observed_pending", None)   # whether the stats read has finished, not the tool's
    assert by_alias == by_id
    assert (await clients.get(f"/catalog/examples/{ALIAS}")).content == (
        await clients.get(f"/catalog/examples/{EP_CALL}")).content
    text = {"Accept": "text/plain"}
    assert (await clients.get(f"/catalog/endpoints/{ALIAS}", headers=text)).text == (
        await clients.get(f"/catalog/endpoints/{EP_CALL}", headers=text)).text


async def test_search_never_shows_an_alias(clients: AsyncClient):
    out = (await clients.get("/catalog/search", params={"q": "facebook group", "limit": 100})).json()
    ids = [r["id"] for r in out["results"]]
    assert EP_CALL in ids and ALIAS not in ids


def test_a_hub_recipe_may_name_a_tool_by_alias():
    by_id = catalog_store.load().by_id
    assert _validate_uses([ALIAS], by_id, set(), frozenset()) == [ALIAS]
    with pytest.raises(ManifestError):
        _validate_uses(["scrapecreators.no-such-tool"], by_id, set(), frozenset())


@pytest.mark.parametrize(("aliases", "says"), [
    ({"example.two": "example.one"}, "example.two is already a tool's id"),
    ({"example.old": "example.gone"}, "example.old names no tool: example.gone"),
])
def test_a_bad_alias_fails_the_load(tmp_path, aliases, says):
    (tmp_path / "example.yaml").write_text(yaml.safe_dump({"provider": "example", "endpoints": [
        {"id": f"example.{n}", "platform": "web", "method": "GET", "path": f"/{n}", "summary": n,
         "tier": "core", "added": "2026-08-01"} for n in ("one", "two")]}))
    assert set(catalog_store.load(directory=tmp_path).by_id) == {"example.one", "example.two"}
    (tmp_path / "id_aliases.yaml").write_text(json.dumps({"aliases": aliases}))
    with pytest.raises(schema.CatalogSchemaError, match=says):
        catalog_store.load(directory=tmp_path)


def test_the_validator_refuses_a_new_id_with_the_tier_marker():
    rows = {
        "example.x.kept": {"capability": ""},
        "example.x.user.profile": {"capability": "x.user.profile"},
        "example.x.user.profile.by_id": {"capability": "x.user.profile"},
    }
    errors: list[str] = []
    validator.check_ids(rows, {"example.kept": "example.x.kept"}, errors)
    assert errors == []
    validator.check_ids(rows | {"example.x.twitter-user": {"capability": "x.user.profile"}},
                        {"example.kept": "example.x.kept", "other.kept": "example.x.kept"}, errors)
    assert len(errors) == 2
    assert "other.kept" in errors[0] and "another provider" in errors[0]
    assert "'example.twitter-user'" in errors[1]


def test_ingest_keeps_a_listed_marked_id_and_marks_no_new_one(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CATALOG", tmp_path)
    listed = tmp_path / "example.extended.yaml"
    listed.write_text("provider: example\nendpoints:\n- id: example.x.v1-old\n")
    assert ingest.slug_id("example", "/v1/old") == "example.x.v1-old"
    assert ingest.slug_id("example", "/v1/new") == "example.v1-new"
    assert ingest.slug_id("unlisted", "/v1/new") == "unlisted.v1-new"
