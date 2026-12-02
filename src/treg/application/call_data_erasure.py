"""Erase specific personal data from calls without deleting the account.

The team-wide `erase-archive` removes the team's archive answers.  This module removes specific
call data: error evidence, reviews, marks, and archive rows that reference particular calls,
while keeping the billing and audit rows needed for accounting.

Incident case: a user ran enrichment lookups on themselves while testing, and under GDPR they may
ask to remove every stored record containing their data while keeping their account.  Archive
answers are erased separately; this handles the remaining personal data: error evidence on failed
calls, reviews (with reasons), marks (with items), and the archive rows the calls created.

Dry run by default, printing counts and a fingerprint.  Execute with `--execute <fingerprint>`.

## Shared archive keys

An archive key/answer may be marked by multiple teams (each team that paid for a call on that
question gets an `ArchiveKeyOrg` mark). When erasing data for one team:

- If the key is ONLY marked by this team, delete the key, its snapshots, and R2 objects.
- If the key is SHARED (marked by other teams too), keep the key and snapshots intact, only
  remove this team's `ArchiveKeyOrg` mark. Report such keys as "shared, kept".

## Marks found through calls

Marks specified via `--mark` are deleted directly.  Marks REACHED through calls (the CallMark
rows whose `call_id` matches a specified call) are discovered and listed in the dry run, but
they are not deleted unless also specified via `--mark`. This avoids accidental deletion of
marks the operator didn't explicitly name.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select, update

from .. import archive_bodies
from ..infra.db import session_maker
from ..infra.object_store import ObjectStoreError
from ..models import (
    ArchiveEndpointStat,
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
    marks_via_calls: list[int] = field(default_factory=list)
    archive_keys_found: int = 0
    archive_keys_shared: int = 0
    archive_snapshots_found: int = 0
    archive_marks_found: int = 0
    archive_r2_keys: list[str] = field(default_factory=list)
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
            "marks_via_calls": self.marks_via_calls,
            "archive_keys_found": self.archive_keys_found,
            "archive_keys_shared": self.archive_keys_shared,
            "archive_snapshots_found": self.archive_snapshots_found,
            "archive_marks_found": self.archive_marks_found,
            "archive_r2_keys": self.archive_r2_keys,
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
    archive_keys_shared_kept: int = 0
    archive_snapshots_deleted: int = 0
    archive_marks_deleted: int = 0
    archive_r2_deleted: int = 0
    archive_r2_failed: list[str] = field(default_factory=list)
    idempotent_calls_scrubbed: int = 0
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "org_id": self.org_id,
            "calls_scrubbed": self.calls_scrubbed,
            "reviews_deleted": self.reviews_deleted,
            "marks_deleted": self.marks_deleted,
            "archive_keys_deleted": self.archive_keys_deleted,
            "archive_keys_shared_kept": self.archive_keys_shared_kept,
            "archive_snapshots_deleted": self.archive_snapshots_deleted,
            "archive_marks_deleted": self.archive_marks_deleted,
            "archive_r2_deleted": self.archive_r2_deleted,
            "archive_r2_failed": self.archive_r2_failed,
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
            "marks_via_calls": sorted(result.marks_via_calls),
            "archive_keys_found": result.archive_keys_found,
            "archive_keys_shared": result.archive_keys_shared,
            "archive_snapshots_found": result.archive_snapshots_found,
            "archive_marks_found": result.archive_marks_found,
            "archive_r2_keys": sorted(result.archive_r2_keys),
            "idempotent_calls_found": result.idempotent_calls_found,
        },
        sort_keys=True,
    )
    return hashlib.sha256(data.encode()).hexdigest()[:12]


def _normalize_call_id(call_id: str) -> tuple[str | None, int | None]:
    """Parse a call identifier into (call_ref, numeric_id).

    Accepts:
    - Hex call_ref: "a05de930ef3b47aeb22e31b90a4c6a52" or "a05de930ef3b47aeb22e31b90a4c6a52:r1"
    - Numeric id: "353169217"

    Returns (call_ref, None) for hex refs, (None, id) for numeric ids.
    """
    # Check if it's a numeric id
    if re.fullmatch(r"\d+", call_id):
        return None, int(call_id)
    # Otherwise treat as call_ref (hex, optionally with :r suffix)
    return call_id, None


async def _resolve_call_ids(db, org_id: int, call_ids: list[str]) -> tuple[list[str], list[str]]:
    """Resolve call identifiers to call_refs, returning (resolved_refs, errors).

    Accepts both hex call_refs and numeric callrecord ids.
    """
    resolved_refs: list[str] = []
    errors: list[str] = []

    for call_id in call_ids:
        call_ref, numeric_id = _normalize_call_id(call_id)

        if numeric_id is not None:
            # Look up by numeric id
            row = (
                await db.execute(
                    select(CallRecord.call_ref, CallRecord.org_id).where(CallRecord.id == numeric_id)
                )
            ).first()
            if row is None:
                errors.append(f"call {call_id}: not found")
            elif row[1] != org_id:
                errors.append(f"call {call_id}: belongs to org {row[1]}, not {org_id}")
            else:
                resolved_refs.append(row[0])
        else:
            # Look up by call_ref
            row = (
                await db.execute(
                    select(CallRecord.org_id).where(CallRecord.call_ref == call_ref)
                )
            ).first()
            if row is None:
                errors.append(f"call {call_id}: not found")
            elif row[0] != org_id:
                errors.append(f"call {call_id}: belongs to org {row[0]}, not {org_id}")
            else:
                resolved_refs.append(call_ref)

    return resolved_refs, errors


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
        # Resolve call identifiers (accepts both hex refs and numeric ids)
        resolved_refs, resolve_errors = await _resolve_call_ids(db, org_id, call_ids)
        result.errors.extend(resolve_errors)
        result.calls_found = len(resolved_refs)

        # Count calls with error evidence
        for ref in resolved_refs:
            row = (
                await db.execute(
                    select(CallRecord.error_request, CallRecord.error_response)
                    .where(CallRecord.call_ref == ref)
                )
            ).first()
            if row and (row[0] is not None or row[1] is not None):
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

        # Find marks reached through calls (not explicitly specified)
        if resolved_refs:
            marks_via_calls = (
                await db.execute(
                    select(CallMark.id).where(
                        CallMark.org_id == org_id,
                        CallMark.call_id.in_(resolved_refs),
                    )
                )
            ).scalars().all()
            # Exclude marks already in mark_ids
            result.marks_via_calls = [m for m in marks_via_calls if m not in mark_ids]

        if result.errors:
            return result

        # Count archive rows that reference these calls
        archive_key_hashes: set[str] = set()
        for ref in resolved_refs:
            row = (
                await db.execute(
                    select(CallRecord.archive_key_hash).where(CallRecord.call_ref == ref)
                )
            ).first()
            if row and row[0]:
                archive_key_hashes.add(row[0])

        if archive_key_hashes:
            # For each key, check if it's shared (marked by other orgs)
            keys_to_delete: list[int] = []
            shared_keys: int = 0

            for key_hash in archive_key_hashes:
                # Count marks from other orgs
                other_marks = (
                    await db.execute(
                        select(func.count()).select_from(ArchiveKeyOrg).where(
                            ArchiveKeyOrg.key_hash == key_hash,
                            ArchiveKeyOrg.org_id != org_id,
                        )
                    )
                ).scalar() or 0

                key_row = (
                    await db.execute(
                        select(ArchiveKey.id).where(ArchiveKey.key_hash == key_hash)
                    )
                ).first()

                if key_row:
                    if other_marks > 0:
                        shared_keys += 1
                    else:
                        keys_to_delete.append(key_row[0])

            result.archive_keys_found = len(keys_to_delete)
            result.archive_keys_shared = shared_keys

            # Count archive snapshots under deletable keys and collect R2 content hashes
            if keys_to_delete:
                snapshots = (
                    await db.execute(
                        select(ArchiveSnapshot.id, ArchiveSnapshot.content_hash, ArchiveSnapshot.body_storage)
                        .where(ArchiveSnapshot.key_id.in_(keys_to_delete))
                    )
                ).all()
                result.archive_snapshots_found = len(snapshots)

                # Collect R2 keys for objects that need deletion
                r2_hashes: set[str] = set()
                for _, content_hash, body_storage in snapshots:
                    if body_storage in ("r2", "both") and content_hash:
                        r2_hashes.add(content_hash)
                result.archive_r2_keys = sorted(r2_hashes)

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
        if resolved_refs:
            result.idempotent_calls_found = len(
                (
                    await db.execute(
                        select(IdempotentCall.id).where(
                            IdempotentCall.org_id == org_id,
                            IdempotentCall.call_ref.in_(resolved_refs),
                        )
                    )
                )
                .scalars()
                .all()
            )

    result.fingerprint = _compute_fingerprint(result)
    return result


async def _delete_r2_objects(content_hashes: list[str]) -> tuple[int, list[str]]:
    """Delete R2 objects by content hash.

    Returns (deleted_count, failed_hashes). Fails closed: any failure is reported.
    """
    store = archive_bodies._store
    if store is None or not content_hashes:
        return 0, []

    deleted = 0
    failed: list[str] = []

    for content_hash in content_hashes:
        try:
            await store.delete(content_hash)
            archive_bodies.forget(content_hash)
            deleted += 1
        except ObjectStoreError as exc:
            _log.warning("R2 delete failed for %s: %s", content_hash[:12], exc.reason)
            failed.append(content_hash)
        except Exception as exc:  # noqa: BLE001
            _log.warning("R2 delete failed for %s: %s", content_hash[:12], exc)
            failed.append(content_hash)

    return deleted, failed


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

    # Delete R2 objects FIRST, before database rows (fail closed)
    if fresh.archive_r2_keys:
        r2_deleted, r2_failed = await _delete_r2_objects(fresh.archive_r2_keys)
        result.archive_r2_deleted = r2_deleted
        result.archive_r2_failed = r2_failed
        if r2_failed:
            result.errors.append(f"R2 deletion failed for {len(r2_failed)} object(s); "
                                 "database rows not deleted to allow retry")
            return result

    async with session_factory() as db:
        # Resolve call identifiers again
        resolved_refs, _ = await _resolve_call_ids(db, org_id, call_ids)

        # Scrub error evidence from calls
        if resolved_refs:
            scrub_result = await db.execute(
                update(CallRecord)
                .where(CallRecord.call_ref.in_(resolved_refs), CallRecord.org_id == org_id)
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
        for ref in resolved_refs:
            row = (
                await db.execute(
                    select(CallRecord.archive_key_hash).where(
                        CallRecord.call_ref == ref, CallRecord.org_id == org_id
                    )
                )
            ).first()
            if row and row[0]:
                archive_key_hashes.add(row[0])

        if archive_key_hashes:
            # Separate shared keys from deletable keys
            keys_to_delete: list[int] = []
            shared_key_hashes: set[str] = set()
            endpoint_stats: dict[str, list[int]] = {}  # endpoint_id -> [snapshots, bodies, bytes, keys]

            for key_hash in archive_key_hashes:
                # Count marks from other orgs
                other_marks = (
                    await db.execute(
                        select(func.count()).select_from(ArchiveKeyOrg).where(
                            ArchiveKeyOrg.key_hash == key_hash,
                            ArchiveKeyOrg.org_id != org_id,
                        )
                    )
                ).scalar() or 0

                key_row = (
                    await db.execute(
                        select(ArchiveKey.id, ArchiveKey.endpoint_id).where(ArchiveKey.key_hash == key_hash)
                    )
                ).first()

                if key_row:
                    if other_marks > 0:
                        shared_key_hashes.add(key_hash)
                        result.archive_keys_shared_kept += 1
                    else:
                        keys_to_delete.append(key_row[0])
                        endpoint_id = key_row[1]
                        if endpoint_id not in endpoint_stats:
                            endpoint_stats[endpoint_id] = [0, 0, 0, 0]
                        endpoint_stats[endpoint_id][3] += 1  # keys

            # Delete snapshots and collect stats for deletable keys
            if keys_to_delete:
                # Get snapshot details for stats
                snapshots = (
                    await db.execute(
                        select(
                            ArchiveSnapshot.key_id,
                            ArchiveSnapshot.body_storage,
                            ArchiveSnapshot.body.is_not(None),
                            ArchiveSnapshot.size_bytes,
                        ).where(ArchiveSnapshot.key_id.in_(keys_to_delete))
                    )
                ).all()

                # Build endpoint -> key mapping
                key_endpoint_map: dict[int, str] = {}
                for key_id in keys_to_delete:
                    row = (await db.execute(
                        select(ArchiveKey.endpoint_id).where(ArchiveKey.id == key_id)
                    )).first()
                    if row:
                        key_endpoint_map[key_id] = row[0]

                for key_id, storage, has_body, size in snapshots:
                    endpoint_id = key_endpoint_map.get(key_id)
                    if endpoint_id:
                        acc = endpoint_stats.setdefault(endpoint_id, [0, 0, 0, 0])
                        acc[0] += 1  # snapshots
                        if storage is not None or bool(has_body):
                            acc[1] += 1  # bodies
                            acc[2] += int(size or 0)  # bytes

                # Delete snapshots
                del_result = await db.execute(
                    delete(ArchiveSnapshot).where(ArchiveSnapshot.key_id.in_(keys_to_delete))
                )
                result.archive_snapshots_deleted = del_result.rowcount or 0

                # Delete archive keys
                del_result = await db.execute(
                    delete(ArchiveKey).where(ArchiveKey.id.in_(keys_to_delete))
                )
                result.archive_keys_deleted = del_result.rowcount or 0

                # Update endpoint stats (decrement counters)
                for endpoint_id, (n_snaps, n_bodies, n_bytes, n_keys) in sorted(endpoint_stats.items()):
                    await db.execute(
                        update(ArchiveEndpointStat)
                        .where(ArchiveEndpointStat.endpoint_id == endpoint_id)
                        .values(
                            keys=ArchiveEndpointStat.keys - n_keys,
                            snapshots=ArchiveEndpointStat.snapshots - n_snaps,
                            bodies_kept=ArchiveEndpointStat.bodies_kept - n_bodies,
                            kept_bytes=ArchiveEndpointStat.kept_bytes - n_bytes,
                        )
                    )

            # Delete archive org marks for this team (both deletable and shared keys)
            del_result = await db.execute(
                delete(ArchiveKeyOrg).where(
                    ArchiveKeyOrg.org_id == org_id,
                    ArchiveKeyOrg.key_hash.in_(archive_key_hashes),
                )
            )
            result.archive_marks_deleted = del_result.rowcount or 0

        # Scrub IdempotentCall response bodies
        if resolved_refs:
            scrub_result = await db.execute(
                update(IdempotentCall)
                .where(IdempotentCall.org_id == org_id, IdempotentCall.call_ref.in_(resolved_refs))
                .values(response_body=None)
            )
            result.idempotent_calls_scrubbed = scrub_result.rowcount or 0

            # Clear archive links from call records so /calls/{id}/result returns expired
            await db.execute(
                update(CallRecord)
                .where(CallRecord.call_ref.in_(resolved_refs), CallRecord.org_id == org_id)
                .values(archive_key_hash=None, archive_content_hash=None)
            )

        await db.commit()

    _log.info("call data erasure for org %s: %s", org_id, result.to_json())
    return result
