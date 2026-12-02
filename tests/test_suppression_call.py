"""The opt-out list held in memory on each worker, and the call-side checks."""
from __future__ import annotations

import asyncio

import pytest

from treg.application.call import suppression as call_suppression
from treg.application.call.types import CallFailure
from treg.config import get_settings
from treg.domain import suppression as rules
from treg.infra.db import session_maker
from treg.models import PeopleSuppression

KEY = "test-suppression-key"
EMAIL = "jane.doe@acme.com"
PEOPLE = {"id": "x.find", "people_data": True}


@pytest.fixture
def suppression_on(monkeypatch):
    monkeypatch.setenv("TREG_SUPPRESSION_ENABLED", "true")
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", KEY)
    get_settings.cache_clear()
    call_suppression.reset()
    yield
    call_suppression.reset()
    get_settings.cache_clear()


async def _block(kind: str, value: str) -> None:
    async with session_maker() as db:
        db.add(PeopleSuppression(kind=kind, digest=rules.digest(KEY.encode(), kind, rules.normalize(kind, value)),
                                 note="test"))
        await db.commit()
    call_suppression.reset()
    await call_suppression.warm()


async def test_switch_off_reads_nothing(monkeypatch):
    called = []
    monkeypatch.setattr(call_suppression._list, "refresh", lambda: called.append(1))
    assert not call_suppression.enabled()
    assert call_suppression.watches(PEOPLE) is False
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is False
    await call_suppression.warm()
    assert called == []


async def test_watches_follows_the_label(suppression_on):
    assert call_suppression.watches(PEOPLE) is True
    assert call_suppression.watches({"id": "x.remove", "people_data": False}) is False
    assert call_suppression.watches({"id": "x.other"}) is False
    assert call_suppression.watches(None) is False


async def test_unloaded_list_refuses_people_tool_503(clients, suppression_on):
    call_suppression._list.next_refresh = call_suppression._clock() + 1000  # no lazy reload here
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [], "", b"", "")
    assert exc.value.status_code == 503
    assert exc.value.kind == "suppression_unavailable"


async def test_missing_key_refuses_503(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [], "", b"", "")
    assert exc.value.status_code == 503


async def test_listed_person_is_refused_451_and_others_pass(clients, suppression_on):
    await _block("email", EMAIL)
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [("email", "Jane.Doe+x@acme.com")], "", b"", "")
    assert exc.value.status_code == 451
    assert exc.value.detail == call_suppression.OPTED_OUT
    await call_suppression.check_request(PEOPLE, [("email", "other@acme.com")], "", b"", "")
    with pytest.raises(CallFailure):
        await call_suppression.check_request(PEOPLE, [], "", b'{"a": {"b": "%s"}}' % EMAIL.encode(),
                                             "application/json")


async def test_large_request_is_scanned_off_the_loop(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)
    seen = []
    real = asyncio.to_thread

    async def spy(fn, *a):
        seen.append(fn)
        return await real(fn, *a)

    monkeypatch.setattr(call_suppression.asyncio, "to_thread", spy)
    big = b'{"pad": "' + b"x" * (call_suppression.INLINE_SCAN_MAX + 10) + b'", "e": "' + EMAIL.encode() + b'"}'
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [], "", big, "application/json")
    assert exc.value.status_code == 451 and seen


async def test_seen_elsewhere_reads_query_and_path_only(clients, suppression_on):
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is False  # not loaded
    await _block("email", EMAIL)
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is True
    assert call_suppression.seen_elsewhere([], f"/people/{EMAIL}") is True
    assert call_suppression.seen_elsewhere([("email", "x@y.com")], "") is False


async def test_stale_list_fails_closed_after_three_intervals(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)
    now = [call_suppression._clock()]
    monkeypatch.setattr(call_suppression, "_clock", lambda: now[0])
    call_suppression._list.loaded_at = now[0]

    async def broken_refresh():
        return None

    monkeypatch.setattr(call_suppression._list, "refresh", broken_refresh)
    await call_suppression.check_request(PEOPLE, [], "", b"", "")
    now[0] += 3 * get_settings().suppression_refresh_s + 10
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [], "", b"", "")
    assert exc.value.status_code == 503
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is False


