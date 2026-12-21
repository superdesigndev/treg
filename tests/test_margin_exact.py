"""`with_margin` is exact: the charge is the provider cost times `1 + margin`, rounded up, in integers."""
from fractions import Fraction
from math import ceil

import pytest

from treg.config import get_settings
from treg.domain import money

MARGINS = (0.05, 0.07, 0.1, 0.125, 0.15, 0.2, 0.25, 0.3, 0.333, 0.5, 1.0, 2.5)


def _exact(cost_micro: int, margin: float) -> int:
    return ceil(cost_micro * (1 + Fraction(str(margin))))


@pytest.mark.parametrize("margin, cost_micro, charged_micro", [
    (0.1, 10, 11),
    (0.1, 1_000, 1_100),
    (0.1, 600, 660),
    (0.1, 50_000, 55_000),
    (0.1, 199_990, 219_989),
    (0.1, 10_000_000, 11_000_000),
    (0.1, 1, 2),
    (0.1, 3, 4),
    (0.5, 3, 5),
    (0.25, 2_401, 3_002),
    (0.0, 1_000, 1_000),
])
def test_a_charge_is_the_exact_product_rounded_up(monkeypatch, margin, cost_micro, charged_micro):
    monkeypatch.setattr(get_settings(), "platform_margin", margin)
    assert money.with_margin(cost_micro) == charged_micro


@pytest.mark.parametrize("margin", MARGINS)
def test_a_charge_never_exceeds_the_exact_product_rounded_up(monkeypatch, margin):
    monkeypatch.setattr(get_settings(), "platform_margin", margin)
    amounts = [*range(0, 20_001), *range(20_001, 5_000_000, 997),
               *(10 ** power + delta for power in range(7, 16) for delta in (-1, 0, 1))]
    for cost_micro in amounts:
        charged = money.with_margin(cost_micro)
        assert charged == _exact(cost_micro, margin), cost_micro
        assert cost_micro <= charged


def test_a_whole_charge_at_a_tenth_margin_gains_no_micro(monkeypatch):
    monkeypatch.setattr(get_settings(), "platform_margin", 0.1)
    assert [cost for cost in range(0, 200_000, 10) if money.with_margin(cost) != cost * 11 // 10] == []


def test_margin_ratio_reads_the_rate_as_a_decimal():
    assert money.margin_ratio(0.1) == (11, 10)
    assert money.margin_ratio(0.25) == (5, 4)
    assert money.margin_ratio(1e-07) == (10_000_001, 10_000_000)
