"""Erasing the personal data stored for specific calls of one team, keeping the account and billing."""

from __future__ import annotations

import argparse
import io
import json
from datetime import timedelta

import pytest

from httpx import AsyncClient
from sqlalchemy import select, text, update

from conftest import verified_signup
from treg import archive, archive_bodies, audit, worker
from treg.application import call_data_erasure, evidence_retention
from treg.application.call import idempotency
from treg.infra.db import session_maker
from treg.timeutil import utcnow_naive
from treg.models import (
    ArchiveEndpointStat,
    ArchiveKey,
    ArchiveKeyOrg,
    ArchiveObjectPending,
    ArchiveSnapshot,
    AsyncTaskRecord,
    CallComparison,
    CallMark,
    CallRecord,
    CallReview,
    IdempotentCall,
)
from tests.test_archive import (  # noqa: F401 - fixtures
    EP, _vendor_says, platform_on, serve,
)


async def _org_id(clients) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _call(clients: AsyncClient, monkeypatch, aweme: str, headers=None) -> str:
    _vendor_says(monkeypatch, json.dumps({"aweme_id": aweme}).encode())
    r = await clients.get(f"/call/{EP}?aweme_id={aweme}", headers=headers or {})
    assert r.status_code == 200
    await archive.drain()
    await audit.drain()
    return r.headers["X-Treg-Call-Id"]


async def _make_calls(clients: AsyncClient, monkeypatch) -> list[str]:
    return [await _call(clients, monkeypatch, "7"), await _call(clients, monkeypatch, "8")]


