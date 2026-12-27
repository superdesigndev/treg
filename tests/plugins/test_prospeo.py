"""Prospeo's outcome plugin."""

from __future__ import annotations

import pytest

from treg.domain.plugins import Answer, prospeo


@pytest.mark.parametrize("body,missed", [
    ({"company": {"company_id": "c1"}}, False),
    ({"company": {}}, True),
    ({"company": None}, True),
    ({"company": "N/A"}, True),
    ({"company": [{"company_id": "c1"}]}, True),
    ({"error": False}, True),
    (None, True),
])
def test_no_company_needs_a_company_record(body, missed):
    assert prospeo.no_company(None, Answer(status=200, headers={}, raw=b"", body=body)) is missed
