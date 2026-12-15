"""Output experiments (application.output_experiments): who is dealt, into which arm, from what
config, and that the CLI and MCP name the same arms for one person without reading anything."""
from __future__ import annotations

import json
import logging
from collections import Counter

import pytest

from conftest import OUTPUT_AA as AA, verified_signup
from test_catalog_find import _abstain
from test_cli_discovery_analytics import CLI
from test_mcp_catalog_get_analytics import CHILD_ID, _get, _tool
from test_mcp_directory import paired_mcp_session
from treg import mcp
from treg.api import app
from treg.application import output_experiments as ox
from treg.config import get_settings
from treg.domain.identity import api_keys, mcp_oauth, session
from treg.infra import judge as judge_infra

QUERY = "find work email"


@pytest.fixture
async def account(clients):
    response = await verified_signup(clients, json={"email": "output-experiments@example.test"})
    assert response.is_success, response.text
    return response.json()


def _config(monkeypatch, value) -> None:
    monkeypatch.setattr(get_settings(), "output_experiments", value if isinstance(value, str) else json.dumps(value))


class _SettledObservations:
    """Every endpoint measured and nothing still being read, the same on every read."""

    @staticmethod
    def _of(endpoint_ids) -> dict:
        return {i: {"samples": 40, "decided": 40, "ok_rate": 0.95, "p50_ms": 800, "p95_ms": 2400,
                    "last_ok_days": 0, "hit_rate": 0.6, "hit_samples": 30} for i in endpoint_ids}

    async def get_many(self, endpoint_ids) -> dict:
        return self._of(endpoint_ids)

    def peek_many(self, endpoint_ids) -> dict:
        return self._of(endpoint_ids)

    def pending(self, endpoint_ids) -> bool:
        return False

    async def routed_costs(self, endpoint_ids) -> dict:
        return {}


def _shares(arms: list[str]) -> dict[str, float]:
    return {arm: n / len(arms) for arm, n in Counter(arms).items()}


def test_no_config_deals_no_arms(monkeypatch):
    _config(monkeypatch, "")
    assert ox.running() == () and ox.arms(session.make_identity(1)) == {}


def test_the_deal_is_deterministic_and_follows_the_weights(monkeypatch):
    _config(monkeypatch, AA)
    tokens = [session.make_identity(uid) for uid in range(4000)]
    first = [ox.arms(t)["aa"] for t in tokens]
    assert first == [ox.arms(t)["aa"] for t in tokens]
    assert 0.46 < _shares(first)["a"] < 0.54

    _config(monkeypatch, {"aa": {"arms": {"a": 90, "b": 10}, "salt": "aa-test"}})
    assert 0.07 < _shares([ox.arms(t)["aa"] for t in tokens])["b"] < 0.13
    _config(monkeypatch, {"aa": {"arms": {"a": 0, "b": 100}, "salt": "aa-test"}})
    assert {ox.arms(t)["aa"] for t in tokens} == {"b"}

    _config(monkeypatch, {"aa": {"arms": {"a": 50, "b": 50}, "salt": "another"}})
    assert [ox.arms(t)["aa"] for t in tokens] != first                 # a new salt re-deals


def test_factors_with_their_own_salts_cross_independently(monkeypatch):
    monkeypatch.setitem(ox.FACTORS, "zz", ("x", "y"))
    _config(monkeypatch, {"aa": {"arms": {"a": 50, "b": 50}, "salt": "s1"},
                          "zz": {"arms": {"x": 50, "y": 50}, "salt": "s2"}})
    cells = [tuple(ox.arms(session.make_identity(uid)).values()) for uid in range(4000)]
    assert set(cells) == {("a", "x"), ("a", "y"), ("b", "x"), ("b", "y")}
    assert all(0.21 < share < 0.29 for share in _shares(cells).values())