async def _row(ref: str) -> CallRecord:
    async with session_maker() as s:
        return (await s.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()


async def _give_evidence(ref: str, *, response: str | None = '{"error": "rate limited"}') -> None:
    async with session_maker() as s:
        row = (await s.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        row.error_request = "GET /x?aweme_id=fail person@example.com"
        row.error_response = response
        await s.commit()


async def _make_review(org_id: int, call_ref: str) -> int:
    async with session_maker() as s:
        review = CallReview(org_id=org_id, user_email="test@example.com", call_id=call_ref,
                            endpoint_id=EP, usefulness="not_useful", reason="it shows my data")
        s.add(review)
        await s.commit()
        return review.id


async def _make_mark(org_id: int, call_ref: str, digest: str = "a" * 64) -> int:
    async with session_maker() as s:
        mark = CallMark(org_id=org_id, user_email="test@example.com", call_id=call_ref,
                        endpoint_id=EP, basis="wrong", content_hash=digest,
                        items=[{"index": 0, "field": "email", "note": "this is my email"}])
        s.add(mark)
        await s.commit()
        return mark.id


async def _key_hash(ref: str) -> str:
    return (await _row(ref)).archive_key_hash


async def _erase(org_id: int, refs: list[str], **kw) -> call_data_erasure.ExecuteResult:
    plan = await call_data_erasure.dry_run(org_id, refs, **kw)
    assert plan.errors == []
    result = await call_data_erasure.execute(org_id, refs, plan.fingerprint, **kw)
    assert result.errors == []
    return result


async def test_dry_run_counts_and_changes_nothing(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    await _give_evidence(refs[0])
    plan = await call_data_erasure.dry_run(org_id, refs)
    assert plan.errors == [] and plan.fingerprint
    assert plan.to_json()["calls_found"] == 2
    assert plan.calls_with_error_evidence == 1
    assert len(plan.archive_key_ids) == 2
    assert (await _row(refs[0])).error_request.startswith("GET /x")


async def test_refuses_calls_reviews_and_marks_of_another_team(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    review_id = await _make_review(org_id, refs[0])
    mark_id = await _make_mark(org_id, refs[0])
    other = (await verified_signup(clients, json={"email": "other@example.com"})).json()["org_id"]
    with_id = await _row(refs[0])
    plan = await call_data_erasure.dry_run(other, [refs[0], str(with_id.id)],
                                           review_ids=[review_id], mark_ids=[mark_id])
    assert len(plan.errors) == 4 and all("another team" in e for e in plan.errors)
    missing = await call_data_erasure.dry_run(org_id, ["nonexistent"], review_ids=[10**9])
    assert len(missing.errors) == 2 and all("not found" in e for e in missing.errors)


async def test_execute_requires_the_dry_runs_fingerprint(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    first = await call_data_erasure.dry_run(org_id, refs[:1])
    assert first.fingerprint != (await call_data_erasure.dry_run(org_id, refs)).fingerprint
    result = await call_data_erasure.execute(org_id, refs, first.fingerprint)
    assert "fingerprint mismatch" in result.errors[0]
    assert (await _row(refs[0])).archive_key_hash is not None


async def test_numeric_and_hex_ids_name_the_same_calls(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    numeric = str((await _row(refs[0])).id)
    plan = await call_data_erasure.dry_run(org_id, [numeric, refs[1]])
    assert plan.errors == [] and plan.call_refs == sorted(refs)


async def test_erases_evidence_only_where_there_was_some(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    await _give_evidence(refs[0], response=None)
    result = await _erase(org_id, refs)
    assert result.calls_scrubbed == 1
    failed, clean = await _row(refs[0]), await _row(refs[1])
    assert failed.error_request == evidence_retention.ERROR_EVIDENCE_ERASED
    assert failed.error_response is None
    assert clean.error_request is None and clean.error_response is None


async def test_reviews_marks_and_comparisons_of_the_calls_go(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    review_id = await _make_review(org_id, refs[0])
    on_call = await _make_mark(org_id, refs[0], "a" * 64)
    unrelated = await _make_mark(org_id, "some-other-call", "b" * 64)
    async with session_maker() as s:
        s.add(CallComparison(org_id=org_id, user_email="t@example.com", call_ref="cmp-1",
                             capability="people.email.find", a_endpoint=EP, a_provider="x",
                             b_provider="y", b_call_ref=refs[1], input='{"name": "someone"}'))
        await s.commit()
    plan = await call_data_erasure.dry_run(org_id, refs)
    assert (plan.reviews, plan.marks, plan.comparisons) == ([review_id], [on_call], 1)
    result = await _erase(org_id, refs, mark_ids=[unrelated])
    assert (result.reviews_deleted, result.marks_deleted, result.comparisons_deleted) == (1, 2, 1)
    async with session_maker() as s:
        assert await s.get(CallReview, review_id) is None
        assert await s.get(CallMark, on_call) is None and await s.get(CallMark, unrelated) is None
        assert (await s.execute(select(CallComparison))).first() is None


async def test_archive_keys_go_and_the_running_totals_follow(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    hashes = [await _key_hash(r) for r in refs]
    async with session_maker() as s:
        before = (await s.execute(select(ArchiveEndpointStat).where(
            ArchiveEndpointStat.endpoint_id == EP))).scalar_one()
        keys_before, snaps_before = before.keys, before.snapshots
    result = await _erase(org_id, refs)
    assert result.archive_keys_deleted == 2 and result.calls_unlinked == 2
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveKey).where(ArchiveKey.key_hash.in_(hashes)))).first() is None
        assert (await s.execute(select(ArchiveKeyOrg).where(
            ArchiveKeyOrg.org_id == org_id, ArchiveKeyOrg.key_hash.in_(hashes)))).first() is None
        after = (await s.execute(select(ArchiveEndpointStat).where(
            ArchiveEndpointStat.endpoint_id == EP))).scalar_one()
    assert (after.keys, after.snapshots) == (keys_before - 2, snaps_before - 2)
    row = await _row(refs[0])
    assert row.archive_key_hash is None and row.archive_content_hash is None
    assert row.endpoint_id == EP and row.org_id == org_id     # the billing row stays
    assert (await clients.get(f"/calls/{refs[0]}/result")).json()["stored"] is False


async def test_a_question_another_team_paid_for_stays(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    key_hash = await _key_hash(refs[0])
    other = (await verified_signup(clients, json={"email": "other@example.com"})).json()["org_id"]
    async with session_maker() as s:
        s.add(ArchiveKeyOrg(org_id=other, key_hash=key_hash))
        await s.commit()
    plan = await call_data_erasure.dry_run(org_id, [refs[0]])
    assert (len(plan.archive_key_ids), plan.archive_keys_shared) == (0, 1)
    result = await _erase(org_id, [refs[0]])
    assert (result.archive_keys_deleted, result.archive_keys_shared_kept) == (0, 1)
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveKey).where(ArchiveKey.key_hash == key_hash))).first()
        assert (await s.execute(select(ArchiveKeyOrg).where(ArchiveKeyOrg.org_id == other))).first()
        assert not (await s.execute(select(ArchiveKeyOrg).where(
            ArchiveKeyOrg.org_id == org_id, ArchiveKeyOrg.key_hash == key_hash))).first()


class _Store:
    def __init__(self, fail=False):
        self.deleted: list[str] = []
        self.fail = fail

    async def delete(self, content_hash):
        if self.fail:
            raise RuntimeError("store down")
        self.deleted.append(content_hash)


async def _bodies_in_r2(monkeypatch, store) -> None:
    monkeypatch.setattr(archive_bodies, "uses_r2", lambda: True)
    monkeypatch.setattr(archive_bodies, "_store", store)


async def test_a_body_another_key_shares_is_not_deleted(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "7")
    other_ref = await _call(clients, monkeypatch, "8")
    async with session_maker() as s:
        mine = (await s.execute(select(ArchiveKey.id).where(
            ArchiveKey.key_hash == await _key_hash(ref)))).scalar_one()
        theirs = (await s.execute(select(ArchiveKey.id).where(
            ArchiveKey.key_hash == await _key_hash(other_ref)))).scalar_one()
        s.add(ArchiveSnapshot(key_id=mine, version=11, content_hash="own-body", size_bytes=1, body_storage="r2"))
        s.add(ArchiveSnapshot(key_id=mine, version=12, content_hash="shared-body", size_bytes=1, body_storage="r2"))
        s.add(ArchiveSnapshot(key_id=theirs, version=11, content_hash="shared-body", size_bytes=1, body_storage="r2"))
        await s.commit()
    store = _Store()
    await _bodies_in_r2(monkeypatch, store)
    plan = await call_data_erasure.dry_run(org_id, [ref])
    assert "own-body" in plan.archive_objects and "shared-body" not in plan.archive_objects
    await _erase(org_id, [ref])
    assert "own-body" in store.deleted and "shared-body" not in store.deleted
    async with session_maker() as s:       # left to the other key, so checked again later
        assert (await s.execute(select(ArchiveObjectPending.content_hash)
                                 .order_by(ArchiveObjectPending.content_hash))).scalars().all() == ["own-body", "shared-body"]


async def test_a_failed_object_delete_changes_no_row(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "7")
    async with session_maker() as s:
        key_id = (await s.execute(select(ArchiveKey.id).where(
            ArchiveKey.key_hash == await _key_hash(ref)))).scalar_one()
        s.add(ArchiveSnapshot(key_id=key_id, version=11, content_hash="own-body", size_bytes=1, body_storage="r2"))
        await s.commit()
    await _bodies_in_r2(monkeypatch, _Store(fail=True))
    plan = await call_data_erasure.dry_run(org_id, [ref])
    result = await call_data_erasure.execute(org_id, [ref], plan.fingerprint)
    assert result.errors and "no row was changed" in result.errors[0]
    assert (await _row(ref)).archive_key_hash is not None


async def test_an_idempotent_retry_gets_410_not_the_erased_answer(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "7", headers={"Idempotency-Key": "k1"})
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "k1"})
    assert replay.status_code == 200
    result = await _erase(org_id, [ref])
    assert result.replays_erased == 1
    async with session_maker() as s:
        row = (await s.execute(select(IdempotentCall).where(IdempotentCall.call_ref == ref))).scalar_one()
        assert row.archive_key_hash is None and row.archive_content_hash is None
    gone = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "k1"})
    assert gone.status_code == 410
    assert gone.json()["detail"]["error"] == "erased"


