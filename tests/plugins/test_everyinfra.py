import pytest

from treg.domain.plugins import Request, everyinfra


@pytest.mark.parametrize("body", [
    {"keyword": "coffee", "page_token": "page-two"},
    {"url": "https://www.douyin.com/video/7411423755882253618"},
    {"keyword": "coffee", "page": 2, "min_price": 100, "tmall_only": True},
])
def test_single_page(body):
    assert everyinfra.single_page(Request("POST", {}, body)) is None


@pytest.mark.parametrize("extra", [
    {"mode": "async"}, {"limit": 100}, {"params": {"limit": 100}},
    {"keyword": ["coffee", "tea"]}, {"url": {"limit": 100}},
])
def test_single_page_rejects_unpriced_options(extra):
    assert everyinfra.single_page(Request("POST", {}, {"keyword": "coffee", **extra}))
