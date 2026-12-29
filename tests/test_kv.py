"""The shared key-value store: windowed counters that fail closed."""
import os
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from treg.config import get_settings
from treg.infra import kv


@pytest.mark.parametrize('operation', ('take', 'ping'))
@pytest.mark.parametrize('cancel', (False, True))
async def test_optional_operations_keep_short_deadlines_and_propagate_cancellation(
    monkeypatch, operation, cancel,
):
    entered, stopped = asyncio.Event(), asyncio.Event()
    faults = MagicMock()
    monkeypatch.setattr(kv, '_note_fault', faults)

    async def blocked():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    pipe = MagicMock()
    pipe.__aenter__.return_value = pipe
    pipe.execute = AsyncMock(side_effect=blocked)
    store = kv.RedisStore.__new__(kv.RedisStore)
    store._client = SimpleNamespace(pipeline=lambda **kwargs: pipe, ping=blocked)
    started = time.monotonic()
    task = asyncio.create_task(store.take('key', 5, 60) if operation == 'take' else store.ping())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            faults.assert_not_called()
        else:
            assert await task is False
            assert 0.15 <= time.monotonic() - started < 0.6
            faults.assert_called_once()
            assert isinstance(faults.call_args.args[0], TimeoutError)
            assert faults.call_args.kwargs['op'] == ('use' if operation == 'take' else 'ping')
            assert faults.call_args.kwargs['timeout_s'] == kv._OPTIONAL_TIMEOUT_S
        assert stopped.is_set()
        if operation == 'take':
            pipe.__aexit__.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_local_window_counts_then_expires(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    store = kv.LocalStore()
    assert [await store.take('k', 2, 60) for _ in range(3)] == [True, True, False]
    assert await store.take('other', 2, 60)  # keys are independent
    clock[0] += 59
    assert not await store.take('k', 2, 60)
    clock[0] += 2  # the window started at the first take and is now over
    assert await store.take('k', 2, 60)


async def test_take_first_uses_the_first_budget_with_room_and_skips_a_zero_one():
    store = kv.LocalStore()
    budgets = [('first', 1), ('second', 1)]
    assert [await store.take_first(budgets, 60) for _ in range(3)] == [0, 1, None]
    assert await store.take_first([('off', 0), ('third', 1)], 60) == 1
    assert 'off' not in store._windows  # a zero budget is never counted


async def test_take_first_waits_for_a_slow_redis_once():
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    store = kv.RedisStore.__new__(kv.RedisStore)
    store._client = SimpleNamespace(eval=blocked)
    started = time.monotonic()
    assert await store.take_first([('a', 5), ('b', 5)], 60) is None  # spent, never free
    assert entered.is_set()
    assert time.monotonic() - started < kv._OPTIONAL_TIMEOUT_S * 1.9  # one deadline for both


async def test_local_store_is_bounded(monkeypatch):
    monkeypatch.setattr(kv, '_LOCAL_MAX_KEYS', 4)
    clock = [0.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    store = kv.LocalStore()
    for i in range(4):
        await store.take(f'old{i}', 1, 10)
    clock[0] += 11  # all expired: eviction drops them instead of growing
    await store.take('new', 1, 10)
    assert set(store._windows) == {'new'}
    for i in range(4):
        await store.take(f'live{i}', 1, 100)
    assert len(store._windows) <= 4  # live keys past the bound: the oldest windows go


async def test_unreachable_redis_fails_closed_and_fast():
    store = kv.RedisStore('redis://127.0.0.1:1')
    started = time.monotonic()
    assert await store.take('k', 5, 60) is False
    assert await store.ping() is False
    assert await store.acquire_lease('lease', 'token', 1000) == 'unavailable'
    assert await store.renew_lease('lease', 'token', 1000) == 'unavailable'
    assert await store.release_lease('lease', 'token') == 'unavailable'
    assert time.monotonic() - started < 2
    await store.aclose()


def test_store_follows_configuration(monkeypatch):
    monkeypatch.setattr(kv, '_store', None)
    monkeypatch.setattr(get_settings(), 'kv_url', '')
    assert isinstance(kv.store(), kv.LocalStore) and not kv.configured()
    monkeypatch.setattr(kv, '_store', None)
    monkeypatch.setattr(get_settings(), 'kv_url', 'redis://127.0.0.1:1')
    assert isinstance(kv.store(), kv.RedisStore) and kv.configured()
    monkeypatch.setattr(kv, '_store', None)


async def test_admin_kv_reports_the_fallback(clients, monkeypatch):
    assert (await clients.get('/admin/kv')).status_code in (401, 403)
    monkeypatch.setattr(get_settings(), 'admin_token', 'kv-admin')
    response = await clients.get('/admin/kv', headers={'X-Treg-Token': 'kv-admin'})
    assert response.json() == {'configured': False, 'reachable': True}


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_window():
    store = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    key = f'treg-test:{time.time_ns()}'
    try:
        assert await store.ping()
        assert [await store.take(key, 2, 5) for _ in range(3)] == [True, True, False]
        ttl = await store._client.ttl(key)
        assert 0 < ttl <= 5
    finally:
        await store._client.delete(key)
        await store.aclose()


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_reads_many_texts_in_one_round_trip():
    store = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    base = f'treg-test:texts:{time.time_ns()}'
    sent = []
    mget = store._client.mget

    async def counted(keys):
        sent.append(list(keys))
        return await mget(keys)

    store._client.mget = counted
    try:
        assert await store.set_text(f'{base}:a', 'one', 30)
        assert await store.set_text(f'{base}:b', 'two', 30)
        keys = [f'{base}:b', f'{base}:missing', f'{base}:a', f'{base}:b']
        assert await store.get_texts(keys) == ['two', None, 'one', 'two']
        assert await store.get_texts([]) == []
        assert len(sent) == 1
    finally:
        await store._client.delete(f'{base}:a', f'{base}:b')
        await store.aclose()


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_gives_a_taken_text_to_one_reader():
    store, key = kv.RedisStore(os.environ['TREG_TEST_KV_URL']), f'treg-test:take:{time.time_ns()}'
    try:
        assert await store.set_text(key, 'one', 30)
        assert sorted(await asyncio.gather(*(store.take_text(key) for _ in range(5))), key=str) == [None] * 4 + ['one']
    finally:
        await store._client.delete(key)
        await store.aclose()


async def test_local_texts_read_in_order():
    store = kv.LocalStore()
    await store.set_text('a', 'one', 30)
    assert await store.get_texts(['missing', 'a']) == [None, 'one']


async def test_local_counters_do_not_claim_distributed_lease_support():
    store = kv.LocalStore()
    assert await store.acquire_lease('lease', 'owner', 1000) == 'unavailable'
    assert await store.renew_lease('lease', 'owner', 1000) == 'unavailable'
    assert await store.release_lease('lease', 'owner') == 'unavailable'


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_clients_exclude_each_other_and_only_the_owner_releases():
    first = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    second = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    key = f'treg-test:money-lease:{time.time_ns()}'
    try:
        results = await asyncio.gather(first.acquire_lease(key, 'first', 3000),
                                       second.acquire_lease(key, 'second', 3000))
        assert sorted(results) == ['acquired', 'busy']
        winner = 'first' if results[0] == 'acquired' else 'second'
        loser = 'second' if winner == 'first' else 'first'
        assert await second.release_lease(key, loser) == 'lost'
        assert await first.renew_lease(key, winner, 5000) == 'renewed'
        assert await first._client.pttl(key) > 3000
        assert await second.release_lease(key, winner) == 'released'
        assert await first._client.get(key) is None
    finally:
        await first._client.delete(key)
        await asyncio.gather(first.aclose(), second.aclose())


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_expired_owner_cannot_renew_or_delete_replacement():
    first = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    second = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    key = f'treg-test:money-lease:{time.time_ns()}'
    try:
        assert await first.acquire_lease(key, 'old-owner', 20) == 'acquired'
        await asyncio.sleep(0.05)
        assert await second.acquire_lease(key, 'new-owner', 3000) == 'acquired'
        assert await first.renew_lease(key, 'old-owner', 5000) == 'lost'
        assert await first.release_lease(key, 'old-owner') == 'lost'
        assert await second._client.get(key) == 'new-owner'
    finally:
        await first._client.delete(key)
        await asyncio.gather(first.aclose(), second.aclose())


async def _exercise_in_flight_mark(store, call_ref: str) -> None:
    assert await store.call_in_flight(call_ref) is False
    assert await store.renew_call_in_flight(call_ref, 60_000) is False, "a gone mark is not set again"
    assert await store.call_in_flight(call_ref) is False
    assert await store.mark_call_in_flight(call_ref, 60_000)
    assert await store.renew_call_in_flight(call_ref, 60_000)
    assert await store.call_in_flight(call_ref) is True
    await store.clear_call_in_flight(call_ref)
    assert await store.call_in_flight(call_ref) is False


async def test_local_in_flight_mark_is_set_renewed_only_while_there_and_cleared():
    await _exercise_in_flight_mark(kv.LocalStore(), 'local-owner')


async def test_an_unreachable_store_cannot_say_whether_a_call_is_in_flight():
    store = kv.RedisStore('redis://127.0.0.1:1')
    assert await store.mark_call_in_flight('owner', 1000) is False
    assert await store.renew_call_in_flight('owner', 1000) is False
    assert await store.call_in_flight('owner') is None
    await store.clear_call_in_flight('owner')
    await store.aclose()


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_in_flight_mark_is_set_renewed_only_while_there_and_cleared():
    store = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    try:
        await _exercise_in_flight_mark(store, f'treg-test-{time.time_ns()}')
    finally:
        await store.aclose()


async def test_an_unreachable_store_clears_and_sets_a_batch_of_marks_within_one_timeout():
    store = kv.RedisStore('redis://127.0.0.1:1')
    refs = [f'owner-{i}' for i in range(500)]
    started = time.monotonic()
    await store.mark_calls_in_flight(refs, 1000)
    await store.clear_calls_in_flight(refs)
    assert time.monotonic() - started < 1
    await store.aclose()


async def test_local_marks_are_set_and_cleared_in_batches_a_lost_one_included():
    store = kv.LocalStore()
    await store.mark_call_in_flight('a', 60_000)
    await store.mark_calls_in_flight(['a', 'lost'], 60_000)
    assert await store.call_in_flight('a') is True and await store.call_in_flight('lost') is True
    await store.clear_calls_in_flight(['a', 'lost'])
    assert await store.call_in_flight('a') is False and await store.call_in_flight('lost') is False


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_marks_are_set_and_cleared_in_one_batch_a_lost_one_included():
    store = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    base = f'treg-test-{time.time_ns()}'
    try:
        await store.mark_call_in_flight(f'{base}-a', 60_000)
        await store.mark_calls_in_flight([f'{base}-a', f'{base}-lost'], 60_000)
        assert await store.call_in_flight(f'{base}-a') is True
        assert await store.call_in_flight(f'{base}-lost') is True
        await store.clear_calls_in_flight([f'{base}-a', f'{base}-lost'])
        assert await store.call_in_flight(f'{base}-a') is False
        assert await store.call_in_flight(f'{base}-lost') is False
    finally:
        await store.aclose()


@pytest.mark.skipif(not os.environ.get('TREG_TEST_KV_URL'), reason='set TREG_TEST_KV_URL to a scratch Redis')
async def test_real_redis_take_first():
    store = kv.RedisStore(os.environ['TREG_TEST_KV_URL'])
    base = f'treg-test:first:{time.time_ns()}'
    budgets = [(f'{base}:a', 1), (f'{base}:b', 1)]
    try:
        assert [await store.take_first(budgets, 5) for _ in range(3)] == [0, 1, None]
        assert 0 < await store._client.ttl(f'{base}:b') <= 5
        assert await store.take_first([(f'{base}:off', 0)], 5) is None
        assert not await store._client.exists(f'{base}:off')
    finally:
        await store._client.delete(f'{base}:a', f'{base}:b')
        await store.aclose()