async def _same_question_twice(clients, monkeypatch, *, trimmed: bool = True) -> tuple[str, str]:
    """Two separate calls asking one question, the first with a retry key; `trimmed`: that retry's
    answer is only in the archive."""
    kept = await _call(clients, monkeypatch, "7", headers={"Idempotency-Key": "k-kept"})
    named = await _call(clients, monkeypatch, "7", headers={"Cache-Control": "no-cache"})
    assert await _key_hash(kept) == await _key_hash(named)
    if trimmed:
        await _trim(kept)
    return kept, named


async def _trim(ref: str) -> None:
    async with session_maker() as s:
        row = (await s.execute(select(IdempotentCall).where(IdempotentCall.call_ref == ref))).scalar_one()
        call = (await s.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        row.response_body, row.archive_key_hash = None, call.archive_key_hash
        row.archive_content_hash = call.archive_content_hash
        await s.commit()


async def _retry(clients):
    return await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "k-kept"})


async def test_a_call_that_replays_the_same_answer_must_be_named_too(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    kept, named = await _same_question_twice(clients, monkeypatch)
    plan = await call_data_erasure.dry_run(org_id, [named])
    assert plan.calls_to_name_too == [kept] and len(plan.errors) == 1 and kept in plan.errors[0]
    refused = await call_data_erasure.execute(org_id, [named], plan.fingerprint)
    assert refused.errors == plan.errors and refused.archive_keys_deleted == 0
    assert (await _retry(clients)).status_code == 200

    result = await _erase(org_id, [kept, named])
    assert (result.archive_keys_deleted, result.replays_erased) == (1, 1)
    gone = await _retry(clients)
    assert gone.status_code == 410 and gone.json()["detail"]["error"] == "erased"


@pytest.mark.parametrize("case", ["own_copy", "expired"])
async def test_a_call_that_does_not_need_the_archive_does_not_block(clients, serve, monkeypatch, case):
    org_id = await _org_id(clients)
    kept, named = await _same_question_twice(clients, monkeypatch, trimmed=case == "expired")
    if case == "expired":
        async with session_maker() as s:
            row = (await s.execute(select(IdempotentCall).where(IdempotentCall.call_ref == kept))).scalar_one()
            row.expires_at = utcnow_naive() - timedelta(minutes=1)
            await s.commit()
    assert (await _erase(org_id, [named])).archive_keys_deleted == 1
    if case == "own_copy":
        assert (await _retry(clients)).status_code == 200


async def test_the_retry_window_does_not_depend_on_the_sessions_time_zone(clients, serve, monkeypatch):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("SQLite sessions have no time zone")
    org_id = await _org_id(clients)
    kept, _ = await _same_question_twice(clients, monkeypatch)
    async with session_maker() as s:
        row = (await s.execute(select(IdempotentCall).where(IdempotentCall.call_ref == kept))).scalar_one()
        row.expires_at = utcnow_naive() + timedelta(hours=1)
        await s.commit()
        for zone in ("Asia/Shanghai", "UTC", "America/New_York"):
            await s.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
            assert await idempotency.replaying_from(s, org_id, [await _key_hash(kept)], []) == [kept]


async def test_a_key_already_gone_does_not_ask_for_the_other_call(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    kept, named = await _same_question_twice(clients, monkeypatch)
    async with session_maker() as s:
        await call_data_erasure.erase_archive_keys(s, (await s.execute(select(ArchiveKey.id))).scalars().all())
        await s.commit()
    assert (await _erase(org_id, [named])).archive_keys_deleted == 0


@pytest.mark.parametrize("storage", ["both", None, "mixed"])
async def test_a_late_retry_with_an_object_store_on(clients, serve, monkeypatch, storage):
    """An object-stored body is already deleted: rolling back would leave a snapshot naming it, for
    the trim to trust, so the erasure finishes and reports the retry. With every body in the
    database nothing is lost yet, so it rolls back as without an object store; so too when the only
    object-stored version (`mixed`) shares its object with another key, which keeps the object."""
    org_id = await _org_id(clients)
    kept, named = await _same_question_twice(clients, monkeypatch, trimmed=False)
    async with session_maker() as s:
        if storage == "mixed":
            mine = (await s.execute(select(ArchiveKey.id))).scalar_one()
            other = ArchiveKey(key_hash="other", endpoint_id=EP, provider="tikhub", policy="transient")
            s.add(other)
            await s.flush()
            for key_id in (mine, other.id):
                s.add(ArchiveSnapshot(key_id=key_id, version=90, content_hash="shared", size_bytes=1,
                                      body_storage="r2"))
        else:
            await s.execute(update(ArchiveSnapshot).values(body_storage=storage))
        await s.commit()
    await _bodies_in_r2(monkeypatch, _Store())
    plan = await call_data_erasure.dry_run(org_id, [named])
    assert plan.errors == [] and plan.archive_objects
    real = call_data_erasure.still_unshared

    async def trimmed_meanwhile(db, *args):
        await _trim(kept)
        return await real(db, *args)
    monkeypatch.setattr(call_data_erasure, "still_unshared", trimmed_meanwhile)
    result = await call_data_erasure.execute(org_id, [named], plan.fingerprint)
    if storage != "both":
        assert len(result.errors) == 1 and kept in result.errors[0] and result.archive_keys_deleted == 0
        assert (await _retry(clients)).status_code == 200
        return
    assert result.errors == [] and result.replays_lost == [kept] and result.archive_keys_deleted == 1
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveSnapshot.id))).all() == []
    assert (await _retry(clients)).status_code == 410


