"""How `store.search` reads the catalog: it runs on the event loop and holds every other request
while it does, so one query's cost follows its different words, not its length, and the fast scan
answers exactly what reading every row word by word would."""
from __future__ import annotations

import pytest

from treg.domain.catalog import store

QUERIES = [
    "job postings",
    "tiktok comments",
    "exa search",                                  # a short provider name: whole words only
    "people data labs company enrichment",         # a named provider: stems too
    "geo web",                                     # short words that start longer ones
    "抖音 视频",                                    # CJK matches anywhere in a word
    "the of k l",                                  # nothing but function words and letters
    "tikhub.douyin-web-fetch-user-profile tikhub.douyin-web-fetch-user-post-videos",
]


def _row_by_row(needles: list[str], cat: store.Catalog) -> list[int]:
    return [max((w for w, text in fields if any(needle in text for needle in needles)), default=0)
            for _, fields in store._search_fields(cat)]


@pytest.mark.parametrize("stems", [False, True])
@pytest.mark.parametrize("query", QUERIES)
def test_the_scan_weighs_every_row_as_reading_it_would(monkeypatch, query, stems):
    cat = store.load()
    fast = store._match(query, cat, stems)
    monkeypatch.setattr(store, "_weights", _row_by_row)
    assert store._match(query, cat, stems) == fast
    assert any(any(row) for row in fast[2])


def test_a_word_said_again_is_not_scanned_again(monkeypatch):
    """A list of tool ids pasted as a query repeats its providers' and verbs' words."""
    cat, scanned = store.load(), []
    weights = store._weights
    monkeypatch.setattr(store, "_weights", lambda needles, cat: scanned.append(needles) or weights(needles, cat))
    store.rank_band("comments videos " * 40, cat, 10)
    assert len(scanned) == 2


def test_a_page_cut_inside_a_tie_scans_the_catalog_once(monkeypatch):
    cat, passes = store.load(), []
    match = store._match
    monkeypatch.setattr(store, "_match", lambda *a, **k: passes.append(a) or match(*a, **k))
    rows, total, _ = store.rank_band("comments", cat, 1)
    assert total > 1 and rows
    assert len(passes) == 1
