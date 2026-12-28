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
    assert dataforseo.limit_held(_req(body)) == {"units": items, "base": 1}


@pytest.mark.parametrize(("clickstream", "times"), [(True, 2), ("true", 2), (False, 1), ("false", 1), (None, 1)])
def test_clickstream_data_doubles_the_items_and_the_base(clickstream, times):
    task = {"limit": 40, "include_clickstream_data": clickstream}
    assert dataforseo.limit_held(_req([task])) == {"units": 40 * times, "base": times}


@pytest.mark.parametrize(("task", "items"), [({}, 700), ({"limit": 10}, 10), ({"limit": 5000}, 1000)])
def test_ideas_held_defaults_to_700(task, items):
    assert dataforseo.ideas_held(_req([task])) == {"units": items, "base": 1}


@pytest.mark.parametrize(("task", "items"), [
    ({}, 9), ({"depth": 0}, 1), ({"depth": 2}, 73), ({"depth": "2"}, 73), ({"depth": 3}, 100),
    ({"depth": 4, "limit": 1000}, 1000), ({"depth": 3, "limit": 1000}, 585), ({"limit": 5}, 5),
    ({"depth": 9, "limit": 1000}, 1000), ({"depth": [1], "limit": 1000}, 1000),
])
def test_related_held_is_the_smaller_of_depth_and_limit(task, items):
    assert dataforseo.related_held(_req([task])) == {"units": items, "base": 1}


@pytest.mark.parametrize(("task", "domains"), [
    ({}, 100), ({"limit": 4446}, 4446), ({"limit": 10_000}, 10_000), ({"limit": 10_001}, 10_000),
])
def test_domains_held_takes_up_to_10000(task, domains):
    assert dataforseo.domains_held(_req([task])) == domains


@pytest.mark.parametrize(("task", "held"), [
    ({"keywords": ["a", "b", "c"]}, {"units": 3, "base": 1}), ({"keywords": []}, {"units": 1, "base": 1}),
    ({}, {"units": 1, "base": 1}), ({"keywords": "a"}, {"units": 1, "base": 1}),
    ({"keywords": ["a", "b"], "include_clickstream_data": True}, {"units": 4, "base": 2}),
])
def test_keywords_held_counts_the_keywords_sent(task, held):
    assert dataforseo.keywords_held(_req([task])) == held


@pytest.mark.parametrize(("body", "pages"), [
    ([{"keyword": "tea"}], 1), ([{"depth": 10}], 1), ([{"depth": 11}], 2), ([{"depth": 100}], 10),
    ([{"depth": 999}], 20), ([{"depth": 100, "max_crawl_pages": 3}], 3),
    ([{"depth": 20, "max_crawl_pages": 7}], 2), ([{"max_crawl_pages": 4}], 4),
    ([{"keyword": "site:example.com tea"}], 5), ([{"keyword": "tea SITE:example.com", "depth": 100}], 50),
    ([{"keyword": "site:a.com intitle:tea"}], 5), ([{"keyword": "website: tea"}], 1),
    ([{"keyword": "offsite:tea"}], 1), ([{"keyword": 7}], 1),
    ([{"calculate_rectangles": True, "load_async_ai_overview": True, "people_also_ask_click_depth": 2}], 4),
    ([{"calculate_rectangles": False, "load_async_ai_overview": "false"}], 1),
    ([{"keyword": "site:a.com", "load_async_ai_overview": True}], 6),
    ([{"depth": 20, "priority": 2}, {"depth": 30}], 7), ([{"depth": 10}] * 100, 100),
    ({"depth": 30}, 3), ([], 1), (None, 1),
])
def test_serp_held_prices_every_task_in_pages(body, pages):
    assert dataforseo.serp_held(_req(body)) == pages


@pytest.mark.parametrize(("task", "held"), [
    ({"keyword": "tea"}, (1, 1)), ({"depth": 100}, (10, 1)), ({"keyword": "site:a.com"}, (5, 1)),
    ({"resolve_poisoned_results": True}, (1, 1)), ({"resolve_poisoned_results": None}, (1, 1)),
    ({"resolve_poisoned_results": False}, (1, 0)), ({"resolve_poisoned_results": "false", "depth": 20}, (2, 0)),
    ({"search_param": "&udm=14"}, (1, 0)), ({"url": "https://www.google.com/search?q=tea&udm=web"}, (1, 0)),
    ({"search_param": "&udm=2"}, (1, 1)), ({"load_async_ai_overview": True}, (2, 1)), ({"priority": 2}, (2, 2)),
])
def test_organic_held_adds_the_restored_page_unless_the_task_opts_out(task, held):
    assert dataforseo.organic_held(_req([task])) == dict(zip(("units", "base"), held, strict=True))


@pytest.mark.parametrize(("body", "pages"), [
    ([{}], 1), ([{"depth": 41}], 2), ([{"depth": 700, "priority": 2}], 36), ([{}] * 100, 100), (None, 1),
])
def test_ads_held_counts_pages_of_forty(body, pages):
    assert dataforseo.ads_held(_req(body)) == pages


@pytest.mark.parametrize(("body", "reviews"), [
    ([{}], 10), ([{"depth": 11}], 20), ([{"depth": 4490}], 4490), ([{"depth": 5000}], 4490),
    ([{"depth": 50, "priority": 2}, {"depth": 10}], 110), (None, 10),
])
def test_google_reviews_held_rounds_each_task_up_to_blocks_of_ten(body, reviews):
    assert dataforseo.google_reviews_held(_req(body)) == reviews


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


@pytest.mark.parametrize(("hold", "body", "units"), [
    ("tasks_held", None, 1), ("tasks_held", [{}] * 100, 100), ("tasks_held", [{"priority": 2}, {}], 3),
    ("pages_of_100_held", [{"depth": 101}], 2), ("pages_of_100_held", [{"keyword": "site:a.com"}], 5),
    ("pages_of_20_held", [{"depth": 21}], 2), ("pages_of_30_held", [{"depth": 210}, {}], 8),
    ("pages_of_25_held", [{"depth": 200}], 8), ("pages_of_150_held", [{"depth": 151, "priority": 2}], 4),
    ("pages_of_10_held", [{"keyword": "site:a.com"}], 1), ("pages_of_10_held", [{"get_website_url": True, "depth": 20}], 20),
    ("pages_of_10_held", [{"calculate_rectangles": True}, {"get_shops_on_google": True}], 4),
    ("pages_of_10_held", [{"depth": 100, "max_crawl_pages": 3}], 3),
    ("tripadvisor_reviews_held", [{"depth": 20, "language_code": "en"}], 3),
    ("tripadvisor_reviews_held", [{"language_code": "en", "language_name": "English", "priority": 2}], 4),
])
def test_batch_holds_price_every_task(hold, body, units):
    assert getattr(dataforseo, hold)(_req(body)) == units


@pytest.mark.parametrize(("hold", "body", "units", "base"), [
    ("updates_held", None, 1, 1), ("updates_held", [{"depth": 21, "priority": 2}, {}], 7, 3),
    ("extended_reviews_held", [{"keyword": "tea", "depth": 40}], 2, 2),
    ("extended_reviews_held", [{"place_id": "x"}], 1, 1), ("extended_reviews_held", [{"keyword": "site:a.com"}], 5, 10),
])
def test_batch_holds_add_a_fee_per_task(hold, body, units, base):
    assert getattr(dataforseo, hold)(_req(body)) == {"units": units, "base": base}
