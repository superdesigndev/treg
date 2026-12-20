"""The opt-out list held in memory on each worker, and the call-side checks."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from httpx import AsyncClient
from sqlmodel import select

import treg.api as A
from treg import audit
from treg.application import suppression as staff_suppression
from treg.application.call import service as call_service
from treg.application.call import suppression as call_suppression
from treg.application.call.types import CallFailure
from treg.config import get_settings
from treg.domain import suppression as rules
from treg.infra.db import session_maker
from treg.models import CallRecord, Hold, HubTool, LedgerEntry, PeopleSuppression

from test_marketplace_call import _balance, _dropleads_response, platform_on  # noqa: F401
from test_route_verify import _relay, verifiers_on  # noqa: F401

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


def _check_row(key: str) -> PeopleSuppression:
    return PeopleSuppression(kind=rules.KEYCHECK_KIND, digest=rules.KEYCHECK_KIND, note="key check",
                             extra_digests=rules.keycheck_digest(key.encode()), added_by="treg")


async def _block(kind: str, value: str, *, key_check: bool = True) -> None:
    """List one identifier under KEY, as staff add does: with the key-check row when there is none."""
    first, *extra = (rules.digest(KEY.encode(), kind, n) for n in staff_suppression.keys(kind, value))
    async with session_maker() as db:
        db.add(PeopleSuppression(kind=kind, digest=first, extra_digests=" ".join(extra), note="test"))
        has_check = (await db.execute(select(PeopleSuppression.id).where(
            PeopleSuppression.kind == rules.KEYCHECK_KIND))).first() is not None
        if key_check and not has_check:
            db.add(_check_row(KEY))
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


async def test_a_large_request_is_digested_off_the_loop_too(clients, suppression_on, monkeypatch):
    import threading
    await _block("email", EMAIL)
    loop_thread, threads = threading.current_thread(), []
    real = call_suppression.rules.digest

    def spy(*a):
        threads.append(threading.current_thread())
        return real(*a)

    monkeypatch.setattr(call_suppression.rules, "digest", spy)
    big = b'{"pad": "' + b"x" * (call_suppression.INLINE_SCAN_MAX + 10) + b'", "e": "a@b.co"}'
    await call_suppression.check_request(PEOPLE, [], "", big, "application/json")
    assert threads and loop_thread not in threads


async def test_seen_elsewhere_reads_query_and_path_only(clients, suppression_on):
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is False  # not loaded
    await _block("email", EMAIL)
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is True
    assert call_suppression.seen_elsewhere([], f"/people/{EMAIL}") is True
    assert call_suppression.seen_elsewhere([("email", "x@y.com")], "") is False


async def test_a_stale_list_serves_until_max_age_then_fails_closed(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)
    now = [call_suppression._clock()]
    monkeypatch.setattr(call_suppression, "_clock", lambda: now[0])
    call_suppression._list.loaded_at = now[0]

    async def broken_refresh():
        return None

    monkeypatch.setattr(call_suppression._list, "refresh", broken_refresh)
    max_age = get_settings().suppression_max_age_s
    assert max_age >= 10 * get_settings().suppression_refresh_s
    now[0] += max_age - 1  # many failed reloads later, the last list still answers
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [("email", EMAIL)], "", b"", "")
    assert exc.value.status_code == 451
    await call_suppression.check_request(PEOPLE, [], "", b"", "")
    now[0] += 2
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [], "", b"", "")
    assert exc.value.status_code == 503
    assert exc.value.kind == "suppression_unavailable"
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is False


async def test_failed_reload_keeps_the_last_list(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(call_suppression, "own_connection_session", boom)
    await call_suppression._list.refresh()
    assert call_suppression._list.loaded
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [("email", EMAIL)], "", b"", "")
    assert exc.value.status_code == 451


async def test_a_reload_reads_on_its_own_connection_not_the_api_pool(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)
    opened = []
    real = call_suppression.own_connection_session

    def spy(connect_s, statement_s):
        opened.append((connect_s, statement_s))
        return real(connect_s, statement_s)

    monkeypatch.setattr(call_suppression, "own_connection_session", spy)
    call_suppression._list.loaded_at = 0.0
    await call_suppression._list.refresh()
    assert opened == [(5.0, 5.0)] and call_suppression._list.loaded_at > 0.0


async def _meta_status(clients) -> int:
    return (await clients.get("/meta")).status_code


async def test_meta_is_ready_with_the_switch_off(clients):
    assert not call_suppression.enabled()
    assert await _meta_status(clients) == 200


async def test_meta_is_not_ready_until_the_list_is_loaded(clients, suppression_on):
    call_suppression._list.next_refresh = call_suppression._clock() + 1000  # no lazy reload here
    assert await _meta_status(clients) == 503
    await call_suppression.warm()
    assert await _meta_status(clients) == 200


async def test_meta_is_not_ready_without_a_key(clients, suppression_on, monkeypatch):
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "")
    get_settings.cache_clear()
    await call_suppression.warm()
    assert call_suppression._list.loaded
    assert await _meta_status(clients) == 503


async def test_meta_is_not_ready_when_the_key_check_row_refuses_the_key(clients, suppression_on, monkeypatch):
    await _block("email", EMAIL)
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "another-key")
    get_settings.cache_clear()
    call_suppression.reset()
    await call_suppression.warm()
    assert call_suppression._list.loaded and not call_suppression._list.key_ok
    assert await _meta_status(clients) == 503
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [], "", b"", "")
    assert exc.value.status_code == 503


async def test_meta_is_not_ready_when_the_first_load_fails(clients, suppression_on, monkeypatch):
    def boom(*_):
        raise RuntimeError("db down")

    monkeypatch.setattr(call_suppression, "own_connection_session", boom)
    await call_suppression.warm()
    assert not call_suppression._list.loaded
    assert await _meta_status(clients) == 503


async def test_a_ready_worker_stays_ready_when_the_list_later_fails(clients, suppression_on, monkeypatch):
    """Once trusted, a worker stays in service: a stale list or a key-check row that stops vouching
    refuses people tools 503, and the health check does not take the whole site down with it."""
    await _block("email", EMAIL)
    assert await _meta_status(clients) == 200
    async with session_maker() as db:
        row = (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.kind == rules.KEYCHECK_KIND))).scalar_one()
        row.extra_digests = rules.keycheck_digest(b"another-key")
        await db.commit()
    await call_suppression._list.refresh()
    assert not call_suppression._list.key_ok
    assert await _meta_status(clients) == 200
    call_suppression._list.next_refresh = call_suppression._clock() + 1000
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [], "", b"", "")
    assert exc.value.status_code == 503
    call_suppression._list.loaded_at = call_suppression._clock() - get_settings().suppression_max_age_s - 1
    assert await _meta_status(clients) == 200


async def test_a_503_refusal_logs_one_line_a_minute_with_its_reason(clients, suppression_on, monkeypatch, caplog):
    now = [1000.0]
    monkeypatch.setattr(call_suppression, "_clock", lambda: now[0])
    call_suppression._list.next_refresh = now[0] + 10_000  # no lazy reload here
    caplog.set_level("ERROR", logger="treg.suppression")

    async def refuse() -> None:
        with pytest.raises(CallFailure):
            await call_suppression.check_request(PEOPLE, [], "", b"", "")

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if "event=suppression_unavailable" in r.getMessage()]

    for _ in range(3):
        await refuse()
    assert lines() == ["event=suppression_unavailable reason=not_loaded refused=1"]
    now[0] += 61
    await refuse()
    assert lines()[-1] == "event=suppression_unavailable reason=not_loaded refused=3"
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "")
    get_settings.cache_clear()
    now[0] += 61
    await refuse()
    assert lines()[-1] == "event=suppression_unavailable reason=no_key refused=1"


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
    assert call_suppression.endpoint_for_upstream(unknown_path, "GET", []) == {"people_data": True, "host_only": True}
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
        "https://old.aviato.example/other/x", "GET", QueryValues(())) == {"people_data": True, "host_only": True}


# --- the call path: a people lookup naming an opted-out person is refused before it leaves ---

PHONE = "+1 555 555 0100"
PHONE_FIND = "forager.people.phone.find"


@pytest.fixture
def forager(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER", "PLATFORM-FORAGER")
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER_ACCOUNT", "1234")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "forager")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def events(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(call_service.analytics, "capture",
                        lambda who, event, props=None, **kw: seen.append(props) if event == "tool_called" else None)
    return seen


async def _send(clients, monkeypatch, method, url, answer=b"{}", **kw):
    """One call through the real relay against a fake vendor; returns (response, what the vendor saw)."""
    seen = []

    def upstream(request):
        seen.append((str(request.url), request.content))
        return _dropleads_response(200, json.loads(answer))

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        response = await clients.request(method, url, **kw)
    return response, seen


async def _row(response) -> CallRecord:
    await audit.drain()
    async with session_maker() as db:
        return (await db.execute(select(CallRecord).where(
            CallRecord.call_ref == response.headers["X-Treg-Call-Id"]))).scalar_one()


async def _own_tool(clients, name: str, base_url: str) -> None:
    sid = (await clients.post("/secrets", json={"name": f"{name}-key", "value": "OWN"})).json()["id"]
    r = await clients.post("/tools", json={"name": name, "base_url": base_url, "secret_id": sid})
    assert r.status_code in (200, 201), r.text


async def test_listed_email_in_query_is_refused_451_and_provider_not_called(
        clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", "/call/myhunter/email-verifier?email=Jane.Doe@acme.com")
    assert r.status_code == 451, r.text
    assert r.json()["detail"] == call_suppression.OPTED_OUT
    assert seen == []


async def test_listed_phone_in_json_body_is_refused(clients, monkeypatch, forager, suppression_on):
    await _block("phone", PHONE)
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                          json={"person_id": 7, "phone": "(555) 555-0100"})
    assert r.status_code == 451, r.text
    assert seen == []


@pytest.mark.parametrize("body", [
    {"person_id": 7, "phone": "06 12 34 56 78"},
    {"person_id": 7, "country_code": "33", "phone": "612345678"},
    {"person_id": 7, "phone": "+33 (0)6 12 34 56 78"},
])
async def test_a_listed_phone_written_the_local_way_is_refused(clients, monkeypatch, forager, suppression_on, body):
    await _block("phone", "+33 6 12 34 56 78")
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json=body)
    assert r.status_code == 451, r.text
    assert seen == []


async def test_listed_linkedin_in_form_body_is_refused(clients, monkeypatch, forager, suppression_on):
    await _block("linkedin", "linkedin.com/in/jane-doe")
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                          content=b"person_id=7&linkedin=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fjane-doe",
                          headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 451, r.text
    assert seen == []


async def test_listed_email_in_path_is_refused(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/myhunter/people/{EMAIL}")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_unlisted_person_goes_through_unchanged(clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    body = {"person_id": 7, "email": "someone.else@acme.com"}
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json=body,
                          answer=b'{"data": []}')
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and json.loads(seen[0][1])["email"] == body["email"]


async def test_non_people_endpoint_is_never_checked(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "pdl", "value": "OWN-PDL"})
    await _block("email", EMAIL)
    checked = []
    monkeypatch.setattr(call_suppression, "check_request", lambda *a, **k: checked.append(a))
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/pdl.companies.enrich?website=acme.com&email={EMAIL}")
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and checked == []


async def test_a_listed_email_deep_in_a_json_body_is_refused(clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    body = {"person_id": 7, "filters": {"any": [{"contact": {"emails": ["x@y.com", "Jane.Doe@acme.com"]}}]}}
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json=body)
    assert r.status_code == 451, r.text
    assert r.json()["detail"] == call_suppression.OPTED_OUT
    assert seen == []


async def test_a_tool_that_is_not_checked_works_while_the_list_cannot_load(
        clients, monkeypatch, forager, suppression_on):
    async def failing_refresh():
        return None

    monkeypatch.setattr(call_suppression._list, "refresh", failing_refresh)
    await call_suppression.warm()
    assert call_suppression._list.loaded is False
    await clients.post("/secrets", json={"name": "pdl", "value": "OWN-PDL"})
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/pdl.companies.enrich?website=acme.com&email={EMAIL}")
    assert r.status_code == 200, r.text
    assert len(seen) == 1
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == "suppression_unavailable"
    assert seen == []


@pytest.mark.parametrize("kind, listed, key", [
    ("email", "jane.doe@example.com", "Jane.Doe@Example.com"),
    ("email", "jane.doe@example.com", "jane.doe%40example.com"),
    ("phone", "+1 555 555 0100", "(555) 555-0100"),
    ("phone", "+1 555 555 0100", "+1-555-555-0100"),
    ("linkedin", "linkedin.com/in/jane-example", "https://www.linkedin.com/in/Jane-Example/?trk=public"),
])
async def test_a_listed_value_only_as_a_json_key_is_refused(
        clients, monkeypatch, forager, suppression_on, kind, listed, key):
    await _block(kind, listed)
    body = {"person_id": 7, "lookups": {"batch": {key: {"want": ["phone"]}}}}
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json=body)
    assert r.status_code == 451, r.text
    assert seen == []


async def test_refusal_holds_nothing_and_charges_nothing(clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    before = await _balance(clients)
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7, "email": EMAIL})
    assert r.status_code == 451, r.text
    assert seen == [] and await _balance(clients) == before
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
        assert [e for e in (await db.execute(select(LedgerEntry))).scalars() if e.kind == "reserve"] == []
    row = await _row(r)
    assert row.cost_charged_micro == 0


async def test_refusal_keeps_no_error_request(clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    r, _ = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7, "email": EMAIL})
    assert r.status_code == 451
    row = await _row(r)
    assert row.refused_by == "opted_out"
    assert not row.error_request
    assert row.error_response == "treg: opted_out"


async def test_own_key_call_is_refused_too(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "forager", "value": "OWN-FORAGER"})
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7, "email": EMAIL})
    assert r.status_code == 451, r.text
    assert seen == []


async def test_body_over_cap_is_413_unread(clients, monkeypatch, forager, suppression_on):
    monkeypatch.setenv("TREG_SUPPRESSION_REQUEST_MAX_BYTES", "1048576")
    get_settings.cache_clear()
    sizes = []
    real = call_suppression.check_body

    def watch(body, **kw):
        sizes.append(len(body))
        return real(body, **kw)

    monkeypatch.setattr(call_suppression, "check_body", watch)
    before = await _balance(clients)
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                          json={"person_id": 7, "pad": "x" * 1_100_000})
    assert r.status_code == 413, r.text
    assert r.json()["detail"]["error"] == "suppression_body_too_large"
    assert "larger than 1 MiB" in r.json()["detail"]["message"]
    assert sizes == [0], "refused from Content-Length; the body was never read"
    assert seen == [] and await _balance(clients) == before


async def test_compressed_body_is_415(clients, monkeypatch, forager, suppression_on):
    import gzip
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                          content=gzip.compress(json.dumps({"person_id": 7}).encode()),
                          headers={"content-type": "application/json", "content-encoding": "gzip"})
    assert r.status_code == 415, r.text
    assert r.json()["detail"]["error"] == "suppression_body_compressed"
    assert seen == []


PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8


@pytest.mark.parametrize("case", ["binary", "compressed", "over_cap"])
async def test_an_unscannable_body_to_a_url_no_catalog_row_matches_is_sent_unscanned(
        clients, monkeypatch, suppression_on, case):
    import gzip
    monkeypatch.setenv("TREG_SUPPRESSION_REQUEST_MAX_BYTES", "1048576")
    get_settings.cache_clear()
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", EMAIL)
    body, headers = {
        "binary": (PNG, {"content-type": "image/png"}),
        "compressed": (gzip.compress(b'{"note": "upload"}'),
                       {"content-type": "application/json", "content-encoding": "gzip"}),
        "over_cap": (b"x" * 1_100_000, {"content-type": "application/octet-stream"}),
    }[case]
    r, seen = await _send(clients, monkeypatch, "POST", "/call/myhunter/zz-upload", content=body, headers=headers)
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and seen[0][1] == body


async def test_an_unscannable_body_does_not_hide_a_listed_person_in_the_query(
        clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/myhunter/zz-upload?email={EMAIL}",
                          content=PNG, headers={"content-type": "image/png"})
    assert r.status_code == 451, r.text
    assert seen == []


def test_a_body_cut_part_way_is_refused_even_without_a_catalog_row(suppression_on):
    with pytest.raises(CallFailure) as refused:
        call_suppression.check_body(b"", too_large=True, is_compressed=False, host_only=True, cut=True)
    assert refused.value.kind == "suppression_body_too_large"


async def test_idempotent_replay_after_listing_is_refused(clients, monkeypatch, forager, suppression_on):
    await call_suppression.warm()
    key = {"Idempotency-Key": "replay-after-opt-out"}
    body = {"person_id": 7, "email": EMAIL}
    first, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json=body,
                              headers=key, answer=b'{"data": []}')
    assert first.status_code == 200, first.text
    assert len(seen) == 1
    await _block("email", EMAIL)
    again, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json=body, headers=key)
    assert again.status_code == 451, again.text
    assert seen == []


async def test_switch_off_changes_nothing(clients, monkeypatch, forager, events):
    async with session_maker() as db:
        db.add(PeopleSuppression(kind="email", digest=rules.digest(KEY.encode(), "email", rules.normalize("email", EMAIL)),
                                 note="test"))
        await db.commit()
    read = []
    monkeypatch.setattr(call_suppression, "check_body", lambda *a, **k: read.append(1))
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}?email={EMAIL}",
                          json={"person_id": 7, "email": EMAIL}, answer=b'{"data": []}')
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and read == []
    assert events and all("optout_seen" not in p for p in events)


async def _hub_verify_tool(clients, monkeypatch) -> str:
    """A live steps recipe whose one step is a people lookup (`hunter.people.email.verify`)."""
    from sqlalchemy import update

    from treg.models import HubTool
    monkeypatch.setenv("TREG_HUB_ENABLED", "1")
    get_settings.cache_clear()
    manifest = {
        "name": "verify-one", "summary": "Checks one address.",
        "inputs": {"email": {"type": "string", "example": "a@b.com"}},
        "uses": ["hunter.people.email.verify"],
        "steps": [{"name": "v", "call": "hunter.people.email.verify", "input": {"email": "$input.email"}}],
        "output": {"result": "$v.data"}, "price_usd": 0.01,
    }
    r = await clients.post("/hub/tools", json={"manifest": manifest, "readme": "x",
                                               "check": {"inputs": {"email": "a@b.com"}, "fields": ["result"]}})
    assert r.status_code in (200, 201), r.text
    tool_id = r.json()["tool_id"]
    async with session_maker() as s:
        await s.execute(update(HubTool).where(HubTool.tool_id == tool_id).values(status="live"))
        await s.commit()
    return tool_id


async def test_hub_catalog_step_naming_listed_person_is_refused(clients, monkeypatch, verifiers_on, suppression_on):
    tool_id = await _hub_verify_tool(clients, monkeypatch)
    await _block("email", EMAIL)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"hunter-verify": [(200, {"data": {}})]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{tool_id}", json={"email": EMAIL})
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out" and r.json()["detail"]["step"] == "v"
    assert seen == [] and await _balance(clients) == before
    from treg.models import HubRun
    async with session_maker() as s:
        run = (await s.execute(select(HubRun))).scalars().all()[-1]
    assert run.status == "stopped", "a refused person is not the maker's failure"
    assert run.trace and all("error" not in e for e in run.trace), "a step's error may echo the person"
    assert all("error" not in e for e in (run.error or {}).get("trace", []))
    seen_run = await clients.get(f"/hub/runs/{run.run_id}")
    assert seen_run.status_code == 200, seen_run.text
    assert seen_run.json()["inputs"] == {}
    assert "jane" not in seen_run.text.lower() and "acme" not in seen_run.text.lower()

    from treg.application.hub import health as hub_health
    for _ in range(2):
        assert (await clients.post(f"/call/{tool_id}", json={"email": EMAIL})).status_code == 451
    async with session_maker() as s:
        row = (await s.execute(select(HubTool).where(HubTool.tool_id == tool_id))).scalars().first()
        health = await hub_health.health_of(s, row.tool_id, row.version, row.check_result)
    assert health.state == "unknown" and health.fails_in_a_row == 0, "opt-out stops are not runs: none counted yet"


async def test_routed_people_call_and_each_child_attempt_are_checked(clients, monkeypatch, verifiers_on, suppression_on):
    await _block("email", EMAIL)
    checked = []
    real = call_suppression.check_request

    async def spy(endpoint, *a):
        checked.append(endpoint.get("id"))
        return await real(endpoint, *a)

    monkeypatch.setattr(call_suppression, "check_request", spy)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    before = await _balance(clients)
    r = await clients.post("/call/treg.people.email.verify", json={"email": EMAIL})
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out"
    assert seen == [] and await _balance(clients) == before
    assert checked == ["treg.people.email.verify"], "the caller's own request stops the route: no child is tried"

    # an unlisted address: the routed request, then every child that runs as its own row
    checked.clear()
    monkeypatch.setattr(call_service, "relay", _relay(
        {"bounceban": [(500, {"error": "down"})], "hunter-verify": [(200, {"data": {"status": "valid"}})],
         "tomba-verify": [(200, {"data": {"email": {"status": "valid"}}})]}, seen))
    r = await clients.post("/call/treg.people.email.verify", json={"email": "other@acme.com"})
    assert checked[0] == "treg.people.email.verify"
    assert len(checked[1:]) == len(seen) >= 1, (checked, seen)
    assert all(i and not i.startswith("treg.") for i in checked[1:])


async def test_route_verify_child_with_listed_found_email_is_refused(clients, monkeypatch, verifiers_on, suppression_on):
    from test_route_verify import ASK, ON, TOMBA_HIT
    await _block("email", "patrick@stripe.com")
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba": [TOMBA_HIT], "bounceban": []}, seen))
    r = await clients.post("/call/treg.people.email.find", json=ASK, headers=ON)
    assert r.status_code == 200, r.text
    assert seen == ["tomba"], "the check naming the found address never left"
    v = r.json()["_treg"]["verification"]
    assert v["checked"] is False and v["cost_micro"] == 0
    assert v["reason"] == "not_allowed"


async def test_own_tool_to_a_people_vendor_path_is_checked(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", EMAIL)
    checked = []
    real = call_suppression.check_request

    async def spy(endpoint, *a):
        checked.append(endpoint.get("id"))
        return await real(endpoint, *a)

    monkeypatch.setattr(call_suppression, "check_request", spy)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/myhunter/email-verifier?email={EMAIL}")
    assert r.status_code == 451, r.text
    assert checked == ["hunter.people.email.verify"] and seen == []


async def test_own_tool_to_a_removal_row_is_not_checked(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "mypdl", "https://api.peopledatalabs.com/v5")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/mypdl/person/subjectrequest?email={EMAIL}")
    assert r.status_code == 200, r.text
    assert len(seen) == 1


async def test_own_tool_to_an_unknown_path_on_a_people_host_is_checked(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/myhunter/zz-not-a-route?email={EMAIL}")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_own_tool_to_an_unknown_host_is_not_checked(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "wx", "https://api.wx.com")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/wx/echo?email={EMAIL}")
    assert r.status_code == 200, r.text
    assert len(seen) == 1


async def test_routed_child_with_a_different_label_uses_the_child_row(
        clients, monkeypatch, verifiers_on, suppression_on):
    from treg.domain.catalog import store as catalog_store
    cat = catalog_store.load()
    for ep in cat.by_id.values():
        if ep.get("capability") == "people.email.verify" and ep.get("kind") != "routed":
            monkeypatch.setitem(ep, "people_data", False)
    await _block("email", EMAIL)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    r = await clients.post("/call/treg.people.email.verify", json={"email": EMAIL})
    assert r.status_code == 451, "the routed row is labelled, so the caller's own request is refused"
    assert seen == []
    # unlabel the routed row too: the parent is not checked, and each child decides by its own row
    monkeypatch.setitem(cat.by_id["treg.people.email.verify"], "people_data", False)
    monkeypatch.setattr(call_service, "relay", _relay(
        {"bounceban": [(200, {"id": "bb-1", "status": "success", "email": EMAIL, "result": "deliverable",
                              "score": 99, "is_accept_all": False, "credits_consumed": 1})]}, seen))
    r = await clients.post("/call/treg.people.email.verify", json={"email": EMAIL})
    assert r.status_code == 200, r.text
    assert seen == ["bounceban"], "the child row is unlabelled, so the child call is not refused"


async def test_other_tool_naming_a_listed_person_passes_and_sets_optout_seen(
        clients, monkeypatch, suppression_on, events):
    await _own_tool(clients, "wx", "https://api.wx.com")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/wx/echo?email={EMAIL}")
    assert r.status_code == 200, r.text
    assert len(seen) == 1
    assert [p.get("optout_seen") for p in events] == [True]
    events.clear()
    r, _ = await _send(clients, monkeypatch, "GET", "/call/wx/echo?email=someone.else@acme.com")
    assert r.status_code == 200
    assert events and all("optout_seen" not in p for p in events)


async def test_optout_seen_event_carries_no_identifier(clients, monkeypatch, suppression_on, events):
    await _own_tool(clients, "wx", "https://api.wx.com")
    await _block("email", EMAIL)
    r, _ = await _send(clients, monkeypatch, "GET", f"/call/wx/people/{EMAIL}?email={EMAIL}")
    assert r.status_code == 200, r.text
    (props,) = events
    assert props["optout_seen"] is True
    text = json.dumps(props, default=str).lower()
    digest = rules.digest(KEY.encode(), "email", rules.normalize("email", EMAIL))
    for leak in ("jane", "acme", digest, "people/", "email="):
        assert leak not in text, leak


async def test_refusal_texts_are_the_approved_ones(clients, monkeypatch, forager, suppression_on):
    from treg.application.call import types as call_types
    assert call_types.FAILURE_KINDS["opted_out"] == ("caller", "treg_policy")
    assert call_types.FAILURE_KINDS["suppression_unavailable"] == ("treg", "treg_capacity")
    assert call_types.FAILURE_KINDS["suppression_body_too_large"] == ("caller", "caller_input")
    assert call_types.FAILURE_KINDS["suppression_body_compressed"] == ("caller", "caller_input")
    from treg.application.call import route as call_route
    assert {"opted_out", "suppression_unavailable", "suppression_body_too_large",
            "suppression_body_compressed"} <= call_route._GLOBAL_REFUSALS
    # the list never loaded on this worker: 503 with the approved text
    call_suppression._list.next_refresh = call_suppression._clock() + 1000
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7})
    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "5"
    assert r.json()["detail"] == {
        "error": "suppression_unavailable",
        "message": "treg cannot check people requests right now. Nothing was sent or charged. "
                   "Try again in a few seconds."}
    assert seen == []
    await _block("email", EMAIL)
    r, _ = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7, "email": EMAIL})
    assert r.json()["detail"] == {
        "error": "opted_out",
        "message": "This request names a person who has asked not to have their contact details shared "
                   "through treg. treg did not send it to the provider and did not charge you. "
                   "Remove this person from the request and try again."}
    r, _ = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                       json={"person_id": 7, "pad": "x" * 9_000_000})
    assert r.json()["detail"] == {
        "error": "suppression_body_too_large",
        "message": "This request body is larger than 8 MiB. treg checks requests to people tools before "
                   "sending them and cannot check one this large. Split it into smaller requests."}
    r, _ = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=b"x",
                       headers={"content-type": "application/json", "content-encoding": "gzip"})
    assert r.json()["detail"] == {
        "error": "suppression_body_compressed",
        "message": "treg cannot read this request body on a people tool: it is compressed, or it is not "
                   "UTF-8 text and has no byte order mark. Send it uncompressed as UTF-8."}


async def test_a_refused_request_leaves_no_trace_of_the_person(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "coresignal", "value": "OWN-CORESIGNAL"})
    await _block("email", EMAIL)
    emitted = []
    monkeypatch.setattr(call_service.call_event_app, "emit", lambda *a, **k: emitted.append((a, k)))
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/coresignal.people.enrich?identifier={EMAIL}")
    assert r.status_code == 451, r.text
    assert seen == []
    row = await _row(r)
    assert row.path.startswith("https://") and "jane" not in row.path and "collect" not in row.path
    assert row.params_hash is None
    assert emitted == [], "no call event carries the request"


async def test_a_refused_replay_records_only_the_tool(clients, monkeypatch, suppression_on):
    monkeypatch.setenv("TREG_PLATFORM_KEY_CORESIGNAL", "PLATFORM-CORESIGNAL")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "coresignal")
    get_settings.cache_clear()
    await call_suppression.warm()
    key = {"Idempotency-Key": "replay-path"}
    url = f"/call/coresignal/employee_multi_source/collect/{EMAIL}"
    first, _ = await _send(clients, monkeypatch, "GET", url, headers=key, answer=b'{"id": 1}')
    assert first.status_code == 200, first.text
    await _block("email", EMAIL)
    again, seen = await _send(clients, monkeypatch, "GET", url, headers=key)
    assert again.status_code == 451, again.text
    row = await _row(again)
    assert row.path == "/call/coresignal"


async def test_switch_off_replay_resolves_nothing(clients, monkeypatch, forager):
    looked = []
    real = call_service._replay_endpoint
    monkeypatch.setattr(call_service, "_replay_endpoint", lambda *a: looked.append(1) or real(*a))
    key = {"Idempotency-Key": "off-replay"}
    for _ in range(2):
        r, _ = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7},
                           headers=key, answer=b'{"data": []}')
        assert r.status_code == 200, r.text
    assert looked == []


def _chunks(data: bytes, size: int = 65536):
    async def gen():
        for i in range(0, len(data), size):
            yield data[i:i + size]
    return gen()


async def test_a_chunked_body_is_read_only_to_the_limit(clients, monkeypatch, forager, suppression_on):
    from starlette.requests import Request
    limit, chunk = 1_048_576, 65_536
    monkeypatch.setenv("TREG_SUPPRESSION_REQUEST_MAX_BYTES", str(limit))
    get_settings.cache_clear()
    await call_suppression.warm()
    taken = [0]
    real_stream = Request.stream

    async def counted(self):
        async for part in real_stream(self):
            taken[0] += len(part)
            yield part

    monkeypatch.setattr(Request, "stream", counted)
    big = json.dumps({"person_id": 7, "pad": "x" * 4_000_000}).encode()
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=_chunks(big, chunk),
                          headers={"content-type": "application/json"})
    assert r.status_code == 413, r.text
    assert "larger than 1 MiB" in r.json()["detail"]["message"] and seen == []
    assert taken[0] <= limit + chunk, f"read {taken[0]} bytes of {len(big)}: no more than the limit plus one chunk"
    # under the limit, chunked: scanned, then relayed whole from the same cached bytes
    small = json.dumps({"person_id": 7, "email": "someone.else@acme.com"}).encode()
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=_chunks(small, 8),
                          headers={"content-type": "application/json"}, answer=b'{"data": []}')
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and json.loads(seen[0][1])["email"] == "someone.else@acme.com"
    await _block("email", EMAIL)
    listed = json.dumps({"person_id": 7, "email": EMAIL}).encode()
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=_chunks(listed, 8),
                          headers={"content-type": "application/json"})
    assert r.status_code == 451, r.text


def test_one_size_rule_decides_the_threaded_scan():
    small = [("q", "x")]
    assert call_suppression.scans_off_loop(small, "", b"") is False
    assert call_suppression.scans_off_loop([("q", "x" * (call_suppression.INLINE_SCAN_MAX + 1))], "", b"") is True
    assert call_suppression.scans_off_loop([], "p" * (call_suppression.INLINE_SCAN_MAX + 1), b"") is True


async def test_opt_out_stops_do_not_count_as_failed_runs(clients, monkeypatch, verifiers_on, suppression_on):
    from conftest import funded_user
    from treg.routers import web as web_routes
    tool_id = await _hub_verify_tool(clients, monkeypatch)
    await _block("email", EMAIL)
    other = {"X-Treg-Token": (await funded_user(clients, "buyer@example.com"))["token"]}
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"hunter-verify": [(200, {"data": {"status": "valid"}})]}, seen))
    assert (await clients.post(f"/call/{tool_id}", json={"email": "someone.else@acme.com"}, headers=other)).status_code == 200
    for _ in range(3):
        assert (await clients.post(f"/call/{tool_id}", json={"email": EMAIL}, headers=other)).status_code == 451
    async with session_maker() as s:
        row = (await s.execute(select(HubTool).where(HubTool.tool_id == tool_id))).scalars().first()
        rel = await web_routes._hub_reliability(s, row.tool_id, row.org_id)
        log = await web_routes._hub_recent_runs(s, row.tool_id, row.org_id)
    assert rel["runs"] == 1 and rel["ok_pct"] == 100
    assert log["total"] == 1 and log["failed"] == 0 and all(r["ok"] for r in log["runs"])
    sales = (await clients.get(f"/hub/tools/{tool_id}/earnings")).json()
    assert sales["runs"] == 1 and all(d["failed"] == 0 for d in sales["by_day"])


# --- a bare LinkedIn slug, read where the endpoint takes a LinkedIn identity ---

SLUG = "jane-doe"


@pytest.mark.parametrize("secret, method, url, kw", [
    ("harvestapi", "GET", f"/call/harvestapi.linkedin.user.profile?publicIdentifier={SLUG}", {}),
    ("fiber-ai", "POST", "/call/fiber-ai.linkedin.user.profile", {"json": {"identifier": SLUG}}),
    ("descovo", "POST", "/call/descovo.people.match",
     {"json": {"profileIdentifier": {"value": SLUG}, "companyDomain": {"value": "acme.com"}}}),
    ("coresignal", "GET", f"/call/coresignal/employee_multi_source/collect/{SLUG}", {}),
])
async def test_a_bare_slug_in_a_linkedin_identity_field_is_refused(
        clients, monkeypatch, suppression_on, secret, method, url, kw):
    await clients.post("/secrets", json={"name": secret, "value": "OWN-KEY"})
    await _block("linkedin", f"https://www.linkedin.com/in/{SLUG}")
    r, seen = await _send(clients, monkeypatch, method, url, **kw)
    assert r.status_code == 451, r.text
    assert r.json()["detail"] == call_suppression.OPTED_OUT
    assert seen == []


async def test_a_relative_profile_path_in_a_list_is_refused(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "fiber-ai", "value": "OWN-KEY"})
    await _block("linkedin", SLUG)
    r, seen = await _send(clients, monkeypatch, "POST", "/call/fiber-ai.linkedin.user.profile",
                          json={"identifier": f"john-roe | in/{SLUG}?trk=x"})
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_routed_linkedin_lookup_is_checked_before_any_provider(
        clients, monkeypatch, platform_on, suppression_on):
    monkeypatch.setenv("TREG_PLATFORM_KEY_HARVESTAPI", "PLATFORM-HARVESTAPI")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "harvestapi")
    get_settings.cache_clear()
    await _block("linkedin", SLUG)
    before = await _balance(clients)
    r, seen = await _send(clients, monkeypatch, "POST", "/call/treg.linkedin.user.profile",
                          json={"linkedin_url": f"https://www.linkedin.com/in/{SLUG}"})
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out"
    assert seen == [] and await _balance(clients) == before
    r, seen = await _send(clients, monkeypatch, "POST", "/call/treg.linkedin.user.profile",
                          json={"linkedin_handle": SLUG})
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_username_on_a_row_that_is_not_checked_is_not_refused(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "justoneapi", "value": "OWN-KEY"})
    await _block("linkedin", SLUG)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/justoneapi.instagram.user.profile?username={SLUG}")
    assert r.status_code == 200, r.text
    assert len(seen) == 1


async def test_a_refused_lookup_gives_back_the_members_call_slot(clients, monkeypatch, forager, suppression_on):
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    r = await clients.post(f"/orgs/{org_id}/agents", json={"name": "rep-optout", "daily_call_cap": 1})
    assert r.status_code == 200, r.text
    token = {"X-Treg-Token": r.json()["token"]}
    await _block("email", EMAIL)
    for _ in range(3):
        r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                              json={"person_id": 7, "email": EMAIL}, headers=token)
        assert r.status_code == 451, r.text
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                          json={"person_id": 7, "email": "someone.else@acme.com"}, headers=token,
                          answer=b'{"data": []}')
    assert r.status_code == 200, "the refused calls did not use the one call a day"
    r, _ = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                       json={"person_id": 7, "email": "someone.else@acme.com"}, headers=token)
    assert r.status_code == 429


async def test_an_own_tool_holding_part_of_the_path_is_checked_on_the_upstream_path(
        clients, monkeypatch, suppression_on):
    await _own_tool(clients, "mycoresignal", "https://api.coresignal.com/cdapi/v2/employee_multi_source/collect")
    await _block("linkedin", SLUG)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/mycoresignal/{SLUG}")
    assert r.status_code == 451, r.text
    assert seen == []
    row = await _row(r)
    assert SLUG not in row.path


async def test_a_catalog_path_parameter_sent_in_the_query_is_checked_on_the_upstream_path(
        clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "coresignal", "value": "OWN-KEY"})
    await _block("linkedin", SLUG)
    r, seen = await _send(clients, monkeypatch, "GET", f"/call/coresignal.people.enrich?identifier={SLUG}")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_an_own_tool_whose_url_carries_the_query_is_checked_on_it(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2/email-verifier?email=jane.doe%40acme.com")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", "/call/myhunter")
    assert r.status_code == 451, r.text
    assert seen == []
    row = await _row(r)
    assert "jane" not in row.path


async def test_an_own_tool_url_query_naming_a_slug_field_is_checked(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myharvest", f"https://api.harvestapi.io/linkedin/profile?publicIdentifier={SLUG}")
    await _block("linkedin", SLUG)
    r, seen = await _send(clients, monkeypatch, "GET", "/call/myharvest")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_opt_out_stops_do_not_clear_a_failing_tool(clients):
    from datetime import datetime, timedelta

    from treg.application.hub import health as hub_health
    from treg.models import HubRun
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    t0 = datetime(2026, 1, 1)
    async with session_maker() as s:
        for i in range(3):
            s.add(HubRun(run_id=f"f{i}", tool_id="t.fail", version=1, caller_org_id=org_id, maker_org_id=org_id,
                         status="failed", error={"error": "hub_step_failed"}, started_at=t0 + timedelta(seconds=i)))
        for i in range(50):
            s.add(HubRun(run_id=f"o{i}", tool_id="t.fail", version=1, caller_org_id=org_id, maker_org_id=org_id,
                         status="stopped", error={"error": "opted_out"},
                         started_at=t0 + timedelta(minutes=1, seconds=i)))
        await s.commit()
        health = await hub_health.health_of(s, "t.fail", 1, None)
    assert health.state == "failing" and health.fails_in_a_row == 3


async def test_a_json_query_parameter_with_an_escaped_email_is_refused(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "pdl", "value": "OWN-PDL"})
    await _block("email", EMAIL)
    q = '{"term":{"emails.address":"jane\\u002edoe@acme.com"}}'
    r, seen = await _send(clients, monkeypatch, "GET", "/call/pdl.people.search", params={"query": q})
    assert r.status_code == 451, r.text
    assert seen == []


# --- spellings and readings a first scan missed ---

async def test_a_raw_plus_in_the_query_is_read_as_a_plus(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", "jane.doe+work@acme.com")
    r, seen = await _send(clients, monkeypatch, "GET", "/call/myhunter/email-verifier?email=jane.doe+work@acme.com")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_raw_plus_in_an_own_tool_url_query_is_read_as_a_plus(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2/email-verifier?email=jane.doe+work@acme.com")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", "/call/myhunter")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_raw_plus_in_a_form_body_is_read_as_a_plus(clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                          content=b"person_id=7&email=jane.doe+work@acme.com",
                          headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_plus_that_is_a_space_before_a_tagged_email_is_read(clients, monkeypatch, forager, suppression_on):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "GET", "/call/myhunter/search?q=find+jane.doe+work@acme.com")
    assert r.status_code == 451, r.text
    assert seen == []
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}",
                          content=b"person_id=7&q=find+jane.doe+work@acme.com",
                          headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_repeated_json_key_is_read_whole(clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    body = b'{"person_id": 7, "email": "jane.doe@acme.com", "email": "x@y.com"}'
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=body,
                          headers={"content-type": "application/json"})
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_utf16_body_is_read_by_its_mark_or_refused(clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    body = json.dumps({"person_id": 7, "email": EMAIL})
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=body.encode("utf-16"),
                          headers={"content-type": "application/json"})
    assert r.status_code == 451, r.text
    assert seen == []
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=body.encode("utf-16-le"),
                          headers={"content-type": "application/json"})
    assert r.status_code == 415, r.text
    assert r.json()["detail"]["error"] == "suppression_body_compressed"
    assert seen == []


async def test_a_body_that_is_not_utf8_passes_on_a_tool_that_is_not_checked(clients, monkeypatch, suppression_on):
    await _own_tool(clients, "wx", "https://api.wx.com")
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "POST", "/call/wx/echo", content="é".encode("latin-1") * 10,
                          headers={"content-type": "text/plain"})
    assert r.status_code == 200, r.text
    assert len(seen) == 1


async def test_a_chunked_body_with_an_idempotency_key_is_read_only_to_the_limit(
        clients, monkeypatch, forager, suppression_on):
    from starlette.requests import Request
    limit, chunk = 1_048_576, 65_536
    monkeypatch.setenv("TREG_SUPPRESSION_REQUEST_MAX_BYTES", str(limit))
    get_settings.cache_clear()
    await call_suppression.warm()
    taken = [0]
    real_stream = Request.stream

    async def counted(self):
        async for part in real_stream(self):
            taken[0] += len(part)
            yield part

    monkeypatch.setattr(Request, "stream", counted)
    big = json.dumps({"person_id": 7, "pad": "x" * 4_000_000}).encode()
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=_chunks(big, chunk),
                          headers={"content-type": "application/json", "Idempotency-Key": "big-one"})
    assert r.status_code == 413, r.text
    assert seen == []
    assert taken[0] <= limit + chunk, f"read {taken[0]} bytes of {len(big)}: no more than the limit plus one chunk"
    # under the limit: claimed, scanned, relayed, then replayed from the label
    taken[0] = 0
    small = json.dumps({"person_id": 7, "email": "someone.else@acme.com"}).encode()
    key = {"content-type": "application/json", "Idempotency-Key": "small-one"}
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=_chunks(small, 8),
                          headers=key, answer=b'{"data": []}')
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and json.loads(seen[0][1])["email"] == "someone.else@acme.com"
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", content=_chunks(small, 8),
                          headers=key)
    assert r.status_code == 200 and r.headers["X-Treg-Idempotent-Replay"] == "true"
    assert seen == []


async def test_a_large_body_with_an_idempotency_key_on_a_tool_that_is_not_checked_passes(
        clients, monkeypatch, suppression_on):
    monkeypatch.setenv("TREG_SUPPRESSION_REQUEST_MAX_BYTES", "1048576")
    get_settings.cache_clear()
    await _own_tool(clients, "wx", "https://api.wx.com")
    await call_suppression.warm()
    big = json.dumps({"pad": "x" * 1_200_000}).encode()
    r, seen = await _send(clients, monkeypatch, "POST", "/call/wx/echo", content=_chunks(big),
                          headers={"content-type": "application/json", "Idempotency-Key": "wx-big"})
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and seen[0][1] == big


# --- the key-check row: a list written with another key is not trusted ---

async def _keycheck(key: str) -> None:
    async with session_maker() as db:
        db.add(_check_row(key))
        await db.commit()


async def test_a_matching_key_check_row_lets_the_list_be_read(clients, suppression_on):
    await _keycheck(KEY)
    await _block("email", EMAIL)
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [("email", EMAIL)], "", b"", "")
    assert exc.value.status_code == 451
    await call_suppression.check_request(PEOPLE, [("email", "other@acme.com")], "", b"", "")


async def test_a_key_check_row_from_another_key_fails_closed(
        clients, monkeypatch, forager, suppression_on, caplog):
    await _keycheck("the-old-key")
    with caplog.at_level("ERROR", logger="treg.suppression"):
        await _block("email", EMAIL)
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "does not match the list" in errors[0].getMessage()
    assert KEY not in caplog.text and "the-old-key" not in caplog.text
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [("email", "other@acme.com")], "", b"", "")
    assert exc.value.status_code == 503 and exc.value.kind == "suppression_unavailable"
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is False

    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == "suppression_unavailable" and seen == []
    await clients.post("/secrets", json={"name": "pdl", "value": "OWN-PDL"})
    r, seen = await _send(clients, monkeypatch, "GET", "/call/pdl.companies.enrich?website=acme.com")
    assert r.status_code == 200, r.text
    assert len(seen) == 1


async def test_entries_without_a_key_check_row_fail_closed(clients, suppression_on, caplog):
    with caplog.at_level("ERROR", logger="treg.suppression"):
        await _block("email", EMAIL, key_check=False)
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "no key-check row" in errors[0].getMessage()
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(PEOPLE, [("email", "other@acme.com")], "", b"", "")
    assert exc.value.status_code == 503 and exc.value.kind == "suppression_unavailable"
    assert call_suppression.seen_elsewhere([("email", EMAIL)], "") is False


async def test_an_empty_list_with_another_keys_row_refuses_no_one(
        clients, monkeypatch, forager, suppression_on, caplog):
    await _keycheck("the-old-key")
    call_suppression.reset()
    with caplog.at_level("WARNING", logger="treg.suppression"):
        await call_suppression.warm()
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
    await call_suppression.check_request(PEOPLE, [("email", EMAIL)], "", b"", "")
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{PHONE_FIND}", json={"person_id": 7},
                          answer=b'{"data": []}')
    assert r.status_code == 200, r.text
    assert len(seen) == 1


async def test_a_load_without_a_key_says_the_key_is_not_set(clients, suppression_on, monkeypatch, caplog):
    await _block("email", EMAIL)
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "")
    get_settings.cache_clear()
    with caplog.at_level("ERROR", logger="treg.suppression"):
        await call_suppression._list.refresh()
    assert "not set" in caplog.text and "does not match" not in caplog.text


async def test_the_key_check_row_never_refuses_a_request(clients, suppression_on):
    await _keycheck(KEY)
    call_suppression.reset()
    await call_suppression.warm()
    check = rules.keycheck_digest(KEY.encode())
    assert not any(d in (check, rules.KEYCHECK_KIND) for _, d in call_suppression._list.digests)
    await call_suppression.check_request(PEOPLE, [("q", rules.KEYCHECK_VALUE), ("q", check)], "", b"", "")


@pytest.mark.parametrize(("provider", "routed_id", "payload", "expected_param", "answer"), [
    ("contactout", "treg.people.email.find", {"linkedin_url": "https://www.linkedin.com/in/alex-smith"},
     "include_phone=false", b'{"status_code": 200, "profile": {"work_email": ["alex@acme.example"]}}'),
    ("orbisearch", "treg.people.email.verify", {"email": "alex@acme.example"},
     "timeout=20", b'{"email": "alex@acme.example", "status": "valid"}'),
], ids=["bool-query-const", "int-query-const"])
async def test_routed_child_with_non_string_query_const_passes_suppression_check(
    clients, monkeypatch, suppression_on, provider, routed_id, payload, expected_param, answer,
):
    await clients.post("/secrets", json={"name": provider, "value": f"OWN-{provider.upper()}"})
    await _block("email", EMAIL)
    r, seen = await _send(clients, monkeypatch, "POST", f"/call/{routed_id}", json=payload, answer=answer)
    assert r.status_code == 200, r.text
    assert len(seen) == 1 and expected_param in seen[0][0]

PROFILE = "https://www.linkedin.com/in/jane-example-1"
DECLARED = {"id": "x.verify", "people_data": True, "path": "/verify/{who}", "input": {
    "queryParams": {"social_url": {"type": "string", "linkedin": True}, "comment": {"type": "string"}},
    "pathParams": {"who": {"type": "string", "linkedin": True}},
    "body": {"person": {"type": "object", "properties": {"social_url": {"type": "string", "linkedin": True}}}}}}


@pytest.fixture
def declared(monkeypatch):
    from treg.domain.catalog import store as catalog_store
    monkeypatch.setitem(catalog_store.load().by_id, DECLARED["id"], DECLARED)
    call_suppression.reset()


async def _refused(query=(), path="", body=b"") -> bool:
    try:
        await call_suppression.check_request(DECLARED, list(query), path, body, "application/json")
    except CallFailure as exc:
        assert exc.status_code == 451
        return True
    return False


async def test_a_bare_handle_in_a_field_the_row_declares_linkedin_is_refused(clients, suppression_on, declared):
    await _block("linkedin", PROFILE)
    for handle in ("jane-example-1", "Jane-Example-1", PROFILE, "linkedin.com/in/jane-example-1/"):
        assert await _refused([("social_url", handle)])
    assert await _refused(path="/verify/Jane-Example-1")
    assert await _refused(body=json.dumps({"person": {"social_url": "jane-example-1"}}).encode())


async def test_a_bare_word_elsewhere_or_free_text_is_not_a_handle(clients, suppression_on, declared):
    await _block("linkedin", PROFILE)
    assert not await _refused([("comment", "jane-example-1")])
    assert not await _refused([("social_url", "jane example 1")])
    assert not await _refused(body=json.dumps({"person": {"comment": "jane-example-1"}}).encode())
    assert not await _refused([("social_url", "omar-example-2")])


@pytest.mark.parametrize("body_spec, body", [
    ({"type": "object", "properties": {"social_url": {"type": "string", "linkedin": True}}},
     {"social_url": "jane-example-1"}),
    ({"people": {"type": "array", "items": {"type": "object", "properties": {
        "social_url": {"type": "string", "linkedin": True}}}}},
     {"people": [{"social_url": "omar-example-2"}, {"social_url": "jane-example-1"}]}),
], ids=["wrapped_body", "array_items"])
async def test_a_declaration_in_any_body_shape_is_read(clients, suppression_on, monkeypatch, body_spec, body):
    from treg.domain.catalog import store as catalog_store
    row = {"id": "x.shapes", "people_data": True, "input": {"body": body_spec}}
    monkeypatch.setitem(catalog_store.load().by_id, row["id"], row)
    call_suppression.reset()
    await _block("linkedin", PROFILE)
    with pytest.raises(CallFailure) as exc:
        await call_suppression.check_request(row, [], "", json.dumps(body).encode(), "application/json")
    assert exc.value.status_code == 451
    shown = json.dumps(catalog_store.public_input(row["input"]))
    assert '"linkedin"' not in shown and "social_url" in shown


def test_slug_fields_are_the_adapter_ones_and_the_declared_ones(declared, monkeypatch):
    from treg.domain.catalog import store as catalog_store
    assert call_suppression.slug_fields(DECLARED) == {"socialurl", "who", "person.socialurl"}
    adapted = "millionphones.people.email.find"
    spec = catalog_store.load().by_id[adapted]["input"]["queryParams"]
    monkeypatch.setitem(spec, "made_up", {"type": "string", "linkedin": True})
    call_suppression.reset()
    assert call_suppression.slug_fields({"id": adapted}) == {"socialurl", "madeup"}


async def test_agents_never_see_the_linkedin_key(clients, platform_on, monkeypatch):
    from treg.domain.catalog import store as catalog_store
    eid = "millionphones.people.contact.verify"
    spec = catalog_store.load().by_id[eid]["input"]["queryParams"]
    monkeypatch.setitem(spec["social_url"], "linkedin", True)
    monkeypatch.setitem(spec, "linkedin", {"type": "string", "linkedin": True, "note": "a param so named"})
    for url in (f"/catalog/endpoints/{eid}", "/catalog/search?q=verify+phone+linkedin+profile"):
        r = await clients.get(url)
        assert r.status_code == 200 and '"linkedin": true' not in r.text and '"linkedin":true' not in r.text
    shown = (await clients.get(f"/catalog/endpoints/{eid}")).json()["endpoint"]["input"]["queryParams"]
    assert shown["social_url"]["note"] and shown["linkedin"] == {"type": "string", "note": "a param so named"}


# --- a generic name (`username`, `handle`, ...) is a LinkedIn handle only on a LinkedIn tool ---

HANDLE = "jane-example-1"


async def _refuses(endpoint: dict, query=(), body=b"") -> bool:
    try:
        await call_suppression.check_request(endpoint, list(query), "", body, "application/json")
    except CallFailure as exc:
        assert exc.status_code == 451
        return True
    return False


async def test_a_generic_name_is_a_handle_only_on_a_linkedin_tool(clients, suppression_on):
    await _block("linkedin", HANDLE)
    other = {"id": "x.photos.user", "people_data": True, "platform": "instagram"}
    assert not await _refuses(other, [("username", HANDLE)])
    assert not await _refuses(other, body=json.dumps({"user": {"handle": HANDLE}}).encode())
    assert await _refuses(other, [("username", f"https://www.linkedin.com/in/{HANDLE}/")])
    assert await _refuses({**other, "platform": "linkedin"}, [("username", HANDLE)])


async def test_a_declared_linkedin_field_is_a_handle_on_any_tool(clients, suppression_on, monkeypatch):
    from treg.domain.catalog import store as catalog_store
    row = {"id": "x.photos.contacts", "people_data": True, "platform": "instagram",
           "input": {"queryParams": {"profile": {"type": "string", "linkedin": True}}}}
    monkeypatch.setitem(catalog_store.load().by_id, row["id"], row)
    call_suppression.reset()
    await _block("linkedin", HANDLE)
    assert await _refuses(row, [("profile", HANDLE)])
    assert not await _refuses(row, [("username", HANDLE)])


async def test_a_routed_linkedin_row_is_a_linkedin_tool(clients, suppression_on):
    from treg.domain.catalog import store as catalog_store
    routed = catalog_store.load().by_id["treg.linkedin.user.posts"]
    assert rules.linkedin_tool(routed)
    await _block("linkedin", HANDLE)
    assert await _refuses(routed, [("username", HANDLE)])


def test_an_own_tool_marker_is_a_linkedin_tool_by_its_host_or_path(suppression_on):
    fetchin = call_suppression.endpoint_for_upstream("https://api.fetchin.io/unknown/x", "GET", [])
    mixed = call_suppression.endpoint_for_upstream("https://api.harvestapi.io/unknown/x", "GET", [])
    named = call_suppression.endpoint_for_upstream("https://api.harvestapi.io/linkedin/unknown", "GET", [])
    assert rules.linkedin_tool(fetchin) and rules.linkedin_tool(named)
    assert mixed == {"people_data": True, "host_only": True}
