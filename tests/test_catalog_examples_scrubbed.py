"""A committed example answer holds nothing about the account that recorded it."""

import json

from scripts.catalog_example_scrub import PLACEHOLDERS, RULES, endpoint_id, scrub
from treg.domain.catalog.store import CATALOG_DIR, EXAMPLES_DIRNAME


def _members(node, path=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield path, key
            yield from _members(value, path + (key,))
    elif isinstance(node, list):
        for item in node:
            yield from _members(item, path)


def test_no_example_keeps_a_field_of_the_recording_account():
    kept = []
    for file in sorted((CATALOG_DIR / EXAMPLES_DIRNAME).glob("*.json")):
        doc = json.loads(file.read_text())
        if scrub(endpoint_id(file.name), doc) != doc:
            kept.append(f"{file.name}: differs from what scripts/catalog_example_scrub.py leaves")
        for path, key in _members(doc):
            if key == "remaining_before" or (key == "proxy" and path[-1:] in (("usage",), ("lines",))):
                kept.append(f"{file.name}: {'.'.join(path + (key,))}")
    assert not kept, "\n".join(kept)


def test_scrub_drops_the_listed_paths_and_leaves_the_answer():
    doc = {"data": {"rows": [1], "usage": {"cost": 2, "remaining_before": {"requests": 9},
                                           "lines": [{"units": 1, "proxy": "x"}]}}}
    assert scrub("crawl4ai.web.search", doc) == {"data": {"rows": [1], "usage": {"cost": 2, "lines": [{"units": 1}]}}}
    assert "remaining_before" in doc["data"]["usage"]
    assert scrub("unlisted.endpoint", doc) is doc


def test_an_account_answer_keeps_its_shape_and_loses_its_values():
    doc = {"plan_name": "Free Plan", "plan_searches_left": 247, "plan_monthly_price": 0.5,
           "plan_renewal_date": "2026-08-28", "account_status": "Active", "_scrubbed": True}
    once = scrub("serpapi.account.usage", doc)
    assert once == {"plan_name": "PLAN", "plan_searches_left": 100, "plan_monthly_price": 100.0,
                    "plan_renewal_date": "2026-01-01", "account_status": "Active", "_scrubbed": True}
    assert scrub("serpapi.account.usage", once) == once
    assert scrub("serpapi.web.search", doc) is doc


def test_every_endpoint_rule_names_a_committed_example():
    names = {endpoint_id(f.name) for f in (CATALOG_DIR / EXAMPLES_DIRNAME).glob("*.json")}
    providers = {name.split(".")[0] for name in names}
    assert not [key for key in {*RULES, *PLACEHOLDERS} if key not in names and key not in providers]


def test_saving_an_account_example_again_keeps_its_identifiers_masked():
    live = {"data": {"id": "u1", "username": "name", "email": "a@b.example",
                     "proxy": {"password": "pw", "groups": [{"name": "G1", "availableCount": 3}]},
                     "plan": {"id": "P1", "tier": "T1", "availableProxyGroups": {"G1": 3}}}}
    assert scrub("apify.account.usage", live) == {"data": {
        "id": "REDACTED", "username": "REDACTED", "email": "REDACTED",
        "proxy": {"password": "REDACTED", "groups": [{"name": "GROUP", "availableCount": 100}]},
        "plan": {"id": "PLAN", "tier": "TIER", "availableProxyGroups": {}}}}
