"""Owned-team limits through the same HTTP routes used by the dashboard and CLI."""
import asyncio
from conftest import verified_signup, accept_with_code


async def test_concurrent_creations_share_the_last_slot(clients):
    for i in range(8):
        assert (await clients.post('/orgs', json={'name': f'team-{i}'})).status_code == 200
    responses = await asyncio.gather(*(
        clients.post('/orgs', json={'name': f'racing-{i}'}) for i in range(4)
    ))
    assert sorted(r.status_code for r in responses) == [200, 403, 403, 403]
    assert len((await clients.get('/orgs')).json()) == 10


async def test_deletion_frees_a_slot_and_legacy_first_team_counts(clients):
    first = (await verified_signup(clients, json={'email': 'legacy-limit@example.org'})).json()
    headers = {'X-Treg-Token': first['token']}
    for i in range(9):
        r = await clients.post('/orgs', headers=headers, json={'name': f'legacy-{i}'})
        assert r.status_code == 200
    last = r.json()
    assert (await clients.post('/orgs', headers=headers, json={'name': 'blocked'})).status_code == 403
    deleted = await clients.delete(f"/orgs/{last['org_id']}", params={'confirm': last['org']},
                                   headers={'X-Treg-Token': last['token']})
    assert deleted.status_code == 200, deleted.text
    assert (await clients.post('/orgs', headers=headers, json={'name': 'replacement'})).status_code == 200
    assert (await clients.post('/orgs', headers=headers, json={'name': 'blocked-again'})).status_code == 403


async def test_joining_does_not_count_but_promotion_does(clients):
    from sqlmodel import select
    from treg.infra.db import session_maker
    from treg.models import User

    other = (await verified_signup(clients, json={'email': 'other-owner@example.org'})).json()
    other_headers = {'X-Treg-Token': other['token']}
    inv = await clients.post(f"/orgs/{other['org_id']}/invites", headers=other_headers,
                             json={'email': 'tim@superdesign.dev', 'role': 'member'})
    accepted = await accept_with_code(clients, json={
        'code': inv.json()['code'], 'email': 'tim@superdesign.dev'})
    assert accepted.status_code == 200, accepted.text
    for i in range(9):
        assert (await clients.post('/orgs', json={'name': f'owned-{i}'})).status_code == 200
    assert len((await clients.get('/orgs')).json()) == 11
    async with session_maker() as db:
        uid = (await db.execute(select(User.id).where(User.email == 'tim@superdesign.dev'))).scalar_one()
    promoted = await clients.patch(f"/orgs/{other['org_id']}/members/{uid}",
                                   headers=other_headers, json={'role': 'owner'})
    assert promoted.status_code == 403, promoted.text
    assert (await clients.get('/tools', headers={'X-Treg-Token': accepted.json()['token']})).status_code == 200


async def test_demo_cannot_bypass_limit_but_existing_demo_can_be_reused(clients):
    for i in range(8):
        assert (await clients.post('/orgs', json={'name': f'owned-{i}'})).status_code == 200
    demo = await clients.post('/onboard/demo', json={'team_name': 'Demo'})
    assert demo.status_code == 200, demo.text
    assert (await clients.post('/orgs', json={'name': 'eleventh'})).status_code == 403
    reused = await clients.post('/onboard/demo', json={'team_name': 'Demo again'})
    assert reused.status_code == 200, reused.text
    assert len((await clients.get('/orgs')).json()) == 10


async def test_demo_refused_at_ten_and_existing_excess_teams_preserved(clients):
    from sqlmodel import select
    from treg.infra.db import session_maker
    from treg.models import Membership, Org, User

    # Seed the pre-upgrade state, which normal creation can no longer produce.
    async with session_maker() as db:
        uid = (await db.execute(select(User.id).where(User.email == 'tim@superdesign.dev'))).scalar_one()
        for i in range(11):
            org = Org(name=f'Existing {i}', slug=f'existing-{i}')
            db.add(org)
            await db.flush()
            db.add(Membership(user_id=uid, org_id=org.id, role='owner', token_hash=f'old-{i}'))
        await db.commit()
    before = (await clients.get('/orgs')).json()
    assert len(before) == 12
    assert (await clients.post('/orgs', json={'name': 'new'})).status_code == 403
    assert (await clients.post('/onboard/demo', json={'team_name': 'demo'})).status_code == 403
    assert (await clients.get('/orgs')).json() == before
    assert (await clients.get('/tools')).status_code == 200