async def test_a_retry_trimmed_after_the_plan_rolls_the_erasure_back(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    kept, named = await _same_question_twice(clients, monkeypatch, trimmed=False)
    plan = await call_data_erasure.dry_run(org_id, [named])
    assert plan.errors == []
    real = call_data_erasure.still_unshared

    async def trimmed_meanwhile(db, *args):
        await _trim(kept)
        return await real(db, *args)
    monkeypatch.setattr(call_data_erasure, "still_unshared", trimmed_meanwhile)
    result = await call_data_erasure.execute(org_id, [named], plan.fingerprint)
    assert len(result.errors) == 1 and kept in result.errors[0] and result.archive_keys_deleted == 0
    assert (await _row(named)).archive_key_hash is not None      # nothing was changed
    assert (await _retry(clients)).status_code == 200


async def test_child_calls_come_with_their_parent(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent = await _call(clients, monkeypatch, "7")
    child = await _call(clients, monkeypatch, "8")
    async with session_maker() as s:
        row = (await s.execute(select(CallRecord).where(CallRecord.call_ref == child))).scalar_one()
        row.call_ref = f"{parent}:r1"
        await s.commit()
    plan = await call_data_erasure.dry_run(org_id, [parent])
    assert plan.child_call_refs == [f"{parent}:r1"] and len(plan.archive_key_ids) == 2
    await _erase(org_id, [parent])
    assert (await _row(f"{parent}:r1")).archive_key_hash is None


async def test_find_then_erase_a_child_also_clears_its_parents_replay(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent = await _call(clients, monkeypatch, "7", headers={"Idempotency-Key": "k2"})
    child = await _call(clients, monkeypatch, "8")
    async with session_maker() as s:
        row = (await s.execute(select(CallRecord).where(CallRecord.call_ref == child))).scalar_one()
        row.call_ref = f"{parent}:r0"
        row.path = "https://upstream.example/v1/people/person%40example.com"
        await s.commit()
    found = await call_data_erasure.find_calls(org_id, ["person@example.com"])
    assert found["call_refs"] == [f"{parent}:r0"]
    plan = await call_data_erasure.dry_run(org_id, found["call_refs"])
    assert plan.parent_call_refs == [parent] and plan.replays == 1
    await _erase(org_id, found["call_refs"])
    gone = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "k2"})
    assert gone.status_code == 410


async def test_a_row_without_a_call_ref_is_refused_and_no_other_row_changes(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    first = await _call(clients, monkeypatch, "7")
    second = await _call(clients, monkeypatch, "8")
    async with session_maker() as s:
        rows = (await s.execute(select(CallRecord).where(
            CallRecord.call_ref.in_([first, second])))).scalars().all()
        for row in rows:
            row.call_ref = ""
            row.error_request = "argv"
        await s.commit()
        first_id = min(r.id for r in rows)
    plan = await call_data_erasure.dry_run(org_id, [str(first_id)])
    assert plan.errors and "has no call ref" in plan.errors[0]
    result = await call_data_erasure.execute(org_id, [str(first_id)], plan.fingerprint)
    assert result.errors
    async with session_maker() as s:
        kept = (await s.execute(select(CallRecord.error_request).where(
            CallRecord.org_id == org_id, CallRecord.call_ref == ""))).scalars().all()
    assert kept == ["argv", "argv"]


async def test_find_lists_calls_carrying_a_value_and_never_echoes_it(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    hit = await _call(clients, monkeypatch, "person@example.com")
    miss = await _call(clients, monkeypatch, "8")
    failed = await _call(clients, monkeypatch, "9")
    await _give_evidence(failed)
    found = await call_data_erasure.find_calls(org_id, ["Person@Example.com"])
    assert set(found["call_refs"]) == {hit, failed} and miss not in found["call_refs"]
    assert found["matched_in"][hit] == ["archive_request"]
    assert found["matched_in"][failed] == ["error_evidence"]
    assert "example.com" not in json.dumps(found)
    other = (await verified_signup(clients, json={"email": "other@example.com"})).json()["org_id"]
    assert (await call_data_erasure.find_calls(other, ["person@example.com"]))["call_refs"] == []


async def test_a_value_in_the_upstream_path_is_found_and_cut_to_the_origin(
        clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "8")
    async with session_maker() as s:
        row = (await s.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        row.path = "https://upstream.example/v1/people/person%40example.com"
        row.archive_key_hash = row.archive_content_hash = row.served_content_hash = None
        await s.commit()
    assert (await _row(ref)).params_hash
    found = await call_data_erasure.find_calls(org_id, ["person@example.com"])
    assert found["matched_in"] == {ref: ["request_url"]}

    result = await _erase(org_id, [ref])
    assert result.calls_trimmed == 1 and result.calls_scrubbed == 0
    after = await _row(ref)
    assert after.path == "https://upstream.example"
    assert after.params_hash is None and after.error_request is None
    assert (await call_data_erasure.find_calls(org_id, ["person@example.com"]))["call_refs"] == []


async def _task(org_id: int, ref: str, status: str) -> None:
    async with session_maker() as s:
        s.add(AsyncTaskRecord(
            call_id=ref, org_id=org_id, provider="tikhub", endpoint_id=EP, reserved_micro=500,
            next_check_at=utcnow_naive(), status=status, settled_micro=400,
            settlement_basis={"when": "terminal", "reserve_micro": 500, "amount": {
                "kind": "table", "unit_micro": 1, "request": {"body": {"prompt": "person@example.com"}}},
                "terms": {"method": "POST", "request": {"prompt": "person@example.com"}}}))
        await s.commit()


async def test_a_finished_async_tasks_request_goes_and_its_price_stays(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "7")
    await _task(org_id, ref, "settled")
    plan = await call_data_erasure.dry_run(org_id, [ref])
    assert plan.async_requests == [ref]
    result = await _erase(org_id, [ref])
    assert result.async_requests_erased == 1
    async with session_maker() as s:
        task = await s.get(AsyncTaskRecord, ref)
    assert "person@example.com" not in json.dumps(task.settlement_basis)
    assert task.settlement_basis["amount"]["kind"] == "table" and task.settled_micro == 400
    assert task.settlement_basis["reserve_micro"] == 500


async def test_find_searches_the_request_an_async_task_froze(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "7")
    await _task(org_id, ref, "settled")
    found = await call_data_erasure.find_calls(org_id, ["person@example.com"])
    assert found["matched_in"] == {ref: ["async_request"]}


async def test_find_reads_only_the_window_it_was_given(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    old = await _call(clients, monkeypatch, "person@example.com")
    new = await _call(clients, monkeypatch, "8")
    async with session_maker() as s:
        row = (await s.execute(select(CallRecord).where(CallRecord.call_ref == old))).scalar_one()
        row.created_at = utcnow_naive() - timedelta(days=90)
        await s.commit()
    found = await call_data_erasure.find_calls(org_id, ["person@example.com"], days=30)
    assert found["call_refs"] == [] and found["calls_scanned"] == 1
    assert (await call_data_erasure.find_calls(org_id, ["8"], days=30))["call_refs"] == [new]


async def test_an_unfinished_async_task_refuses_the_erase(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "7")
    await _task(org_id, ref, "pending")
    plan = await call_data_erasure.dry_run(org_id, [ref])
    assert plan.errors and "has not finished" in plan.errors[0]
    result = await call_data_erasure.execute(org_id, [ref], plan.fingerprint)
    assert result.errors and result.async_requests_erased == 0
    async with session_maker() as s:
        task = await s.get(AsyncTaskRecord, ref)
    assert "person@example.com" in json.dumps(task.settlement_basis)


async def test_worker_commands(clients, serve, monkeypatch, capsys):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "person@example.com")
    await _give_evidence(ref)
    monkeypatch.setattr(worker, "_need_server", lambda: None)

    monkeypatch.setattr("sys.stdin", io.StringIO("person@example.com\n"))
    assert await worker._admin_find_call_data(argparse.Namespace(org=org_id, days=30)) == 0
    assert json.loads(capsys.readouterr().out)["call_refs"] == [ref]

    args = argparse.Namespace(org=org_id, call=[ref], review=None, mark=None, execute=None)
    assert await worker._admin_erase_call_data(args) == 0
    fingerprint = json.loads(capsys.readouterr().out)["fingerprint"]
    args.execute = fingerprint
    assert await worker._admin_erase_call_data(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["calls_scrubbed"] == 1 and out["errors"] == []

    empty = argparse.Namespace(org=org_id, call=None, review=None, mark=None, execute=None)
    assert await worker._admin_erase_call_data(empty) == 1
    assert "at least one" in json.loads(capsys.readouterr().out)["error"]


async def test_an_async_calls_terminal_answer_goes_too(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _call(clients, monkeypatch, "7")
    terminal = archive.cache_key("GET", EP, f"treg://asynctasks/{ref}", b"", {})
    async with session_maker() as s:
        s.add(ArchiveKey(key_hash=terminal, endpoint_id=EP, provider="tikhub", policy="cache"))
        await s.commit()
    plan = await call_data_erasure.dry_run(org_id, [ref])
    assert len(plan.archive_key_ids) == 2
    await _erase(org_id, [ref])
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveKey).where(ArchiveKey.key_hash == terminal))).first() is None


async def _move(ref: str, new_ref: str, **values) -> str:
    async with session_maker() as s:
        row = (await s.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        row.call_ref = new_ref
        for name, value in values.items():
            setattr(row, name, value)
        await s.commit()
    return new_ref


async def _family(clients, monkeypatch, parent_headers=None, **children: str) -> tuple[str, dict]:
    """A parent call and children under it, each its own question: {suffix: aweme}."""
    parent = await _call(clients, monkeypatch, "100", headers=parent_headers)
    made = {}
    for suffix, aweme in children.items():
        ref = await _call(clients, monkeypatch, aweme)
        made[suffix] = await _move(ref, f"{parent}:{suffix.replace('_', ':')}")
    return parent, made


async def _stored(clients, ref: str) -> bool:
    return (await clients.get(f"/calls/{ref}/result")).json()["stored"]


async def test_a_named_step_leaves_its_siblings_answers(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, {"Idempotency-Key": "k-hub"},
                                 s0="21", s1="22", s2_0="23")
    sibling_keys = {k: await _key_hash(kids[k]) for k in ("s1", "s2_0")}
    parent_key = await _key_hash(parent)
    plan = await call_data_erasure.dry_run(org_id, [kids["s0"]])
    assert plan.errors == [] and plan.child_call_refs == []
    assert (plan.parent_call_refs, plan.parent_answer_refs) == ([parent], [])
    assert plan.replays == 1 and len(plan.archive_key_ids) == 1
    await _erase(org_id, [kids["s0"]])
    assert await _stored(clients, kids["s0"]) is False
    for k, key_hash in sibling_keys.items():
        assert await _stored(clients, kids[k]) is True
        assert (await _key_hash(kids[k])) == key_hash and await _key_exists(key_hash)
    assert await _key_exists(parent_key) and (await _key_hash(parent)) == parent_key
    gone = await clients.get(f"/call/{EP}?aweme_id=100", headers={"Idempotency-Key": "k-hub"})
    assert gone.status_code == 410


async def test_a_named_parent_brings_every_child(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, s0="21", s1="22", r0_p1="23")
    plan = await call_data_erasure.dry_run(org_id, [parent])
    assert plan.child_call_refs == sorted(kids.values()) and len(plan.archive_key_ids) == 4
    await _erase(org_id, [parent])
    for ref in [parent, *kids.values()]:
        assert await _stored(clients, ref) is False


async def test_a_named_child_brings_its_own_descendants_only(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, r0="21", r0_p1="22", r0_v="23",
                                 r1="24", r1_p1="25")
    plan = await call_data_erasure.dry_run(org_id, [kids["r0"]])
    assert plan.child_call_refs == sorted([kids["r0_p1"], kids["r0_v"]])
    assert plan.parent_call_refs == [parent]
    await _erase(org_id, [kids["r0"]])
    for k in ("r0", "r0_p1", "r0_v"):
        assert await _stored(clients, kids[k]) is False
    for k in ("r1", "r1_p1"):
        assert await _stored(clients, kids[k]) is True
    assert await _stored(clients, parent) is True


async def test_a_parent_that_served_the_named_child_loses_its_copy(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, r0="21", r1="22")
    await _give_evidence(parent)
    parent_key = await _key_hash(parent)
    async with session_maker() as s:
        row = (await s.execute(select(CallRecord).where(CallRecord.call_ref == parent))).scalar_one()
        row.served_call_ref, row.served_content_hash = kids["r1"], "served-body"
        row.path = "https://upstream.example/v1/route?q=kept"
        await s.commit()
    unrelated = await call_data_erasure.dry_run(org_id, [kids["r0"]])
    assert unrelated.parent_answer_refs == [] and unrelated.calls_with_error_evidence == 1
    plan = await call_data_erasure.dry_run(org_id, [kids["r1"]])
    assert plan.parent_answer_refs == [parent] and len(plan.archive_key_ids) == 2
    result = await _erase(org_id, [kids["r1"]])
    assert (result.calls_unlinked, result.calls_scrubbed, result.calls_trimmed) == (2, 1, 1)
    after = await _row(parent)
    assert after.archive_key_hash is None and after.served_content_hash is None
    assert after.error_request == evidence_retention.ERROR_EVIDENCE_ERASED
    assert after.path == "https://upstream.example/v1/route?q=kept"   # its own request is not derived
    assert not await _key_exists(parent_key)
    assert await _stored(clients, kids["r0"]) is True


async def test_a_question_a_sibling_also_asked_stays_with_it(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, s0="21", s1="21", s2="22")
    shared = await _key_hash(kids["s0"])
    assert shared == await _key_hash(kids["s1"])
    plan = await call_data_erasure.dry_run(org_id, [kids["s0"]])
    assert plan.archive_keys_kept_for_other_calls == 1
    assert plan.other_calls_on_archive_keys == [kids["s1"]] and plan.archive_key_ids == []
    assert shared not in plan.archive_marks
    await _erase(org_id, [kids["s0"]])
    assert await _key_exists(shared) and await _stored(clients, kids["s1"]) is True
    assert (await _row(kids["s0"])).archive_key_hash is None
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveKeyOrg).where(
            ArchiveKeyOrg.org_id == org_id, ArchiveKeyOrg.key_hash == shared))).first()
    both = await call_data_erasure.dry_run(org_id, [kids["s0"], kids["s1"]])
    assert both.archive_keys_kept_for_other_calls == 0 and len(both.archive_key_ids) == 1


async def test_a_body_a_sibling_shares_is_not_deleted(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, s0="21", s1="22")
    async with session_maker() as s:
        mine = (await s.execute(select(ArchiveKey.id).where(
            ArchiveKey.key_hash == await _key_hash(kids["s0"])))).scalar_one()
        theirs = (await s.execute(select(ArchiveKey.id).where(
            ArchiveKey.key_hash == await _key_hash(kids["s1"])))).scalar_one()
        s.add(ArchiveSnapshot(key_id=mine, version=11, content_hash="own-body", size_bytes=1, body_storage="r2"))
        s.add(ArchiveSnapshot(key_id=mine, version=12, content_hash="shared-body", size_bytes=1, body_storage="r2"))
        s.add(ArchiveSnapshot(key_id=theirs, version=11, content_hash="shared-body", size_bytes=1, body_storage="r2"))
        await s.commit()
    store = _Store()
    await _bodies_in_r2(monkeypatch, store)
    await _erase(org_id, [kids["s0"]])
    assert "own-body" in store.deleted and "shared-body" not in store.deleted
    assert await _key_exists(await _key_hash(kids["s1"]))


async def test_two_named_siblings_go_and_the_third_stays(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, s0="21", s1="22", s2="23")
    plan = await call_data_erasure.dry_run(org_id, [kids["s0"], kids["s1"]])
    assert plan.parent_call_refs == [parent] and len(plan.archive_key_ids) == 2
    await _erase(org_id, [kids["s0"], kids["s1"]])
    assert [await _stored(clients, kids[k]) for k in ("s0", "s1", "s2")] == [False, False, True]


async def test_erasing_again_changes_nothing_more(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    parent, kids = await _family(clients, monkeypatch, {"Idempotency-Key": "k-again"}, r0="21", r1="22")
    await _give_evidence(kids["r0"])
    await _erase(org_id, [kids["r0"]])
    again = await call_data_erasure.dry_run(org_id, [kids["r0"]])
    assert again.errors == [] and again.archive_key_ids == [] and again.calls_with_error_evidence == 0
    result = await _erase(org_id, [kids["r0"]])
    assert (result.archive_keys_deleted, result.calls_unlinked, result.calls_trimmed) == (0, 0, 0)
    assert (await _row(kids["r0"])).error_request == evidence_retention.ERROR_EVIDENCE_ERASED
    assert await _stored(clients, kids["r1"]) is True
    gone = await clients.get(f"/call/{EP}?aweme_id=100", headers={"Idempotency-Key": "k-again"})
    assert gone.status_code == 410


async def _key_exists(key_hash: str) -> bool:
    async with session_maker() as s:
        return (await s.execute(select(ArchiveKey.id).where(ArchiveKey.key_hash == key_hash))).first() is not None


_SHED = "feedfacecafe0001"


async def _shed_task(org_id: int, status: str = "settled") -> str:
    """An async call whose audit row was dropped: only its durable task is on file."""
    await _task(org_id, _SHED, status)
    terminal = archive.cache_key("GET", EP, f"treg://asynctasks/{_SHED}", b"", {})
    async with session_maker() as s:
        s.add(ArchiveKey(key_hash=terminal, endpoint_id=EP, provider="tikhub", policy="cache"))
        await s.commit()
    return terminal


async def test_an_async_call_without_its_audit_row_is_erased_from_its_task(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    terminal = await _shed_task(org_id)
    found = await call_data_erasure.find_calls(org_id, ["person@example.com"])
    assert found["matched_in"] == {_SHED: ["async_request"]}
    plan = await call_data_erasure.dry_run(org_id, [_SHED])
    assert plan.errors == [] and plan.call_refs == [_SHED]
    assert plan.async_requests == [_SHED] and len(plan.archive_key_ids) == 1
    result = await _erase(org_id, [_SHED])
    assert result.async_requests_erased == 1 and result.archive_keys_deleted == 1
    assert not await _key_exists(terminal)
    async with session_maker() as s:
        task = await s.get(AsyncTaskRecord, _SHED)
    assert "person@example.com" not in json.dumps(task.settlement_basis)


async def test_an_async_call_without_its_audit_row_keeps_the_usual_refusals(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    await _shed_task(org_id, status="pending")
    plan = await call_data_erasure.dry_run(org_id, [_SHED])
    assert plan.errors and "has not finished" in plan.errors[0]
    other = (await verified_signup(clients, json={"email": "other@example.com"})).json()["org_id"]
    theirs = await call_data_erasure.dry_run(other, [_SHED])
    assert theirs.errors == [f"call {_SHED}: belongs to another team"]
    nothing = await call_data_erasure.dry_run(org_id, ["feedfacecafe0002"])
    assert nothing.errors == ["call feedfacecafe0002: not found"]


async def _archived_body(clients, monkeypatch, body: bytes) -> str:
    ref = await _call(clients, monkeypatch, "8")
    async with session_maker() as s:
        key = (await s.execute(select(ArchiveKey).where(
            ArchiveKey.key_hash == await _key_hash(ref)))).scalar_one()
        key.req_body = body
        await s.commit()
    return ref


def _escaped(text: str) -> bytes:
    """A stored request body, `~` standing for one backslash."""
    return text.replace("~", chr(92)).encode()


@pytest.mark.parametrize(("body", "value"), [
    ('{"name": "~u5f20~u4f1f"}', "张伟"),
    ('{"name": "~u5F20~u4F1F"}', "张伟"),
    ('{"name": "Ren~u00C9e"}', "renée"),
    ('{"name": "ana ~ud83d~ude00"}', "ana 😀"),
    ('{"name": "ana ~uD83D~uDE00"}', "ana 😀"),
    ('{"url": "https:~/~/example.com~/in~/someone"}', "https://example.com/in/someone"),
    ('{"q": "say ~"hi~" to me"}', 'say "hi" to me'),
    ('{"user": "corp~~someone"}', "corp~someone".replace("~", chr(92))),
    ('{"note": "line one~nline two"}', "line one" + chr(10) + "line two"),
    ('{"name": "张伟"}', "张伟"),
])
async def test_find_reads_json_escapes_in_an_archived_request(clients, serve, monkeypatch, body, value):
    org_id = await _org_id(clients)
    ref = await _archived_body(clients, monkeypatch, _escaped(body))
    found = await call_data_erasure.find_calls(org_id, [value])
    assert found["matched_in"] == {ref: ["archive_request"]}


@pytest.mark.parametrize(("body", "value"), [
    ('{"name": "~u5f20~u4f1f"}', "李四"),
    ('{"name": "~~u5f20~~u4f1f"}', "张伟"),
    ('{"name": "~u5f2"}', "張"),
    ('{"name": "ana ~ud83d"}', "ana 😀"),
    ('{"name": "ana ~ude00~ud83d"}', "ana 😀"),
    ("not json at all ~", "someone"),
])
async def test_find_does_not_match_other_or_broken_escapes(clients, serve, monkeypatch, body, value):
    org_id = await _org_id(clients)
    await _archived_body(clients, monkeypatch, _escaped(body))
    assert (await call_data_erasure.find_calls(org_id, [value]))["call_refs"] == []


async def test_find_reads_json_escapes_in_a_comparison_input(clients, serve, monkeypatch):
    org_id = await _org_id(clients)
    async with session_maker() as s:
        s.add(CallComparison(org_id=org_id, user_email="t@example.com", call_ref="cmp-escaped",
                             capability="people.email.find", a_endpoint=EP, a_provider="x",
                             b_provider="y", b_call_ref="cmp-b",
                             input=json.dumps({"name": "张伟"})[:-1] + ', "url": ' + _escaped('"https:~/~/example.com~/in~/x"}').decode()))
        await s.commit()
    assert (await call_data_erasure.find_calls(org_id, ["张伟"]))["call_refs"] == ["cmp-escaped"]
    assert (await call_data_erasure.find_calls(org_id, ["https://example.com/in/x"]))["call_refs"] == ["cmp-escaped"]
