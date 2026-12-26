"""Crawl4AI Cloud: every paid route runs on treg's key and settles at the charge Crawl4AI reports
(x-c4-cost on a single answer, the closing summary line of a batch stream, a finished job's
usage.cost). Prices and wire shapes observed live 2026-10-05; see src/treg/catalog/crawl4ai.yaml."""
from __future__ import annotations


import pytest

from treg.domain.capacity import signatures as S
from treg.domain.money import settlement as settlement_basis


@pytest.mark.parametrize("status, body, kind", [
    (402, b'{"error":"no_credit"}', "balance"),
    (402, b'{"error":"spend_cap"}', "quota"),
    (402, b'{"error":"plan_cap","message":"..."}', "quota"),
    (429, b'{"message":"You reached the free plan\'s limit"}', "burst"),
])
def test_crawl4ai_out_of_credit_answers_are_classified(status, body, kind):
    signal = S.classify("crawl4ai", status, {}, body)
    assert signal is not None and signal.kind == kind


@pytest.mark.parametrize("raw, value", [
    ("0.500", 0.5), ("12", 12.0), (0.25, 0.25), ("-1", None), ("1e3", None), ("abc", None), (True, None), ("", None),
])
def test_a_usage_figure_reported_as_a_decimal_string_is_read(raw, value):
    """Crawl4AI's batch summary and job usage report credits as strings ("0.500"); before this they
    read as "no usage" and the call settled at its whole hold (50 credits for a 0.5-credit batch)."""
    assert settlement_basis._usage_number(raw) == value