async def test_failed_reload_keeps_the_last_list(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(call_suppression, "session_maker", boom)
    await call_suppression._list.refresh()
    assert call_suppression._list.loaded
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [("email", EMAIL)], "", b"", "")
    assert exc.value.status_code == 451


async def test_the_list_reloads_on_a_timer_without_people_calls(monkeypatch, suppression_on):
    monkeypatch.setenv("TREG_SUPPRESSION_REFRESH_S", "5")
    get_settings.cache_clear()
    reloads = []

    async def refresh():
        reloads.append(1)

    real_sleep = asyncio.sleep
    monkeypatch.setattr(call_suppression._list, "refresh", refresh)
    monkeypatch.setattr(call_suppression.asyncio, "sleep", lambda s: real_sleep(0))
    task = asyncio.create_task(call_suppression.keep_fresh())
    for _ in range(20):
        await real_sleep(0)
    task.cancel()
    assert len(reloads) >= 2


def test_endpoint_for_upstream_uses_the_row_then_the_host(suppression_on):
    from treg.domain.catalog import store as catalog_store
    cat = catalog_store.load()
    people = next(ep for ep in cat.by_id.values() if ep.get("people_data") is True and ep.get("provider"))
    from treg import oauth_providers
    prov = oauth_providers.get(people["provider"])
    assert prov and prov.base_url
    unknown_path = f"{prov.base_url.rstrip('/')}/zz-not-a-real-path-zz"
    assert call_suppression.endpoint_for_upstream(unknown_path, "GET", []) == {"people_data": True}
    assert call_suppression.endpoint_for_upstream("https://nothing.example.invalid/x", "GET", []) is None


def test_a_templated_people_row_is_matched_with_the_request_query(suppression_on):
    from treg.application.call.resolve import QueryValues
    url = "https://data.api.aviato.co/social/post/abc123/reactions"
    found = call_suppression.endpoint_for_upstream(url, "GET", QueryValues((("x", "1"),)))
    assert found is not None and found["id"] == "aviato.linkedin.post.reactions"
    # a plain list of pairs is accepted too, never an AttributeError
    assert call_suppression.endpoint_for_upstream(url, "GET", [("x", "1")])["id"] == found["id"]


def test_a_removal_row_decides_for_itself(suppression_on, monkeypatch):
    from treg.application.call.resolve import QueryValues
    from treg.domain.catalog import store as catalog_store
    cat = catalog_store.load()
    row = {"id": "aviato.people.remove", "provider": "aviato", "method": "DELETE", "path": "/gone/{id}",
           "people_data": False}
    fake = type("C", (), {"by_id": {**cat.by_id, row["id"]: row}})()
    monkeypatch.setattr(catalog_store, "load", lambda: fake)
    assert call_suppression.endpoint_for_upstream(
        "https://data.api.aviato.co/gone/7", "DELETE", QueryValues(())) is None


def test_a_legacy_base_url_of_a_people_provider_is_checked(suppression_on, monkeypatch):
    from dataclasses import replace
    from treg import oauth_providers
    from treg.application.call.resolve import QueryValues
    apollo = oauth_providers.get("aviato")
    monkeypatch.setitem(oauth_providers.REGISTRY, "aviato",
                        replace(apollo, legacy_base_urls=("https://old.aviato.example/api",)))
    found = call_suppression.endpoint_for_upstream(
        "https://old.aviato.example/api/social/post/abc/reactions", "GET", QueryValues(()))
    assert found is not None and found["id"] == "aviato.linkedin.post.reactions"
    assert call_suppression.endpoint_for_upstream(
        "https://old.aviato.example/other/x", "GET", QueryValues(())) == {"people_data": True}
