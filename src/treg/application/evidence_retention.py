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

from sqlalchemy import case, column, func, or_, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.governance import call_removals
from ..domain.governance.teams import CALL_RECORD_COPIES, call_record_copies
from ..infra import team_guard
from ..infra.db import only_one_run, session_maker
from ..models import CallRecord
from ..timeutil import utcnow_naive
from . import call_record_partitions

ERROR_EVIDENCE_TTL_DAYS = 14
ERROR_EVIDENCE_EXPIRED = "<expired>"
ERROR_EVIDENCE_ERASED = call_removals.ERROR_EVIDENCE_ERASED


def cutoff():
    return utcnow_naive() - timedelta(days=ERROR_EVIDENCE_TTL_DAYS)


async def purge(batch_size: int = 5000, session_factory=session_maker) -> dict:
    """Blank expired evidence `batch_size` rows per transaction → {purged, batches, error}.

    Each batch is its own short transaction on a bounded id set, so no run holds a lock over the
    whole backlog, and a failure keeps the batches already committed (the next run resumes, because
    purged rows no longer match). Overlapping runs are harmless: the UPDATE is idempotent.

    A copy of `callrecord` (`governance.teams.call_record_copies`) is blanked with the same cutoff, always
    after the table a backfill copies from: a batch that read a row before it was blanked there
    has committed by then (`wait_for_copy_batches`), and a later one reads it blanked. `purged`
    counts the live table's rows, `batches` every transaction."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    limit = cutoff()
    out = {"purged": 0, "batches": 0, "error": None}
    try:
        async with session_factory() as db:
            others = await call_record_copies(db)
        # The replaced table is copied into `callrecord`, `callrecord` into the staged one.
        order = [name for name in (call_record_partitions.LEGACY, call_record_partitions.TABLE,
                                   call_record_partitions.STAGED)
                 if name == call_record_partitions.TABLE or name in others]
        for position, name in enumerate(order):
            if position:
                async with session_factory() as db:
                    await call_record_partitions.wait_for_copy_batches(db)
                    await db.commit()
            await _purge_table(name, limit, batch_size, session_factory, out)
        # Last, the weeks that `callrecord` no longer shows. While a drop runs, theirs is as good as gone.
        async with only_one_run(call_record_partitions.DROP_LOCK_KEY) as no_drop_runs:
            async with session_factory() as db:
                weeks = set(await call_record_copies(db)) - set(CALL_RECORD_COPIES) if no_drop_runs else set()
            for name in sorted(weeks):
                await _purge_table(name, limit, batch_size, session_factory, out)
    except Exception as exc:  # noqa: BLE001 — reported, and the worker exits non-zero on it
        logging.getLogger("treg").warning("error-evidence purge failed: %s", exc)
        out["error"] = str(exc)
    return out


async def _purge_table(name: str, limit, batch_size: int, session_factory, out: dict) -> None:
    calls = table(name, *(column(c) for c in ("id", "created_at", "error_request", "error_response")))
    c = calls.c
    # `coalesce`, not a bare `!=`: SQL three-valued logic makes `error_response != '<expired>'`
    # UNKNOWN when that column is NULL, so a row carrying request-only evidence would never age
    # out — excluded by the very predicate meant only to skip rows already purged.
    pending = (c.created_at < limit,
               or_(c.error_request.is_not(None), c.error_response.is_not(None)),
               or_(func.coalesce(c.error_request, "") != ERROR_EVIDENCE_EXPIRED,
                   func.coalesce(c.error_response, "") != ERROR_EVIDENCE_EXPIRED))
    while True:
        async with session_factory() as db:
            ids = select(c.id).where(*pending).order_by(c.id).limit(batch_size).scalar_subquery()
            # `created_at` again: on a partitioned table it leaves out the weeks still kept.
            result = await db.execute(
                update(calls).where(c.id.in_(ids), c.created_at < limit)
                .values(error_request=ERROR_EVIDENCE_EXPIRED, error_response=ERROR_EVIDENCE_EXPIRED)
                .execution_options(synchronize_session=False))
            await db.commit()
        count = int(result.rowcount or 0)
        if name == call_record_partitions.TABLE:
            out["purged"] += count
        out["batches"] += 1
        if count < batch_size:
            return


def _erased(column):
    return case((column.is_(None), None), else_=ERROR_EVIDENCE_ERASED)


# What an erasure rewrites, and what names the rows: enough to address a copy of `callrecord`.
_ERASURE_COLUMNS = ("id", "org_id", "call_ref", "path", "params_hash", "error_request",
                    "error_response", "archive_key_hash", "archive_content_hash",
                    "served_content_hash")


async def erase_for_calls(db: AsyncSession, org_id: int, *, evidence: list[str],
                          unlink: list[str], trim: list[str]) -> tuple[int, int, int]:
    """An erasure request (application/call_data_erasure.py), in `db` (no commit) ->
    (rows whose evidence was erased, rows unlinked from the archive, rows whose request was
    cut to its origin). Each list names the team's call refs that lose that part.

    Evidence the row holds becomes the erased sentinel; a column that never held any stays NULL,
    so a successful call does not start to look like a failure. The archive pointers go, so
    `/calls/{id}/result` answers expired. The stored upstream URL keeps only its origin and the
    params hash goes, as on a call recorded with `forget_request`. The request of an unlinked or trimmed
    call goes too, with every hash, so the row leads to no stored answer. The rest of the row is the
    audit trail and stays.

    A copy of `callrecord` (`governance.teams.call_record_copies`) gets the same statements in the same
    transaction, or the erased values would come back when the copy becomes the table readers
    read. The counts are the live table's. Copies kept outside this database learn of the unlinked
    and trimmed calls from `callrecordremoval`, written here too."""
    if not (evidence or unlink or trim):
        return 0, 0, 0
    await call_record_partitions.wait_for_copy_batches(db)
    # Every audit batch in flight ends first and its rows are erased below; a later one sees the removals.
    await team_guard.exclusive(db, org_id, guard=team_guard.ERASURE_GUARD)
    counts = await _erase_in(db, CallRecord.__table__, org_id, evidence, unlink, trim)
    # Read after the statements above took their lock on `callrecord`: the tables cannot trade
    # names between them and the ones below.
    for name in await call_record_copies(db):
        names = [*_ERASURE_COLUMNS]
        if await call_record_partitions.has_column(db, name, "request_text"):
            names.append("request_text")
        await _erase_in(db, table(name, *(column(c) for c in names)), org_id, evidence, unlink, trim)
    await call_removals.record_calls(db, org_id, unlinked=unlink, trimmed=trim)
    return counts


async def erase_late(db: AsyncSession, org_id: int, call_ref: str) -> None:
    """Once more for a call that an erasure named, in case its row was written after (no commit). Only where
    a row says that the call is kept as an object: the hashes of any other lead to what is still stored."""
    # Before any row is locked, as every erasure does.
    await team_guard.share(db, org_id, guard=team_guard.AUDIT_GUARD)
    trimmed = (await call_removals.removed(db, [(org_id, call_ref)])).get((org_id, call_ref))
    if trimmed is not None and await _kept_as_object(db, org_id, call_ref):
        whole = [call_ref] if trimmed else []
        await erase_for_calls(db, org_id, evidence=whole, unlink=[call_ref], trim=whole)


async def _kept_as_object(db: AsyncSession, org_id: int, call_ref: str) -> bool:
    for name in ("callrecord", *await call_record_copies(db)):
        c = table(name, column("org_id"), column("call_ref"), column("request_text")).c
        if (name == "callrecord" or await call_record_partitions.has_column(db, name, "request_text")) and (
                await db.execute(select(c.call_ref).where(
                    c.org_id == org_id, c.call_ref == call_ref, c.request_text.is_not(None)).limit(1))).first():
            return True
    return False


async def _erase_in(db: AsyncSession, calls, org_id: int, evidence: list[str],
                    unlink: list[str], trim: list[str]) -> tuple[int, int, int]:
    c = calls.c

    def mine(refs: list[str]):
        return c.org_id == org_id, c.call_ref.in_(refs)

    scrubbed = unlinked = trimmed = 0
    if evidence:
        scrubbed = int((await db.execute(
            update(calls)
            .where(*mine(evidence), or_(c.error_request.is_not(None), c.error_response.is_not(None)))
            .values(error_request=_erased(c.error_request), error_response=_erased(c.error_response))
            .execution_options(synchronize_session=False))).rowcount or 0)
    if unlink:
        unlinked = int((await db.execute(
            update(calls)
            .where(*mine(unlink), or_(c.archive_key_hash.is_not(None),
                                      c.archive_content_hash.is_not(None),
                                      c.served_content_hash.is_not(None)))
            .values(archive_key_hash=None, archive_content_hash=None, served_content_hash=None)
            .execution_options(synchronize_session=False))).rowcount or 0)
    if trim:
        rows = (await db.execute(select(c.id, c.path, c.params_hash).where(*mine(trim)))).all()
        for row_id, path, params_hash in rows:
            cut = call_removals.origin(path or "")
            if cut == (path or "") and params_hash is None:
                continue
            await db.execute(update(calls).where(c.id == row_id, c.org_id == org_id)
                             .values(path=cut, params_hash=None)
                             .execution_options(synchronize_session=False))
            trimmed += 1
    if (unlink or trim) and "request_text" in c:
        await db.execute(
            update(calls)
            .where(*mine([*{*unlink, *trim}]), c.request_text.is_not(None))
            .values(request_text=None, archive_key_hash=None, archive_content_hash=None,
                    served_content_hash=None)
            .execution_options(synchronize_session=False))
    return scrubbed, unlinked, trimmed