def test_a_disabled_factor_deals_nothing(monkeypatch):
    _config(monkeypatch, {"aa": {"arms": {"a": 50, "b": 50}, "salt": "s1", "enabled": False}})
    assert ox.running() == () and ox.arms(session.make_identity(1)) == {}


@pytest.mark.parametrize("value", [
    "{not json",
    "[]",
    {"bb": {"arms": {"a": 50, "b": 50}, "salt": "s"}},                         # a factor the code does not name
    {"aa": {"arms": {"a": 50, "c": 50}, "salt": "s"}},                         # an arm the code does not name
    {"aa": {"arms": {"a": 100}, "salt": "s"}},                                 # an arm missing
    {"aa": {"arms": {"a": 50, "b": 40}, "salt": "s"}},                         # weights not 100
    {"aa": {"arms": {"a": 50.0, "b": 50}, "salt": "s"}},
    {"aa": {"arms": {"a": True, "b": 99}, "salt": "s"}},
    {"aa": {"arms": {"a": 110, "b": -10}, "salt": "s"}},
    {"aa": {"arms": {"a": 50, "b": 50}}},                                      # no salt
    {"aa": {"arms": {"a": 50, "b": 50}, "salt": " "}},
    {"aa": {"arms": {"a": 50, "b": 50}, "salt": "s", "enabled": "yes"}},
    {"aa": {"arms": {"a": 50, "b": 50}, "salt": "s", "weight": 1}},           # an unknown key
])
def test_a_malformed_config_fails_closed_and_says_so_once(monkeypatch, caplog, value):
    _config(monkeypatch, value)
    with caplog.at_level(logging.ERROR, logger="treg.output_experiments"):
        assert ox.arms(session.make_identity(1)) == {} and ox.arms(session.make_identity(2)) == {}
    assert len(caplog.records) == 1 and "control output" in caplog.records[0].getMessage()


def test_factors_sharing_a_salt_fail_closed(monkeypatch):
    monkeypatch.setitem(ox.FACTORS, "zz", ("x", "y"))
    _config(monkeypatch, {"aa": {"arms": {"a": 50, "b": 50}, "salt": "same"},
                          "zz": {"arms": {"x": 50, "y": 50}, "salt": "same", "enabled": False}})
    assert ox.running() == ()


def test_every_signed_token_of_one_person_is_one_unit(monkeypatch):
    """An identity token, a team's Default key and MCP OAuth access tokens (each refresh a new one)
    all name the same user id, so they are one unit; a hash-backed key is dealt by itself."""
    _config(monkeypatch, AA)
    uid, org_id = 41, 7
    tokens = [
        session.make_identity(uid),
        session.make_identity(uid, org="acme", key_generation=1, scope=session.TEAM_SCOPE),
        mcp_oauth.make_access_token(user_id=uid, org_id=org_id, audience=mcp_oauth.mcp_resource_url("v1")),
        mcp_oauth.make_access_token(user_id=uid, org_id=org_id, audience=mcp_oauth.mcp_resource_url("v1"),
                                    scope="treg:catalog"),
        mcp_oauth.make_access_token(user_id=uid, org_id=org_id, audience=mcp_oauth.mcp_resource_url("v2")),
    ]
    assert {ox.unit_of(t) for t in tokens} == {f"user:{uid}"}
    managed = f"{api_keys.MANAGED_PREFIX}not-a-signed-token"   # a hash-backed key's shape
    assert ox.unit_of(managed).startswith("token:") and ox.unit_of(managed) == ox.unit_of(managed)
    assert ox.unit_of("") is None and ox.arms("") == {}

    # a population, so a coincidence of arms cannot pass for one unit
    for uid in range(200):
        access_token = mcp_oauth.make_access_token(user_id=uid, org_id=org_id, audience=mcp_oauth.mcp_resource_url("v1"))
        assert ox.arms(session.make_identity(uid)) == ox.arms(access_token)


