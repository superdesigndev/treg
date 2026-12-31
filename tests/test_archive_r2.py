"""R2 double writes and reads through /call and /calls, with no real object network."""
import asyncio
from collections import Counter
import hashlib
from pathlib import Path

import pytest
from sqlalchemy import event, select

from treg import archive, archive_bodies, audit, bootstrap
from treg.application.call import service
from treg.config import get_settings
from treg.infra import db
from treg.models import ArchiveKey, ArchiveSnapshot
from tests.fake_object_store import MemoryObjectStore
from tests.test_marketplace_call import _fake_relay

EP = 'tikhub.tiktok.video.comments'
RAW = b'{"data":{"comments":[{"text":"hello"}]}}'
URL = '/call/' + EP + '?aweme_id=7'


@pytest.fixture
async def r2(monkeypatch):
    monkeypatch.setenv('TREG_PLATFORM_KEY_TIKHUB', 'test-platform-key')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tikhub')
    get_settings.cache_clear()
    s = get_settings()
    for name, value in {
        'archive_mode': 'serve', 'archive_body_write': 'both',
        'archive_serve_endpoints': EP, 'archive_serve_percent': 100,
        'archive_object_store_endpoint': 'https://' + 'a' * 32 + '.r2.cloudflarestorage.com', 'archive_object_store_bucket': 'treg-dev',
        'archive_object_store_access_key_id': 'test-access', 'archive_object_store_secret_access_key': 'test-secret',
    }.items():
        monkeypatch.setattr(s, name, value)
    store = MemoryObjectStore()
    bootstrap.configure_archive_object_store(store)
    # Enforce the invariant at the actual I/O seam, including request dependency sessions and
    # the background pool. Other requests may use DB concurrently; this task must own none.
    held = Counter()
    def checkout(connection, record, proxy):
        owner = asyncio.current_task()
        record.info['r2_test_owner'] = owner
        held[owner] += 1
    def checkin(connection, record):
        held[record.info.pop('r2_test_owner', None)] -= 1
    engines = {engine.sync_engine for engine in db._engines}
    for engine in engines:
        event.listen(engine, 'checkout', checkout)
        event.listen(engine, 'checkin', checkin)
    def check_io():
        assert held[asyncio.current_task()] == 0, 'object I/O holds a DB connection'
    store.check_io = check_io
    monkeypatch.setattr(service, 'relay', _fake_relay(200, RAW))
    yield store
    await archive.drain()
    bootstrap.configure_archive_object_store(None)
    for engine in engines:
        event.remove(engine, 'checkout', checkout)
        event.remove(engine, 'checkin', checkin)
    get_settings.cache_clear()


async def snapshots():
    async with db.session_maker() as s:
        return (await s.execute(select(ArchiveSnapshot).order_by(ArchiveSnapshot.id))).scalars().all()


# An auxiliary path (admin) reads R2 first only under the switch it shares (result).
@pytest.mark.parametrize('path,switch', [('lookup', 'lookup'), ('admin', 'result')])
@pytest.mark.parametrize('outcome', ['r2', 'db_fallback', 'unavailable'])
async def test_legacy_read_reports_final_source(r2, monkeypatch, path, switch, outcome):
    from treg import analytics
    monkeypatch.setattr(get_settings(), 'archive_body_read_' + switch, 'r2-first')
    digest = archive.content_hash(RAW)
    if outcome == 'r2':
        r2.objects[digest] = RAW
    pointer = archive_bodies.BodyPointer(digest, None, RAW if outcome == 'db_fallback' else None, None)
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props: events.append((name, props)))
    actual = await archive_bodies.read(pointer, path)
    assert actual == (None if outcome == 'unavailable' else RAW)
    (name, report), = events
    assert name == 'archive_body_read' and report['outcome'] == outcome
    assert report['path'] == path and report['storage'] == 'legacy'
    assert report['source'] == {'r2': 'r2', 'db_fallback': 'db', 'unavailable': 'none'}[outcome]
    assert report['fallback_reason'] == ('none' if outcome == 'r2' else 'not_found')
    assert report['r2_attempts'] == 1 and report['total_ms'] >= report['r2_read_ms']
    assert 'snapshot_id' not in report  # Inline pointers have no snapshot identity.
    assert digest not in str(report) and RAW.decode() not in str(report)


@pytest.mark.parametrize('outcome', ['r2', 'db_fallback', 'unavailable'])
async def test_only_routine_reads_are_sampled(r2, monkeypatch, outcome):
    from treg import analytics
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    monkeypatch.setattr(get_settings(), 'archive_body_event_sample_percent', 0.0)
    digest = archive.content_hash(RAW)
    if outcome == 'r2':
        r2.objects[digest] = RAW
    pointer = archive_bodies.BodyPointer(digest, None, RAW if outcome == 'db_fallback' else None, None)
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props: events.append((name, props)))
    await archive_bodies.read(pointer, 'lookup')
    if outcome == 'r2':
        assert events == []
    else:
        (name, report), = events
        assert report['outcome'] == outcome and report['sample_weight'] == 1.0


@pytest.mark.parametrize('outcome', ['r2', 'db_fallback', 'unavailable'])
async def test_observation_identifies_only_failed_selected_snapshot(clients, r2, monkeypatch, outcome):
    from treg import analytics
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    for _ in range(2):
        await clients.get(URL, headers={'Cache-Control': 'no-cache'})
        await archive.drain()
    async with db.session_maker() as s:
        rows = (await s.execute(select(ArchiveSnapshot).order_by(ArchiveSnapshot.id))).scalars().all()
        carrier, selected = rows
        assert selected.body_of == carrier.id
        for row in rows:
            row.body_storage = None
            if outcome != 'db_fallback':
                row.body = None
            s.add(row)
        selected_id = selected.id
        await s.commit()
    if outcome != 'r2':
        r2.objects.clear()
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props: events.append((name, props)))
    actual = await archive._read_change_body(selected_id)
    assert actual == (None if outcome == 'unavailable' else RAW)
    (name, report), = events
    assert name == 'archive_body_read' and report['outcome'] == outcome
    assert report['path'] == 'observation' and report['storage'] == 'legacy'
    if outcome == 'unavailable':
        assert report['snapshot_id'] == selected_id
    else:
        assert 'snapshot_id' not in report
    assert archive.content_hash(RAW) not in str(report) and RAW.decode() not in str(report)


@pytest.mark.parametrize('failure', ['db_error', 'cancelled'])
@pytest.mark.parametrize('snapshot_id', [None, 123])
async def test_read_failure_and_cancellation_finish_observation(r2, monkeypatch, failure, snapshot_id):
    from treg import analytics
    monkeypatch.setattr(get_settings(), 'archive_body_read_result', 'r2-first')
    async def fail(*args):
        if failure == 'cancelled':
            raise asyncio.CancelledError()
        raise RuntimeError('private database details')
    monkeypatch.setattr(archive_bodies, '_db_fallback', fail)
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props: events.append(props))
    with pytest.raises(asyncio.CancelledError if failure == 'cancelled' else RuntimeError):
        pointer = archive_bodies.BodyPointer(archive.content_hash(RAW), None, None, None, snapshot_id)
        await archive_bodies.read(pointer, 'result')
    assert len(events) == 1 and events[0]['outcome'] == failure
    assert events[0]['source'] == 'none' and 'private database details' not in str(events)
    if failure == 'db_error' and snapshot_id is not None:
        assert events[0]['snapshot_id'] == snapshot_id
    else:
        assert 'snapshot_id' not in events[0]


@pytest.mark.parametrize('analytics_failure', ['queue_full', 'internal_error'])
async def test_read_survives_analytics_failure(r2, monkeypatch, analytics_failure):
    from treg import analytics
    monkeypatch.setattr(get_settings(), 'archive_body_read_result', 'r2-first')
    digest = archive.content_hash(RAW)
    monkeypatch.setattr(analytics, 'enabled', lambda: True)
    monkeypatch.setattr(analytics, '_queue', [])
    if analytics_failure == 'queue_full':
        monkeypatch.setattr(analytics, '_MAX_PENDING', 0)
    else:
        def broken_flusher():
            raise RuntimeError('analytics unavailable')
        monkeypatch.setattr(analytics, '_ensure_flusher', broken_flusher)
    pointer = archive_bodies.BodyPointer(digest, None, RAW, None)
    assert await archive_bodies.read(pointer, 'result') == RAW


@pytest.mark.parametrize('missing', [False, True])
async def test_admin_reads_migrated_reference_and_falls_back_on_admin_pool(clients, r2, monkeypatch, missing):
    monkeypatch.setattr(get_settings(), 'admin_token', 'ADM-TOKEN')
    monkeypatch.setattr(get_settings(), 'archive_body_read_result', 'r2-first')
    for _ in range(2):
        await clients.get(URL, headers={'Cache-Control': 'no-cache'})
        await archive.drain()
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        for snap in (await s.execute(select(ArchiveSnapshot))).scalars():
            snap.body_storage = None
            if not missing:
                snap.body = None
            s.add(snap)
        await s.commit()
    if missing:
        r2.objects.clear()
    original = db.admin_session_maker
    fallbacks = []
    def admin_session():
        fallbacks.append(True)
        return original()
    monkeypatch.setattr(db, 'admin_session_maker', admin_session)
    response = await clients.get(f'/admin/archive/body?key_hash={key.key_hash}&version=2',
                                 headers={'X-Treg-Token': 'ADM-TOKEN'})
    assert response.status_code == 200
    assert response.json()['body_text'] == RAW.decode()
    assert response.json()['carried_by_version'] == 1
    # One admin route session, plus the common reader's fallback session on a miss.
    assert len(fallbacks) == (2 if missing else 1)


async def _arena_migrated_record():
    from tests.test_arena_insights import record
    from treg.models import CallRecord
    raw = b'{"data":{"email":"found@example.test"}}'
    ident = await record('historical', response={'data': {'email': 'found@example.test'}})
    async with db.session_maker() as s:
        row = await s.get(CallRecord, ident)
        snap = (await s.execute(select(ArchiveSnapshot))).scalar_one()
        snap.content_hash = row.archive_content_hash = archive.content_hash(raw)
        snap.body, snap.enc, snap.body_storage = None, None, None
        s.add(snap)
        s.add(row)
        await s.commit()
    return raw


