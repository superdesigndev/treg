"""`provider_call_minute`: exact provider call counts, whatever `tool_called` sampling drops."""
from datetime import datetime, timezone

import pytest

from treg import analytics
from treg.config import get_settings
from treg.infra import provider_call_minutes as minutes


@pytest.fixture(autouse=True)
def all_calls_sampled_out(monkeypatch):
    monkeypatch.setattr(get_settings(), "tool_called_full_limit", 0)
    monkeypatch.setattr(get_settings(), "tool_called_sample_percent", 0.0)


def _call(**props):
    analytics.capture("a@b.c", "tool_called", {
        "team": "acme", "tier": "platform", "endpoint_id": "acme.find", "status_code": 200, "cached": False, **props})


def _at(minute: str):
    analytics._queue[-1]["timestamp"] = f"{minute}:30.000000+00:00"


async def test_sampled_out_calls_are_still_counted_by_minute(posthog_events):
    for _ in range(3):
        _call()
        _at("2026-01-02T03:04")
    _call(status_code=429, capacity_signal="burst")
    _at("2026-01-02T03:04")
    _call(status_code=429, refused_by="capacity", failure_kind="share_busy")
    _at("2026-01-02T03:05")
    assert await posthog_events() == []
    first, second = [e["properties"] for e in await posthog_events(minutes.EVENT)]
    none = {"refused_by": None, "capacity_signal": None, "failure_kind": None}
    assert first["minute"] == "2026-01-02T03:04:00Z"
    assert first["rows"] == [
        none | {"endpoint_id": "acme.find", "status_code": 200, "calls": 3},
        none | {"endpoint_id": "acme.find", "status_code": 429, "capacity_signal": "burst", "calls": 1}]
    assert second["minute"] == "2026-01-02T03:05:00Z"
    assert [(r["failure_kind"], r["calls"]) for r in second["rows"]] == [("share_busy", 1)]
    assert first["$process_person_profile"] is False


async def test_only_uncached_calls_on_the_servers_own_key_count(posthog_events):
    _call(cached=True)
    _call(tier="own")
    _call(tier=None)
    assert await posthog_events(minutes.EVENT) == []


async def test_the_running_minute_waits_until_it_is_over(posthog_events):
    _call()
    _at("2026-01-02T03:04")
    _call()
    _at(datetime.now(timezone.utc).isoformat()[:16].replace("20", "29", 1))
    batch, analytics._queue[:] = analytics._queue[:], []
    minutes.count(batch)
    minutes.emit()
    assert [e["properties"]["minute"] for e in analytics._queue] == ["2026-01-02T03:04:00Z"]
    assert len(await posthog_events(minutes.EVENT)) == 2


async def test_the_events_fixture_starts_without_an_earlier_tests_minutes(request):
    minutes.count([{"event": "tool_called", "timestamp": "2026-01-01T00:00:00+00:00",
                    "properties": {"tier": "platform", "endpoint_id": "left.behind", "status_code": 402}}])
    events = request.getfixturevalue("posthog_events")
    assert await events(minutes.EVENT) == []
