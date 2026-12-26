"""Signup-credit abuse regressions through HTTP, with real money and identity transactions."""
import asyncio

import pytest
from sqlmodel import select

from conftest import unproven_member, verified_identity, verified_session
from treg.config import get_settings
from treg.domain import money
from treg.infra.db import session_maker
from treg.domain.identity.emails import norm_email
from treg.domain.identity.promotions import promo_inbox
from treg.models import CreditBlock, Hold, LedgerEntry, Org, SignupPromoClaim, User


async def _team(client, token, name):
    headers = token if isinstance(token, dict) else {'X-Treg-Token': token}
    r = await client.post('/orgs', json={'name': name}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _funding(ids):
    async with session_maker() as db:
        orgs = (await db.execute(select(Org).where(Org.id.in_(ids)))).scalars().all()
        entries = (await db.execute(select(LedgerEntry).where(
            LedgerEntry.org_id.in_(ids), LedgerEntry.kind == 'grant'))).scalars().all()
        blocks = (await db.execute(select(CreditBlock).where(CreditBlock.org_id.in_(ids)))).scalars().all()
        holds = (await db.execute(select(Hold).where(Hold.org_id.in_(ids)))).scalars().all()
    assert sum(o.balance_micro for o in orgs) == sum(b.remaining_micro for b in blocks) - sum(h.amount_micro for h in holds)
    return sum(o.balance_micro for o in orgs), entries


async def test_an_unproven_identity_cannot_mint_credit(clients):
    created = await unproven_member(clients, 'unverified@example.org')
    teams = []
    for index in range(3):
        teams.append(await _team(clients, created['token'], f'unverified-{index}'))
    assert await _funding([t['org_id'] for t in teams]) == (0, [])
    # An invite-code token never becomes proof. A real inbox proof funds ONE team, once.
    token = await verified_session(clients, 'unverified@example.org')
    teams.append(await _team(clients, token, 'after-proof'))
    teams.append(await _team(clients, created['token'], 'old-token-after-proof'))
    await verified_identity(clients, 'unverified@example.org')
    balance, entries = await _funding([t['org_id'] for t in teams])
    assert balance == get_settings().promo_grant_micro
    assert len(entries) == 1


async def test_verifying_after_making_a_team_funds_that_team(clients):
    """An invite-code member can make a team before any inbox proof; proving the inbox later funds it."""
    member = await unproven_member(clients, 'later@example.org')
    registered = await _team(clients, member['token'], 'later-first')
    assert await _funding([registered['org_id']]) == (0, [])
    token = await verified_session(clients, 'later@example.org')
    balance, entries = await _funding([registered['org_id']])
    assert balance == get_settings().promo_grant_micro
    assert [e.meta['source'] for e in entries] == ['signup']
    # The claim is spent: a second sign-in and a new team add nothing.
    await verified_identity(clients, 'later@example.org')
    second = await _team(clients, token, 'later-second')
    assert await _funding([second['org_id']]) == (0, [])
    assert (await _funding([registered['org_id']]))[0] == get_settings().promo_grant_micro


async def test_only_one_of_two_racing_proofs_is_the_first(clients):
    from treg.application import signup
    async with session_maker() as db:
        db.add(User(email='racing-proof@example.org'))
        await db.commit()
    proven = [set(), set()]
    async with session_maker() as first, session_maker() as second:
        # Both hold the user loaded while still unverified (as a door does), then prove it in turn.
        held = [await signup.find_or_create_user(first, 'racing-proof@example.org'),
                await signup.find_or_create_user(second, 'racing-proof@example.org')]
        await signup.find_or_create_user(first, 'racing-proof@example.org', verified=True, proven=proven[0])
        await first.commit()
        await signup.find_or_create_user(second, 'racing-proof@example.org', verified=True, proven=proven[1])
        await second.commit()
    assert [len(p) for p in proven] == [1, 0]
    assert held[0].email_verified_at is not None


async def test_verifying_with_no_team_keeps_the_claim_for_the_first_team(clients):
    token = await verified_identity(clients, 'no-team-yet@example.org')
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == 'no-team-yet@example.org'))).scalar_one()
        assert user.signup_promo_available
    first = await _team(clients, token, 'no-team-yet')
    assert (await _funding([first['org_id']]))[0] == get_settings().promo_grant_micro


