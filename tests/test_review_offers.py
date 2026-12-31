"""One person is offered a review rarely, and never after they said no more."""
import asyncio

import pytest

from conftest import email_code
from test_hints import _platform_call
from treg.application import review_offers
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import CallRecord

DAY = 86400


@pytest.fixture
def clock(clients, monkeypatch):
    clients.headers['X-Treg-Client'] = 'claude-code'
    _platform_call(monkeypatch)
    monkeypatch.setattr(get_settings(), 'review_sample_rate', 1)
    monkeypatch.setattr(get_settings(), 'review_budget_per_hour', 1000)
    monkeypatch.setattr(get_settings(), 'feedback_hint_rate', 0)
    now = [1_800_000_000]
    monkeypatch.setattr(review_offers.time, 'time', lambda: now[0])
    return now


async def _offered(clients, **headers) -> bool:
    response = await clients.get('/call/example.search', headers=headers)
    assert response.status_code == 200
    return response.headers.get('X-Treg-Hint') == 'review'


async def test_unanswered_offers_come_less_often_and_then_stop(clients, clock):
    start, offered = clock[0], []
    for day in range(200):
        clock[0] = start + day * DAY
        if await _offered(clients):
            offered.append(day)
        assert not await _offered(clients)
    assert offered == [0, 1, 8, 38]


async def test_parallel_calls_offer_once(clients, clock):
    assert sum(await asyncio.gather(*(_offered(clients) for _ in range(8)))) == 1


async def test_a_sent_review_waits_a_week_and_starts_the_count_over(clients, clock):
    start = clock[0]
    for day in (0, 1, 8, 38):
        clock[0] = start + day * DAY
        assert await _offered(clients)
    async with session_maker() as db:
        db.add(CallRecord(org_id=(await clients.get('/auth/me')).json()['org_id'], user_email='tim@superdesign.dev',
                          tool_name='example', method='GET', path='/', call_ref='review-call', status_code=200,
                          endpoint_id='example.search', provider='example'))
        await db.commit()
    sent = await clients.post('/reviews', json={'call_id': 'review-call', 'usefulness': 'useful'})
    assert sent.status_code == 201, sent.text
    offered = []
    for day in range(38, 120):
        clock[0] = start + day * DAY
        if await _offered(clients):
            offered.append(day - 38)
    assert offered == [7, 14, 44]


async def test_the_switch_reaches_a_caller_already_remembered(clients, clock, monkeypatch):
    monkeypatch.setattr(get_settings(), 'review_offer_gap_days', ())
    assert await _offered(clients) and await _offered(clients)
    assert (await clients.put('/me/review-offers', json={'enabled': False})).json() == {'review_offers': False}
    assert not await _offered(clients)
    await clients.put('/me/review-offers', json={'enabled': True})
    assert await _offered(clients)


async def test_mcp_stop_asking_records_no_review(clients, clock):
    from test_mcp import _call_tool, mcp_session

    token = clients.headers['X-Treg-Token']
    async with mcp_session(clients) as c:
        out = await _call_tool(c, 'review', {'call_id': 'a' * 32, 'stop_asking': True}, token=token)
        assert out == {'status': 'offers_off'}
        refused = await _call_tool(c, 'review', {'call_id': 'a' * 32}, token=token)
        assert 'usefulness' in str(refused)
    assert not await _offered(clients, **{'X-Treg-Token': token})


async def test_a_machine_identity_is_never_asked(clients, clock):
    org_id = (await clients.get('/auth/me')).json()['org_id']
    made = await clients.post(f'/orgs/{org_id}/agents', json={'name': 'nightly'})
    assert made.status_code in (200, 201), made.text
    assert not await _offered(clients, **{'X-Treg-Token': made.json()['token']})
    assert await _offered(clients)


async def test_the_switch_needs_no_team_chosen(clients):
    email = 'no-team-yet@example.com'
    code = await email_code(clients, email)
    token = (await clients.post('/auth/email/verify', json={'email': email, 'code': code})).json()['token']
    clients.cookies.clear()
    mine = {'X-Treg-Token': token}
    assert (await clients.put('/me/review-offers', json={'enabled': False}, headers=mine)).status_code == 200
    assert (await clients.get('/auth/me', headers=mine)).json()['review_offers'] is False
    foreign = await clients.put('/me/review-offers', json={'enabled': True}, headers=mine | {'Origin': 'https://evil.example'})
    assert foreign.status_code == 403
