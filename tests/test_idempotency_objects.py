"""Large retry answers in object storage: replayed whole, never run twice, erased with their call."""
import asyncio
import contextvars

import pytest
from sqlmodel import select

from treg.application import call_data_erasure, media
from treg.application.call import idempotency
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import IdempotentCall
from fake_object_store import MemoryObjectStore
from test_marketplace_call import EP, _balance, platform_on  # noqa: F401

URL = f"/call/{EP}?aweme_id=7"


@pytest.fixture
def bucket(platform_on, monkeypatch):
    monkeypatch.setenv("TREG_IDEMPOTENCY_OBJECT_MIN_BYTES", "1")
    get_settings.cache_clear()
    store = MemoryObjectStore()
    media.use_store(store)
    yield store
    media.use_store(None)


async def _get(clients, key="k"):
    return await clients.get(URL, headers={"Idempotency-Key": key})


async def _claim(key="k") -> IdempotentCall:
    async with session_maker() as db:
        return (await db.execute(select(IdempotentCall).where(IdempotentCall.key == key))).scalar_one()


async def test_a_large_answer_replays_from_its_object(clients, bucket):
    first = await _get(clients)
    await idempotency.drain()
    row = await _claim()
    assert row.status == "done" and row.response_body is None
    assert bucket.objects == {row.response_object: first.content}
    before = await _balance(clients)
    again = await _get(clients)
    assert again.status_code == 200 and again.content == first.content
    assert again.headers["X-Treg-Idempotent-Replay"] == "true"
    assert again.headers["X-Treg-Call-Id"] == first.headers["X-Treg-Call-Id"]
    assert await _balance(clients) == before


async def test_a_small_answer_stays_in_the_row(clients, bucket, monkeypatch):
    monkeypatch.setenv("TREG_IDEMPOTENCY_OBJECT_MIN_BYTES", "1000000")
    get_settings.cache_clear()
    first = await _get(clients)
    row = await _claim()
    assert row.response_body == first.content and row.response_object is None and not bucket.objects


async def test_turning_it_off_still_replays_what_was_stored(clients, bucket, monkeypatch):
    first = await _get(clients)
    await idempotency.drain()
    monkeypatch.setenv("TREG_IDEMPOTENCY_OBJECT_MIN_BYTES", "0")
    get_settings.cache_clear()
    assert (await _get(clients)).content == first.content


async def test_the_response_does_not_wait_and_a_retry_meanwhile_never_runs(clients, bucket, monkeypatch):
    gate, put = asyncio.Event(), bucket.put_named

    async def slow(name, body):
        await gate.wait()
        await put(name, body)
    monkeypatch.setattr(bucket, "put_named", slow)
    first = await _get(clients)
    assert first.status_code == 200 and (await _claim()).status == "pending"
    before = await _balance(clients)
    meanwhile = await _get(clients)
    assert meanwhile.status_code == 409
    assert meanwhile.json()["detail"]["call_id"] == first.headers["X-Treg-Call-Id"]
    gate.set()
    await idempotency.drain()
    assert (await _get(clients)).content == first.content
    assert await _balance(clients) == before


async def test_a_failed_upload_keeps_the_answer_in_the_row(clients, bucket):
    bucket.fail_puts = 1
    first = await _get(clients)
    await idempotency.drain()
    row = await _claim()
    assert row.status == "done" and row.response_body == first.content and row.response_object is None
    assert (await _get(clients)).content == first.content


async def test_an_upload_that_hangs_gives_up_and_keeps_the_row(clients, bucket, monkeypatch):
    monkeypatch.setattr(idempotency, "_OBJECT_PUT_TIMEOUT_S", 0.01)
    monkeypatch.setattr(bucket, "put_named", lambda *_: asyncio.sleep(60))
    first = await _get(clients)
    await idempotency.drain()
    assert (await _claim()).response_body == first.content


async def test_too_much_waiting_goes_to_the_row(clients, bucket, monkeypatch):
    monkeypatch.setattr(idempotency, "_STORING_MAX_BYTES", 0)
    first = await _get(clients)
    assert (await _claim()).response_body == first.content and not bucket.objects
    assert idempotency._storing_bytes == 0


@pytest.mark.parametrize("damage", ["gone", "altered"])
async def test_a_lost_object_is_a_410_and_never_a_second_run(clients, bucket, damage):
    await _get(clients)
    await idempotency.drain()
    [name] = bucket.objects
    if damage == "gone":
        del bucket.objects[name]
    else:
        bucket.objects[name] = b"{}"
    before = await _balance(clients)
    lost = await _get(clients)
    assert lost.status_code == 410 and lost.json()["detail"]["error"] == "idempotency_response_lost"
    assert await _balance(clients) == before


