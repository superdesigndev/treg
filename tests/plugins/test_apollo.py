"""Apollo's request check."""

from __future__ import annotations

import pytest

from treg.domain.plugins import Request, apollo


def _check(**query: object) -> dict | None:
    return apollo.no_webhook_options(Request(method="POST", query=query, body=None))


@pytest.mark.parametrize("query", [
    {}, {"email": "a@example.com"}, {"reveal_personal_emails": "true"},
    {"reveal_phone_number": "false"}, {"poll_only": ["false", "false"]},
    {"run_waterfall_email": "false", "run_waterfall_phone": "false"},
])
def test_an_ordinary_match_and_an_exact_false_are_served(query):
    assert _check(**query) is None


@pytest.mark.parametrize("name", ["reveal_phone_number", "poll_only", "run_waterfall_email", "run_waterfall_phone"])
@pytest.mark.parametrize("value", ["true", "False", "0", "", ["false", "true"]])
def test_any_other_spelling_of_a_switch_is_refused(name, value):
    refused = _check(**{name: value})
    assert refused["parameter"] == f"queryParams.{name}"
    assert "connect your own key" in refused["message"]


@pytest.mark.parametrize("value", ["https://example.com/hook", "false", ""])
def test_a_webhook_url_is_always_refused(value):
    assert _check(webhook_url=value)["parameter"] == "queryParams.webhook_url"
