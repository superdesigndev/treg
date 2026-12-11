"""Age out failed-call evidence (`callrecord.error_request` / `error_response`) past retention.

Run by the `treg-worker admin purge-evidence` cron, never on a request: `GET /admin/errors` is a
read, and an admin reading errors during an incident must not blank evidence platform-wide. Until
the cron has run, the view itself withholds evidence older than the window (routers/admin.py), so
a late or missing schedule delays the UPDATE but never extends what a reader can see.

An UPDATE, not a DELETE: `callrecord` is the audit trail and the rest of the row must survive. The
sentinel rather than NULL keeps "captured, then aged out" distinguishable from "never captured" —
without it an old failure and a successful call look identical.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..infra.db import session_maker
from ..models import CallRecord
from ..timeutil import utcnow_naive

ERROR_EVIDENCE_TTL_DAYS = 14
ERROR_EVIDENCE_EXPIRED = "<expired>"
ERROR_EVIDENCE_ERASED = "<erased>"


def cutoff():
    return utcnow_naive() - timedelta(days=ERROR_EVIDENCE_TTL_DAYS)


async def purge(batch_size: int = 5000, session_factory=session_maker) -> dict:
    """Blank expired evidence `batch_size` rows per transaction → {purged, batches, error}.

    Each batch is its own short transaction on a bounded id set, so no run holds a lock over the
    whole backlog, and a failure keeps the batches already committed (the next run resumes, because
    purged rows no longer match). Overlapping runs are harmless: the UPDATE is idempotent."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    limit = cutoff()
    # `coalesce`, not a bare `!=`: SQL three-valued logic makes `error_response != '<expired>'`
    # UNKNOWN when that column is NULL, so a row carrying request-only evidence would never age
    # out — excluded by the very predicate meant only to skip rows already purged.
    pending = (CallRecord.created_at < limit,
               or_(CallRecord.error_request.is_not(None), CallRecord.error_response.is_not(None)),
               or_(func.coalesce(CallRecord.error_request, "") != ERROR_EVIDENCE_EXPIRED,
                   func.coalesce(CallRecord.error_response, "") != ERROR_EVIDENCE_EXPIRED))
    purged = batches = 0
    try:
        while True:
            async with session_factory() as db:
                ids = (select(CallRecord.id).where(*pending)
                       .order_by(CallRecord.id).limit(batch_size).scalar_subquery())
                result = await db.execute(
                    update(CallRecord).where(CallRecord.id.in_(ids))
                    .values(error_request=ERROR_EVIDENCE_EXPIRED, error_response=ERROR_EVIDENCE_EXPIRED)
                    .execution_options(synchronize_session=False))
                await db.commit()
            count = int(result.rowcount or 0)
            purged += count
            batches += 1
            if count < batch_size:
                break
    except Exception as exc:  # noqa: BLE001 — reported, and the worker exits non-zero on it
        logging.getLogger("treg").warning("error-evidence purge failed: %s", exc)
        return {"purged": purged, "batches": batches, "error": str(exc)}
    return {"purged": purged, "batches": batches, "error": None}


def _erased(column):
    return case((column.is_(None), None), else_=ERROR_EVIDENCE_ERASED)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""


async def erase_for_calls(db: AsyncSession, org_id: int, *, evidence: list[str],
                          unlink: list[str], trim: list[str]) -> tuple[int, int, int]:
    """An erasure request (application/call_data_erasure.py), in `db` (no commit) ->
    (rows whose evidence was erased, rows unlinked from the archive, rows whose request was
    cut to its origin). Each list names the team's call refs that lose that part.

    Evidence the row holds becomes the erased sentinel; a column that never held any stays NULL,
    so a successful call does not start to look like a failure. The archive pointers go, so
    `/calls/{id}/result` answers expired. The stored upstream URL keeps only its origin and the
    params hash goes, as on a call recorded with `forget_request`. The rest of the row is the
    audit trail and stays."""
    def mine(refs: list[str]):
        return CallRecord.org_id == org_id, CallRecord.call_ref.in_(refs)

    scrubbed = unlinked = trimmed = 0
    if evidence:
        scrubbed = int((await db.execute(
            update(CallRecord)
            .where(*mine(evidence), or_(CallRecord.error_request.is_not(None),
                                        CallRecord.error_response.is_not(None)))
            .values(error_request=_erased(CallRecord.error_request),
                    error_response=_erased(CallRecord.error_response))
            .execution_options(synchronize_session=False))).rowcount or 0)
    if unlink:
        unlinked = int((await db.execute(
            update(CallRecord)
            .where(*mine(unlink), or_(CallRecord.archive_key_hash.is_not(None),
                                      CallRecord.archive_content_hash.is_not(None),
                                      CallRecord.served_content_hash.is_not(None)))
            .values(archive_key_hash=None, archive_content_hash=None, served_content_hash=None)
            .execution_options(synchronize_session=False))).rowcount or 0)
    if trim:
        rows = (await db.execute(select(CallRecord.id, CallRecord.path, CallRecord.params_hash)
                                 .where(*mine(trim)))).all()
        for row_id, path, params_hash in rows:
            cut = _origin(path or "")
            if cut == (path or "") and params_hash is None:
                continue
            await db.execute(update(CallRecord).where(CallRecord.id == row_id)
                             .values(path=cut, params_hash=None)
                             .execution_options(synchronize_session=False))
            trimmed += 1
    return scrubbed, unlinked, trimmed
