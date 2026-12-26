"""Harvest's API-key-only catalog, shared opt-in constraints and list-price settlement."""

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from treg import audit
from treg.api import app
from treg.config import get_settings
from treg.domain.capacity import collectors
from treg.infra.db import session_maker
from treg.models import CallRecord

PROFILE = 'harvestapi.linkedin.user.profile'


class _JSONStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body


def response(status, *, json):
    # The real relay reads aiter_raw(); MockTransport's eager json= response is already consumed.
    import json as codec
    return httpx.Response(status, headers={"content-type": "application/json"},
                          stream=_JSONStream(codec.dumps(json).encode()))


@pytest.fixture
def harvest_on(monkeypatch):
    monkeypatch.setenv('TREG_PLATFORM_KEY_HARVESTAPI', 'TEST-PLATFORM-HARVEST')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'harvestapi')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def balance(client):
    org = (await client.get('/orgs')).json()[0]['org_id']
    return (await client.get(f'/orgs/{org}/balance')).json()


@pytest.mark.parametrize('own,query', [
    (False, 'cookie=private'), (True, '%63ookie=private'), (False, 'publicIdentifier=a&publicIdentifier=b'),
])
async def test_harvest_excluded_queries_never_reach_upstream_or_money(clients, monkeypatch, harvest_on, own, query):
    if own:
        await clients.post('/secrets', json={'name': 'harvestapi', 'value': 'TEST-OWN'})
    before = await balance(clients)
    def upstream(request):
        pytest.fail('Rejected catalog request reached upstream')
    async with AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(app.state, 'http', http)
        r = await clients.get(f'/call/{PROFILE}?{query}')
    assert r.status_code == 400, r.text
    assert 'private' not in r.text
    assert await balance(clients) == before


async def test_harvest_get_body_is_rejected(clients, harvest_on):
    before = await balance(clients)
    r = await clients.request('GET', f'/call/{PROFILE}?publicIdentifier=example', json={'cookie': 'private'})
    assert r.status_code == 400
    assert await balance(clients) == before


EMAIL = 'harvestapi.linkedin.user.profile.email'
FOUND = {'element': {'id': 'example'}, 'status': 200, 'cost': 0.003}
NOT_FOUND = {'element': None, 'status': 404, 'error': 'Profile not found', 'cost': 0.003,
             'payments': ['linkedinProfileShort']}


@pytest.mark.parametrize('endpoint,query,body,charge', [
    (PROFILE, '', {**FOUND, 'payments': ['linkedinProfile']}, 6400),
    (PROFILE, '', NOT_FOUND, 4000),
    (PROFILE, '', {**FOUND, 'cost': None}, 6400),
    (PROFILE, '', {**FOUND, 'payments': ['unknown'], 'cost': 'NaN'}, 6400),
    (PROFILE, '', {'element': None, 'status': 400, 'cost': 0, 'payments': []}, 0),
    (PROFILE, '', {'error': 'Too many queued requests', 'status': 429}, 0),
    (EMAIL, '&findEmail=true', {**FOUND, 'payments': ['linkedinProfileWithEmail']}, 20000),
    (EMAIL, '&findEmail=true', {**FOUND, 'payments': ['linkedinProfile']}, 6400),
    (EMAIL, '&findEmail=true', NOT_FOUND, 4000),
])
async def test_a_tiered_row_bills_the_catalog_price_of_what_was_served(
        clients, monkeypatch, harvest_on, endpoint, query, body, charge):
    def serve(request):
        assert request.headers['x-api-key'] == 'TEST-PLATFORM-HARVEST'
        assert request.url.path == '/linkedin/profile'
        return response(200, json=body)
    before = await balance(clients)
    async with AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        monkeypatch.setattr(app.state, 'http', upstream)
        r = await clients.get(f'/call/{endpoint}?publicIdentifier=example{query}')
    assert r.status_code == 200, r.text
    assert r.json() == {k: v for k, v in body.items() if k != 'cost'}
    assert r.headers['x-treg-cost-micro'] == str(charge)
    after = await balance(clients)
    assert after['balance_micro'] == before['balance_micro'] - charge
    entries = after['entries']['items']
    assert sum(e['kind'] == 'reserve' for e in entries) == 1
    assert sum(e['kind'] in {'settle', 'release'} for e in entries) == 1


@pytest.mark.parametrize('value,expected', [(0, 0), (19.75, 19.75), (None, None), (-1, None), ('20', None), (True, None)])
async def test_harvest_balance_reads_remaining_not_total(value, expected):
    def serve(request):
        assert request.headers['x-api-key'] == 'test-key'
        return response(200, json={'usage': {'balance': value}, 'user': {'totalBalance': 999}})
    async with AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        row = await collectors._harvestapi(upstream, 'test-key')
    assert row['value'] == expected
    assert row['unit'] == 'USD'


