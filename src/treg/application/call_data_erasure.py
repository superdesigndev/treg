"""Erase specific personal data from calls without deleting the account.

The team-wide `erase-archive` removes the team's archive answers.  This module removes specific
call data: error evidence, reviews, marks, and archive rows that reference particular calls,
while keeping the billing and audit rows needed for accounting.

Incident case: a user ran enrichment lookups on themselves while testing, and under GDPR they may
ask to remove every stored record containing their data while keeping their account.  Archive
answers are erased separately; this handles the remaining personal data: error evidence on failed
calls, reviews (with reasons), marks (with items), and the archive rows the calls created.

Dry run by default, printing counts and a fingerprint.  Execute with `--execute <fingerprint>`.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field

from sqlalchemy import delete, select, update

from ..infra.db import session_maker
from ..models import (
    ArchiveKey,
    ArchiveKeyOrg,
    ArchiveSnapshot,
    CallMark,
    CallRecord,
    CallReview,
    IdempotentCall,
)

_log = logging.getLogger("treg.call_data_erasure")

SCRUBBED = "<erased:gdpr>"


@dataclass
class DryRunResult:
    """What a dry run found.  `fingerprint` is the execute token."""

    org_id: int
    call_ids: list[str]
    review_ids: list[int]
    mark_ids: list[int]
    calls_found: int = 0
    calls_with_error_evidence: int = 0
    reviews_found: int = 0
    marks_found: int = 0
    archive_keys_found: int = 0
    archive_snapshots_found: int = 0
    archive_marks_found: int = 0
    idempotent_calls_found: int = 0
    fingerprint: str = ""
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "org_id": self.org_id,
            "call_ids": self.call_ids,
            "review_ids": self.review_ids,
            "mark_ids": self.mark_ids,
            "calls_found": self.calls_found,
            "calls_with_error_evidence": self.calls_with_error_evidence,
            "reviews_found": self.reviews_found,
            "marks_found": self.marks_found,
            "archive_keys_found": self.archive_keys_found,
            "archive_snapshots_found": self.archive_snapshots_found,
            "archive_marks_found": self.archive_marks_found,
            "idempotent_calls_found": self.idempotent_calls_found,
            "fingerprint": self.fingerprint,
            "errors": self.errors,
        }


@dataclass
class ExecuteResult:
    """What an execute run deleted or scrubbed."""

    org_id: int
    calls_scrubbed: int = 0
    reviews_deleted: int = 0
    marks_deleted: int = 0
    archive_keys_deleted: int = 0
    archive_snapshots_deleted: int = 0
    archive_marks_deleted: int = 0
    idempotent_calls_scrubbed: int = 0
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "org_id": self.org_id,
            "calls_scrubbed": self.calls_scrubbed,
            "reviews_deleted": self.reviews_deleted,
            "marks_deleted": self.marks_deleted,
            "archive_keys_deleted": self.archive_keys_deleted,
            "archive_snapshots_deleted": self.archive_snapshots_deleted,
            "archive_marks_deleted": self.archive_marks_deleted,
            "idempotent_calls_scrubbed": self.idempotent_calls_scrubbed,
            "errors": self.errors,
        }


def _compute_fingerprint(result: DryRunResult) -> str:
    """A short hash of the dry run to match on execute.  Not cryptographically secure, just
    enough to catch typos and confirm the operator saw the dry run."""
    data = json.dumps(
        {
            "org_id": result.org_id,
            "call_ids": sorted(result.call_ids),
            "review_ids": sorted(result.review_ids),
            "mark_ids": sorted(result.mark_ids),
            "calls_found": result.calls_found,
            "calls_with_error_evidence": result.calls_with_error_evidence,
            "reviews_found": result.reviews_found,
            "marks_found": result.marks_found,
            "archive_keys_found": result.archive_keys_found,
            "archive_snapshots_found": result.archive_snapshots_found,
            "archive_marks_found": result.archive_marks_found,
            "idempotent_calls_found": result.idempotent_calls_found,
        },
        sort_keys=True,
    )
    return hashlib.sha256(data.encode()).hexdigest()[:12]


async def dry_run(
    org_id: int,
    call_ids: list[str],
    *,
    review_ids: list[int] | None = None,
    mark_ids: list[int] | None = None,
    session_factory=session_maker,
) -> DryRunResult:
    """Count what would be erased without touching anything."""
    review_ids = review_ids or []
    mark_ids = mark_ids or []
    result = DryRunResult(
        org_id=org_id,
        call_ids=call_ids,
        review_ids=review_ids,
        mark_ids=mark_ids,
    )

    async with session_factory() as db:
        # Verify calls belong to org
        for call_id in call_ids:
            row = (
                await db.execute(
                    select(CallRecord.org_id, CallRecord.error_request, CallRecord.error_response)
                    .where(CallRecord.call_ref == call_id)
                )
            ).first()
            if row is None:
                result.errors.append(f"call {call_id}: not found")
            elif row[0] != org_id:
                result.errors.append(f"call {call_id}: belongs to org {row[0]}, not {org_id}")
            else:
                result.calls_found += 1
                if row[1] is not None or row[2] is not None:
                    result.calls_with_error_evidence += 1

        # Verify reviews belong to org
        for review_id in review_ids:
            row = (
                await db.execute(
                    select(CallReview.org_id).where(CallReview.id == review_id)
                )
            ).first()
            if row is None:
                result.errors.append(f"review {review_id}: not found")
            elif row[0] != org_id:
                result.errors.append(f"review {review_id}: belongs to org {row[0]}, not {org_id}")
            else:
                result.reviews_found += 1

        # Verify marks belong to org
        for mark_id in mark_ids:
            row = (
                await db.execute(
                    select(CallMark.org_id).where(CallMark.id == mark_id)
                )
            ).first()
            if row is None:
                result.errors.append(f"mark {mark_id}: not found")
            elif row[0] != org_id:
                result.errors.append(f"mark {mark_id}: belongs to org {row[0]}, not {org_id}")
            else:
                result.marks_found += 1

        if result.errors:
            return result

        # Count archive rows that reference these calls
        archive_key_hashes: set[str] = set()
        for call_id in call_ids:
            row = (
                await db.execute(
                    select(CallRecord.archive_key_hash).where(CallRecord.call_ref == call_id)
                )
            ).first()
            if row and row[0]:
                archive_key_hashes.add(row[0])

        if archive_key_hashes:
            # Count archive keys
            key_ids = (
                await db.execute(
                    select(ArchiveKey.id).where(ArchiveKey.key_hash.in_(archive_key_hashes))
                )
            ).scalars().all()
            result.archive_keys_found = len(key_ids)

            # Count archive snapshots under those keys
            if key_ids:
                result.archive_snapshots_found = len(
                    (
                        await db.execute(
                            select(ArchiveSnapshot.id).where(ArchiveSnapshot.key_id.in_(key_ids))
                        )
                    )
                    .scalars()
                    .all()
                )

            # Count archive org marks for this team on those keys
            result.archive_marks_found = len(
                (
                    await db.execute(
                        select(ArchiveKeyOrg.key_hash).where(
                            ArchiveKeyOrg.org_id == org_id,
                            ArchiveKeyOrg.key_hash.in_(archive_key_hashes),
                        )
                    )
                )
                .scalars()
                .all()
            )

        # Count IdempotentCall rows that reference these call_refs
        result.idempotent_calls_found = len(
            (
                await db.execute(
                    select(IdempotentCall.id).where(
                        IdempotentCall.org_id == org_id,
                        IdempotentCall.call_ref.in_(call_ids),
                    )
                )
            )
            .scalars()
            .all()
        )

    result.fingerprint = _compute_fingerprint(result)
    return result


async def execute(
    org_id: int,
    call_ids: list[str],
    fingerprint: str,
    *,
    review_ids: list[int] | None = None,
    mark_ids: list[int] | None = None,
    session_factory=session_maker,
) -> ExecuteResult:
    """Execute the erasure after verifying the fingerprint matches a fresh dry run."""
    review_ids = review_ids or []
    mark_ids = mark_ids or []

    # First, do a fresh dry run and verify fingerprint
    fresh = await dry_run(
        org_id, call_ids, review_ids=review_ids, mark_ids=mark_ids, session_factory=session_factory
    )
    if fresh.errors:
        return ExecuteResult(org_id=org_id, errors=fresh.errors)

    if fresh.fingerprint != fingerprint:
        return ExecuteResult(
            org_id=org_id,
            errors=[
                f"fingerprint mismatch: expected {fingerprint}, got {fresh.fingerprint}; "
                "run dry-run again to get the current fingerprint"
            ],
        )

    result = ExecuteResult(org_id=org_id)

    async with session_factory() as db:
        # Scrub error evidence from calls
        scrub_result = await db.execute(
            update(CallRecord)
            .where(CallRecord.call_ref.in_(call_ids), CallRecord.org_id == org_id)
            .values(error_request=SCRUBBED, error_response=SCRUBBED)
        )
        result.calls_scrubbed = scrub_result.rowcount or 0

        # Delete reviews
        if review_ids:
            del_result = await db.execute(
                delete(CallReview).where(
                    CallReview.id.in_(review_ids), CallReview.org_id == org_id
                )
            )
            result.reviews_deleted = del_result.rowcount or 0

        # Delete marks
        if mark_ids:
            del_result = await db.execute(
                delete(CallMark).where(CallMark.id.in_(mark_ids), CallMark.org_id == org_id)
            )
            result.marks_deleted = del_result.rowcount or 0

        # Collect archive key hashes
        archive_key_hashes: set[str] = set()
        for call_id in call_ids:
            row = (
                await db.execute(
                    select(CallRecord.archive_key_hash).where(
                        CallRecord.call_ref == call_id, CallRecord.org_id == org_id
                    )
                )
            ).first()
            if row and row[0]:
                archive_key_hashes.add(row[0])

        if archive_key_hashes:
            # Get key ids for snapshots
            key_ids = (
                await db.execute(
                    select(ArchiveKey.id).where(ArchiveKey.key_hash.in_(archive_key_hashes))
                )
            ).scalars().all()

            # Delete snapshots first (they reference keys)
            if key_ids:
                del_result = await db.execute(
                    delete(ArchiveSnapshot).where(ArchiveSnapshot.key_id.in_(key_ids))
                )
                result.archive_snapshots_deleted = del_result.rowcount or 0

            # Delete archive keys
            del_result = await db.execute(
                delete(ArchiveKey).where(ArchiveKey.key_hash.in_(archive_key_hashes))
            )
            result.archive_keys_deleted = del_result.rowcount or 0

            # Delete archive org marks for this team
            del_result = await db.execute(
                delete(ArchiveKeyOrg).where(
                    ArchiveKeyOrg.org_id == org_id,
                    ArchiveKeyOrg.key_hash.in_(archive_key_hashes),
                )
            )
            result.archive_marks_deleted = del_result.rowcount or 0

        # Scrub IdempotentCall response bodies
        scrub_result = await db.execute(
            update(IdempotentCall)
            .where(IdempotentCall.org_id == org_id, IdempotentCall.call_ref.in_(call_ids))
            .values(response_body=None)
        )
        result.idempotent_calls_scrubbed = scrub_result.rowcount or 0

        # Clear archive links from call records so /calls/{id}/result returns expired
        await db.execute(
            update(CallRecord)
            .where(CallRecord.call_ref.in_(call_ids), CallRecord.org_id == org_id)
            .values(archive_key_hash=None, archive_content_hash=None)
        )

        await db.commit()

    _log.info("call data erasure for org %s: %s", org_id, result.to_json())
    return result
