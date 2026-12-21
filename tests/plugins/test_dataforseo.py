import pytest

from treg.domain.plugins import Request, dataforseo


def _req(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


@pytest.mark.parametrize(("body", "items"), [
    ([{"app_id": "a", "limit": 10}], 10), ([{"app_id": "a", "limit": 300}], 300),
    ([{"app_id": "a", "limit": "300"}], 300), ([{"app_id": "a"}], 100), ([{"limit": None}], 100),
    ([{"limit": 0}], 1000), ([{"limit": -3}], 1000), ([{"limit": True}], 1000),
    ([{"limit": 2.5}], 1000), ([{"limit": "many"}], 1000), ([{"limit": 5000}], 1000),
    ([{"limit": 10**310}], 1000), ([{"limit": "9" * 310}], 1000), ([{"limit": "9" * 5000}], 1000),
    ([{"limit": 10}, {"limit": 900}], 10), ({"limit": 40}, 40), ([], 100), (None, 100), ("x", 100),
])
def test_limit_held_reads_the_limit_of_the_first_task(body, items):
    assert dataforseo.limit_held(_req(body)) == items


@pytest.mark.parametrize(("body", "reviews"), [
    ([{"domain": "d"}], 20), ([{"domain": "d", "depth": 20}], 20), ([{"depth": 21}], 40),
    ([{"depth": 40}], 40), ([{"depth": 100}], 100), ([{"depth": 200}], 200), ([{"depth": "100"}], 100),
    ([{"depth": 100, "priority": 2}], 200), ([{"depth": 100, "priority": 1}], 100),
    ([{"depth": 0}], 200), ([{"depth": 201}], 200), ([{"depth": 10**310}], 200), ([{"depth": "9" * 310}], 200), ([{"depth": "deep"}], 200), ([{"depth": False}], 200),
    ([{"depth": 100}] * 6, 600), ([{"depth": 20}, {"depth": 45, "priority": 2}], 140),
    ({"depth": 60}, 60), ([], 20), (None, 20),
])
def test_reviews_held_rounds_each_task_up_to_blocks_of_twenty(body, reviews):
    assert dataforseo.reviews_held(_req(body)) == reviews
