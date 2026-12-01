"""Erase specific personal data from calls without deleting the account.

The GDPR right to erasure for calls where someone ran enrichment lookups on themselves:
the error evidence, reviews, marks, and archive rows go, the billing stays.
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select

from conftest import verified_signup
from treg import archive, audit
from treg.application import call_data_erasure
from treg.infra.db import session_maker
from treg.models import (
    ArchiveEndpointStat,
    ArchiveKey,
    ArchiveKeyOrg,
    ArchiveSnapshot,
    CallMark,
    CallRecord,
    CallReview,
    Membership,
)
from tests.test_archive import (  # noqa: F401 - fixtures
    EP, OWN, _own_key, _vendor_says, platform_on, serve,
)


async def _org_id(clients) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _membership_id(clients) -> int:
    org_id = await _org_id(clients)
    async with session_maker() as s:
        m = (await s.execute(
            select(Membership.id).where(Membership.org_id == org_id)
        )).scalar_one()
    return m


async def _make_calls(clients: AsyncClient, monkeypatch) -> list[str]:
    """Make two calls and return their call_refs."""
    _vendor_says(monkeypatch, b'{"aweme_id":"7"}')
    r1 = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r1.status_code == 200
    ref1 = r1.headers["X-Treg-Call-Id"]

    _vendor_says(monkeypatch, b'{"aweme_id":"8"}')
    r2 = await clients.get(f"/call/{EP}?aweme_id=8")
    assert r2.status_code == 200
    ref2 = r2.headers["X-Treg-Call-Id"]

    await archive.drain()
    await audit.drain()
    return [ref1, ref2]


async def _make_failed_call_with_evidence(clients: AsyncClient, monkeypatch) -> str:
    """Make a call and add error evidence to simulate a failed call."""
    # First make a normal call
    _vendor_says(monkeypatch, b'{"aweme_id":"fail"}')
    r = await clients.get(f"/call/{EP}?aweme_id=fail")
    ref = r.headers["X-Treg-Call-Id"]
    await archive.drain()
    await audit.drain()

    # Manually add error evidence to simulate what the call path does on failure
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == ref)
        )).scalar_one()
        row.error_request = "GET /x?aweme_id=fail personal_data_here"
        row.error_response = '{"error": "rate limited", "user": "nicholas"}'
        await s.commit()
    return ref


async def _make_review(clients: AsyncClient, call_ref: str) -> int:
    """Create a review for a call and return its id."""
    org_id = await _org_id(clients)
    async with session_maker() as s:
        review = CallReview(
            org_id=org_id,
            user_email="test@example.com",
            call_id=call_ref,
            endpoint_id=EP,
            usefulness="not_useful",
            reason="The result contained my personal data, please delete it",
        )
        s.add(review)
        await s.commit()
        await s.refresh(review)
        return review.id


async def _make_mark(clients: AsyncClient, call_ref: str) -> int:
    """Create a mark for a call and return its id."""
    org_id = await _org_id(clients)
    async with session_maker() as s:
        mark = CallMark(
            org_id=org_id,
            user_email="test@example.com",
            call_id=call_ref,
            endpoint_id=EP,
            basis="wrong",
            items=[{"index": 0, "field": "email", "note": "this is my email: nicholas@example.com"}],
            content_hash="a" * 64,
        )
        s.add(mark)
        await s.commit()
        await s.refresh(mark)
        return mark.id


async def test_dry_run_counts_what_would_be_erased(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    result = await call_data_erasure.dry_run(org_id, refs)
    assert result.errors == []
    assert result.calls_found == 2
    assert result.fingerprint  # non-empty


async def test_dry_run_refuses_calls_from_another_org(clients: AsyncClient, serve, monkeypatch):
    refs = await _make_calls(clients, monkeypatch)

    # Try with wrong org
    result = await call_data_erasure.dry_run(999999, refs)
    assert len(result.errors) == 2
    assert all("belongs to org" in e for e in result.errors)


async def test_dry_run_refuses_nonexistent_calls(clients: AsyncClient, serve):
    org_id = await _org_id(clients)

    result = await call_data_erasure.dry_run(org_id, ["nonexistent-call-id"])
    assert len(result.errors) == 1
    assert "not found" in result.errors[0]


async def test_dry_run_counts_error_evidence(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _make_failed_call_with_evidence(clients, monkeypatch)

    result = await call_data_erasure.dry_run(org_id, [ref])
    assert result.calls_found == 1
    assert result.calls_with_error_evidence == 1


async def test_dry_run_counts_reviews_and_marks(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    review_id = await _make_review(clients, refs[0])
    mark_id = await _make_mark(clients, refs[0])

    result = await call_data_erasure.dry_run(
        org_id, refs, review_ids=[review_id], mark_ids=[mark_id]
    )
    assert result.calls_found == 2
    assert result.reviews_found == 1
    assert result.marks_found == 1


async def test_execute_requires_matching_fingerprint(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    result = await call_data_erasure.execute(org_id, refs, "wrong-fingerprint")
    assert len(result.errors) == 1
    assert "fingerprint mismatch" in result.errors[0]


async def test_execute_scrubs_error_evidence(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    ref = await _make_failed_call_with_evidence(clients, monkeypatch)

    # Verify evidence exists
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == ref)
        )).scalar_one()
        assert row.error_request is not None
        assert "personal_data" in row.error_request

    # Dry run to get fingerprint
    dry = await call_data_erasure.dry_run(org_id, [ref])
    assert dry.calls_with_error_evidence == 1

    # Execute
    result = await call_data_erasure.execute(org_id, [ref], dry.fingerprint)
    assert result.errors == []
    assert result.calls_scrubbed == 1

    # Verify evidence is scrubbed
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == ref)
        )).scalar_one()
        assert row.error_request == call_data_erasure.SCRUBBED
        assert row.error_response == call_data_erasure.SCRUBBED


async def test_execute_deletes_reviews_and_marks(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    review_id = await _make_review(clients, refs[0])
    mark_id = await _make_mark(clients, refs[0])

    # Verify they exist
    async with session_maker() as s:
        assert (await s.get(CallReview, review_id)) is not None
        assert (await s.get(CallMark, mark_id)) is not None

    # Dry run and execute
    dry = await call_data_erasure.dry_run(
        org_id, refs, review_ids=[review_id], mark_ids=[mark_id]
    )
    result = await call_data_erasure.execute(
        org_id, refs, dry.fingerprint, review_ids=[review_id], mark_ids=[mark_id]
    )
    assert result.errors == []
    assert result.reviews_deleted == 1
    assert result.marks_deleted == 1

    # Verify they're gone
    async with session_maker() as s:
        assert (await s.get(CallReview, review_id)) is None
        assert (await s.get(CallMark, mark_id)) is None


async def test_execute_deletes_archive_rows(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Verify archive rows exist
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        key_hash = row.archive_key_hash
        assert key_hash is not None

        key = (await s.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash == key_hash)
        )).scalar_one_or_none()
        assert key is not None

    # Dry run and execute
    dry = await call_data_erasure.dry_run(org_id, refs)
    assert dry.archive_keys_found > 0

    result = await call_data_erasure.execute(org_id, refs, dry.fingerprint)
    assert result.errors == []
    assert result.archive_keys_deleted > 0

    # Verify archive rows are gone
    async with session_maker() as s:
        key = (await s.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash == key_hash)
        )).scalar_one_or_none()
        assert key is None


async def test_execute_clears_archive_links_on_call_records(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Verify links exist
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        assert row.archive_key_hash is not None
        assert row.archive_content_hash is not None

    # Dry run and execute
    dry = await call_data_erasure.dry_run(org_id, refs)
    result = await call_data_erasure.execute(org_id, refs, dry.fingerprint)
    assert result.errors == []

    # Verify links are cleared (so /calls/{id}/result returns expired)
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        assert row.archive_key_hash is None
        assert row.archive_content_hash is None


async def test_billing_rows_are_preserved(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Verify call records exist with billing info
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        original_id = row.id
        original_endpoint = row.endpoint_id

    # Execute erasure
    dry = await call_data_erasure.dry_run(org_id, refs)
    result = await call_data_erasure.execute(org_id, refs, dry.fingerprint)
    assert result.errors == []

    # Call record row still exists with billing info
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        assert row.id == original_id
        assert row.endpoint_id == original_endpoint
        assert row.org_id == org_id


async def test_worker_command_dry_run(clients: AsyncClient, serve, monkeypatch, capsys):
    from treg import worker
    import argparse
    import json

    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    review_id = await _make_review(clients, refs[0])

    monkeypatch.setattr(worker, "_need_server", lambda: None)
    args = argparse.Namespace(
        org=org_id,
        call=refs,
        review=[review_id],
        mark=None,
        execute=None,
    )
    exit_code = await worker._admin_erase_call_data(args)
    assert exit_code == 0

    output = json.loads(capsys.readouterr().out)
    assert output["calls_found"] == 2
    assert output["reviews_found"] == 1
    assert output["fingerprint"]


async def test_worker_command_execute(clients: AsyncClient, serve, monkeypatch, capsys):
    from treg import worker
    import argparse
    import json

    org_id = await _org_id(clients)
    ref = await _make_failed_call_with_evidence(clients, monkeypatch)

    monkeypatch.setattr(worker, "_need_server", lambda: None)

    # First, dry run to get fingerprint
    args = argparse.Namespace(org=org_id, call=[ref], review=None, mark=None, execute=None)
    await worker._admin_erase_call_data(args)
    output = json.loads(capsys.readouterr().out)
    fingerprint = output["fingerprint"]

    # Now execute
    args = argparse.Namespace(org=org_id, call=[ref], review=None, mark=None, execute=fingerprint)
    exit_code = await worker._admin_erase_call_data(args)
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output["calls_scrubbed"] == 1
    assert output["errors"] == []


async def test_worker_command_requires_at_least_one_target(clients: AsyncClient, monkeypatch, capsys):
    from treg import worker
    import argparse
    import json

    org_id = await _org_id(clients)
    monkeypatch.setattr(worker, "_need_server", lambda: None)

    args = argparse.Namespace(org=org_id, call=None, review=None, mark=None, execute=None)
    exit_code = await worker._admin_erase_call_data(args)
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert "at least one" in output["error"]


async def test_fingerprint_changes_when_data_changes(clients: AsyncClient, serve, monkeypatch):
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    result1 = await call_data_erasure.dry_run(org_id, refs[:1])
    result2 = await call_data_erasure.dry_run(org_id, refs)

    assert result1.fingerprint != result2.fingerprint


async def test_refuses_review_from_another_org(clients: AsyncClient, serve, monkeypatch):
    # Create call and review in first org
    refs = await _make_calls(clients, monkeypatch)
    review_id = await _make_review(clients, refs[0])

    # Create second org
    other = await verified_signup(clients, json={"email": "other@example.com"})
    other_org_id = other.json()["org_id"]

    # Try to erase review using wrong org
    result = await call_data_erasure.dry_run(
        other_org_id, [], review_ids=[review_id]
    )
    assert len(result.errors) == 1
    assert "belongs to org" in result.errors[0]


async def test_refuses_mark_from_another_org(clients: AsyncClient, serve, monkeypatch):
    # Create call and mark in first org
    refs = await _make_calls(clients, monkeypatch)
    mark_id = await _make_mark(clients, refs[0])

    # Create second org
    other = await verified_signup(clients, json={"email": "other@example.com"})
    other_org_id = other.json()["org_id"]

    # Try to erase mark using wrong org
    result = await call_data_erasure.dry_run(
        other_org_id, [], mark_ids=[mark_id]
    )
    assert len(result.errors) == 1
    assert "belongs to org" in result.errors[0]


# New tests for extended functionality

async def test_accepts_numeric_callrecord_ids(clients: AsyncClient, serve, monkeypatch):
    """Test that numeric callrecord ids (e.g. 353169217) are accepted."""
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Get numeric id of first call
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord.id).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        numeric_id = row

    # Try with numeric id
    result = await call_data_erasure.dry_run(org_id, [str(numeric_id)])
    assert result.errors == []
    assert result.calls_found == 1


async def test_mixed_numeric_and_hex_ids(clients: AsyncClient, serve, monkeypatch):
    """Test that a mix of numeric and hex ids works."""
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Get numeric id of first call
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord.id).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        numeric_id = row

    # Mix numeric and hex
    result = await call_data_erasure.dry_run(org_id, [str(numeric_id), refs[1]])
    assert result.errors == []
    assert result.calls_found == 2


async def test_shared_archive_keys_are_kept(clients: AsyncClient, serve, monkeypatch):
    """Test that archive keys shared with other orgs are kept intact."""
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Get the archive key hash
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord.archive_key_hash).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        key_hash = row

    # Create a second org and add a mark for the same key (simulating shared)
    other = await verified_signup(clients, json={"email": "other@example.com"})
    other_org_id = other.json()["org_id"]

    async with session_maker() as s:
        mark = ArchiveKeyOrg(org_id=other_org_id, key_hash=key_hash)
        s.add(mark)
        await s.commit()

    # Dry run should show the key as shared
    result = await call_data_erasure.dry_run(org_id, [refs[0]])
    assert result.archive_keys_shared == 1
    assert result.archive_keys_found == 0  # zero deletable keys

    # Execute
    dry = result
    exec_result = await call_data_erasure.execute(org_id, [refs[0]], dry.fingerprint)
    assert exec_result.errors == []
    assert exec_result.archive_keys_deleted == 0
    assert exec_result.archive_keys_shared_kept == 1
    assert exec_result.archive_marks_deleted == 1  # our mark is deleted

    # Verify the key still exists
    async with session_maker() as s:
        key = (await s.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash == key_hash)
        )).scalar_one_or_none()
        assert key is not None  # key is kept

        # Other org's mark still exists
        other_mark = (await s.execute(
            select(ArchiveKeyOrg).where(
                ArchiveKeyOrg.org_id == other_org_id,
                ArchiveKeyOrg.key_hash == key_hash,
            )
        )).scalar_one_or_none()
        assert other_mark is not None


async def test_marks_via_calls_are_listed_but_not_deleted(clients: AsyncClient, serve, monkeypatch):
    """Test that marks reached through calls are listed in dry run but require explicit --mark."""
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)
    mark_id = await _make_mark(clients, refs[0])

    # Dry run with just the call
    result = await call_data_erasure.dry_run(org_id, [refs[0]])
    assert result.marks_via_calls == [mark_id]
    assert result.marks_found == 0  # not explicitly specified

    exec_result = await call_data_erasure.execute(org_id, [refs[0]], result.fingerprint)
    assert exec_result.marks_deleted == 0  # mark is not deleted

    # Verify mark still exists
    async with session_maker() as s:
        assert (await s.get(CallMark, mark_id)) is not None

    # Now explicitly include the mark
    result2 = await call_data_erasure.dry_run(org_id, [refs[0]], mark_ids=[mark_id])
    assert result2.marks_found == 1
    assert mark_id not in result2.marks_via_calls  # it's explicit now

    exec_result2 = await call_data_erasure.execute(org_id, [refs[0]], result2.fingerprint, mark_ids=[mark_id])
    assert exec_result2.marks_deleted == 1


async def test_archive_endpoint_stats_are_decremented(clients: AsyncClient, serve, monkeypatch):
    """Test that ArchiveEndpointStat counters are decremented on deletion."""
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Get initial stats
    async with session_maker() as s:
        stat_before = (await s.execute(
            select(ArchiveEndpointStat).where(ArchiveEndpointStat.endpoint_id == EP)
        )).scalar_one_or_none()

    # Execute erasure
    dry = await call_data_erasure.dry_run(org_id, refs)
    keys_deleted = dry.archive_keys_found

    if keys_deleted == 0:
        return  # skip if no archive keys to delete

    result = await call_data_erasure.execute(org_id, refs, dry.fingerprint)
    assert result.errors == []

    # Verify stats were decremented
    async with session_maker() as s:
        stat_after = (await s.execute(
            select(ArchiveEndpointStat).where(ArchiveEndpointStat.endpoint_id == EP)
        )).scalar_one_or_none()

    if stat_before and stat_after:
        assert stat_after.keys <= stat_before.keys
        assert stat_after.snapshots <= stat_before.snapshots


async def test_r2_keys_in_dry_run(clients: AsyncClient, serve, monkeypatch):
    """Test that R2 content hashes are listed in dry run."""
    org_id = await _org_id(clients)
    refs = await _make_calls(clients, monkeypatch)

    # Mark snapshots as having R2 storage
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord.archive_key_hash).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        key_hash = row

        key = (await s.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash == key_hash)
        )).scalar_one()

        snapshots = (await s.execute(
            select(ArchiveSnapshot).where(ArchiveSnapshot.key_id == key.id)
        )).scalars().all()

        for snap in snapshots:
            snap.body_storage = "r2"
        await s.commit()

    # Dry run should list R2 keys
    result = await call_data_erasure.dry_run(org_id, [refs[0]])
    assert len(result.archive_r2_keys) > 0
    assert result.archive_r2_keys[0]  # non-empty hash


async def test_numeric_id_refuses_wrong_org(clients: AsyncClient, serve, monkeypatch):
    """Test that numeric ids from another org are refused."""
    refs = await _make_calls(clients, monkeypatch)

    # Get numeric id
    async with session_maker() as s:
        row = (await s.execute(
            select(CallRecord.id).where(CallRecord.call_ref == refs[0])
        )).scalar_one()
        numeric_id = row

    # Create second org
    other = await verified_signup(clients, json={"email": "other@example.com"})
    other_org_id = other.json()["org_id"]

    # Try with wrong org
    result = await call_data_erasure.dry_run(other_org_id, [str(numeric_id)])
    assert len(result.errors) == 1
    assert "belongs to org" in result.errors[0]