async def test_a_store_that_does_not_answer_is_a_503_and_the_same_key_works_later(clients, bucket):
    first = await _get(clients)
    await idempotency.drain()
    bucket.fail_gets = True
    before = await _balance(clients)
    down = await _get(clients)
    assert down.status_code == 503 and int(down.headers["Retry-After"]) > 0
    assert down.json()["detail"]["error"] == "idempotency_response_unavailable"
    bucket.fail_gets = False
    assert (await _get(clients)).content == first.content
    assert await _balance(clients) == before


async def test_an_erasure_deletes_the_object(clients, bucket):
    first = await _get(clients)
    kept = await _get(clients, "other")
    await idempotency.drain()
    ref, org_id = first.headers["X-Treg-Call-Id"], (await clients.get("/orgs")).json()[0]["org_id"]
    plan = await call_data_erasure.dry_run(org_id, [ref])
    result = await call_data_erasure.execute(org_id, [ref], plan.fingerprint)
    assert result.errors == [] and result.replays_erased == 1
    assert list(bucket.objects) == [(await _claim("other")).response_object]
    gone = await _get(clients)
    assert gone.status_code == 410 and gone.json()["detail"]["error"] == "erased"
    assert (await _get(clients, "other")).content == kept.content


async def test_an_erasure_during_the_upload_leaves_nothing_to_replay(clients, bucket, monkeypatch):
    gate, put = asyncio.Event(), bucket.put_named

    async def slow(name, body):
        await gate.wait()
        await put(name, body)
    monkeypatch.setattr(bucket, "put_named", slow)
    first = await _get(clients)
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    ref = first.headers["X-Treg-Call-Id"]
    plan = await call_data_erasure.dry_run(org_id, [ref])
    result = await call_data_erasure.execute(org_id, [ref], plan.fingerprint)
    assert result.errors == [] and plan.replays == result.replays_erased == 1
    gate.set()
    await idempotency.drain()
    assert bucket.put_calls == 1 and not bucket.objects
    gone = await _get(clients)
    assert gone.status_code == 410 and gone.json()["detail"]["error"] == "erased"
    assert gone.headers["X-Treg-Original-Cost-Micro"] == first.headers["X-Treg-Cost-Micro"] != "0"


async def test_a_slow_delete_holds_up_no_other_answer(clients, bucket, monkeypatch):
    uploads, deletes, deleting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    put, remove = bucket.put_named, bucket.delete_named

    async def slow_put(name, body):
        await uploads.wait()
        await put(name, body)

    async def slow_delete(name):
        deleting.set()
        await deletes.wait()
        await remove(name)
    monkeypatch.setattr(bucket, "put_named", slow_put)
    monkeypatch.setattr(bucket, "delete_named", slow_delete)
    erased = await _get(clients)
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        await idempotency.erase_replays(db, org_id, [erased.headers["X-Treg-Call-Id"]])
        await db.commit()
    uploads.set()
    await asyncio.wait_for(deleting.wait(), 5)
    other = await _get(clients, "other")
    async with asyncio.timeout(5):
        while (await _claim("other")).status != "done":
            await asyncio.sleep(0.01)
    assert (await _get(clients, "other")).content == other.content
    deletes.set()
    await idempotency.drain()
    assert list(bucket.objects) == [(await _claim("other")).response_object]


async def test_the_upload_keeps_no_context_and_takes_no_request_connection(clients, bucket, monkeypatch):
    asked = contextvars.ContextVar("asked", default="nothing")
    seen, put, api = [], bucket.put_named, idempotency.session_maker

    async def look(name, body):
        seen.append(asked.get())
        monkeypatch.setattr(idempotency, "session_maker", lambda: pytest.fail("the request pool"))
        await put(name, body)
    monkeypatch.setattr(bucket, "put_named", look)
    asked.set("a call's credentials")
    await _get(clients)
    await idempotency.drain()
    monkeypatch.setattr(idempotency, "session_maker", api)
    assert seen == ["nothing"] and (await _claim()).response_object


async def test_an_erasure_by_a_build_without_the_column_is_honoured(clients, bucket):
    await _get(clients)
    await idempotency.drain()
    async with session_maker() as db:
        row = (await db.execute(select(IdempotentCall))).scalar_one()
        row.response_status, row.response_body = 410, b'{"detail":{"error":"erased"}}'
        await db.commit()
    gone = await _get(clients)
    assert gone.status_code == 410 and gone.json()["detail"]["error"] == "erased"


def test_startup_refuses_it_without_a_bucket(monkeypatch):
    monkeypatch.setenv("TREG_IDEMPOTENCY_OBJECT_MIN_BYTES", "16384")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="not configured"):
        idempotency.validate_configuration()
    get_settings.cache_clear()