async def test_one_person_has_the_same_arms_on_the_cli_and_mcp(account, clients, monkeypatch, posthog_events):
    _config(monkeypatch, AA)
    monkeypatch.setattr(get_settings(), "search_experiment", "v2")
    monkeypatch.setattr(get_settings(), "typesafe_api_key", "test-key")
    monkeypatch.setattr(judge_infra, "judge", _abstain)
    expected = ox.Factor("aa", (("a", 50), ("b", 50)), "aa-test", True).arm(f"user:{account['id']}")
    cli = CLI | {"X-Treg-Token": session.make_identity(account["id"]), "X-Treg-Org": account["org"], "X-Treg-View": "1"}
    assert (await clients.get("/catalog/search", params={"q": QUERY, "engine": "agent"}, headers=cli)).is_success
    assert (await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=cli)).is_success
    access_token = mcp_oauth.make_access_token(user_id=account["id"], org_id=account["org_id"],
                                        audience=mcp_oauth.mcp_resource_url("v1"), scope="treg:catalog")
    async with paired_mcp_session() as client:
        await _tool(client, "/mcp/", access_token, "catalog_search", {"query": QUERY}, modern=True)
        await _get(client, access_token, CHILD_ID, modern=True)

    events = [e for name in ("catalog_search_called", "catalog_get_called") for e in await posthog_events(name)]
    assert sorted(e["properties"]["source"] for e in events) == ["cli", "cli", "mcp", "mcp"]
    assert {e["properties"]["exp_aa"] for e in events} == {expected}


async def test_an_anonymous_caller_is_in_no_experiment(clients, monkeypatch, posthog_events):
    _config(monkeypatch, AA)
    clients.headers.pop("X-Treg-Token", None)
    assert (await clients.get("/catalog/search", params={"q": QUERY}, headers=CLI | {"X-Treg-View": "1"})).is_success
    (captured,) = await posthog_events("catalog_search_called")
    assert not any(key.startswith("exp_") for key in captured["properties"])


async def test_the_python_cli_renders_its_own_text_so_it_is_in_no_experiment(clients, monkeypatch, posthog_events):
    _config(monkeypatch, AA)
    assert ox.arms(clients.headers["X-Treg-Token"])
    for view in ({}, {"X-Treg-View": "1"}):
        assert (await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=CLI | view)).is_success
    python, binary = await posthog_events("catalog_get_called")
    assert not any(key.startswith("exp_") for key in python["properties"])
    assert binary["properties"]["exp_aa"] == ox.arms(clients.headers["X-Treg-Token"])["aa"]


@pytest.mark.parametrize("surface", ["cli", "mcp"])
async def test_the_aa_arms_see_the_same_output(account, clients, monkeypatch, surface):
    token = session.make_identity(account["id"])
    cli = CLI | {"X-Treg-Token": token, "X-Treg-Org": account["org"], "X-Treg-View": "1"}

    async def answers() -> list:
        if surface == "cli":
            return [(await clients.get("/catalog/search", params={"q": QUERY}, headers=cli)).json(),
                    (await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=cli)).json()]
        async with paired_mcp_session() as client:
            return [(await _tool(client, "/mcp/", token, "catalog_search", {"query": QUERY}, modern=True))[0],
                    (await _get(client, token, CHILD_ID, modern=True))[0]]

    observations = _SettledObservations()
    monkeypatch.setattr(app.state, "endpoint_observation_reader", observations)
    monkeypatch.setattr(mcp, "_endpoint_observation_reader", observations)
    seen = []
    for arms in ({"a": 100, "b": 0}, {"a": 0, "b": 100}):
        _config(monkeypatch, {"aa": {"arms": arms, "salt": "aa-test"}})
        assert ox.arms(token) == {"aa": "a" if arms["a"] else "b"}
        seen.append(await answers())
    assert seen[0] == seen[1] and all(seen[0])
    if surface == "cli":
        assert all(answer["text"] for answer in seen[0])