@pytest.mark.parametrize('concurrent', [False, True])
async def test_verified_user_gets_one_grant_across_teams(clients, concurrent):
    token = await verified_session(clients, 'verified@example.org')
    if concurrent:
        teams = await asyncio.gather(*(_team(clients, token, f'racing-{i}') for i in range(8)))
    else:
        teams = [await _team(clients, token, f'sequential-{i}') for i in range(4)]
    balance, entries = await _funding([t['org_id'] for t in teams])
    assert balance == get_settings().promo_grant_micro
    assert len(entries) == 1
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == 'verified@example.org'))).scalar_one()
        assert not user.signup_promo_available
        assert entries[0].meta['source'] == 'signup'
        assert entries[0].meta['user_id'] == user.id


async def test_deleting_funded_team_does_not_restore_claim(clients):
    token = await verified_identity(clients, 'delete@example.org')
    first = await _team(clients, token, 'delete-me')
    assert (await _funding([first['org_id']]))[0] == get_settings().promo_grant_micro
    deleted = await clients.request('DELETE', f"/orgs/{first['org_id']}",
        params={'confirm': first['org']}, headers={'X-Treg-Token': first['token']})
    assert deleted.status_code == 200, deleted.text
    recreated = await _team(clients, token, 'delete-me')
    assert await _funding([recreated['org_id']]) == (0, [])


async def test_legacy_user_remains_ineligible_after_verification(clients):
    async with session_maker() as db:
        db.add(User(email='legacy@example.org', signup_promo_available=False))
        await db.commit()
    token = await verified_session(clients, 'legacy@example.org')
    teams = [await _team(clients, token, f'legacy-{i}') for i in range(2)]
    assert await _funding([t['org_id'] for t in teams]) == (0, [])


async def test_failed_grant_rolls_back_claim_and_money(clients, monkeypatch):
    token = await verified_session(clients, 'failure@example.org')
    original = money.grant

    async def fail_after_staging(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError('synthetic post-write failure')

    with monkeypatch.context() as patch:
        patch.setattr(money, 'grant', fail_after_staging)
        first = await _team(clients, token, 'failed-grant')
    assert await _funding([first['org_id']]) == (0, [])
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == 'failure@example.org'))).scalar_one()
        assert user.signup_promo_available
    second = await _team(clients, token, 'retry-grant')
    third = await _team(clients, token, 'after-retry')
    balance, entries = await _funding([first['org_id'], second['org_id'], third['org_id']])
    assert balance == get_settings().promo_grant_micro
    assert len(entries) == 1


async def test_disabled_promo_does_not_consume_new_user_claim(clients, monkeypatch):
    token = await verified_session(clients, 'disabled@example.org')
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), 'promo_grant_micro', 0)
        first = await _team(clients, token, 'disabled-grant')
    assert await _funding([first['org_id']]) == (0, [])
    second = await _team(clients, token, 'enabled-grant')
    assert (await _funding([second['org_id']]))[0] == get_settings().promo_grant_micro


@pytest.mark.parametrize(('address', 'inbox'), [
    ('Jane.Doe+promo@GMail.com', 'janedoe@gmail.com'),
    ('j.a.n.e.d.o.e@googlemail.com', 'janedoe@gmail.com'),
    ('jane.doe+a+b@example.org', 'jane.doe@example.org'),
    (' ops@example.org ', 'ops@example.org'),
    ('farmer@GMail.com.', 'farmer@gmail.com'),
    ('ops@example.org..', 'ops@example.org'),
    ('Far.Mer+x@GMail.com.', 'farmer@gmail.com'),
])
def test_promo_inbox_folds_aliases_of_one_mailbox(address, inbox):
    assert promo_inbox(address) == inbox


