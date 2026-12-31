"""Which calls nothing may be kept of, the cutoff row of a team, and migration 0180."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import inspect, select, text

from treg.domain.governance import call_object_cutoffs as cutoffs, call_removals
from treg.infra.db import session_maker
from treg.models import CallObjectCutoff, CallRecordRemoval
from treg.timeutil import utcnow_naive
from test_tagspend_index_migration import _run

A, B = "a" * 32, "b" * 32
MINUTE = timedelta(minutes=1)


async def _do(step, *args, **kwargs):
    async with session_maker() as db:
        result = await step(db, *args, **kwargs)
        await db.commit()
        return result


@pytest.fixture
async def org(clients) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _row() -> CallObjectCutoff:
    async with session_maker() as db:
        return (await db.execute(select(CallObjectCutoff))).scalar_one()


async def test_an_erased_call_takes_its_children_and_an_unlinked_one_only_itself(org):
    await _do(call_removals.record_calls, org, unlinked=[A, B], trimmed=[A])
    asked = [A, f"{A}:r0", f"{A}:r0:p1", f"{A}:fallback", B, f"{B}:r0", "c" * 32]
    assert await _do(call_removals.erased, [(org, ref, None) for ref in asked]) == {
        (org, ref) for ref in [A, f"{A}:r0", f"{A}:r0:p1", f"{A}:fallback", B]}


async def test_each_erasure_lists_its_calls_and_one_with_the_request_counts(org):
    for unlinked, trimmed in (([A, B], []), ([A, B], []), ([A], [A]), ([A, B], [A]), ([A], [])):
        await _do(call_removals.record_calls, org, unlinked=unlinked, trimmed=trimmed)
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecordRemoval.call_ref, CallRecordRemoval.trimmed))).all()
    assert sorted(map(tuple, rows)) == [(A, False)] * 3 + [(A, True)] * 2 + [(B, False)] * 3
    asked = [(org, A), (org, f"{A}:fallback"), (org, B), (org, f"{B}:r0"), (org + 1, A)]
    assert await _do(call_removals.removed, asked) == {(org, A): True, (org, f"{A}:fallback"): True, (org, B): False}


async def test_a_cutoff_takes_the_calls_that_began_before_it(org):
    now = utcnow_naive()
    await _do(cutoffs.erase_before, org, now, again_at=now)
    assert await _do(call_removals.erased, [(org, A, now - MINUTE), (org, B, now), (org, "c" * 32, None)]) == {(org, A)}


async def test_nothing_is_kept_of_a_team_that_is_gone_and_teams_are_told_apart(clients, org):
    other = (await clients.post("/orgs", json={"name": "Other"})).json()["org_id"]
    await _do(call_removals.record_calls, org, unlinked=[], trimmed=[A])
    assert await _do(call_removals.erased, [(org, A, None), (other, A, None), (10**6, A, None)]) == {
        (org, A), (10**6, A)}


async def test_a_cutoff_never_moves_back(org):
    now = utcnow_naive()
    await _do(cutoffs.erase_before, org, now, again_at=now + MINUTE)
    await _do(cutoffs.erase_before, org, now - MINUTE, again_at=now)
    assert ((row := await _row()).before, row.again_at) == (now, now + MINUTE)


async def test_a_team_is_done_after_a_pass_that_began_late_enough(org):
    now = utcnow_naive()
    await _do(cutoffs.erase_before, org, now, again_at=now - MINUTE)
    [due] = await _do(cutoffs.due)
    await _do(cutoffs.finish, due, began_at=now - 2 * MINUTE)
    assert (await _row()).due_at == due.again_at      # once more
    await _do(cutoffs.finish, due, began_at=now)
    assert (await _row()).due_at is None and await _do(cutoffs.due) == [] and await _do(cutoffs.open_count) == 0
    # A slower pass that failed opens nothing.
    await _do(cutoffs.set_aside, due, position="x", began_at=now, due_at=now)
    assert (await _row()).due_at is None


async def test_a_pass_does_not_end_an_erasure_asked_for_meanwhile(org):
    now = utcnow_naive()
    await _do(cutoffs.erase_before, org, now - MINUTE, again_at=now - MINUTE)
    [due] = await _do(cutoffs.due)
    await _do(cutoffs.set_aside, due, position="x", began_at=now, due_at=now - MINUTE)
    assert [(team.position, team.pass_began_at) for team in await _do(cutoffs.due)] == [("x", now)]
    await _do(cutoffs.erase_before, org, now, again_at=now + MINUTE)
    await _do(cutoffs.set_aside, due, position="y", began_at=now, due_at=now)
    assert ((row := await _row()).position, row.pass_began_at) == (None, None)     # from the first object again
    await _do(cutoffs.finish, due, began_at=now)
    assert (await _row()).due_at is not None and await _do(cutoffs.open_count) == 1


async def test_the_migration_builds_the_index_and_can_run_again(clients):
    import importlib
    revision = importlib.import_module("treg.alembic.versions.0180_call_object_cutoff")

    async def there() -> bool:
        async with session_maker() as db:
            found = await (await db.connection()).run_sync(lambda c: inspect(c).get_indexes("callrecordremoval"))
            return revision.INDEX in {i["name"] for i in found}
    async with session_maker() as db:
        await db.execute(text(f"DROP INDEX {revision.INDEX}"))
        await db.commit()
    assert not await there()
    await _run(revision)
    assert await there()
    await _run(revision)
    assert await there()