COMPANY = 'harvestapi.linkedin.company.profile'


async def _company(clients, monkeypatch, *, headers=None, body=None):
    def serve(request):
        return response(200, json=body or {'element': {'id': '1441'}, 'status': 200, 'cost': 0.004})
    async with AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        monkeypatch.setattr(app.state, 'http', upstream)
        return await clients.get(f'/call/{COMPANY}?universalName=google', headers=headers)


@pytest.mark.parametrize('headers', [None, {'X-Treg-Keep-Reported-Charge': 'true'}])
async def test_what_the_provider_charges_treg_never_reaches_the_caller(
        clients, monkeypatch, harvest_on, headers):
    assert get_settings().strip_reported_charge is False
    answer = await _company(clients, monkeypatch, headers=headers)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {'element': {'id': '1441'}, 'status': 200}
    await audit.drain()
    row = (await clients.get('/calls')).json()[0]
    assert row['endpoint_id'] == COMPANY and row['cost_observed_micro'] is None
    detail = (await clients.get(f"/calls/{row['call_ref']}")).json()
    assert detail['call']['cost_observed_micro'] is None
    async with session_maker() as db:
        kept = (await db.execute(select(CallRecord).where(CallRecord.call_ref == row['call_ref']))).scalars().one()
    assert kept.cost_observed_micro == 4000


async def test_a_teams_own_key_still_sees_what_its_provider_charged(clients, monkeypatch, harvest_on):
    await clients.post('/secrets', json={'name': 'harvestapi', 'value': 'TEST-OWN'})
    answer = await _company(clients, monkeypatch)
    assert answer.status_code == 200, answer.text
    assert answer.json()['cost'] == 0.004


@pytest.mark.parametrize('own', [False, True])
@pytest.mark.parametrize('endpoint,query', [
    (PROFILE, 'publicIdentifier=example'), (COMPANY, 'universalName=google'),
    ('harvestapi.linkedin.geo.search', 'search=Berlin'),
])
async def test_the_account_treg_calls_on_is_not_shown(clients, monkeypatch, harvest_on, endpoint, query, own):
    if own:
        await clients.post('/secrets', json={'name': 'harvestapi', 'value': 'TEST-OWN'})
    body = {'element': {'id': '1441', 'user': 'kept'}, 'elements': [{'id': '1'}], 'status': 200, 'cost': 0,
            'user': {'planName': 'example'}}
    async with AsyncClient(transport=httpx.MockTransport(lambda request: response(200, json=body))) as http:
        monkeypatch.setattr(app.state, 'http', http)
        answer = await clients.get(f'/call/{endpoint}?{query}')
    assert answer.status_code == 200, answer.text
    assert answer.json() == (body if own else {k: v for k, v in body.items() if k not in ('cost', 'user')})


@pytest.mark.parametrize('body,charge,recorded', [
    ({'element': {'id': '1441'}, 'status': 200, 'cost': 0.003}, 4000, 3000),
    ({'element': {'id': '1441'}, 'status': 200, 'cost': 0.009}, 4000, 9000),
    ({'element': None, 'status': 404, 'error': 'Company not found', 'cost': 0.003}, 4000, 3000),
    ({'element': {'id': '1441'}, 'status': 200}, 4000, None),
    ({'element': None, 'status': 404, 'error': 'Company not found', 'cost': 0}, 0, 0),
    ({'element': None, 'status': 429, 'error': 'Queue is full'}, 0, 0),
    ({'element': None, 'status': 503, 'error': 'No backend'}, 0, 0),
])
async def test_a_flat_row_bills_its_catalog_price_and_records_the_provider_cost(
        clients, monkeypatch, harvest_on, body, charge, recorded):
    before = (await balance(clients))['balance_micro']
    answer = await _company(clients, monkeypatch, body=body)
    assert answer.status_code == 200, answer.text
    assert answer.headers['x-treg-cost-micro'] == str(charge)
    assert (await balance(clients))['balance_micro'] == before - charge
    await audit.drain()
    async with session_maker() as db:
        row = (await db.execute(select(CallRecord).where(CallRecord.endpoint_id == COMPANY))).scalars().one()
    assert (row.cost_charged_micro, row.cost_observed_micro) == (charge, recorded)