async def test_evidence_reads_a_migrated_body_without_holding_a_connection(clients, r2, monkeypatch):
    from treg.application import arena_insights
    from treg.models import CallRecord
    monkeypatch.setattr(get_settings(), 'archive_body_read_result', 'r2-first')
    raw = await _arena_migrated_record()
    await audit.drain()
    r2.objects[archive.content_hash(raw)] = raw
    def no_connections():
        assert all(getattr(e.sync_engine.pool, 'checkedout', lambda: 0)() == 0 for e in db._engines)
    r2.check_io = no_connections
    async with db.session_maker() as s:
        row = (await s.execute(select(CallRecord))).scalar_one()
    evidence = await arena_insights._evidence([row])
    assert evidence[row.id][2] == {'data': {'email': 'found@example.test'}} and r2.get_calls == 1


async def test_legacy_initialization_reads_r2_before_write_lock(clients, r2, monkeypatch):
    from tests.test_cache_result_admission import FOUND
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    common = dict(method='GET', endpoint_id='hunter.companies.emails', provider='hunter',
                  url='https://api.hunter.io/v2/domain-search?domain=example.com', caller_body=b'',
                  headers={}, status_code=200, media_type='application/json')
    await archive._store(**common, body=FOUND)
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        key.result_state = key.result_snapshot_id = key.result_observed_version = None
        snap = (await s.execute(select(ArchiveSnapshot))).scalar_one()
        snap.body = snap.enc = snap.body_storage = None
        s.add(key)
        s.add(snap)
        await s.commit()
    before = r2.get_calls
    await archive._store(**common, body=FOUND + b' ')
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        assert key.result_state == 'found' and key.stable_seen == 1
    assert r2.get_calls > before


@pytest.mark.parametrize('previous_state', ['found', 'empty'])
@pytest.mark.parametrize('reference', [False, True])
async def test_legacy_initialization_keeps_db_baseline_when_r2_precompare_times_out(
        clients, r2, monkeypatch, previous_state, reference):
    from tests.test_cache_result_admission import FOUND, EMPTY
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    common = dict(method='GET', endpoint_id='hunter.companies.emails', provider='hunter',
                  url='https://api.hunter.io/v2/domain-search?domain=example.com', caller_body=b'',
                  headers={}, status_code=200, media_type='application/json')
    await archive._store(**common, body=FOUND if previous_state == 'found' else EMPTY)
    if reference:
        await archive._store(**common, body=FOUND if previous_state == 'found' else EMPTY)
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        baseline_id = key.result_snapshot_id
        before = key.ttl_s, key.stable_seen, key.change_seen
        key.result_state = key.result_snapshot_id = key.result_observed_version = None
        s.add(key)
        await s.commit()
    attempted = asyncio.Event()
    async def stalled_get(key):
        r2.check_io()
        attempted.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(r2, 'get', stalled_get)
    # The bound also covers the database reads before the R2 get; 0.1 s could expire there under a
    # loaded parallel run, never reaching the stalled get this test is about. The get never returns,
    # so a wider bound still ends in the timeout.
    monkeypatch.setattr(archive, '_CHANGE_TIMEOUT_S', 1.0)
    await archive._store(**common, body=b'{}')  # Unknown must preserve the previous decisive result.
    assert attempted.is_set()
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        assert (key.result_state, key.result_snapshot_id) == (previous_state, baseline_id)
        assert (key.ttl_s, key.stable_seen, key.change_seen) == before


@pytest.mark.parametrize('failure', [None, 'missing_credentials', 'factory_error', 'sdk_init_error'])
async def test_asynctasks_worker_archives_and_drains_even_without_r2(r2, monkeypatch, caplog, failure):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from treg import call_events, worker
    from treg.application import asynctasks
    from treg.infra import object_store

    await db.reset_db()
    bootstrap.configure_archive_object_store(None)
    steps = []

    @asynccontextmanager
    async def opened(settings):
        steps.append('open')
        try:
            yield r2
        finally:
            steps.append('close')

    def broken():
        raise RuntimeError('cannot open store')

    async def verified():
        steps.append('verify')

    async def settle(*, limit):
        assert limit == 7
        await archive.store_terminal_response('terminal-test', 'tikhub', EP, 200, RAW)
        steps.append('settle')
        return asynctasks.TickResult(settled=1)

    async def drained():
        assert archive_bodies._store is (None if failure else r2)
        steps.append('drain')

    if failure != 'sdk_init_error':
        monkeypatch.setattr(object_store, 'open_r2', opened)
    monkeypatch.setattr(db, 'verify_db', verified)
    monkeypatch.setattr(asynctasks, 'settle_due', settle)
    monkeypatch.setattr(call_events, 'drain', drained)
    if failure == 'missing_credentials':
        monkeypatch.setattr(get_settings(), 'archive_object_store_secret_access_key', '')
    elif failure == 'factory_error':
        monkeypatch.setattr(bootstrap, 'archive_object_store', broken)
    elif failure == 'sdk_init_error':
        monkeypatch.setenv('AWS_CHECKSUM_ALGORITHM', 'CRC32')

    assert await worker._asynctasks_settle(SimpleNamespace(limit=7)) == 0
    assert archive_bodies._store is None
    snapshot, = await snapshots()
    warnings = [r.getMessage() for r in caplog.records if r.name == 'treg.asynctasks' and r.levelname == 'WARNING']
    if failure:
        assert steps == ['verify', 'settle', 'drain']
        assert snapshot.body_storage == 'db' and snapshot.body == RAW
        if failure == 'sdk_init_error':
            assert warnings == ['archive object store unavailable: GenericError']
        else:
            assert len(warnings) == 1 and warnings[0].startswith('archive object store unavailable: ')
    else:
        assert steps == ['open', 'verify', 'settle', 'drain', 'close']
        assert snapshot.body_storage == 'both' and r2.objects[snapshot.content_hash] == RAW
        assert not warnings


async def test_a_routine_store_is_sampled_and_carries_its_weight(clients, r2, monkeypatch):
    from treg import analytics
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    monkeypatch.setattr(get_settings(), 'archive_body_event_sample_percent', 1.0)
    monkeypatch.setattr(analytics.random, 'random', lambda: 0.5)
    assert (await clients.get(URL)).status_code == 200
    await archive.drain()
    assert not [p for name, p in events if name == 'archive_body_stored']
    monkeypatch.setattr(analytics.random, 'random', lambda: 0.001)
    assert (await clients.get(URL, headers={'Cache-Control': 'no-cache'})).status_code == 200
    await archive.drain()
    stored = [p for name, p in events if name == 'archive_body_stored']
    assert len(stored) == 1 and stored[0]['sample_weight'] == 100.0


async def test_upload_precedes_pointer_and_call_does_not_wait(clients, r2, monkeypatch):
    # Warm catalog/auth initialization before measuring only the non-blocking archive behavior.
    with monkeypatch.context() as warm:
        warm.setattr(get_settings(), 'archive_mode', 'off')
        assert (await clients.get(URL)).status_code == 200
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    r2.gate = asyncio.Event()
    response = await asyncio.wait_for(clients.get(URL), 2)
    assert response.status_code == 200 and response.content == RAW
    await asyncio.wait_for(r2.entered.wait(), 2)
    assert await snapshots() == []
    assert len([p for name, p in events if name == 'tool_called']) == 1
    assert not [p for name, p in events if name == 'archive_body_stored']
    r2.gate.set()
    await archive.drain()
    rows = await snapshots()
    assert len(rows) == 1 and rows[0].body_storage == 'both'
    assert r2.objects[rows[0].content_hash] == RAW
    assert archive._unpack(rows[0].body, rows[0].enc) == RAW
    props = [p for name, p in events if name == 'archive_body_stored']
    assert len(props) == 1 and props[0]['upload_status'] == 'uploaded'
    assert props[0]['upload_ms'] >= 0
    assert props[0]['dropped'] is False
    assert props[0]['failure_phase'] is None
    for phase in ('record_key_wait', 'record_sem_wait', 'compare', 'record_db'):
        assert props[0][phase + '_ms'] >= 0


@pytest.mark.parametrize('phase', ['record_key_wait', 'record_sem_wait', 'record_db'])
async def test_call_reports_where_archive_db_deadline_expires(clients, r2, monkeypatch, phase, caplog):
    # The upstream answer and R2 object succeed even when archive indexing cannot finish.
    monkeypatch.setattr(archive, '_STORE_TIMEOUT_S', .15)
    blocked = asyncio.Lock()
    await blocked.acquire()
    if phase == 'record_key_wait':
        monkeypatch.setattr(archive, '_get_key_lock', lambda key: blocked)
    elif phase == 'record_sem_wait':
        monkeypatch.setattr(archive, '_get_sem', lambda: blocked)
    else:
        async def blocked_store(**kwargs):
            await asyncio.Event().wait()
        monkeypatch.setattr(archive, '_store_locked', blocked_store)
    monkeypatch.setattr(get_settings(), 'archive_body_event_sample_percent', 0.0)
    reports = []
    monkeypatch.setattr(service.analytics, 'capture',
                        lambda who, name, props, **kw: reports.append(props)
                        if name == 'archive_body_stored' else None)
    try:
        response = await clients.get(URL)
        assert response.status_code == 200 and response.content == RAW
        await archive.drain()
    finally:
        blocked.release()
    assert r2.objects[archive.content_hash(RAW)] == RAW
    assert await snapshots() == []
    assert len(reports) == 1
    report = reports[0]
    assert report['drop_reason'] == 'record_timeout' and report['dropped'] is True
    assert report['sample_weight'] == 1.0
    assert not [r for r in caplog.records if 'record_timeout' in r.getMessage() and r.levelname == 'ERROR']
    assert [r for r in caplog.records if 'record_timeout' in r.getMessage()]
    assert report['failure_phase'] == phase
    assert report[phase + '_ms'] >= 40
    if phase != 'record_db':
        assert report['record_db_ms'] is None
    if phase == 'record_key_wait':
        assert report['record_sem_wait_ms'] is None


