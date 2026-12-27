"""Akta's holds: any `limit` the provider takes is served, within a bounded hold."""

import pytest

from treg.domain.plugins import Request, akta


def _held(hold, **query) -> int:
    return hold(Request(method="GET", query=query, body=None))


@pytest.mark.parametrize("hold, default, most", [(akta.product_reviews_held, 1, 50), (akta.listings_held, 10, 100)])
def test_the_hold_follows_the_limit_within_bounds(hold, default, most):
    assert _held(hold) == _held(hold, limit="many") == _held(hold, limit="0") == default
    assert _held(hold, limit="7") == _held(hold, limit=7) == 7
    assert _held(hold, limit="100000") == most
