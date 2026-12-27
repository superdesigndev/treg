"""The Swarm: which rows treg's shared key may serve, and what may not be asked on it."""
from __future__ import annotations

import pytest

from treg.application.call import resolve
from treg.domain.catalog import store


def _rows():
    return {i: ep for i, ep in store.load().by_id.items() if ep["provider"] == "theswarm"}


def test_only_rows_about_the_key_owners_own_team_need_an_own_key():
    cat = store.load()
    assert {i for i, ep in _rows().items() if not cat.platform_eligible(ep)} == {
        "theswarm.people.network.search", "theswarm.account.usage"}


@pytest.mark.parametrize("endpoint, body", [
    ("theswarm.people.search", b'{"query": {"match_all": {}}, "in_network_only": true}'),
    ("theswarm.people.enrich", b'{"linkedin_names": ["a"], "fields": ["tags"]}'),
    ("theswarm.companies.enrich", b'{"linkedin_names": ["a"], "fields": ["tags"]}'),
])
def test_a_shared_key_call_cannot_ask_for_treg_teams_own_data(endpoint, body):
    with pytest.raises(resolve.ResolutionFailed):
        resolve._enforce_strict_body(_rows()[endpoint], body)


def test_a_mapping_is_checked_only_by_the_team_that_started_it():
    rows = _rows()
    made = rows["theswarm.people.network.map"]["resource_ownership"]["produces"]
    assert [p["kind"] for p in made] == ["network_mapping"]
    assert rows["theswarm.people.network.map.status"]["resource_ownership"]["requires"]["kind"] == "network_mapping"