async def test_a_write_slot_freed_after_the_waits_share_of_the_budget_starts_no_work(
        clients, r2, monkeypatch):
    monkeypatch.setattr(archive, '_STORE_TIMEOUT_S', 1.2)
    sem = archive._get_sem()
    loop = asyncio.get_running_loop()
    for _ in range(archive._MAX_CONCURRENT_WRITES):
        await sem.acquire()

    freeing = []

    class FreedAfterTheWaitsShare:
        # Timed from the recorder's own wait, not the test's start: a loaded run can reach the
        # wait late, and a slot freed early would then fall inside the wait's share.
        async def acquire(self):
            if not freeing:
                freeing.extend(loop.call_later(1.0, sem.release)
                               for _ in range(archive._MAX_CONCURRENT_WRITES))
            return await sem.acquire()

        def __getattr__(self, name):
            return getattr(sem, name)
    monkeypatch.setattr(archive, '_get_sem', FreedAfterTheWaitsShare)
    started = []
    real_ignored_matches, real_store_locked = archive._ignored_matches, archive._store_locked
    async def ignored_matches(*args, **kwargs):
        started.append('compare')
        return await real_ignored_matches(*args, **kwargs)
    async def store_locked(**kwargs):
        started.append('write')
        return await real_store_locked(**kwargs)
    monkeypatch.setattr(archive, '_ignored_matches', ignored_matches)
    monkeypatch.setattr(archive, '_store_locked', store_locked)
    reports = []
    monkeypatch.setattr(service.analytics, 'capture',
                        lambda who, name, props, **kw: reports.append(props)
                        if name == 'archive_body_stored' else None)
    response = await clients.get(URL)
    assert response.status_code == 200 and response.content == RAW
    await archive.drain()
    assert started == []
    assert await snapshots() == []
    assert len(reports) == 1
    assert reports[0]['drop_reason'] == 'record_timeout'
    assert reports[0]['failure_phase'] == 'record_sem_wait'
    assert reports[0]['record_db_ms'] is None


async def test_a_landed_write_skips_the_change_observation_while_no_slot_is_free(
        clients, r2, monkeypatch):
    await archive._store(method='GET', endpoint_id=EP, provider='tikhub', url=URL,
                         caller_body=b'', headers={}, status_code=200,
                         media_type='application/json', body=b'{"before":1}',
                         plan=archive_bodies.WritePlan('db'))
    free, busy = asyncio.Semaphore(2), asyncio.Semaphore(0)
    sems = iter([free, busy])
    monkeypatch.setattr(archive, '_get_sem', lambda: next(sems))
    observed = []
    async def observe_change(*args, **kwargs):
        observed.append(args)
    monkeypatch.setattr(archive, '_observe_change', observe_change)
    skipped = archive.change_outcomes['skipped_busy']
    reports = []
    await asyncio.wait_for(archive._store(
        method='GET', endpoint_id=EP, provider='tikhub', url=URL, caller_body=b'',
        headers={}, status_code=200, media_type='application/json', body=RAW,
        plan=archive_bodies.WritePlan('db'),
        observation=archive_bodies.StorageReport(emit=reports.append)), 2)
    assert observed == []
    assert archive.change_outcomes['skipped_busy'] == skipped + 1
    assert len(reports) == 1 and reports[0]['dropped'] is False
    assert len(await snapshots()) == 2


async def test_a_write_admitted_at_once_may_use_the_whole_budget(clients, r2, monkeypatch):
    monkeypatch.setattr(archive, '_STORE_TIMEOUT_S', 1.2)
    real_store_locked = archive._store_locked
    async def slow_store_locked(**kwargs):
        await asyncio.sleep(0.6)
        return await real_store_locked(**kwargs)
    monkeypatch.setattr(archive, '_store_locked', slow_store_locked)
    reports = []
    monkeypatch.setattr(service.analytics, 'capture',
                        lambda who, name, props, **kw: reports.append(props)
                        if name == 'archive_body_stored' else None)
    response = await clients.get(URL)
    assert response.status_code == 200 and response.content == RAW
    await archive.drain()
    assert len(await snapshots()) == 1
    assert len(reports) == 1
    assert reports[0]['dropped'] is False and reports[0]['failure_phase'] is None


@pytest.mark.parametrize('mode', ['both', 'r2'])
async def test_upload_failure_falls_back_to_db_without_r2_pointer(clients, r2, monkeypatch, mode):
    monkeypatch.setattr(get_settings(), 'archive_body_write', mode)
    r2.fail_puts = 100
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    response = await clients.get(URL)
    assert response.content == RAW and response.status_code == 200
    await archive.drain()
    rows = await snapshots()
    assert len(rows) == 1 and rows[0].body_storage == 'db'
    assert archive._unpack(rows[0].body, rows[0].enc) == RAW
    assert not r2.objects
    props = [p for name, p in events if name == 'archive_body_stored']
    assert len(props) == 1
    assert props[0]['drop_reason'] == 'store_error'
    assert props[0]['upload_status'] == 'failed'
    assert props[0]['upload_attempts'] == 2
    assert props[0]['upload_retry_reason'] == 'store_error'
    assert props[0]['upload_retry_recovered'] is False
    assert props[0]['storage'] == 'db'
    assert props[0]['dropped'] is False


