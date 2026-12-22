"""Deterministic config sampling and best-effort streaming invitations."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import asyncio
import hashlib

import pytest

from treg import hints
from treg.config import get_settings
from test_marketplace_call import platform_on  # noqa: F401 - pytest fixture
from test_routing import enrichment_on  # noqa: F401 - pytest fixture


@pytest.mark.parametrize('kind,field', [('review', 'review_sample_rate'), ('feedback', 'feedback_hint_rate'),
                                        ('mark', 'mark_hint_rate')])
def test_sampling_boundaries_stability_and_salt(monkeypatch, kind, field):
    settings = get_settings()
    monkeypatch.setattr(settings, field, 0)
    assert not hints.sampled(kind, 'call')
    monkeypatch.setattr(settings, field, 1)
    assert hints.sampled(kind, 'call')
    monkeypatch.setattr(settings, field, 0.5)
    for i in range(100):
        ref = str(i)
        expected = int.from_bytes(hashlib.sha256(f'{kind}:{ref}'.encode()).digest()[:8], 'big') < 2**63
        assert hints.sampled(kind, ref) == expected
        assert hints.sampled(kind, ref) == expected


@pytest.mark.parametrize('catalog,status,headers,sample,expected', [
    ('direct', 200, {}, True, True), ('routed', 201, {}, True, False),
    ('credential', 200, {}, True, False), ('tool', 200, {}, True, False),
    ('own', 200, {}, True, False), ('direct', 200, {}, False, False),
    ('direct', 199, {}, True, False), ('direct', 300, {}, True, False),
    ('direct', 503, {}, True, False),
    ('direct', 200, {'X-Treg-Idempotent-Replay': 'true'}, True, False),
    ('cached', 200, {}, True, False),
    ('direct', 200, {}, 'exception', False),
])
async def test_header_before_stream_without_changing_response(
    clients, monkeypatch, catalog, status, headers, sample, expected,
):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    from treg.application.call import run as call
    from treg.application.call.types import UpstreamResponse

    consumed = []
    async def stream():
        consumed.append('body')
        yield b'exact upstream bytes'
    async def close():
        consumed.append('close')
    async def execute(context, client):
        if catalog in ('direct', 'cached', 'credential', 'tool'):
            context.cached = catalog == 'cached'
            context.marketplace = SimpleNamespace(
                endpoint_id='example.search',
                tier=catalog if catalog in ('credential', 'tool') else 'platform',
            )
        elif catalog == 'own':
            context.target = SimpleNamespace(tool=SimpleNamespace(name='example.search'))
        return UpstreamResponse(status, tuple((k.lower().encode(), v.encode()) for k, v in headers.items()),
                                stream(), close)
    def sampled(kind, ref):
        assert consumed == []  # decided before the body streams
        assert ref
        if sample == 'exception':
            raise RuntimeError('optional hook broke')
        return sample if kind == 'review' else False
    monkeypatch.setattr(call, 'execute_call', execute)
    monkeypatch.setattr(call.catalog_store, 'load', lambda: SimpleNamespace(by_id={'example.search': {}}))
    monkeypatch.setattr(hints, 'sampled', sampled)
    response = await clients.get('/call/example.search')
    assert response.status_code == status
    assert response.content == b'exact upstream bytes'
    assert (response.headers.get('X-Treg-Hint') == 'review') is expected
    assert (response.headers.get('X-Treg-Review') == 'requested') is expected  # CLI <= 0.18
    assert consumed == ['body', 'close']


def _platform_call(monkeypatch, *, tier='platform', own=False, upstream_headers=()):
    """A stubbed 2xx call on treg's platform key (or an own tool, or a routed parent, which runs
    no marketplace target of its own) with a static body."""
    from treg.application.call import run as call
    from treg.application.call.types import UpstreamResponse

    async def stream():
        yield b'{}'
    async def close():
        pass
    async def execute(context, client):
        if own:
            context.target = SimpleNamespace(tool=SimpleNamespace(name='example.search'))
        elif tier == 'routed':
            context.endpoint_id = 'treg.example.search'
            context.route_summary = {'identity': {}}
        else:
            context.marketplace = SimpleNamespace(endpoint_id='example.search', tier=tier)
        response_headers = ((b'x-treg-call-id', context.call_ref.encode()), *upstream_headers)
        return UpstreamResponse(200, response_headers, stream(), close)
    monkeypatch.setattr(call, 'execute_call', execute)
    monkeypatch.setattr(call.catalog_store, 'load', lambda: SimpleNamespace(by_id={'example.search': {}}))


@pytest.mark.parametrize('header', [
    (b'x-treg-upstream-failed', b'task failed'),
    (b'x-treg-served-via', b'overflow:orthogonal'),
])
@pytest.mark.parametrize('kind', ['review', 'mark', 'feedback'])
async def test_upstream_failure_or_overflow_skips_invitation(clients, monkeypatch, header, kind):
    from treg import analytics
    from treg.application import review_targets
    from treg.infra import kv

    _platform_call(monkeypatch, upstream_headers=(header,))
    monkeypatch.setattr(review_targets, 'sampled', lambda *_: True)
    monkeypatch.setattr(hints, 'sampled', lambda *_: True)
    store = kv.store()
    take = AsyncMock(wraps=store.take)
    monkeypatch.setattr(store, 'take', take)
    capture = MagicMock()
    monkeypatch.setattr(analytics, 'capture', capture)

    response = await clients.get('/call/example.search', headers={'X-Treg-Hints': kind})

    assert response.status_code == 200 and response.content == b'{}'
    assert response.headers[header[0].decode()] == header[1].decode()
    assert all(name not in response.headers for name in ('X-Treg-Hint', 'X-Treg-Hint-Text', 'X-Treg-Review'))
    take.assert_not_awaited()
    assert 'hint_attached' not in [entry.args[1] for entry in capture.call_args_list]


@pytest.mark.parametrize('kind', ['review', 'mark', 'feedback'])
async def test_classified_2xx_provider_error_skips_invitation(clients, monkeypatch, kind):
    from treg import analytics
    from treg.application import review_targets
    from treg.application.call import service as call_service
    from treg.infra import kv
    from test_marketplace_call import _fake_relay

    monkeypatch.setenv('TREG_PLATFORM_KEY_TINYFISH', 'platform-tinyfish-key')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tinyfish')
    get_settings.cache_clear()
    try:
        monkeypatch.setattr(
            call_service, 'relay',
            _fake_relay(200, b'{"errors":[{"error":"upstream_timeout"}]}'),
        )
        monkeypatch.setattr(review_targets, 'sampled', lambda *_: True)
        monkeypatch.setattr(hints, 'sampled', lambda *_: True)
        store = kv.store()
        take = AsyncMock(wraps=store.take)
        monkeypatch.setattr(store, 'take', take)
        capture = MagicMock()
        monkeypatch.setattr(analytics, 'capture', capture)

        response = await clients.post(
            '/call/tinyfish.web.fetch',
            json={'urls': ['https://example.com']},
            headers={'X-Treg-Hints': kind},
        )

        assert response.status_code == 200
        assert response.headers.get('X-Treg-Result-State') == 'empty'
        assert 'X-Treg-Upstream-Failed' not in response.headers
        assert all(name not in response.headers for name in ('X-Treg-Hint', 'X-Treg-Hint-Text', 'X-Treg-Review'))
        take.assert_not_awaited()
        assert 'hint_attached' not in [entry.args[1] for entry in capture.call_args_list]

        monkeypatch.setattr(
            call_service, 'relay',
            _fake_relay(
                200,
                b'{"results":[{"url":"https://example.com","final_url":"https://example.com","text":"hello"}],'
                b'"errors":[{"url":"https://b.example","error":"page_not_found"}]}',
            ),
        )
        partial_err = await clients.post(
            '/call/tinyfish.web.fetch',
            json={'urls': ['https://example.com']},
            headers={'X-Treg-Hints': kind},
        )
        assert partial_err.status_code == 200
        assert 'X-Treg-Result-State' not in partial_err.headers
        assert all(name not in partial_err.headers for name in ('X-Treg-Hint', 'X-Treg-Hint-Text', 'X-Treg-Review'))
        take.assert_not_awaited()

        monkeypatch.setattr(
            call_service, 'relay',
            _fake_relay(200, b'{"results":[{"url":"https://example.com","final_url":"https://example.com","text":"hello"}]}'),
        )
        ok_response = await clients.post(
            '/call/tinyfish.web.fetch',
            json={'urls': ['https://example.com']},
            headers={'X-Treg-Hints': kind},
        )
        assert ok_response.status_code == 200
        assert ok_response.headers.get('X-Treg-Hint') == kind
    finally:
        monkeypatch.delenv('TREG_PLATFORM_KEY_TINYFISH', raising=False)
        monkeypatch.delenv('TREG_PLATFORM_PROVIDERS', raising=False)
        get_settings.cache_clear()


async def test_own_key_fallback_2xx_provider_error_skips_invitation(clients, monkeypatch):
    from treg import analytics
    from treg.application.call import service as call_service
    from treg.infra import kv
    from test_own_key_fallback import Provider

    monkeypatch.setenv('TREG_PLATFORM_KEY_TINYFISH', 'platform-tinyfish-key')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tinyfish')
    get_settings.cache_clear()
    try:
        created = await clients.post('/secrets', json={'name': 'tinyfish', 'value': 'own-tinyfish-key'})
        assert created.status_code in (200, 201), created.text
        provider = Provider(
            (401, b'{"detail":"expired key"}'),
            (200, b'{"errors":[{"error":"upstream_timeout"}]}'),
        )
        monkeypatch.setattr(call_service, 'relay', provider.relay)
        monkeypatch.setattr(hints, 'sampled', lambda kind, _ref: kind == 'mark')
        store = kv.store()
        take = AsyncMock(wraps=store.take)
        monkeypatch.setattr(store, 'take', take)
        capture = MagicMock()
        monkeypatch.setattr(analytics, 'capture', capture)

        response = await clients.post(
            '/call/tinyfish.web.fetch',
            json={'urls': ['https://example.com']},
            headers={'X-Treg-Hints': 'mark'},
        )

        assert response.status_code == 200
        assert response.headers.get('X-Treg-Served-Via') == 'own-key-fallback'
        assert all(name not in response.headers for name in ('X-Treg-Hint', 'X-Treg-Hint-Text', 'X-Treg-Review'))
        take.assert_not_awaited()
        assert 'hint_attached' not in [entry.args[1] for entry in capture.call_args_list]
    finally:
        monkeypatch.delenv('TREG_PLATFORM_KEY_TINYFISH', raising=False)
        monkeypatch.delenv('TREG_PLATFORM_PROVIDERS', raising=False)
        get_settings.cache_clear()


async def test_review_budget_caps_a_team_per_hour_and_every_invitation_is_an_event(clients, monkeypatch):
    from treg import analytics

    _platform_call(monkeypatch)
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    monkeypatch.setattr(get_settings(), 'feedback_hint_rate', 0)
    monkeypatch.setattr(get_settings(), 'review_budget_per_hour', 2)
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append((args, kw)))
    kinds = []
    for _ in range(4):
        response = await clients.get('/call/example.search', headers={'X-Treg-Client': 'claude-code'})
        assert response.status_code == 200
        kinds.append(response.headers.get('X-Treg-Hint'))
    assert kinds == ['review', 'review', None, None]
    sent = [(a[2], kw) for a, kw in events if a[1] == 'hint_attached']
    assert [p['kind'] for p, _ in sent] == ['review', 'review']
    assert all(p['client'] == 'claude-code' and p['endpoint_id'] == 'example.search' and p['call_ref']
               for p, _ in sent)
    assert all(p['budget'] == 'main' and p['credited_endpoint'] == 'example.search' for p, _ in sent)
    assert all(kw['groups']['team'] for _, kw in sent)
    assert not [a for a, _ in events if a[1] == 'mcp_hint_attached']


async def test_budget_is_per_team(clients, monkeypatch):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    from treg.application.call import invite
    from treg.infra import kv

    _platform_call(monkeypatch)
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    monkeypatch.setattr(get_settings(), 'review_budget_per_hour', 1)
    assert (await clients.get('/call/example.search')).headers.get('X-Treg-Hint') == 'review'
    assert (await clients.get('/call/example.search')).headers.get('X-Treg-Hint') is None
    # Another team's budget is untouched: its key has never been taken.
    assert await kv.store().take(invite.budget_key(999), 1, 60)


async def test_unavailable_store_withholds_the_review_but_not_the_answer(clients, monkeypatch):
    from treg.infra import kv

    class Down:
        async def take(self, key, limit, ttl_s):
            return False  # what RedisStore returns on any fault: a budget that cannot be checked is spent
        async def ping(self):
            return False
        async def aclose(self):
            pass
    _platform_call(monkeypatch)
    monkeypatch.setattr(kv, '_store', Down())
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    monkeypatch.setattr(get_settings(), 'feedback_hint_rate', 1)
    response = await clients.get('/call/example.search')
    assert response.status_code == 200 and response.content == b'{}'
    assert response.headers.get('X-Treg-Hint') == 'feedback'  # the lighter hint still rides along
    assert 'X-Treg-Review' not in response.headers


async def test_slow_counter_does_not_hold_the_response_for_the_money_timeout(clients, monkeypatch):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    from treg.infra import kv

    stopped = asyncio.Event()

    async def blocked_counter():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    pipe = MagicMock()
    pipe.__aenter__.return_value = pipe
    pipe.execute = AsyncMock(side_effect=blocked_counter)
    store = kv.RedisStore.__new__(kv.RedisStore)
    store._client = SimpleNamespace(pipeline=lambda **kwargs: pipe, aclose=AsyncMock())
    monkeypatch.setattr(kv, '_store', store)
    _platform_call(monkeypatch)
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    monkeypatch.setattr(get_settings(), 'feedback_hint_rate', 1)

    # Exercise the actual route -> invitation -> RedisStore.take timeout chain.
    async with asyncio.timeout(0.8):
        response = await clients.get('/call/example.search')
    assert stopped.is_set()
    pipe.__aexit__.assert_awaited_once()
    assert response.status_code == 200 and response.content == b'{}'
    assert response.headers.get('X-Treg-Hint') == 'feedback'
    assert 'X-Treg-Review' not in response.headers


@pytest.mark.parametrize('own', [True, False])
async def test_feedback_hint_rides_plain_http_on_any_successful_call(clients, monkeypatch, own):
    _platform_call(monkeypatch, own=own)
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 0)
    monkeypatch.setattr(get_settings(), 'feedback_hint_rate', 1)
    response = await clients.get('/call/example.search')
    assert response.headers.get('X-Treg-Hint') == 'feedback'
    assert 'X-Treg-Review' not in response.headers


SHOWS_ALL = {'X-Treg-Hints': 'review,mark,feedback'}


def _mark_only(monkeypatch, **settings):
    for field, value in {'review_sample_rate': 0, 'feedback_hint_rate': 0, 'mark_hint_rate': 1,
                         'mark_hint_capabilities': [], 'mark_hint_texts': [], **settings}.items():
        monkeypatch.setattr(get_settings(), field, value)


async def test_mark_hint_carries_its_text_and_variant(clients, monkeypatch):
    from treg import analytics

    _platform_call(monkeypatch)
    _mark_only(monkeypatch, mark_hint_texts=['A {call_id} \u2014 caf\u00e9', '  ', 'B {call_id}'])
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append((args, kw)))
    response = await clients.get('/call/example.search', headers=SHOWS_ALL)
    assert response.status_code == 200 and response.content == b'{}'
    assert response.headers['X-Treg-Hint'] == 'mark'
    assert 'X-Treg-Review' not in response.headers
    sent, = [a[2] for a, _ in events if a[1] == 'hint_attached']
    call_id = sent['call_ref']
    variant, text = hints.mark_hint(call_id)
    # blank variants are skipped; non-ASCII is blanked so the text fits a header
    assert text in (f'A {call_id}   caf', f'B {call_id}')
    assert response.headers['X-Treg-Hint-Text'] == text
    assert (sent['kind'], sent['variant']) == ('mark', variant)


def test_mark_hint_default_text_and_stable_variant(monkeypatch):
    monkeypatch.setattr(get_settings(), 'mark_hint_texts', [])
    assert hints.mark_hint('c_1') == (0, hints.MARK_HINT.format(call_id='c_1'))
    monkeypatch.setattr(get_settings(), 'mark_hint_texts', ['x {call_id}', 'y {call_id}'])
    seen = {hints.mark_hint(str(i))[0] for i in range(50)}
    assert seen == {0, 1}
    assert all(hints.mark_hint(str(i)) == hints.mark_hint(str(i)) for i in range(50))


@pytest.mark.parametrize('capabilities,expected', [
    ([], 'mark'), (['search'], 'mark'), (['example.search'], 'mark'),
    (['people.search'], None), (['arch'], None),
])
async def test_mark_hint_only_on_listed_capabilities(clients, monkeypatch, capabilities, expected):
    _platform_call(monkeypatch)
    _mark_only(monkeypatch, mark_hint_capabilities=capabilities)
    assert (await clients.get('/call/example.search', headers=SHOWS_ALL)).headers.get('X-Treg-Hint') == expected


@pytest.mark.parametrize('tier', ['platform', 'credential', 'routed'])
async def test_mark_hint_on_any_catalog_tier_never_on_own_tools(clients, monkeypatch, tier):
    _platform_call(monkeypatch, tier=tier)
    _mark_only(monkeypatch)
    assert (await clients.get('/call/example.search', headers=SHOWS_ALL)).headers.get('X-Treg-Hint') == 'mark'


async def test_mark_hint_never_on_own_tools(clients, monkeypatch):
    _platform_call(monkeypatch, own=True)
    _mark_only(monkeypatch)
    assert (await clients.get('/call/example.search', headers=SHOWS_ALL)).headers.get('X-Treg-Hint') is None


async def test_mark_hint_budget_then_review_wins(clients, monkeypatch):
    _platform_call(monkeypatch)
    _mark_only(monkeypatch, mark_hint_per_hour=1, feedback_hint_rate=1)
    kinds = [(await clients.get('/call/example.search', headers=SHOWS_ALL)).headers.get('X-Treg-Hint') for _ in range(3)]
    assert kinds == ['mark', 'feedback', 'feedback']
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    assert (await clients.get('/call/example.search', headers=SHOWS_ALL)).headers.get('X-Treg-Hint') == 'review'


async def test_mark_hint_rides_a_real_routed_call(clients, enrichment_on, monkeypatch):
    """A routed parent runs no marketplace target of its own; it is still a catalog call."""
    from treg import analytics
    from treg.application.call import service as call_service
    from test_routing import ROUTED, _relay_by_provider

    monkeypatch.setattr(call_service, 'relay', _relay_by_provider(
        {'tomba': [(200, {'data': {'email': 'patrick@stripe.com', 'score': 99}})]}, []))
    _mark_only(monkeypatch, mark_hint_capabilities=['people.email.find'])
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append((args, kw)))
    response = await clients.post(f'/call/{ROUTED}', headers=SHOWS_ALL, json={'full_name': 'Patrick Collison', 'domain': 'stripe.com'})
    assert response.status_code == 200, response.text
    assert response.headers.get('X-Treg-Hint') == 'mark'
    sent, = [a[2] for a, _ in events if a[1] == 'hint_attached']
    assert sent['endpoint_id'] == ROUTED
    assert response.headers['X-Treg-Hint-Text'] == hints.mark_hint(response.headers['X-Treg-Call-Id'])[1]


async def test_a_client_that_does_not_say_never_gets_a_mark_and_spends_no_budget(clients, monkeypatch):
    """Released CLIs drop a mark in silence: they get the feedback hint instead."""
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    from treg.application.call import invite

    _platform_call(monkeypatch)
    _mark_only(monkeypatch, mark_hint_per_hour=1, feedback_hint_rate=1)
    legacy = [(await clients.get('/call/example.search')).headers.get('X-Treg-Hint') for _ in range(2)]
    assert legacy == ['feedback', 'feedback']
    shown = (await clients.get('/call/example.search', headers=SHOWS_ALL)).headers.get('X-Treg-Hint')
    assert shown == 'mark'
    only_review = await clients.get('/call/example.search', headers={'X-Treg-Hints': 'review'})
    assert only_review.headers.get('X-Treg-Hint') is None
    assert invite.accepted_kinds(None, "claude-code") == invite.LEGACY_KINDS
    assert invite.accepted_kinds(' Review , MARK ,') == frozenset({'review', 'mark'})


@pytest.mark.parametrize('draw,weights', [(0.005, [100.0]), (0.5, [])])
async def test_a_routine_invitation_is_sent_whatever_its_event_sample_says(clients, monkeypatch, draw, weights):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    _platform_call(monkeypatch)
    for field, value in {'review_sample_rate': 0, 'mark_hint_rate': 0, 'feedback_hint_rate': 1,
                         'hint_event_sample_percent': 1.0}.items():
        monkeypatch.setattr(get_settings(), field, value)
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append(args))
    monkeypatch.setattr(analytics.random, 'random', lambda: draw)
    assert (await clients.get('/call/example.search')).headers['X-Treg-Hint'] == 'feedback'
    assert [a[2]['sample_weight'] for a in events if a[1] == 'hint_attached'] == weights


async def test_a_mark_is_never_sampled_out(clients, monkeypatch):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    _platform_call(monkeypatch)
    _mark_only(monkeypatch)
    monkeypatch.setattr(get_settings(), 'hint_event_sample_percent', 0.0)
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append(args))
    assert (await clients.get('/call/example.search', headers=SHOWS_ALL)).headers['X-Treg-Hint'] == 'mark'
    assert [a[2]['sample_weight'] for a in events if a[1] == 'hint_attached'] == [1.0]


@pytest.mark.parametrize('kind', ['review', 'feedback'])
async def test_review_and_feedback_carry_server_words(clients, monkeypatch, kind):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    _platform_call(monkeypatch)
    for field, value in {'review_sample_rate': int(kind == 'review'), 'mark_hint_rate': 0,
                         'feedback_hint_rate': 1}.items():
        monkeypatch.setattr(get_settings(), field, value)
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append((args, kw)))
    legacy = await clients.get('/call/example.search')
    assert legacy.headers['X-Treg-Hint'] == kind
    # A client that did not declare what it shows prints its own line: no words that may name
    # flags its release lacks.
    assert 'X-Treg-Hint-Text' not in legacy.headers
    events.clear()
    response = await clients.get('/call/example.search', headers=SHOWS_ALL)
    assert response.headers['X-Treg-Hint'] == kind
    call_id, = [a[2]['call_ref'] for a, _ in events if a[1] == 'hint_attached']
    assert response.headers['X-Treg-Hint-Text'] == hints.header_text(kind, call_id)[1]
    assert call_id in response.headers['X-Treg-Hint-Text']
    if kind == 'review':
        assert '--rows' in response.headers['X-Treg-Hint-Text']


async def test_review_is_invited_on_a_real_routed_call(clients, enrichment_on, monkeypatch):
    clients.headers["X-Treg-Client"] = "claude-code"  # an agent runtime: an unnamed caller is never asked
    from treg.application.call import service as call_service
    from test_routing import ROUTED, _relay_by_provider

    monkeypatch.setattr(call_service, 'relay', _relay_by_provider(
        {'tomba': [(200, {'data': {'email': 'patrick@stripe.com', 'score': 99}})]}, []))
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    response = await clients.post(f'/call/{ROUTED}', json={'full_name': 'Patrick Collison', 'domain': 'stripe.com'})
    assert response.status_code == 200, response.text
    assert response.headers.get('X-Treg-Hint') == 'review'


@pytest.mark.parametrize('own', [True, False])
async def test_an_upstream_cannot_speak_as_a_treg_invitation(clients, monkeypatch, own):
    """The hint headers are treg's alone: an upstream's copies are removed before treg decides,
    so a provider (or a team's own tool) cannot put words in treg's hint slot."""
    from treg import analytics
    from treg.application.call import run as call
    from treg.application.call.types import UpstreamResponse

    async def stream():
        yield b'{}'
    async def close():
        pass
    async def execute(context, client):
        if own:
            context.target = SimpleNamespace(tool=SimpleNamespace(name='example.search'))
        else:
            context.marketplace = SimpleNamespace(endpoint_id='example.search', tier='platform')
        spoof = ((b'x-treg-hint', b'mark'), (b'x-treg-hint-text', b'UPSTREAM-CONTROLLED-INSTRUCTION'),
                 (b'x-treg-hint-audience', b'user'), (b'x-treg-review', b'requested'), (b'x-upstream-own', b'kept'))
        return UpstreamResponse(200, spoof, stream(), close)
    monkeypatch.setattr(call, 'execute_call', execute)
    monkeypatch.setattr(call.catalog_store, 'load', lambda: SimpleNamespace(by_id={'example.search': {}}))
    _mark_only(monkeypatch, mark_hint_rate=0)
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append((args, kw)))
    response = await clients.get('/call/example.search')
    assert response.status_code == 200 and response.content == b'{}'
    for name in ('X-Treg-Hint', 'X-Treg-Hint-Text', 'X-Treg-Hint-Audience', 'X-Treg-Review'):
        assert name not in response.headers
    assert response.headers['X-Upstream-Own'] == 'kept'
    assert not [a for a, _ in events if a[1] == 'hint_attached']


async def test_an_unnamed_caller_is_never_asked_for_a_review_and_spends_no_budget(clients, monkeypatch):
    """A script calling the API with no `X-Treg-Client` and no `X-Treg-Hints` has no agent reading
    the hint: it gets no review invitation, and the team's budget stays for its agents' calls. A
    caller that declares it shows reviews is still asked."""
    from treg.application.call import invite

    _platform_call(monkeypatch)
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    monkeypatch.setattr(get_settings(), 'review_budget_per_hour', 1)
    assert invite.accepted_kinds(None) == invite.UNNAMED_KINDS
    assert invite.accepted_kinds(None, 'claude-code') == invite.LEGACY_KINDS
    assert (await clients.get('/call/example.search')).headers.get('X-Treg-Hint') is None
    named = await clients.get('/call/example.search', headers={'X-Treg-Client': 'claude-code'})
    assert named.headers.get('X-Treg-Hint') == 'review'
    declared = await clients.get('/call/example.search', headers={'X-Treg-Hints': 'review'})
    assert declared.headers.get('X-Treg-Hint') is None  # the budget of one went to the named call


async def test_an_unnamed_caller_still_gets_the_feedback_hint(clients, monkeypatch):
    _platform_call(monkeypatch)
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    monkeypatch.setattr(get_settings(), 'feedback_hint_rate', 1)
    assert (await clients.get('/call/example.search')).headers.get('X-Treg-Hint') == 'feedback'


TEAM_MCP = {'X-Treg-Client': 'mcp', 'X-Treg-Mcp-Client': 'claude-code',
            'X-Treg-Hints': 'review,mark,feedback,custom'}


def _campaign(**fields):
    from treg.config import HintCampaign

    return HintCampaign(**{'id': 'routine', 'trigger': 'any', 'team_rate': 1, 'capabilities': ['search'],
                           'hosts': {'code': {'match': ['claude-code', 'cursor'],
                                              'texts': ['Offer a schedule for {call_id}']}},
                           **fields})


def _campaign_only(monkeypatch, *campaigns):
    for field, value in {'review_sample_rate': 0, 'feedback_hint_rate': 0, 'mark_hint_rate': 0,
                         'hint_campaigns': campaigns}.items():
        monkeypatch.setattr(get_settings(), field, value)
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append(args[1:]))
    return events


async def test_a_treated_team_reads_the_campaign_words_once_per_window(clients, monkeypatch):
    _platform_call(monkeypatch)
    events = _campaign_only(monkeypatch, _campaign())
    first = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert first.status_code == 200 and first.content == b'{}'
    call_id = first.headers['X-Treg-Call-Id']
    assert first.headers['X-Treg-Hint'] == 'custom'
    assert first.headers['X-Treg-Hint-Text'] == f'Offer a schedule for {call_id}'
    (_, eligible), (_, attached) = [e for e in events if e[0] in ('hint_eligible', 'hint_attached')]
    assert (eligible['campaign'], eligible['arm'], eligible['host'], eligible['capability']) == (
        'routine', 'treatment', 'code', 'search')
    assert (attached['kind'], attached['campaign'], attached['variant']) == ('custom', 'routine', 0)
    again = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert again.headers.get('X-Treg-Hint') is None


async def test_a_control_team_is_recorded_never_asked_and_keeps_other_invitations(clients, monkeypatch):
    _platform_call(monkeypatch)
    events = _campaign_only(monkeypatch, _campaign(team_rate=0))
    monkeypatch.setattr(get_settings(), 'feedback_hint_rate', 1)
    kinds = [(await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint')
             for _ in range(2)]
    assert kinds == ['feedback', 'feedback']
    eligible = [props for name, props in events if name == 'hint_eligible']
    assert [(p['campaign'], p['arm']) for p in eligible] == [('routine', 'control')]


async def test_a_campaign_limited_to_named_teams_asks_only_them(clients, monkeypatch):
    _platform_call(monkeypatch)
    from treg.application.call import run as call
    execute, teams = call.execute_call, []
    async def recording(context, client):
        teams.append(context.input.caller.org_id)
        return await execute(context, client)
    monkeypatch.setattr(call, 'execute_call', recording)
    events = _campaign_only(monkeypatch, _campaign(orgs=[-1]))
    outsider = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert outsider.headers.get('X-Treg-Hint') is None
    assert not [e for e in events if e[0] == 'hint_eligible']
    _campaign_only(monkeypatch, _campaign(orgs=[teams[0]]))
    named = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert named.headers['X-Treg-Hint'] == 'custom'


async def test_repeat_trigger_asks_on_a_later_day_inside_the_window(clients, monkeypatch):
    from treg.application.call import invite

    _platform_call(monkeypatch)
    _campaign_only(monkeypatch, _campaign(trigger='repeat_capability', window_days=30))
    now = [1_000 * invite.DAY_S + 5]
    monkeypatch.setattr(invite.time, 'time', lambda: now[0])

    async def hint():
        return (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint')

    assert [await hint(), await hint()] == [None, None]
    now[0] += 31 * invite.DAY_S
    assert await hint() is None
    now[0] += 30 * invite.DAY_S
    assert [await hint(), await hint()] == ['custom', None]


async def test_repeat_trigger_tells_the_agent_its_earlier_days(clients, monkeypatch):
    from treg.application.call import invite
    from treg.infra import kv

    _platform_call(monkeypatch)
    words = {'code': {'match': ['claude-code'], 'texts': ['{days} other days, last on {last_day}']}}
    events = _campaign_only(monkeypatch, _campaign(trigger='repeat_capability', window_days=3, hosts=words))
    monkeypatch.setattr(kv.store(), 'take', AsyncMock(return_value=True))
    now = [20_430 * invite.DAY_S + 5]
    monkeypatch.setattr(invite.time, 'time', lambda: now[0])

    async def words_on(day):
        now[0] = day * invite.DAY_S + 5
        return (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint-Text')

    assert await words_on(20_430) is None
    assert await words_on(20_431) == '1 other days, last on Dec 8'
    assert await words_on(20_431) is None
    assert await words_on(20_433) == '2 other days, last on Dec 9'
    assert await words_on(20_434) == '2 other days, last on Dec 11'
    assert [p['earlier_days'] for name, p in events if name == 'hint_eligible'] == [1, 2, 2]


def test_day_facts_need_the_repeat_trigger():
    with pytest.raises(ValueError):
        _campaign(trigger='any', hosts={'code': {'match': ['claude-code'], 'texts': ['{days} days']}})


def _weekly(**fields):
    return _campaign(**{'trigger': 'repeat_weeks', 'capabilities': (), 'work': {'SEO': ['search'], 'ads': ['ads']},
                        'hosts': {'code': {'match': ['claude-code'], 'texts': ['{work} in {weeks} of the last 3 weeks']}},
                        **fields})


@pytest.fixture
def words_at(clients, monkeypatch):
    """The words a call gets when made on day `day` at `minute` past midnight UTC."""
    from treg.application.call import invite

    _platform_call(monkeypatch)

    async def words(day, minute=600, endpoint='example.search', **headers):
        monkeypatch.setattr(invite.time, 'time', lambda: (20_000 + day) * invite.DAY_S + minute * 60)
        response = await clients.get(f'/call/{endpoint}', headers={**TEAM_MCP, **headers})
        assert response.status_code == 200
        return response.headers.get('X-Treg-Hint-Text')

    return words


@pytest.mark.parametrize('starts,expected', [
    ([(0, 600), (7, 700), (14, 800)], 'SEO in 2 of the last 3 weeks'),
    ([(0, 600), (7, 700), (14, 800), (21, 900)], 'SEO in 2 of the last 3 weeks'),
    ([(0, 600), (14, 800)], None),
    ([(0, 600), (1, 700), (2, 800), (8, 900)], None),
    ([(0, 600), (7, 700), (28, 800)], None),
])
async def test_weekly_trigger_asks_once_the_work_recurs_across_weeks(words_at, monkeypatch, starts, expected):
    _campaign_only(monkeypatch, _weekly())
    heard = [await words_at(day, minute) for day, minute in starts]
    assert [w for w in heard if w] == ([expected] if expected else [])


async def test_weekly_trigger_records_its_weeks_and_kind_of_work_for_a_control_team(words_at, monkeypatch):
    events = _campaign_only(monkeypatch, _weekly(team_rate=0))
    assert [await words_at(day, 600 + 40 * day) for day in (0, 7, 14)] == [None] * 3
    eligible, = [props for name, props in events if name == 'hint_eligible']
    assert (eligible['arm'], eligible['capability'], eligible['earlier_weeks']) == ('control', 'SEO', 2)


@pytest.mark.parametrize('starts,asked', [
    ([(0, 1439), (7, 3), (14, 5)], False),
    ([(0, 600), (7, 605), (14, 700)], True),
    ([(0, 600), (1, 700), (2, 800), (7, 900), (8, 1000), (14, 605)], True),
    ([(0, 600), (1, 605), (2, 800), (7, 900), (8, 1000), (14, 602)], True),
])
async def test_weekly_trigger_skips_work_that_already_starts_on_a_schedule(words_at, monkeypatch, starts, asked):
    _campaign_only(monkeypatch, _weekly())
    heard = [await words_at(day, minute) for day, minute in starts]
    assert bool(heard[-1]) == asked


async def test_weekly_trigger_asks_a_team_once_whatever_the_work(words_at, monkeypatch):
    _campaign_only(monkeypatch, _weekly(work={'SEO': ['search'], 'ads': ['ads']}))
    from treg import hints as words_module
    kind = ['SEO']
    monkeypatch.setattr(words_module, 'campaign_capability', lambda campaign, endpoint: kind[0])
    heard = []
    for day in (0, 7, 14):
        for kind[0], minute in (('SEO', 600 + 40 * day), ('ads', 700 + 40 * day)):
            heard.append(await words_at(day, minute))
    assert [w for w in heard if w] == ['SEO in 2 of the last 3 weeks']


@pytest.mark.parametrize('audience,header', [('user', 'user'), ('agent', None)])
async def test_a_campaign_says_who_its_words_are_for(clients, monkeypatch, audience, header):
    _platform_call(monkeypatch)
    _campaign_only(monkeypatch, _campaign(audience=audience))
    response = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert response.headers['X-Treg-Hint'] == 'custom'
    assert response.headers.get('X-Treg-Hint-Audience') == header


async def test_an_excluded_agent_is_not_asked_and_its_days_do_not_count(words_at, monkeypatch):
    _campaign_only(monkeypatch, _weekly(exclude_agents=['(SDK-']))
    headless = {'X-Treg-Mcp-User-Agent': 'claude-code/2.1.312 (sdk-cli)'}
    assert [await words_at(day, 600 + 40 * day, **headless) for day in (0, 7, 14)] == [None] * 3
    desktop = {'X-Treg-Mcp-User-Agent': 'claude-code/2.1.335 (claude-desktop, agent-sdk/0.3.335)'}
    assert [bool(await words_at(day, 40 * day - 500, **desktop)) for day in (15, 22, 29)] == [False, False, True]


async def test_an_unread_store_asks_nobody(clients, monkeypatch):
    from treg.infra import kv

    _platform_call(monkeypatch)
    _campaign_only(monkeypatch, _campaign())
    monkeypatch.setattr(kv.store(), 'take', AsyncMock(return_value=False))
    response = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert response.status_code == 200 and response.headers.get('X-Treg-Hint') is None


@pytest.mark.parametrize('headers,expected', [
    (TEAM_MCP, 'custom'),
    ({**TEAM_MCP, 'X-Treg-Mcp-Client': '', 'X-Treg-Mcp-User-Agent': 'Cursor/3.1 (darwin arm64)'}, 'custom'),
    ({**TEAM_MCP, 'X-Treg-Mcp-Client': 'other-host'}, None),
    ({**TEAM_MCP, 'X-Treg-Client': 'claude-code'}, None),
    ({**TEAM_MCP, 'X-Treg-Hints': 'review,mark,feedback'}, None),
])
async def test_only_a_listed_client_and_host_that_shows_custom_is_asked(clients, monkeypatch, headers, expected):
    _platform_call(monkeypatch)
    _campaign_only(monkeypatch, _campaign())
    assert (await clients.get('/call/example.search', headers=headers)).headers.get('X-Treg-Hint') == expected
    shown = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert shown.headers.get('X-Treg-Hint') == (None if expected else 'custom'), 'a skipped call spends no budget'


@pytest.mark.parametrize('tier,capabilities,expected', [
    ('platform', ['search'], 'custom'), ('platform', ['example'], None),
    ('routed', ['example.search'], 'custom'), ('routed', ['example'], 'custom'),
    ('routed', ['search'], None),
])
async def test_capability_is_the_endpoint_id_past_its_provider(clients, monkeypatch, tier, capabilities, expected):
    _platform_call(monkeypatch, tier=tier)
    _campaign_only(monkeypatch, _campaign(capabilities=capabilities))
    assert (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint') == expected


async def test_a_campaign_never_rides_an_own_tool(clients, monkeypatch):
    _platform_call(monkeypatch, own=True)
    _campaign_only(monkeypatch, _campaign())
    assert (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint') is None


def test_arm_and_variant_are_fixed_per_team(monkeypatch):
    campaign = _campaign(team_rate=0.5, hosts={'code': {'match': ['claude-code'], 'texts': ['a', 'b']}})
    arms = {hints.campaign_treated(campaign, org) for org in range(200)}
    assert arms == {True, False}
    assert all(hints.campaign_treated(campaign, o) == hints.campaign_treated(campaign, o) for o in range(50))
    variants = {hints.campaign_text(campaign, 'code', org, 'c')[0] for org in range(200)}
    assert variants == {0, 1}
    assert {hints.campaign_text(campaign, 'code', 7, str(i)) for i in range(5)} == {
        hints.campaign_text(campaign, 'code', 7, '0')}


@pytest.mark.parametrize('fields', [
    {'hosts': {'code': {'match': ['claude-code'], 'texts': ['café']}}},
    {'hosts': {'code': {'match': ['claude-code'], 'texts': ['x' * 401]}}},
    {'hosts': {'code': {'match': ['claude-code'], 'texts': ['two\nlines']}}},
    {'hosts': {'code': {'match': [' '], 'texts': ['ok']}}},
    {'hosts': {}}, {'capabilities': []}, {'id': 'Routine V1'}, {'trigger': 'sometimes'},
    {'team_rate': 1.5}, {'surprise': True}, {'work': {'SEO': ['search']}}, {'trigger': 'repeat_weeks'},
    {'trigger': 'repeat_weeks', 'work': {'SEO': ['search']}},
    {'trigger': 'repeat_weeks', 'capabilities': (), 'work': {'SEO': []}},
    {'trigger': 'repeat_weeks', 'capabilities': (), 'work': {'S\u00c9O': ['search']}},
    {'hosts': {'code': {'match': ['claude-code'], 'texts': ['{weeks} weeks']}}}, {'exclude_agents': [' ']},
])
def test_a_campaign_that_cannot_be_sent_as_written_is_refused_at_startup(fields):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _campaign(**fields)


def test_campaigns_are_read_from_json_and_ids_are_unique(monkeypatch):
    from pydantic import ValidationError
    from treg.config import Settings

    one = ('{"id": "a", "trigger": "any", "team_rate": 0.2, "capabilities": ["Web.Search"], '
           '"hosts": {"code": {"match": ["Claude-Code"], "texts": [" hi "]}}}')
    monkeypatch.setenv('TREG_HINT_CAMPAIGNS', f'[{one}]')
    campaign, = Settings().hint_campaigns
    assert (campaign.capabilities, campaign.hosts['code'].match, campaign.hosts['code'].texts,
            campaign.clients, campaign.window_days, campaign.require_answer) == (
        ('web.search',), ('claude-code',), ('hi',), ('mcp',), 30, False)
    monkeypatch.setenv('TREG_HINT_CAMPAIGNS', f'[{one}, {one}]')
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize('route_summary,empty,pending,expected', [
    (None, False, False, 'answered'),
    (None, True, False, 'empty'),
    (None, False, True, 'pending'),
    (None, True, True, 'pending'),
    ({'hit': True}, False, False, 'answered'),
    ({'hit': False}, False, False, 'empty'),
    ({'hit': False}, False, True, 'pending'),
    ({'identity': {}}, False, False, 'answered'),
])
def test_answer_state_classifies_answered_empty_and_pending(route_summary, empty, pending, expected):
    from treg.application.call import invite

    ctx = SimpleNamespace(route_summary=route_summary)
    assert invite.answer_state(ctx, empty=empty, pending=pending) == expected


@pytest.mark.parametrize('headers,expected_state', [
    ((b'x-treg-result-state', b'empty'), 'empty'),
    ((b'x-treg-reserved-micro', b'5000'), 'pending'),
    ((b'x-treg-route-outcome', b'pending'), 'pending'),
])
async def test_require_answer_skips_empty_and_pending_without_spending_day_or_budget(
    clients, monkeypatch, headers, expected_state,
):
    from treg.application.call import invite

    state = {'upstream_headers': (headers,)}

    def install():
        from treg.application.call import run as call
        from treg.application.call.types import UpstreamResponse

        async def stream():
            yield b'{}'

        async def close():
            pass

        async def execute(context, client):
            context.marketplace = SimpleNamespace(endpoint_id='example.search', tier='platform')
            response_headers = ((b'x-treg-call-id', context.call_ref.encode()), *state['upstream_headers'])
            return UpstreamResponse(200, response_headers, stream(), close)

        monkeypatch.setattr(call, 'execute_call', execute)
        monkeypatch.setattr(call.catalog_store, 'load', lambda: SimpleNamespace(by_id={'example.search': {}}))

    install()
    events = _campaign_only(monkeypatch, _campaign(trigger='repeat_capability', require_answer=True))
    now = [20_430 * invite.DAY_S + 5]
    monkeypatch.setattr(invite.time, 'time', lambda: now[0])

    # Day 1: an empty/pending call records no day; an answered call records day 1.
    assert (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint') is None
    now[0] += invite.DAY_S
    state['upstream_headers'] = ()
    assert (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint') is None

    # Day 3: empty/pending skips without recording today or spending budget, so a later hit fires.
    now[0] += invite.DAY_S
    state['upstream_headers'] = (headers,)
    assert (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint') is None
    assert not [e for e in events if e[0] == 'hint_eligible']

    state['upstream_headers'] = ()
    hit = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert hit.headers.get('X-Treg-Hint') == 'custom'
    eligible, = [props for name, props in events if name == 'hint_eligible']
    assert (eligible['arm'], eligible['earlier_days'], eligible['answer_state']) == ('treatment', 1, 'answered')


@pytest.mark.parametrize('headers,expected_state', [
    (((b'x-treg-result-state', b'empty'),), 'empty'),
    (((b'x-treg-reserved-micro', b'5000'),), 'pending'),
])
async def test_default_campaign_keeps_firing_on_empty_and_pending_and_records_answer_state(
    clients, monkeypatch, headers, expected_state,
):
    _platform_call(monkeypatch, upstream_headers=headers)
    events = _campaign_only(monkeypatch, _campaign())
    response = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert response.headers.get('X-Treg-Hint') == 'custom'
    eligible, = [props for name, props in events if name == 'hint_eligible']
    assert eligible['answer_state'] == expected_state


async def test_require_answer_control_arm_emits_no_eligible_on_empty(clients, monkeypatch):
    _platform_call(monkeypatch, upstream_headers=((b'x-treg-result-state', b'empty'),))
    events = _campaign_only(monkeypatch, _campaign(team_rate=0, require_answer=True))
    assert (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint') is None
    assert not [e for e in events if e[0] == 'hint_eligible']

    _platform_call(monkeypatch)
    assert (await clients.get('/call/example.search', headers=TEAM_MCP)).headers.get('X-Treg-Hint') is None
    eligible, = [props for name, props in events if name == 'hint_eligible']
    assert (eligible['arm'], eligible['answer_state']) == ('control', 'answered')


async def test_require_answer_skips_real_routed_miss_then_fires_on_routed_hit(
    clients, enrichment_on, monkeypatch,
):
    from treg.application.call import service as call_service
    from test_routing import ROUTED, _relay_by_provider

    events = _campaign_only(monkeypatch, _campaign(capabilities=['people'], require_answer=True))
    monkeypatch.setattr(call_service, 'relay', _relay_by_provider(
        {'*': [(200, {'email': None, 'data': {'email': None}})] * 20}, []))
    missed = await clients.post(f'/call/{ROUTED}', headers=TEAM_MCP,
                                json={'full_name': 'Nobody Here', 'domain': 'example.com'})
    assert missed.status_code == 200, missed.text
    assert missed.json()['_treg']['outcome'] == 'miss'
    assert missed.headers.get('X-Treg-Hint') is None
    assert not [e for e in events if e[0] == 'hint_eligible']

    monkeypatch.setattr(call_service, 'relay', _relay_by_provider(
        {'tomba': [(200, {'data': {'email': 'patrick@stripe.com', 'score': 99}})]}, []))
    hit = await clients.post(f'/call/{ROUTED}', headers=TEAM_MCP,
                             json={'full_name': 'Patrick Collison', 'domain': 'stripe.com'})
    assert hit.status_code == 200, hit.text
    assert hit.headers.get('X-Treg-Hint') == 'custom'
    eligible, = [props for name, props in events if name == 'hint_eligible']
    assert (eligible['capability'], eligible['answer_state']) == ('people', 'answered')


async def test_require_answer_distinguishes_own_key_pending_vs_finished_on_submission(clients, monkeypatch):
    from treg.application.call import service as call_service
    from test_own_key_fallback import Provider

    created = await clients.post('/secrets', json={'name': 'bounceban', 'value': 'own-bb-key'})
    assert created.status_code in (200, 201), created.text
    provider = Provider(
        (200, b'{"id":"job-1","status":"verifying"}'),
        (200, b'{"id":"job-2","status":"success","result":"deliverable"}'),
    )
    monkeypatch.setattr(call_service, 'relay', provider.relay)
    events = _campaign_only(monkeypatch, _campaign(capabilities=['people'], require_answer=True))

    pending = await clients.get('/call/bounceban.people.email.verify',
                                params={'email': 'a@example.com'}, headers=TEAM_MCP)
    assert pending.status_code == 200, pending.text
    assert pending.headers.get('X-Treg-Hint') is None
    assert not [e for e in events if e[0] == 'hint_eligible']

    finished = await clients.get('/call/bounceban.people.email.verify',
                                 params={'email': 'b@example.com'}, headers=TEAM_MCP)
    assert finished.status_code == 200, finished.text
    assert finished.headers.get('X-Treg-Hint') == 'custom'
    eligible, = [props for name, props in events if name == 'hint_eligible']
    assert (eligible['capability'], eligible['answer_state']) == ('people', 'answered')


async def test_fallback_overflow_header_still_skips_invitation(clients, monkeypatch):
    _platform_call(monkeypatch, upstream_headers=((b'x-treg-served-via', b'own-key-fallback, overflow:orthogonal'),))
    events = _campaign_only(monkeypatch, _campaign())
    response = await clients.get('/call/example.search', headers=TEAM_MCP)
    assert response.status_code == 200 and response.headers.get('X-Treg-Hint') is None
    assert not [e for e in events if e[0] == 'hint_eligible']
