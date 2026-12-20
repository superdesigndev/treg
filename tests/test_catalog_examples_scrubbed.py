"""A committed example answer holds nothing about the account that recorded it."""

import json

from scripts.catalog_example_scrub import scrub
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
        if scrub(file.name, doc) != doc:
            kept.append(f"{file.name}: a field scripts/catalog_example_scrub.py removes")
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