async def test_r2_only_upload_admission_failure_falls_back_to_db(clients, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    monkeypatch.setattr(get_settings(), 'archive_r2_max_pending', 0)
    events = []
    monkeypatch.setattr(service.analytics, 'capture',
                        lambda who, name, props, **kw: events.append((name, props)))

    response = await clients.get(URL)
    assert response.content == RAW and response.status_code == 200
    await archive.drain()

    rows = await snapshots()
    assert len(rows) == 1 and rows[0].body_storage == 'db'
    assert archive._unpack(rows[0].body, rows[0].enc) == RAW
    assert r2.put_calls == 0 and not r2.objects
    report = next(p for name, p in events if name == 'archive_body_stored')
    assert report['upload_status'] == 'dropped'
    assert report['drop_reason'] == 'upload_queue_full'
    assert report['storage'] == 'db' and report['dropped'] is False


async def test_r2_queue_has_independent_concurrency_and_sheds_observably(clients, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_r2_max_pending', 3)
    r2.gate = asyncio.Event()
    events = []
    dropped = asyncio.Event()
    def capture(who, name, props, **kw):
        events.append((name, props))
        if props.get('drop_reason') == 'upload_queue_full':
            dropped.set()
    monkeypatch.setattr(service.analytics, 'capture', capture)
    try:
        for i in range(4):
            monkeypatch.setattr(service, 'relay', _fake_relay(200, RAW + b' ' * i))
            await clients.get(URL + '&count=' + str(i))
        # Wait for the DB fallback's completion event, not an arbitrary scheduling delay.
        await asyncio.wait_for(dropped.wait(), 5)
        assert r2.put_calls == 3  # more uploads than the two DB write slots
        assert all(row.body_storage == 'db' for row in await snapshots())
    finally:
        r2.gate.set()
    await archive.drain()
    assert len(await snapshots()) == 4 and len(r2.objects) == 3
    assert len([p for name, p in events if name == 'tool_called']) == 4


@pytest.mark.parametrize('path', ['lookup', 'result', 'terminal'])
@pytest.mark.parametrize('fallback', [False, 'missing', 'corrupt', 'timeout'])
async def test_read_switches_and_fallback_without_db_connection(clients, r2, monkeypatch, path, fallback):
    monkeypatch.setattr(get_settings(), 'archive_body_read_' + path, 'r2-first')
    if path == 'terminal':
        await archive.store_terminal_response('terminal-test', 'tikhub', EP, 200, RAW)
    else:
        await clients.get(URL)
        await archive.drain()
        await audit.drain()
    if fallback == 'missing':
        r2.objects.clear()
    elif fallback == 'corrupt':
        r2.objects = {key: b'corrupt' for key in r2.objects}
    elif fallback == 'timeout':
        monkeypatch.setattr(get_settings(), 'archive_r2_read_timeout_s', 0.02)
        async def stalled_get(key):
            r2.check_io()
            r2.get_calls += 1
            await asyncio.Event().wait()
        monkeypatch.setattr(r2, 'get', stalled_get)
    async with db.session_maker() as s:
        for row in (await s.execute(select(ArchiveSnapshot))).scalars():
            row.body_storage = None
            if not fallback:
                # Includes backfilled legacy objects whose DB copies were subsequently pruned.
                row.body = None
            s.add(row)
        await s.commit()
    if path == 'lookup':
        response = await clients.get(URL)
        assert response.headers.get('x-treg-cache') == 'hit' and response.content == RAW
    elif path == 'result':
        call = (await clients.get('/calls')).json()[0]
        response = await clients.get(f"/calls/{call['id']}/result")
        assert response.status_code == 200
        assert response.json()['response']['body_text'] == RAW.decode()
    else:
        assert await archive.load_terminal_responses([('terminal-test', EP)]) == {'terminal-test': RAW}
    assert r2.get_calls > 0


async def test_terminal_snapshots_carry_the_recorded_status_and_use_the_given_sessions(clients, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_body_read_terminal', 'r2-first')
    await archive.store_terminal_response('terminal-404', 'tikhub', EP, 404, RAW)
    r2.objects.clear()  # the bytes now come from the DB fallback, through the given factory
    opened = []

    def factory():
        opened.append(True)
        return db.session_maker()
    assert await archive.load_terminal_snapshots(
        [('terminal-404', EP), ('absent', EP)], session_factory=factory) == {'terminal-404': (404, RAW)}
    assert len(opened) == 2  # the metadata session, then the fallback read
    assert await archive.load_terminal_responses([('terminal-404', EP)]) == {'terminal-404': RAW}


async def test_defaults_read_db_and_r2_only_has_no_db_carrier(clients, r2, monkeypatch):
    await clients.get(URL)
    await archive.drain()
    await clients.get(URL)
    assert r2.get_calls == 0
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    for _ in range(2):
        await clients.get(URL, headers={'Cache-Control': 'no-cache'})
        await archive.drain()
    rows = await snapshots()
    assert all(row.body is None and row.body_of is None and row.body_storage == 'r2' for row in rows[1:])
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    assert (await clients.get(URL)).content == RAW


async def test_terminal_retries_synchronously_bypassing_full_queue(clients, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_r2_max_pending_bytes', 1)
    r2.fail_puts = 2
    await archive.store_terminal_response('terminal-test', 'tikhub', EP, 200, RAW)
    assert r2.put_calls == 3
    assert (await snapshots())[0].body_storage == 'both'
    assert not archive_bodies._pending


async def test_pruner_strips_both_db_bytes_but_preserves_r2(clients, r2, monkeypatch):
    from datetime import timedelta
    for i in range(4):
        monkeypatch.setattr(service, 'relay', _fake_relay(200, RAW + b' ' * i))
        await clients.get(URL, headers={'Cache-Control': 'no-cache'})
        await archive.drain()
    async with db.session_maker() as s:
        for row in (await s.execute(select(ArchiveSnapshot))).scalars():
            row.fetched_at -= timedelta(days=40)
            s.add(row)
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        key.last_requested_at -= timedelta(days=40)
        key.ttl_s = archive.TTL_NEVER
        s.add(key)
        await s.commit()
    assert await archive.prune_once() == 3
    rows = await snapshots()
    assert all(row.body is None and row.body_storage == "r2" for row in rows[:-1])
    assert rows[-1].body is not None and rows[-1].body_storage == "both"
    for row in rows:
        assert await r2.get(row.content_hash) is not None


async def test_erasure_holds_no_connection_across_object_deletes(clients, r2, monkeypatch):
    """Team deletion erases the team's own-key bodies from R2 (archive.md, "Opting out"); the
    fixture's `check_io` asserts no DB connection is checked out by the deleting task while the
    store is being asked to delete, the same invariant the uploads are held to."""
    from tests.test_archive import OWN, _own_key, _vendor_says
    _vendor_says(monkeypatch, OWN)
    monkeypatch.delitem(__import__('treg.domain.catalog.store', fromlist=['load']).load().by_id[EP], 'cache')
    await _own_key(clients)
    await clients.get(URL)
    await archive.drain()
    assert hashlib.sha256(OWN).hexdigest() in r2.objects
    org = (await clients.get('/orgs')).json()[0]
    r = await clients.delete(f"/orgs/{org['org_id']}", params={'confirm': org['slug']})
    assert r.status_code == 200, r.text
    assert r2.delete_calls == 1 and hashlib.sha256(OWN).hexdigest() not in r2.objects


@pytest.mark.parametrize('setting', ['archive_body_write', 'archive_body_read_lookup',
                                    'archive_body_read_result', 'archive_body_read_terminal'])
async def test_startup_fails_before_db_when_r2_configuration_missing(monkeypatch, setting):
    from fastapi import FastAPI
    s = get_settings()
    monkeypatch.setattr(s, 'archive_mode', 'serve')
    monkeypatch.setattr(s, setting, 'both' if setting == 'archive_body_write' else 'r2-first')
    monkeypatch.setattr(s, 'archive_object_store_endpoint', '')
    async def no_db():
        pytest.fail('startup should reject missing R2 configuration before DB I/O')
    monkeypatch.setattr(bootstrap, 'verify_db', no_db)
    with pytest.raises(RuntimeError, match='Archive R2'):
        async with bootstrap._lifespan('control')(FastAPI()):
            pass


async def test_checksum_mismatch_is_not_published(clients, r2, monkeypatch):
    from treg.infra.object_store import ObjectInfo
    async def wrong(body, **kw):
        return ObjectInfo('0' * 64, len(body))
    monkeypatch.setattr(r2, 'put', wrong)
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    await clients.get(URL)
    await archive.drain()
    row = (await snapshots())[0]
    assert row.body_storage == 'db'
    assert archive._unpack(row.body, row.enc) == RAW
    assert not r2.objects


@pytest.mark.parametrize('path', ['/calls', '/calls/{ref}'])
async def test_activity_terminal_reads_release_request_session(clients, r2, monkeypatch, path):
    from treg.models import AsyncTaskRecord, CallRecord
    from treg.timeutil import utcnow_naive
    monkeypatch.setattr(get_settings(), 'archive_body_read_terminal', 'r2-first')
    await clients.get(URL)
    await archive.drain()
    await audit.drain()
    async with db.session_maker() as s:
        call = (await s.execute(select(CallRecord))).scalar_one()
        ref = call.call_ref
        s.add(AsyncTaskRecord(call_id=ref, org_id=call.org_id, endpoint_id=EP, provider='tikhub',
                              reserved_micro=0, settled_micro=0, status='settled',
                              next_check_at=utcnow_naive(), completed_at=utcnow_naive()))
        await s.commit()
    await archive.store_terminal_response(ref, 'tikhub', EP, 200, RAW)
    response = await clients.get(path.format(ref=ref))
    assert response.status_code == 200
    assert r2.get_calls > 0


@pytest.mark.parametrize("body", [RAW, b"\xff"])
async def test_call_result_releases_request_session_before_loading_terminal_snapshot(clients, r2, monkeypatch, body):
    from treg.models import AsyncTaskRecord, CallRecord
    from treg.timeutil import utcnow_naive

    monkeypatch.setattr(get_settings(), "archive_body_read_terminal", "r2-first")
    await clients.get(URL)
    await archive.drain()
    await audit.drain()
    async with db.session_maker() as session:
        call = (await session.execute(select(CallRecord))).scalar_one()
        ref = call.call_ref
        call.archive_key_hash = call.archive_content_hash = None
        session.add(AsyncTaskRecord(call_id=ref, org_id=call.org_id, endpoint_id=EP, provider="tikhub",
                                    reserved_micro=1, settled_micro=1, status="settled",
                                    next_check_at=utcnow_naive(), completed_at=utcnow_naive()))
        await session.commit()
    path = f"/calls/{ref}/result"
    missing = (await clients.get(path)).json()
    assert missing["stored"] is False and "no terminal answer is on file" in missing["note"]

    await archive.store_terminal_response(ref, "tikhub", EP, 201, body)
    before = r2.get_calls
    load = archive.load_terminal_snapshots

    async def check_request_connection(tasks):
        r2.check_io()
        return await load(tasks)

    monkeypatch.setattr(archive, "load_terminal_snapshots", check_request_connection)
    response = await clients.get(path, params={"offset": 0})
    assert response.status_code == 200 and r2.get_calls > before
    answer = response.json()
    assert answer["stored"] is True and answer["response"]["status_code"] == 201
    assert answer["response"]["size_bytes"] == len(body)
    assert answer["response"]["body_text"] == (RAW.decode() if body == RAW else None)


async def test_upload_timeout_and_byte_shedding_are_observable(clients, r2, monkeypatch):
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    monkeypatch.setattr(get_settings(), 'archive_r2_timeout_s', 0.02)
    r2.gate = asyncio.Event()
    await clients.get(URL)
    await archive.drain()
    assert any(p.get('drop_reason') == 'timeout' for _, p in events)
    monkeypatch.setattr(get_settings(), 'archive_r2_max_pending_bytes', 1)
    await clients.get(URL, headers={'Cache-Control': 'no-cache'})
    await archive.drain()
    assert any(p.get('drop_reason') == 'upload_bytes_full' for _, p in events)


async def test_upload_timeout_retries_once_and_recovers(clients, r2, monkeypatch):
    # One attempt may use 40% of this budget. 2s still times out a 1s put and leaves
    # room to retry when a busy event loop delivers that timeout late.
    monkeypatch.setattr(get_settings(), 'archive_r2_timeout_s', 2.0)
    events, calls = [], 0
    real_put = r2.put
    async def timeout_once(body, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(1)
        return await real_put(body, **kwargs)
    monkeypatch.setattr(r2, 'put', timeout_once)
    monkeypatch.setattr(archive_bodies.random, 'uniform', lambda low, high: 0.001)
    monkeypatch.setattr(service.analytics, 'capture',
                        lambda who, name, props, **kw: events.append((name, props)))

    assert (await clients.get(URL)).content == RAW
    await archive.drain()

    row = (await snapshots())[0]
    report = next(props for name, props in events if name == 'archive_body_stored')
    assert calls == 2 and row.body_storage == 'both'
    assert report['upload_attempts'] == 2
    assert report['upload_retry_reason'] == 'timeout'
    assert report['upload_retry_recovered'] is True


async def test_obstore_client_uses_one_request_and_checks_hash_and_size():
    from treg.infra.object_store import R2ObjectStore, ObjectInfo
    from tests.fake_object_store import MemoryObstoreSDK
    sdk = MemoryObstoreSDK()
    store = R2ObjectStore(sdk, 1000)
    digest = hashlib.sha256(RAW).hexdigest()
    assert await store.put(RAW) == ObjectInfo(digest, len(RAW))
    assert sdk.path == digest and 'sha256' not in sdk.attributes
    assert sdk.calls == ['put']
    assert await store.head(digest) == ObjectInfo(digest, len(RAW))
    assert sdk.calls == ['put', 'head']
    assert await store.get(digest) == RAW
    assert sdk.calls == ['put', 'head', 'get']
    small = R2ObjectStore(sdk, len(RAW) - 1)
    with pytest.raises(ValueError, match='too large'):
        await small.put(RAW)
    with pytest.raises(ValueError, match='too_large'):
        await small.get(digest)
    with pytest.raises(ValueError, match='content hash'):
        await store.get('../caller-controlled')
    sdk.body = b'corrupt'
    with pytest.raises(ValueError, match='hash_mismatch'):
        await store.get(digest)


async def test_dev_smoke_refuses_production_bucket(monkeypatch):
    import runpy
    for name, value in {'ENDPOINT': 'https://' + 'a' * 32 + '.r2.cloudflarestorage.com',
                        'BUCKET': 'treg-archive', 'ACCESS_KEY_ID': 'fake',
                        'SECRET_ACCESS_KEY': 'fake'}.items():
        monkeypatch.setenv('TREG_ARCHIVE_OBJECT_STORE_' + name, value)
    smoke = runpy.run_path(str(Path(__file__).parents[1] / 'scripts' / 'smoke_archive_r2.py'))
    with pytest.raises(SystemExit, match='Refusing'):
        await smoke['run']()


async def test_a_db_mode_result_read_uses_the_object_of_a_stripped_both_row(clients, r2, monkeypatch):
    """The prune leaves a "both" row its object only, and the trim counts that as on file: a
    replay under `archive_body_read_result=db` still gets the answer."""
    from treg import analytics
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'both')
    monkeypatch.setattr(get_settings(), 'archive_body_read_result', 'db')
    await clients.get(URL)
    await archive.drain()
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        row = (await s.execute(select(ArchiveSnapshot))).scalar_one()
        assert row.body_storage == 'both' and await archive.answer_bytes(key.key_hash, row.content_hash) == RAW
        row.body, row.enc, row.body_storage = None, None, 'r2'
        s.add(row)
        await s.commit()
    # A fallback is reported whatever the sample rate for routine reads.
    monkeypatch.setattr(get_settings(), 'archive_body_event_sample_percent', 0.0)
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props: events.append((name, props)))
    assert await archive.answer_bytes(key.key_hash, row.content_hash) == RAW
    assert [(e, p['source'], p['read_mode']) for e, p in events] == [('archive_body_read', 'r2', 'db')]


async def test_pruner_keeps_legacy_carrier_referenced_by_both_row(clients, r2, monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'db')
    await clients.get(URL)
    await archive.drain()
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'both')
    await clients.get(URL, headers={'Cache-Control': 'no-cache'})
    await archive.drain()
    async with db.session_maker() as s:
        rows = (await s.execute(select(ArchiveSnapshot).order_by(ArchiveSnapshot.version))).scalars().all()
        assert rows[1].body_of == rows[0].id and rows[1].body_storage == 'both'
        for row in rows:
            row.fetched_at -= timedelta(days=40)
            s.add(row)
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        key.ttl_s = archive.TTL_NEVER
        key.last_requested_at -= timedelta(days=40)
        s.add(key)
        await s.commit()
    assert await archive.prune_once() == 0
    assert (await snapshots())[0].body is not None


@pytest.mark.parametrize('write_mode', ['both', 'r2'])
async def test_result_admission_retains_decisive_r2_snapshot(clients, r2, monkeypatch, write_mode):
    from tests.test_cache_result_admission import FOUND, EMPTY, _call, _key
    s = get_settings()
    monkeypatch.setattr(s, 'platform_providers', 'hunter')
    monkeypatch.setattr(s, 'platform_key_hunter', 'test-platform-key')
    monkeypatch.setattr(s, 'archive_serve_endpoints', 'hunter.companies.emails')
    monkeypatch.setattr(s, 'archive_body_write', write_mode)
    monkeypatch.setattr(s, 'archive_body_read_lookup', 'r2-first')
    monkeypatch.setattr(s, 'archive_body_read_result', 'r2-first')
    await _call(clients, monkeypatch, FOUND)
    first = await _key()
    await _call(clients, monkeypatch, b'{}', live=True)
    uncertain = await _key()
    assert uncertain.result_snapshot_id == first.result_snapshot_id
    assert uncertain.result_observed_version == 2
    assert uncertain.result_state == 'found' and uncertain.ttl_s == first.ttl_s
    cached = await _call(clients, monkeypatch, EMPTY)
    assert cached.headers['x-treg-cache'] == 'hit' and cached.content == FOUND
    await _call(clients, monkeypatch, FOUND, live=True)
    assert (await _key()).stable_seen == 1  # compare hashes across an uncertain version
    await _call(clients, monkeypatch, EMPTY, live=True)
    empty = await _key()
    assert empty.result_state == 'empty' and empty.change_seen == 1
    miss = await _call(clients, monkeypatch, EMPTY)
    assert 'x-treg-cache' not in miss.headers and (await _key()).ttl_s == empty.ttl_s
    history = await archive.resolve_result(first.key_hash, archive.content_hash(FOUND))
    assert history['response']['body_text'] == FOUND.decode()
    await _call(clients, monkeypatch, FOUND)
    recovered = await _key()
    assert (recovered.result_state, recovered.stable_seen, recovered.change_seen) == ('found', 1, 2)
    if write_mode == 'r2':
        assert all(row.body_of is None for row in await snapshots())


@pytest.mark.parametrize('write_timeout,read_timeout', [(0.01, 2.0), (30.0, 0.01)])
async def test_obstore_factory_configuration_and_missing_objects(monkeypatch, write_timeout, read_timeout):
    from treg.infra.object_store import open_r2
    from tests.fake_object_store import MemoryObstoreSDK
    from obstore.store import S3Store
    import obstore.store
    from treg.config import Settings
    opened = []
    class Missing(MemoryObstoreSDK):
        async def head_async(self, path):
            raise FileNotFoundError('absent')
        async def get_async(self, path, **kwargs):
            raise FileNotFoundError('absent')
    def factory(bucket, **kwargs):
        opened.append(kwargs)
        # Parse config with the real wheel, but perform no network I/O.
        S3Store(bucket, **kwargs)
        return Missing()
    monkeypatch.setattr(obstore.store, 'S3Store', factory)
    settings = Settings(_env_file=None, archive_object_store_bucket='treg-dev',
                        archive_object_store_endpoint='https://' + 'a' * 32 + '.r2.cloudflarestorage.com',
                        archive_object_store_access_key_id='fake', archive_object_store_secret_access_key='fake')
    settings.archive_r2_timeout_s = write_timeout
    settings.archive_r2_read_timeout_s = read_timeout
    async with open_r2(settings) as store:
        assert await store.head('0' * 64) is None
        assert await store.get('0' * 64) is None
    transport_timeout = f'{max(write_timeout, read_timeout)}s'
    assert 'SHA256' in [kwargs['config'].get('checksum_algorithm') for kwargs in opened]
    for kwargs in opened:
        assert kwargs['config']['region'] == 'auto'
        assert kwargs['retry_config'] == {'max_retries': 0}
        assert kwargs['client_options'] == {'timeout': transport_timeout, 'connect_timeout': transport_timeout}


@pytest.mark.parametrize('reason,level', [('not_found', 'WARNING'), ('timeout', 'WARNING'),
                                         ('permission_denied', 'ERROR'), ('hash_mismatch', 'ERROR'),
                                         ('rate_limited', 'WARNING'), ('upstream_error', 'WARNING')])
async def test_read_fallback_reason_level_and_diagnostics(r2, monkeypatch, caplog, reason, level):
    from treg.infra.object_store import ObjectStoreError
    path = 'lookup'
    monkeypatch.setattr(get_settings(), 'archive_body_read_' + path, 'r2-first')
    monkeypatch.setattr(get_settings(), 'archive_r2_read_timeout_s', 0.01)
    monkeypatch.setattr(get_settings(), 'archive_r2_timeout_s', 30.0)
    calls = 0
    async def fail(key):
        nonlocal calls
        calls += 1
        if reason == 'timeout':
            await asyncio.sleep(1)
        elif reason == 'not_found':
            return None
        else:
            raise ObjectStoreError(reason)
    monkeypatch.setattr(r2, 'get', fail)
    p = archive_bodies.BodyPointer(archive.content_hash(RAW), 'both', RAW, None)
    diagnostics = {}
    before = archive_bodies.outcomes['read_fallback_' + path]
    assert await archive_bodies.read(p, path, diagnostics=diagnostics) == RAW
    assert diagnostics['cache_body_source'] == 'db'
    assert diagnostics['cache_body_fallback_reason'] == reason
    retryable = reason in {'timeout', 'rate_limited', 'upstream_error'}
    assert calls == diagnostics['cache_r2_attempts'] == (2 if retryable else 1)
    assert diagnostics['cache_r2_retry_reason'] == (reason if retryable else 'none')
    assert diagnostics['cache_r2_retry_recovered'] is False
    assert 0 <= diagnostics['cache_r2_read_ms'] < 500
    assert archive_bodies.outcomes['read_fallback_' + path] == before + 1
    record = [r for r in caplog.records if 'archive R2 read fallback' in r.message][-1]
    assert record.levelname == level and f'path={path}' in record.message
    assert f"elapsed_ms={diagnostics['cache_r2_read_ms']} " in record.message
    assert reason in record.message and RAW.decode() not in record.message
    assert p.content_hash not in record.message


@pytest.mark.parametrize('reason', ['timeout', 'store_error'])
async def test_read_transient_failure_retries_once_and_recovers(r2, monkeypatch, reason):
    from treg.infra.object_store import ObjectStoreError
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    monkeypatch.setattr(get_settings(), 'archive_r2_read_timeout_s', 0.08)
    digest = archive.content_hash(RAW)
    r2.objects[digest] = RAW
    calls = 0
    real_get = r2.get
    async def fail_once(key):
        nonlocal calls
        calls += 1
        if calls == 1:
            if reason == 'timeout':
                await asyncio.sleep(1)
            raise ObjectStoreError(reason)
        return await real_get(key)
    monkeypatch.setattr(r2, 'get', fail_once)
    monkeypatch.setattr(archive_bodies.random, 'uniform', lambda low, high: 0.001)
    diagnostics = {}

    pointer = archive_bodies.BodyPointer(digest, 'both', RAW, None)
    assert await archive_bodies.read(pointer, 'lookup', diagnostics=diagnostics) == RAW
    assert calls == 2
    assert diagnostics['cache_body_source'] == 'r2'
    assert diagnostics['cache_body_fallback_reason'] == 'none'
    assert diagnostics['cache_r2_attempts'] == 2
    assert diagnostics['cache_r2_retry_reason'] == reason
    assert diagnostics['cache_r2_retry_recovered'] is True


@pytest.mark.parametrize('fallback', [False, True])
async def test_lookup_read_diagnostics_use_existing_tool_called(clients, r2, monkeypatch, fallback):
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    await clients.get(URL)
    await archive.drain()
    if fallback:
        r2.objects.clear()
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, event, props, **kw: events.append((event, props)))
    response = await clients.get(URL)
    await archive.drain()
    assert response.headers['x-treg-cache'] == 'hit'
    called = [props for name, props in events if name == 'tool_called']
    assert len(called) == 1
    assert called[0]['cache_body_source'] == ('db' if fallback else 'r2')
    assert called[0]['cache_body_fallback_reason'] == ('not_found' if fallback else 'none')
    assert called[0]['cache_r2_read_ms'] >= 0


async def test_upload_does_not_use_read_timeout(clients, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_r2_read_timeout_s', 0.001)
    monkeypatch.setattr(get_settings(), 'archive_r2_timeout_s', 1.0)
    put = r2.put
    async def slow(body, **kw):
        await asyncio.sleep(0.02)
        return await put(body, **kw)
    monkeypatch.setattr(r2, 'put', slow)
    await clients.get(URL)
    await archive.drain()
    assert (await snapshots())[0].body_storage == 'both'


@pytest.mark.parametrize('path', ['lookup', 'result', 'terminal'])
async def test_r2_only_missing_body_has_no_db_fallback(clients, r2, monkeypatch, path):
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    monkeypatch.setattr(get_settings(), 'archive_body_read_' + path, 'r2-first')
    if path == 'terminal':
        await archive.store_terminal_response('terminal-test', 'tikhub', EP, 200, RAW)
    else:
        await clients.get(URL)
        await archive.drain()
        await audit.drain()
    r2.objects.clear()
    if path == 'lookup':
        calls = r2.put_calls
        response = await clients.get(URL)
        await archive.drain()
        assert 'x-treg-cache' not in response.headers and response.content == RAW
        assert r2.put_calls == calls + 1
    elif path == 'result':
        call = (await clients.get('/calls')).json()[0]
        result = (await clients.get(f"/calls/{call['id']}/result")).json()
        assert result['stored'] is False and result['response']['body_text'] is None
    else:
        assert await archive.load_terminal_responses([('terminal-test', EP)]) == {}


@pytest.mark.parametrize('paged', [False, True])
async def test_a_large_answer_in_object_storage_is_read_whole_with_no_db_connection(
        clients, r2, monkeypatch, paged):
    big = b'{"rows":[' + b','.join(b'{"n":%d,"t":"%s"}' % (i, b'y' * 90) for i in range(1000)) + b']}'
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    monkeypatch.setattr(get_settings(), 'archive_body_read_result', 'r2-first')
    monkeypatch.setattr(service, 'relay', _fake_relay(200, big))
    await clients.get(URL)
    await archive.drain()
    await audit.drain()
    assert (await snapshots())[0].body is None and len(big) > 100_000
    call = (await clients.get('/calls')).json()[0]
    gets = r2.get_calls
    params = {'offset': 0, 'limit': 50_000} if paged else {}
    first = (await clients.get(f"/calls/{call['id']}/result", params=params)).json()['response']
    assert r2.get_calls > gets          # every read went to object storage, under check_io
    if not paged:
        assert first['body_text'] == big.decode()
        return
    rest = (await clients.get(f"/calls/{call['id']}/result",
                              params={'offset': first['next_offset'], 'limit': 10**6})).json()['response']
    assert first['body_text'] + rest['body_text'] == big.decode() and rest['next_offset'] is None


def test_normalized_mode_and_r2_read_guard(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, 'archive_mode', 'typo')
    monkeypatch.setattr(s, 'archive_body_write', 'r2')
    assert archive_bodies.validate_configuration() is False
    monkeypatch.setattr(s, 'archive_mode', 'serve')
    with pytest.raises(RuntimeError, match='all read paths'):
        archive_bodies.validate_configuration()


@pytest.mark.parametrize('jurisdiction', ['', '.eu', '.fedramp'])
def test_r2_endpoint_jurisdictions(jurisdiction):
    from treg.infra.object_store import R2_ENDPOINT_RE
    assert R2_ENDPOINT_RE.fullmatch('https://' + 'a'*32 + jurisdiction + '.r2.cloudflarestorage.com')
    assert not R2_ENDPOINT_RE.fullmatch('https://' + 'a'*32 + '.evil.r2.cloudflarestorage.com')


async def test_terminal_upload_budget_leaves_time_for_db(clients, r2, monkeypatch, caplog):
    monkeypatch.setattr(archive, '_TERMINAL_UPLOAD_S', 0.02)
    r2.gate = asyncio.Event()
    await archive.store_terminal_response('bounded', 'tikhub', EP, 200, RAW)
    assert (await snapshots())[0].body_storage == 'db'
    assert 'upload deadline exceeded' in caplog.text


async def test_upload_wait_is_not_transfer_timeout(r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_r2_timeout_s', 0.01)
    sem = archive_bodies._upload_sem()
    for _ in range(get_settings().archive_r2_upload_concurrency):
        await sem.acquire()
    observation = archive_bodies.StorageReport()
    task = asyncio.create_task(archive_bodies.prepare(RAW, archive.content_hash(RAW), mode="both", observation=observation))
    await asyncio.sleep(0.03)
    assert not task.done()
    for _ in range(get_settings().archive_r2_upload_concurrency):
        sem.release()
    assert (await task).storage == 'both'
    assert observation.props['archive_body_queue_wait_ms'] >= 20

async def test_terminal_reads_are_bounded_and_do_not_load_db_body(clients, r2, monkeypatch):
    from sqlalchemy import inspect
    monkeypatch.setattr(get_settings(), 'archive_body_read_terminal', 'r2-first')
    for i in range(17):
        await archive.store_terminal_response(str(i), 'tikhub', EP, 200, RAW)
    original_pointer = archive_bodies.pointer
    async def pointer(session, row, path):
        assert 'body' in inspect(row).unloaded
        return await original_pointer(session, row, path)
    monkeypatch.setattr(archive_bodies, 'pointer', pointer)
    async def no_db(pointer):
        pytest.fail('successful R2 read fetched DB fallback')
    monkeypatch.setattr(archive_bodies, '_db_fallback', no_db)
    original_get = r2.get
    active = peak = 0
    async def get(key):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(.01)
            return await original_get(key)
        finally:
            active -= 1
    monkeypatch.setattr(r2, 'get', get)
    assert len(await archive.load_terminal_responses([(str(i), EP) for i in range(17)])) == 17
    assert peak == 8


async def test_r2_legacy_admission_restarts_unknown_baseline(clients, r2, monkeypatch):
    from tests.test_cache_result_admission import FOUND
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    async def store():
        await archive._store(method='GET', endpoint_id='hunter.companies.emails', provider='hunter',
                             url='https://api.hunter.io/v2/domain-search?domain=example.com',
                             caller_body=b'', headers={}, status_code=200,
                             media_type='application/json', body=FOUND)
    await store()
    async with db.session_maker() as session:
        key = (await session.execute(select(ArchiveKey))).scalar_one()
        key.result_state = key.result_snapshot_id = key.result_observed_version = None
        session.add(key)
        await session.commit()
    async def no_get(key):
        pytest.fail('lazy write classification fetched R2 body')
    monkeypatch.setattr(r2, 'get', no_get)
    await store()
    async with db.session_maker() as session:
        key = (await session.execute(select(ArchiveKey))).scalar_one()
        assert key.result_state == 'found' and key.stable_seen == 0
    await store()
    async with db.session_maker() as session:
        key = (await session.execute(select(ArchiveKey))).scalar_one()
        assert key.result_state == 'found' and key.stable_seen == 1

@pytest.mark.parametrize('phase', [
    'record_key_wait', 'record_sem_wait', 'compare', 'record_db', 'observe',
])
async def test_cancelled_record_reports_elapsed_phase(clients, r2, monkeypatch, phase):
    entered = asyncio.Event()
    class BlockedGate(asyncio.Semaphore):
        async def acquire(self):
            entered.set()
            return await super().acquire()
    blocked_gate = BlockedGate(0)
    async def blocked_work(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    sem = asyncio.Semaphore(2)
    key_lock = asyncio.Lock()
    sem_calls = 0
    def get_sem():
        nonlocal sem_calls
        sem_calls += 1
        return blocked_gate if phase == 'record_sem_wait' and sem_calls == 1 else sem
    monkeypatch.setattr(archive, '_get_sem', get_sem)
    monkeypatch.setattr(archive, '_get_key_lock',
                        lambda key: blocked_gate if phase == 'record_key_wait' else key_lock)
    if phase == 'compare':
        monkeypatch.setattr(archive, '_ignored_matches', blocked_work)
    elif phase == 'record_db':
        monkeypatch.setattr(archive, '_store_locked', blocked_work)
    elif phase == 'observe':
        monkeypatch.setattr(archive, '_observe_change', blocked_work)
    # A prior version ensures the post-commit observation phases are reached.
    if phase.startswith('observe'):
        await archive._store(method='GET', endpoint_id=EP, provider='tikhub', url=URL,
                             caller_body=b'', headers={}, status_code=200,
                             media_type='application/json', body=b'{"before":1}',
                             plan=archive_bodies.WritePlan('db'))
        sem_calls = 0
    reports = []
    task = asyncio.create_task(archive._store(
        method='GET', endpoint_id=EP, provider='tikhub', url=URL, caller_body=b'',
        headers={}, status_code=200, media_type='application/json', body=RAW,
        plan=archive_bodies.WritePlan('db'),
        observation=archive_bodies.StorageReport(emit=reports.append)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(reports) == 1
    assert reports[0]['drop_reason'] == 'cancelled'
    assert reports[0]['failure_phase'] == phase
    assert reports[0][phase + '_ms'] > 0
    assert reports[0]['dropped'] is (not phase.startswith('observe'))
    assert sem._value == 2 and not key_lock.locked() and blocked_gate._value == 0


async def test_cancel_before_start_reports_once(clients, r2, monkeypatch):
    reports = []
    archive.record(method='GET', endpoint_id=EP, provider='tikhub', url=URL,
                   caller_body=b'', headers={}, status_code=200,
                   media_type='application/json', body=RAW,
                   observation=archive_bodies.StorageReport(emit=reports.append))
    for task in list(archive_bodies._pending):
        task.cancel()
    await archive.drain()
    assert len(reports) == 1 and reports[0]['drop_reason'] == 'cancelled'
    assert reports[0]['failure_phase'] is None
    assert reports[0]['record_key_wait_ms'] is None and reports[0]['record_db_ms'] is None


@pytest.mark.parametrize('error,reason', [
    (PermissionError, 'permission_denied'), (TimeoutError, 'timeout'),
    (FileNotFoundError, 'not_found'), (RuntimeError, 'store_error')])
async def test_object_boundary_classifies_put_and_get_by_type(error, reason):
    from treg.infra.object_store import R2ObjectStore, ObjectStoreError
    class Broken:
        async def put_async(self, *args, **kwargs):
            raise error('SignatureDoesNotMatch secret text never forwarded')
        async def get_async(self, *args, **kwargs):
            raise error('SignatureDoesNotMatch secret text never forwarded')
    store = R2ObjectStore(Broken(), 1000)
    with pytest.raises(ObjectStoreError) as caught:
        await store.put(RAW, content_hash=archive.content_hash(RAW))
    assert str(caught.value) == reason
    if error is FileNotFoundError:
        assert await store.get(archive.content_hash(RAW)) is None
    else:
        with pytest.raises(ObjectStoreError) as caught:
            await store.get(archive.content_hash(RAW))
        assert str(caught.value) == reason


async def test_same_body_refetch_skips_duplicate_put(clients, r2, monkeypatch):
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    for _ in range(2):
        response = await clients.get(URL, headers={'Cache-Control': 'no-cache'})
        assert response.content == RAW
        await archive.drain()
    assert r2.put_calls == 1
    assert len(await snapshots()) == 2
    reports = [p for name, p in events if name == 'archive_body_stored']
    assert [p['upload_status'] for p in reports] == ['uploaded', 'skipped_duplicate']
    assert all(p['storage'] == 'both' and not p['dropped'] for p in reports)


@pytest.mark.parametrize('write_mode', ['both', 'r2'])
async def test_new_and_identical_calls_skip_unused_normalization(clients, r2, monkeypatch, write_mode):
    monkeypatch.setattr(get_settings(), 'archive_body_write', write_mode)
    if write_mode == 'r2':
        monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    normalized = []
    real_normalize = archive._normalized_hash
    def normalize(body, paths):
        normalized.append(body)
        return real_normalize(body, paths)
    monkeypatch.setattr(archive, '_normalized_hash', normalize)
    for _ in range(2):
        response = await clients.get(URL, headers={'Cache-Control': 'no-cache'})
        assert response.status_code == 200 and response.content == RAW
        await archive.drain()
        assert normalized == []

    # Default JSON equality still applies when the raw bytes actually differ.
    reformatted = b'  ' + RAW + b'\n'
    monkeypatch.setattr(service, 'relay', _fake_relay(200, reformatted))
    assert (await clients.get(URL, headers={'Cache-Control': 'no-cache'})).content == reformatted
    await archive.drain()
    assert RAW in normalized and reformatted in normalized
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        assert key.stable_seen == 2 and key.change_seen == 0
    rows = await snapshots()
    assert len(rows) == 3
    assert [row.content_hash for row in rows] == [archive.content_hash(raw) for raw in (RAW, RAW, reformatted)]


async def test_concurrent_same_body_calls_share_one_put(clients, r2):
    r2.gate = asyncio.Event()
    try:
        for i in range(8):
            assert (await clients.get(URL + '&count=' + str(i))).content == RAW
        await asyncio.wait_for(r2.entered.wait(), 2)
        await asyncio.sleep(0)
        assert r2.put_calls == 1
    finally:
        r2.gate.set()
    await archive.drain()
    rows = await snapshots()
    assert len(rows) == 8 and all(row.body_storage == 'both' for row in rows)
    assert r2.put_calls == 1 and not archive_bodies._inflight


@pytest.mark.parametrize('status', [429, 500])
@pytest.mark.parametrize('exhausted', [False, True])
async def test_transient_put_retry_and_db_fallback(clients, r2, monkeypatch, status, exhausted, caplog):
    r2.put_failures = [status] * (2 if exhausted else 1)
    events, delays = [], []
    def jitter(low, high):
        assert archive_bodies._upload_sem()._value == get_settings().archive_r2_upload_concurrency
        delays.append((low, high))
        return 0.001
    monkeypatch.setattr(archive_bodies.random, 'uniform', jitter)
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    assert (await clients.get(URL)).content == RAW
    await archive.drain()
    assert r2.put_calls == 2 and delays == [(1.0, 1.5)]
    row = (await snapshots())[0]
    assert archive._unpack(row.body, row.enc) == RAW
    report = next(p for name, p in events if name == 'archive_body_stored')
    reason = 'rate_limited' if status == 429 else 'upstream_error'
    if exhausted:
        assert row.body_storage == 'db' and not r2.objects
        assert report['upload_status'] == 'failed' and report['drop_reason'] == reason
        assert reason in caplog.text
        assert archive.content_hash(RAW) not in archive_bodies._uploaded
    else:
        assert row.body_storage == 'both' and report['upload_status'] == 'uploaded'
        assert report['upload_retry_recovered'] is True
    assert report['upload_attempts'] == 2
    assert report['upload_retry_reason'] == reason
    assert report['dropped'] is False


@pytest.mark.parametrize('mode', ['both', 'r2'])
async def test_retry_jitter_stays_inside_existing_upload_budget(clients, r2, monkeypatch, mode):
    monkeypatch.setattr(get_settings(), 'archive_body_write', mode)
    monkeypatch.setattr(get_settings(), 'archive_r2_timeout_s', 0.02)
    r2.put_failures = [429]
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    await clients.get(URL)
    await archive.drain()
    assert r2.put_calls == 1 and (await snapshots())[0].body_storage == 'db'
    report = next(p for name, p in events if name == 'archive_body_stored')
    assert report['drop_reason'] == 'timeout' and report['upload_ms'] < 500
    assert not archive_bodies._inflight and not archive_bodies._uploaded


async def test_recent_upload_lru_is_bounded_and_resets_with_store(r2, monkeypatch):
    monkeypatch.setattr(archive_bodies, '_RECENT_UPLOADS', 2)
    async def put(raw):
        return await archive_bodies.prepare(raw, archive.content_hash(raw), mode='both',
                                            observation=archive_bodies.StorageReport())
    for raw in (b'a', b'b', b'a', b'c'):
        assert (await put(raw)).storage == 'both'
    assert len(archive_bodies._uploaded) == 2 and r2.put_calls == 3
    assert archive.content_hash(b'b') not in archive_bodies._uploaded
    await put(b'b')
    assert r2.put_calls == 4
    replacement = MemoryObjectStore()
    archive_bodies.configure(replacement)
    await put(b'b')
    assert replacement.put_calls == 1


@pytest.mark.parametrize('cancel_leader', [False, True])
async def test_singleflight_cancellation_releases_waiters(r2, cancel_leader):
    r2.gate = asyncio.Event()
    async def put():
        return await archive_bodies.prepare(RAW, archive.content_hash(RAW), mode='both',
                                            observation=archive_bodies.StorageReport())
    leader = asyncio.create_task(put())
    await asyncio.wait_for(r2.entered.wait(), 2)
    follower = asyncio.create_task(put())
    await asyncio.sleep(0)
    cancelled, remaining = (leader, follower) if cancel_leader else (follower, leader)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    r2.gate.set()
    plan = await asyncio.wait_for(remaining, 2)
    assert plan.storage == ('db' if cancel_leader else 'both')
    assert not archive_bodies._inflight
    assert (await put()).storage == 'both'
    assert r2.put_calls == (2 if cancel_leader else 1)


@pytest.mark.parametrize('path', ['lookup', 'put'])
async def test_store_error_logs_only_underlying_exception_class(r2, monkeypatch, caplog, path):
    from treg.infra.object_store import ObjectStoreError
    async def fail(*args, **kwargs):
        raise ObjectStoreError('store_error', exception_type='GenericError')
    if path == 'put':
        monkeypatch.setattr(r2, 'put', fail)
        plan = await archive_bodies.prepare(RAW, archive.content_hash(RAW), mode='both',
                                            observation=archive_bodies.StorageReport())
        assert plan.reason == 'store_error'
    else:
        monkeypatch.setattr(get_settings(), 'archive_body_read_' + path, 'r2-first')
        monkeypatch.setattr(r2, 'get', fail)
        pointer = archive_bodies.BodyPointer(archive.content_hash(RAW), 'both', RAW, None)
        assert await archive_bodies.read(pointer, path) == RAW
    assert 'exception_type=GenericError' in caplog.text
    assert RAW.decode() not in caplog.text and archive.content_hash(RAW) not in caplog.text


@pytest.mark.parametrize('status,reason', [(429, 'rate_limited'), (500, 'upstream_error'),
                                         (400, 'store_error')])
async def test_real_obstore_http_status_classification(status, reason):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from obstore.exceptions import GenericError
    from obstore.store import S3Store
    from treg.infra.object_store import R2ObjectStore, ObjectStoreError

    calls = []
    class Handler(BaseHTTPRequestHandler):
        def fail(self):
            calls.append(self.command)
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            self.send_response(status)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(b'<Error><Code>TestError</Code><Message>private-body-token</Message></Error>')
        do_PUT = do_GET = do_HEAD = fail
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        sdk = S3Store('test', config={'endpoint': f'http://127.0.0.1:{server.server_port}',
                                      'region': 'auto', 'access_key_id': 'test', 'secret_access_key': 'test'},
                      client_options={'allow_http': True}, retry_config={'max_retries': 0})
        store = R2ObjectStore(sdk, 1000, status_errors=(GenericError,))
        key = archive.content_hash(RAW)
        for operation in (lambda: store.put(RAW, content_hash=key), lambda: store.get(key), lambda: store.head(key)):
            before = len(calls)
            with pytest.raises(ObjectStoreError) as caught:
                await operation()
            assert len(calls) == before + 1  # real SDK max_retries=0, including HTTP 429
            assert caught.value.reason == reason
            assert str(caught.value) == reason
            assert caught.value.exception_type == 'GenericError'
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join()


async def test_generic_sdk_body_cannot_spoof_http_status():
    from obstore.exceptions import GenericError
    from treg.infra.object_store import R2ObjectStore
    store = R2ObjectStore(None, 1000, status_errors=(GenericError,))
    for text in ('503 secret-body', 'Server returned non-2xx status code: 429 secret-body',
                 'Generic S3 error: Error performing GET https://test/abc in 1ms - '
                 'Server returned non-2xx status code: 400 Bad Request: '
                 'Server returned non-2xx status code: 429 Too Many Requests'):
        error = store._failure(GenericError(text))
        assert error.reason == 'store_error' and str(error) == 'store_error'


async def test_same_query_burst_bypasses_upload_queue_budget(clients, r2, monkeypatch):
    # A burst of identical search results, before any upload can finish. Duplicates must not
    # consume the distinct-upload budget even before the first background task starts.
    monkeypatch.setattr(get_settings(), 'archive_r2_max_pending', 1)
    monkeypatch.setattr(get_settings(), 'archive_r2_max_pending_bytes', len(RAW))
    r2.gate = asyncio.Event()
    reports = []
    for _ in range(30):
        archive.record(method='GET', endpoint_id=EP, provider='tikhub', url=URL,
                       caller_body=b'', headers={}, status_code=200, media_type='application/json', body=RAW,
                       observation=archive_bodies.StorageReport(emit=reports.append))
    assert len(archive_bodies._pending) == 1
    assert archive_bodies._pending_bytes == len(RAW)
    try:
        await asyncio.wait_for(r2.entered.wait(), 2)
        assert r2.put_calls == 1
    finally:
        r2.gate.set()
    await archive.drain()
    rows = await snapshots()
    assert len(rows) == 30 and len({row.key_id for row in rows}) == 1
    assert len(reports) == 30 and all(p['storage'] == 'both' and not p['dropped'] for p in reports)
    assert r2.put_calls == 1 and not archive_bodies._queued_hashes
    assert archive_bodies._pending_bytes == 0


async def test_cached_hash_bypasses_saturated_upload_queue(clients, r2, monkeypatch):
    await clients.get(URL)
    await archive.drain()
    monkeypatch.setattr(get_settings(), 'archive_r2_max_pending', 0)
    response = await clients.get(URL, headers={'Cache-Control': 'no-cache'})
    await archive.drain()
    assert response.content == RAW and r2.put_calls == 1
    assert all(row.body_storage == 'both' for row in await snapshots())


async def test_singleflight_shares_exhausted_retry_result(r2, monkeypatch):
    r2.gate = asyncio.Event()
    r2.put_failures = [429, 429]
    monkeypatch.setattr(archive_bodies.random, 'uniform', lambda low, high: 0.001)
    async def put():
        return await archive_bodies.prepare(RAW, archive.content_hash(RAW), mode='both',
                                            observation=archive_bodies.StorageReport())
    tasks = [asyncio.create_task(put()) for _ in range(30)]
    await asyncio.wait_for(r2.entered.wait(), 2)
    r2.gate.set()
    plans = await asyncio.gather(*tasks)
    assert all(plan.storage == 'db' and plan.reason == 'rate_limited' for plan in plans)
    assert r2.put_calls == 2 and not archive_bodies._uploaded and not archive_bodies._inflight
    assert (await put()).storage == 'both' and r2.put_calls == 3


async def test_change_observation_reads_r2_only_without_db_connection(clients, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    monkeypatch.setattr(get_settings(), 'archive_mode', 'shadow')
    events = []
    monkeypatch.setattr(service.analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    for body in (RAW, RAW.replace(b'hello', b'world')):
        monkeypatch.setattr(service, 'relay', _fake_relay(200, body))
        assert (await clients.get(URL)).content == body
        await archive.drain()
    rows = await snapshots()
    assert all(row.body is None and row.body_storage == 'r2' for row in rows)
    observed = [p for name, p in events if name == 'archive_change_observed']
    assert len(observed) == 1
    assert observed[0]['changed_paths'] == ['data.comments[*].text']


async def test_ignore_learning_reads_r2_only_without_db_connection(clients, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    from treg.domain.catalog import store
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    monkeypatch.setattr(get_settings(), 'archive_mode', 'shadow')
    monkeypatch.setitem(store.load().by_id[EP], 'cache',
                        {'mode': 'transient', 'ignore_paths': ['data.comments[*].text']})
    for body in (RAW, RAW.replace(b'hello', b'world')):
        monkeypatch.setattr(service, 'relay', _fake_relay(200, body))
        assert (await clients.get(URL)).content == body
        await archive.drain()
    async with db.session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        assert (key.stable_seen, key.change_seen) == (1, 0)
    assert all(row.body is None for row in await snapshots())


@pytest.mark.parametrize('read_mode', ['db', 'r2-first'])
async def test_observation_uses_background_fallback_and_lookup_switch(clients, r2, monkeypatch, read_mode):
    from contextlib import asynccontextmanager
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', read_mode)
    calls = []
    @asynccontextmanager
    async def background():
        calls.append('background')
        class Session:
            async def get(self, *args):
                return None
        yield Session()
    def api():
        pytest.fail('observation must never use API pool')
    class Store:
        async def get(self, *args):
            calls.append('r2')
            return None
    monkeypatch.setattr(db, 'background_session_maker', background)
    monkeypatch.setattr(db, 'session_maker', api)
    monkeypatch.setattr(archive_bodies, '_store', Store())
    pointer = archive_bodies.BodyPointer(archive.content_hash(RAW), 'both', None, None, 1)
    assert await archive_bodies.read(pointer, 'observation') is None
    assert calls == (['r2', 'background'] if read_mode == 'r2-first' else ['background'])
    assert archive_bodies._r2_first('observation') == (read_mode == 'r2-first')


# Compressed objects (archive.md, "Compressed objects"): one name, two stored forms.
BIG = b'{"rows":[' + b','.join(b'{"n":%d,"t":"row"}' % i for i in range(3000)) + b']}'


class SharedBucket:
    """An SDK stand-in with many objects, shared by stores that write differently."""
    def __init__(self):
        self.objects, self.attributes = {}, {}

    async def put_async(self, path, body, *, attributes, use_multipart):
        self.objects[path], self.attributes[path] = body, attributes

    async def get_async(self, path):
        from tests.fake_object_store import MemoryObstoreSDK
        if path not in self.objects:
            raise FileNotFoundError(path)
        return MemoryObstoreSDK.Result(self.objects[path])

    async def head_async(self, path):
        if path not in self.objects:
            raise FileNotFoundError(path)
        return {'size': len(self.objects[path])}

    async def delete_async(self, path):
        del self.objects[path]


def _stores(limit=2_000_000):
    from treg.infra.object_store import R2ObjectStore
    bucket = SharedBucket()
    return bucket, R2ObjectStore(bucket, limit), R2ObjectStore(bucket, limit, compress=True)


@pytest.mark.parametrize('body', [BIG, b'{"rows":[]}' + b' ' * 300], ids=['off the loop', 'inline'])
async def test_plain_and_compressed_copies_share_one_name_and_read_alike(body):
    from treg.infra.object_store import ObjectInfo
    bucket, plain, compressing = _stores()
    digest = hashlib.sha256(body).hexdigest()
    assert await compressing.put(body, content_hash=digest) == ObjectInfo(digest, len(body))
    assert list(bucket.objects) == [digest] and len(bucket.objects[digest]) < len(body)
    # Not Content-Encoding: a client that honours it would hand readers other bytes than stored.
    assert bucket.attributes[digest] == {'Content-Type': 'application/gzip'}
    assert await plain.get(digest) == await compressing.get(digest) == body
    assert (await plain.put(body)).stored_size == len(body)      # the setting turned off again
    assert bucket.objects == {digest: body}
    assert await plain.get(digest) == await compressing.get(digest) == body
    await plain.put(body)
    await compressing.put(body)
    await plain.delete(digest)
    assert not bucket.objects and await compressing.get(digest) is None


async def test_an_answer_that_is_gzip_data_is_never_unpacked():
    import gzip
    bucket, plain, compressing = _stores()
    # Real gzip, one that shrinks again, and bytes that only start like gzip.
    for body in (gzip.compress(BIG), gzip.compress(b'a' * 1_500_000, 1), b'\x1f\x8b\x08' + b'z' * 40_000):
        digest = hashlib.sha256(body).hexdigest()
        for writer in (plain, compressing):
            await writer.put(body)
            assert await plain.get(digest) == body


async def test_answers_that_do_not_shrink_stay_plain():
    import random
    bucket, _, compressing = _stores()
    for body in (b'', b'{"ok":true}', random.Random(1).randbytes(300), random.Random(1).randbytes(50_000)):
        assert (await compressing.put(body)).stored_size == len(body)
        digest = hashlib.sha256(body).hexdigest()
        assert bucket.objects[digest] == body
        assert bucket.attributes[digest] == {'Content-Type': 'application/octet-stream'}
        assert await compressing.get(digest) == body


async def test_unpacking_is_bounded_and_damage_is_never_an_answer():
    import gzip
    import tracemalloc
    from treg.infra.object_store import ObjectStoreError
    bucket, plain, _ = _stores(limit=100_000)
    huge = b'\0' * 50_000_000
    digest = hashlib.sha256(huge).hexdigest()
    bucket.objects[digest] = gzip.compress(huge)
    del huge
    tracemalloc.start()
    try:
        with pytest.raises(ObjectStoreError, match='too_large'):
            await plain.get(digest)
        assert tracemalloc.get_traced_memory()[1] < 1_000_000
    finally:
        tracemalloc.stop()
    packed = gzip.compress(BIG)
    digest = hashlib.sha256(BIG).hexdigest()
    for damaged in (packed[:-20], packed[:200] + b'\0' + packed[201:], gzip.compress(BIG + b' '), b'\x1f\x8b\x08'):
        bucket.objects[digest] = damaged
        with pytest.raises(ObjectStoreError, match='hash_mismatch'):
            await plain.get(digest)


async def test_named_objects_are_never_compressed():
    bucket, _, compressing = _stores()
    name = 'find-vectors/model/' + '0' * 64
    await compressing.put_named(name, BIG)
    assert bucket.objects[name] == BIG and await compressing.get_named(name) == BIG


async def test_only_the_setting_turns_compression_on(monkeypatch):
    import obstore.store
    from treg.config import Settings
    from treg.infra.object_store import open_r2
    bucket = SharedBucket()
    monkeypatch.setattr(obstore.store, 'S3Store', lambda *a, **kw: bucket)
    digest = hashlib.sha256(BIG).hexdigest()
    async with open_r2(Settings(_env_file=None)) as store:
        await store.put(BIG)
        assert bucket.objects[digest] == BIG
    async with open_r2(Settings(_env_file=None, archive_body_compress=True)) as store:
        await store.put(BIG)
        assert len(bucket.objects[digest]) < len(BIG)


async def test_every_reader_gives_the_same_answer_from_a_compressed_object(clients, r2, monkeypatch):
    """A served repeat (body and headers), /result, the terminal, admin and comparison reads, over
    a bucket that holds the plain form, then the same answer recorded again as the compressed one."""
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda who, name, props, **kw: events.append((name, props)))
    monkeypatch.setattr(get_settings(), 'archive_body_event_sample_percent', 100.0)
    monkeypatch.setattr(get_settings(), 'archive_body_write', 'r2')
    for path in ('lookup', 'result', 'terminal'):
        monkeypatch.setattr(get_settings(), 'archive_body_read_' + path, 'r2-first')
    body = RAW + b' ' * 5000
    monkeypatch.setattr(service, 'relay', _fake_relay(200, body))
    digest = hashlib.sha256(body).hexdigest()
    seen = {}
    bucket, plain, compressing = _stores()
    for form, writer in (('plain', plain), ('compressed', compressing)):
        bootstrap.configure_archive_object_store(writer)
        await clients.get(URL, headers={'Cache-Control': 'no-cache'})
        await archive.drain()
        assert (bucket.objects[digest] == body) is (form == 'plain')
        hit = await clients.get(URL)
        await archive.drain()
        await audit.drain()
        assert hit.headers['x-treg-cache'].startswith('hit')
        call = (await clients.get('/calls')).json()[0]
        result = (await clients.get(f"/calls/{call['id']}/result")).json()['response']['body_text']
        volatile = {'x-treg-call-id', 'x-treg-cache-age', 'x-request-id', 'date', 'server-timing', 'x-treg-review',
                    'x-treg-fetched-at', 'x-treg-age'}
        seen[form] = (hit.content, result,
                      {k: v for k, v in hit.headers.items() if k not in volatile})
    assert seen['plain'] == seen['compressed'] and seen['plain'][0] == body
    row = (await snapshots())[-1]
    for path in ('lookup', 'result', 'terminal', 'admin', 'arena', 'observation', 'initialization'):
        assert await archive_bodies.read(archive_bodies.BodyPointer(digest, 'r2', None, None, row.id), path) == body
    assert row.size_bytes == len(body)
    stored = [p for name, p in events if name == 'archive_body_stored' and p['upload_status'] == 'uploaded']
    assert [(p['raw_bytes'], p['stored_bytes']) for p in stored] == [
        (len(body), len(body)), (len(body), len(bucket.objects[digest]))]