async def test_promotion_and_creation_compete_for_same_slot(clients):
    from sqlmodel import select
    from treg.infra.db import session_maker
    from treg.models import User

    other = (await verified_signup(clients, json={'email': 'race-owner@example.org'})).json()
    headers = {'X-Treg-Token': other['token']}
    inv = await clients.post(f"/orgs/{other['org_id']}/invites", headers=headers,
                             json={'email': 'tim@superdesign.dev'})
    assert (await accept_with_code(clients, json={
        'code': inv.json()['code'], 'email': 'tim@superdesign.dev'})).status_code == 200
    for i in range(8):
        assert (await clients.post('/orgs', json={'name': f'before-race-{i}'})).status_code == 200
    async with session_maker() as db:
        uid = (await db.execute(select(User.id).where(User.email == 'tim@superdesign.dev'))).scalar_one()
    results = await asyncio.gather(
        clients.post('/orgs', json={'name': 'last-slot'}),
        clients.patch(f"/orgs/{other['org_id']}/members/{uid}", headers=headers, json={'role': 'owner'}),
    )
    assert sorted(r.status_code for r in results) == [200, 403]
    assert sum(t['role'] == 'owner' for t in (await clients.get('/orgs')).json()) == 10


async def test_popular_name_gets_a_random_suffix_after_nine_numbered_slugs(clients):
    import re

    from treg.infra.db import session_maker
    from treg.models import Org

    async with session_maker() as db:
        db.add(Org(name="Popular", slug="popular"))
        db.add(Org(name="Popular", slug="popular-renamed", previous_slug="popular-2"))
        for i in range(3, 10):
            db.add(Org(name="Popular", slug=f"popular-{i}"))
        await db.commit()
    r = await clients.post('/orgs', json={'name': 'Popular'})
    assert r.status_code == 200, r.text
    assert re.fullmatch(r"popular-[a-z0-9]{6}", r.json()['org']), r.json()['org']


async def test_a_random_slug_fits_the_rename_limit_so_the_team_can_switch_back(clients):
    from treg.infra.db import session_maker
    from treg.models import Org

    name, base = "Northwood International Studio Group", "northwood-international-studio-group"
    async with session_maker() as db:
        db.add(Org(name=name, slug=base))
        for i in range(2, 10):
            db.add(Org(name=name, slug=f"{base}-{i}"))
        await db.commit()
    created = (await clients.post('/orgs', json={'name': name})).json()
    generated = created['org']
    assert len(generated) <= 40 and not generated.startswith(f"{base}-"), generated
    headers = {'X-Treg-Token': created['token']}
    away = await clients.patch(f"/orgs/{created['org_id']}", headers=headers, json={'slug': 'northwood-elsewhere'})
    assert away.status_code == 200, away.text
    back = await clients.patch(f"/orgs/{created['org_id']}", headers=headers, json={'slug': generated})
    assert back.status_code == 200, back.text


async def test_slug_is_chosen_before_the_user_lock(clients, monkeypatch):
    from treg.domain.governance import teams

    order = []
    real_lock, real_slug = teams.lock_user, teams._unique_slug

    async def lock(db, user_id):
        order.append("lock")
        await real_lock(db, user_id)

    async def slug(base, db):
        order.append("slug")
        return await real_slug(base, db)

    monkeypatch.setattr(teams, "lock_user", lock)
    monkeypatch.setattr(teams, "_unique_slug", slug)
    assert (await clients.post('/orgs', json={'name': 'ordered'})).status_code == 200
    assert order == ["slug", "lock"]


async def test_a_slug_claimed_after_the_lookup_retries_instead_of_failing(clients, monkeypatch):
    from treg.domain.governance import teams

    assert (await clients.post('/orgs', json={'name': 'claimed'})).status_code == 200
    real_slug, stale = teams._unique_slug, ["claimed"]

    async def slug(base, db):
        return stale.pop() if stale else await real_slug(base, db)

    monkeypatch.setattr(teams, "_unique_slug", slug)
    r = await clients.post('/orgs', json={'name': 'claimed'})
    assert r.status_code == 200, r.text
    assert r.json()['org'] == 'claimed-2'