@pytest.mark.parametrize(('address', 'identity'), [
    (' Bob@X.com. ', 'bob@x.com'),
    ('bob+tag@x.com..', 'bob+tag@x.com'),   # login identity keeps the alias; only the gift folds it
    ('a@.', 'a@.'),                          # a domain of dots alone is not emptied into `a@`
    ('no-at-sign.', 'no-at-sign.'),
])
def test_login_identity_drops_only_a_trailing_domain_dot(address, identity):
    assert norm_email(address) == identity


@pytest.mark.parametrize('concurrent', [False, True])
async def test_aliases_of_one_inbox_share_one_grant(clients, concurrent):
    aliases = ['farm.er+1@gmail.com', 'farmer+2@gmail.com', 'f.a.r.m.e.r@googlemail.com',
               'farmer@gmail.com', 'farmer+3@gmail.com.']
    tokens = [await verified_identity(clients, alias) for alias in aliases]
    if concurrent:
        teams = await asyncio.gather(*(_team(clients, t, f'alias-{i}') for i, t in enumerate(tokens)))
    else:
        teams = [await _team(clients, t, f'alias-{i}') for i, t in enumerate(tokens)]
    balance, entries = await _funding([t['org_id'] for t in teams])
    assert balance == get_settings().promo_grant_micro
    assert len(entries) == 1
    async with session_maker() as db:
        claims = (await db.execute(select(SignupPromoClaim).where(
            SignupPromoClaim.inbox == 'farmer@gmail.com'))).scalars().all()
    assert [(c.inbox, c.user_id) for c in claims] == [('farmer@gmail.com', entries[0].meta['user_id'])]


@pytest.mark.parametrize('address', ['"farmer"@gmail.com', '"far mer"@gmail.com', '" farmer "@gmail.com',
                                     'far mer@gmail.com', 'farmer@gma il.com', 'farmer@', '@gmail.com'])
async def test_the_email_door_refuses_an_address_that_is_not_plain(clients, address):
    r = await clients.post('/auth/email/start', json={'email': address})
    assert r.status_code == 400, r.text
    assert r.json()['detail'] == 'Use a plain email address, like name@example.com.'
    async with session_maker() as db:
        assert (await db.execute(select(User).where(User.email == norm_email(address)))).first() is None


async def test_distinct_inboxes_on_one_domain_each_get_a_grant(clients):
    teams = [await _team(clients, await verified_identity(clients, email), email)
             for email in ('first@example.org', 'second@example.org')]
    balance, entries = await _funding([t['org_id'] for t in teams])
    assert balance == 2 * get_settings().promo_grant_micro
    assert len(entries) == 2


