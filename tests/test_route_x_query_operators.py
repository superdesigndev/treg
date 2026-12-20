"""Routed X post search discloses posts that fail operators written inline in `q`."""

from __future__ import annotations

from datetime import UTC, datetime

from httpx import AsyncClient

from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog.routing import x_operators

from test_routing import _relay_by_provider


def _ts(day: str, hour: int = 12) -> int:
    return int(datetime.fromisoformat(f"{day}T{hour:02d}:00:00").replace(tzinfo=UTC).timestamp())


def _post(i: int, text: str, day: str, likes: int = 5, **extra) -> dict:
    return {"id": str(i), "text": text, "createdUtc": _ts(day), "likeCount": likes,
            "isReply": False, "retweetedPost": None, **extra}


def test_parse_reads_inline_operators_and_leaves_plain_queries_alone():
    assert [p for _, p in x_operators.parse('"machine learning"')["phrases"]] == ["machine learning"]
    assert x_operators.parse("rust lang") is None
    ops = x_operators.parse('"machine learning" since:2026-12-01 until:2026-12-03 min_faves:10 -filter:retweets')
    assert [v for _, v in ops["min_faves"]] == [10]
    assert ops["no_retweets"] is True
    assert [p for _, p in ops["phrases"]] == ["machine learning"]
    assert ops["unchecked"] == []


def test_check_counts_posts_outside_the_window_and_below_min_faves():
    posts = [_post(1, "machine learning a", "2026-12-02", 20),
             _post(2, "machine learning b", "2026-12-04", 20),
             _post(3, "machine learning c", "2026-12-02", 3),
             _post(4, "RT @someone machine learning", "2026-12-02", 30)]
    note = x_operators.check(
        '"machine learning" since:2026-12-01 until:2026-12-03 min_faves:10 -filter:retweets', posts)
    by = {o["operator"]: o["failing"] for o in note["operators"]}
    assert by == {"since:2026-12-01": 0, "until:2026-12-03": 1, "min_faves:10": 1,
                  "-filter:retweets": 1, '"machine learning"': 0}
    assert note["posts"] == 4 and note["failing"] == 3


def test_check_reads_tikhub_row_shape_and_leaves_article_links_unchecked():
    posts = [{"text": "deep learning", "created_at": "Thu Dec 03 12:22:00 +0000 2026", "favorites": 4},
             {"text": "https://x.com/i/article/123", "created_at": "Tue Dec 01 12:22:00 +0000 2026",
              "favorites": 4}]
    note = x_operators.check('"machine learning" until:2026-12-03', posts)
    by = {o["operator"]: o for o in note["operators"]}
    assert by["until:2026-12-03"]["failing"] == 1
    assert by['"machine learning"'] == {"operator": '"machine learning"', "failing": 1, "unchecked": 1}


def test_a_date_no_calendar_holds_is_unchecked_not_an_error():
    posts = [{"text": "a", "created_at": 1.7e18}, {"text": "b", "created_at": 10 ** 30}]
    note = x_operators.check("since:2026-12-01", posts)
    assert note["operators"] == [{"operator": "since:2026-12-01", "failing": 0, "unchecked": 2}]


def test_boolean_queries_do_not_judge_quoted_phrases():
    note = x_operators.check('("a b" OR "c d") until:2026-12-03', [_post(1, "zz", "2026-12-01")])
    assert note["operators"] == []
    assert '"a b"' in note["unchecked"] and "until:2026-12-03" in note["unchecked"]


def test_boolean_queries_do_not_judge_branch_local_operators():
    note = x_operators.check("min_faves:100 OR min_faves:1", [_post(1, "a", "2026-12-01", 5)])
    assert note["failing"] == 0 and note["operators"] == []
    assert {"min_faves:100", "min_faves:1"} <= set(note["unchecked"])
    note = x_operators.check("cats OR dogs -filter:retweets", [_post(1, "RT @x cats", "2026-12-01")])
    assert note["operators"] == [] and "-filter:retweets" in note["unchecked"]
    # other operators without OR or parentheses still leave date checks judged
    note = x_operators.check("cats lang:ja until:2026-12-03", [_post(1, "cats", "2026-12-04")])
    assert [o["operator"] for o in note["operators"]] == ["until:2026-12-03"]


def test_quoted_phrases_keep_non_latin_characters():
    note = x_operators.check('"東京 AI"', [_post(1, "大阪 AI", "2026-12-01")])
    assert note["operators"] == [{"operator": '"東京 AI"', "failing": 1}]
    note = x_operators.check('"東京"', [_post(1, "大阪の天気", "2026-12-01"),
                                       _post(2, "東京タワー", "2026-12-01")])
    assert note["operators"] == [{"operator": '"東京"', "failing": 1}]
    note = x_operators.check('"привет мир"', [_post(1, "привет всем", "2026-12-01"),
                                             _post(2, "Привет, мир!", "2026-12-01")])
    assert note["operators"] == [{"operator": '"привет мир"', "failing": 1}]
    note = x_operators.check('"café"', [_post(1, "Cafe latte", "2026-12-01")])
    assert note["operators"] == [{"operator": '"café"', "failing": 0}]


async def test_routed_x_search_keeps_every_post_and_discloses_failing_operators(
    clients: AsyncClient, monkeypatch
):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ANYAPI", "PLATFORM-ANYAPI")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "anyapi")
    get_settings.cache_clear()
    items = [_post(1, "machine learning one", "2026-12-04"),
             _post(2, "machine learning two", "2026-12-04"),
             _post(3, "something else", "2026-12-04")]
    answer = {"output": {"data": {"items": items, "nextCursor": None}, "found": True},
              "provider": "AnyAPI", "costUsd": 0.0004}
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"anyapi": [(200, answer)]}, seen))
    r = await clients.post("/call/treg.x.search.posts",
                           json={"q": '"machine learning" since:2026-12-01 until:2026-12-03'})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["_treg"]["served_by"] == "anyapi.x.search.posts" and d["_treg"]["outcome"] == "hit"
    assert [p["id"] for p in d["output"]["posts"]] == ["1", "2", "3"], "every billed post reaches the caller"
    assert seen and seen[0][3]["query"] == '"machine learning" since:2026-12-01 until:2026-12-03', \
        "the caller's query is forwarded as written"
    note = d["_treg"]["query_operators"]
    assert note["posts"] == 3 and note["failing"] == 3
    assert {o["operator"]: o["failing"] for o in note["operators"]} == {
        "since:2026-12-01": 0, "until:2026-12-03": 3, '"machine learning"': 1}

    # a query with no inline operator gets no note
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"anyapi": [(200, answer)]}, []))
    r2 = await clients.post("/call/treg.x.search.posts", json={"q": "machine learning"})
    assert r2.status_code == 200, r2.text
    assert "query_operators" not in r2.json()["_treg"]
    get_settings.cache_clear()


def test_operator_like_text_inside_quotes_is_literal():
    note = x_operators.check('"using min_faves:100 today"',
                             [_post(1, "using min_faves:100 today", "2026-12-01", 0)])
    assert note["operators"] == [{"operator": '"using min_faves:100 today"', "failing": 0}]
    note = x_operators.check('"cats OR dogs" min_faves:5', [_post(1, "cats or dogs", "2026-12-01", 9)])
    assert [o["operator"] for o in note["operators"]] == ["min_faves:5", '"cats OR dogs"']