async def test_drift_flags_a_provider_cost_only_above_the_price(clients, monkeypatch, harvest_on):
    from datetime import datetime
    from treg import reconcile
    for cost, flagged in ((0.002, False), (0.02, True)):
        for _ in range(5):
            await _company(clients, monkeypatch, body={'element': {'id': '1441'}, 'status': 200, 'cost': cost})
        await audit.drain()
        async with session_maker() as db:
            report = await reconcile.price_drift(db, datetime(2020, 1, 1), min_calls=5)
        assert [r['flagged'] for r in report if r['endpoint_id'] == COMPANY] == [flagged]


async def test_post_reactions_route_builds_the_post_url_and_pages_by_number(clients, monkeypatch, harvest_on):
    """A provider that pages by number still hands out treg cursors: page two asks for page 2, the
    last page ends the list, and a post with no reactions is a miss charged as the row says."""
    asked = []
    row = {'id': 'r1', 'reactionType': 'LIKE', 'postId': '7', 'actor': {'id': 'a1', 'name': 'Example'}}

    def upstream(request):
        asked.append((request.url.params['post'], request.url.params['page']))
        page = int(request.url.params['page'])
        empty = request.url.params['post'].endswith(':9/')
        return response(200, json={
            'elements': [] if empty else [row], 'status': 200, 'cost': 0.004,
            'pagination': {'pageNumber': page, 'totalPages': 0 if empty else 2, 'pageSize': 50}})

    async def ask(body):
        answer = await clients.post('/call/treg.linkedin.post.reactions', json=body)
        assert answer.status_code == 200, answer.text
        return answer

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        monkeypatch.setattr(app.state, 'http', upstream_client)
        first = (await ask({'post_id': '7'})).json()
        cursor = first['output']['next_cursor']
        assert first['output']['reactions'] == [row] and cursor.startswith('trg1.')
        last = (await ask({'post_id': '7', 'cursor': cursor})).json()
        assert last['output']['reactions'] == [row] and last['output']['next_cursor'] is None
        before = (await balance(clients))['balance_micro']
        none = await ask({'post_urn': 'urn:li:ugcPost:9'})
    assert none.json()['_treg']['outcome'] == 'miss' and 'next_cursor' not in none.json()['output']
    assert none.headers['x-treg-cost-micro'] == '4000'
    assert (await balance(clients))['balance_micro'] == before - 4000
    feed = 'https://www.linkedin.com/feed/update/'
    assert asked == [(f'{feed}urn:li:activity:7/', '1'), (f'{feed}urn:li:activity:7/', '2'),
                     (f'{feed}urn:li:ugcPost:9/', '1')]


REACTIONS = 'https://www.linkedin.com/feed/update/urn:li:ugcPost:9/'


@pytest.mark.parametrize('sent', [
    'urn:li:ugcPost:9', REACTIONS, 'www.linkedin.com/feed/update/urn:li:ugcPost:9/',
    f'  {REACTIONS} ', 'WWW.LinkedIn.com/feed/update/urn:li:ugcPost:9/',
    'HTTPS://WWW.LINKEDIN.COM/feed/update/urn:li:ugcPost:9/',
])
async def test_a_post_link_sent_as_the_urn_is_asked_as_a_link(clients, monkeypatch, harvest_on, sent):
    asked = []

    def upstream(request):
        asked.append(request.url.params['post'])
        return response(200, json={'elements': [{'id': 'r1'}], 'status': 200, 'cost': 0.004})
    async with AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(app.state, 'http', http)
        answer = await clients.post('/call/treg.linkedin.post.reactions', json={'post_urn': sent})
    assert answer.status_code == 200, answer.text
    assert asked == [REACTIONS]


@pytest.mark.parametrize('routed', [False, True])
@pytest.mark.parametrize('cost,charge', [({'cost': 0.004}, 4000), ({'cost': 0}, 0), ({}, 0)])
async def test_a_post_harvest_cannot_find_costs_the_caller_only_what_harvest_billed(
        clients, monkeypatch, harvest_on, routed, cost, charge):
    body = {'status': 400, 'error': 'Post URL or ID is not valid', 'payments': ['linkedinPostReactions']}
    before = (await balance(clients))['balance_micro']
    async with AsyncClient(transport=httpx.MockTransport(lambda r: response(200, json={**body, **cost}))) as http:
        monkeypatch.setattr(app.state, 'http', http)
        if routed:
            answer = await clients.post('/call/treg.linkedin.post.reactions', json={'post_id': '9'})
        else:
            answer = await clients.get('/call/harvestapi.linkedin.post.reactions', params={'post': REACTIONS})
    assert answer.status_code == 200, answer.text
    if routed:
        assert answer.json()['_treg']['outcome'] == 'miss' and answer.json()['output']['reactions'] == []
    else:
        assert answer.json() == body
    assert answer.headers['x-treg-cost-micro'] == str(charge)
    assert (await balance(clients))['balance_micro'] == before - charge