async def test_failed_grant_leaves_the_inbox_unclaimed(clients, monkeypatch):
    token = await verified_identity(clients, 'retry+1@example.org')
    original = money.grant

    async def fail_after_staging(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError('synthetic post-write failure')

    with monkeypatch.context() as patch:
        patch.setattr(money, 'grant', fail_after_staging)
        failed = await _team(clients, token, 'failed-grant')
    alias = await _team(clients, await verified_identity(clients, 'retry+2@example.org'), 'alias')
    balance, entries = await _funding([failed['org_id'], alias['org_id']])
    assert balance == get_settings().promo_grant_micro
    assert len(entries) == 1




async def _told(client, token, team):
    me = await client.get('/auth/me', headers={'X-Treg-Token': token})
    balance = await client.get(f"/orgs/{team['org_id']}/balance", headers={'X-Treg-Token': team['token']})
    assert me.status_code == 200 and balance.status_code == 200, (me.text, balance.text)
    return me.json().get('signup_credit'), balance.json()


async def test_a_granted_credit_is_reported_as_before(clients):
    token = await verified_identity(clients, 'told-granted@example.org')
    me = await clients.get('/auth/me', headers={'X-Treg-Token': token})
    assert me.json()['signup_credit'] == 'pending'
    team = await _team(clients, token, 'told-granted')
    assert team['signup_credit'] == 'granted'
    state, balance = await _told(clients, token, team)
    assert state == balance['signup_credit'] == 'granted'
    assert balance['promo_grant_micro'] == balance['balance_micro'] == get_settings().promo_grant_micro
    assert 'signup_credit_note' not in balance


@pytest.mark.parametrize('held_by', ['browser_check', 'policy'])
async def test_a_withheld_credit_is_said_plainly(clients, monkeypatch, held_by):
    from treg import policy
    from treg.domain.identity.promotions import SIGNUP_CREDIT_WITHHELD_NOTE
    email = f'told-{held_by}@example.org'
    await _team(clients, await verified_identity(clients, f'earlier-{held_by}@example.org'), f'earlier-{held_by}')
    if held_by == 'policy':
        async def defer(ctx):
            return policy.CreditDecision.DEFER
        registry = policy.PolicyRegistry()
        registry.on_signup_credit(defer)
        monkeypatch.setattr(policy, 'registry', registry)
    else:
        async with session_maker() as db:
            db.add(User(email=email, signup_promo_available=False))
            await db.commit()
    token = await verified_identity(clients, email)
    team = await _team(clients, token, f'told-{held_by}')
    assert team['signup_credit'] == 'withheld'
    state, balance = await _told(clients, token, team)
    assert state == balance['signup_credit'] == 'withheld'
    assert balance['balance_micro'] == balance['promo_grant_micro'] == 0
    assert balance['signup_credit_note'] == SIGNUP_CREDIT_WITHHELD_NOTE
    view = await clients.get(f"/orgs/{team['org_id']}/balance",
                             headers={'X-Treg-Token': team['token'], 'X-Treg-View': '1'})
    assert SIGNUP_CREDIT_WITHHELD_NOTE in view.text

    async with session_maker() as db:
        await money.grant(db, team['org_id'], amount_micro=2_000_000, kind='bonus', once=False)
        await db.commit()
    state, balance = await _told(clients, token, team)
    assert state == 'withheld' and 'signup_credit_note' not in balance


async def test_a_withheld_credit_says_nothing_on_another_owner_s_team(clients):
    """The note and the zeroed amount are for the team the credit would have paid into."""
    from treg.application import billing
    from treg.domain.identity.access import Caller
    from treg.models import Membership
    await _team(clients, await verified_identity(clients, 'earlier-member@example.org'), 'earlier-member')
    async with session_maker() as db:
        db.add(User(email='held-member@example.org', signup_promo_available=False))
        await db.commit()
    token = await verified_identity(clients, 'held-member@example.org')
    own = await _team(clients, token, 'held-own')
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == 'held-member@example.org'))).scalar_one()
        membership = (await db.execute(select(Membership).where(Membership.user_id == user.id))).scalar_one()
        org = await db.get(Org, own['org_id'])
        membership.role = 'member'
        answer = await billing.balance_of(db, Caller(membership=membership, user=user, org=org, api_key=None))
        await db.rollback()
    assert answer['signup_credit'] == 'withheld' and answer['balance_micro'] == 0
    assert answer['promo_grant_micro'] == get_settings().promo_grant_micro
    assert 'signup_credit_note' not in answer


async def test_an_account_older_than_the_claim_table_is_told_nothing(clients):
    """Such an account has no claim row whether or not it was given credit, so nothing is said."""
    from datetime import datetime
    await _team(clients, await verified_identity(clients, 'earlier-legacy@example.org'), 'earlier-legacy')
    async with session_maker() as db:
        db.add(User(email='old-account@example.org', signup_promo_available=False, created_at=datetime(2020, 1, 1)))
        await db.commit()
    token = await verified_identity(clients, 'old-account@example.org')
    team = await _team(clients, token, 'old-account')
    assert 'signup_credit' not in team
    state, balance = await _told(clients, token, team)
    assert state is None and balance['signup_credit'] is None
    assert balance['promo_grant_micro'] == get_settings().promo_grant_micro
    assert 'signup_credit_note' not in balance


async def test_resolving_an_identity_reads_no_signup_credit(clients, monkeypatch):
    """`current_identity` is on every MCP call's path; only `GET /auth/me` adds the state."""
    from treg.application import auth
    token = await verified_identity(clients, 'mcp-path@example.org')

    async def unexpected(*args, **kwargs):
        raise AssertionError('signup credit read on the identity path')
    monkeypatch.setattr(auth, 'signup_credit_state', unexpected)
    identity = await auth.current_identity(token, '')
    assert identity.email == 'mcp-path@example.org'
