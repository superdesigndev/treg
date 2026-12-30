"""Removals of call records, for copies of `callrecord` kept outside this database: every write to
`callrecordremoval`, in the caller's session (no commit), so a removal that rolls back lists
nothing (docs/context/architecture/data-model.md, "Removals of call records")."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CallObjectCutoff, CallRecord, CallRecordRemoval, Org
from ...timeutil import utcnow_naive

ERROR_EVIDENCE_ERASED = "<erased>"
_REFS_PER_STATEMENT = 1_000


async def record_team(db: AsyncSession, org_id: int) -> None:
    """The team is being deleted, with all its calls."""
    await db.execute(insert(CallRecordRemoval.__table__).values(
        created_at=utcnow_naive(), org_id=org_id, call_ref=None, trimmed=False))


async def record_calls(db: AsyncSession, org_id: int, *, unlinked: Collection[str],
                       trimmed: Collection[str]) -> None:
    """An erasure cleared the archive pointers of the `unlinked` calls and the stored request of
    the `trimmed` ones: one row per call ref, whether or not a call record held anything to clear,
    since a copy may still hold it. A call that is listed already is listed again only when it is now
    trimmed and was not."""
    now, cut = utcnow_naive(), set(trimmed)
    there = await _of_calls(db, {org_id}, cut | set(unlinked))
    rows = [{"created_at": now, "org_id": org_id, "call_ref": ref, "trimmed": ref in cut}
            for ref in sorted(cut | set(unlinked)) if (org_id, ref) not in there or ref in cut and not there[org_id, ref]]
    if rows:
        await db.execute(insert(CallRecordRemoval.__table__), rows)   # one executemany


async def listed(db: AsyncSession) -> int:
    """How many removals there are, of all teams. A copy reads them all, again and again."""
    return (await db.execute(select(func.count()).select_from(CallRecordRemoval))).scalar_one()


def ancestors(refs: Iterable[str]) -> set[str]:
    """The calls that these were made on behalf of: `a` and `a:r0` for `a:r0:p1`."""
    return {":".join(ref.split(":")[:n]) for ref in refs for n in range(1, ref.count(":") + 1)}


async def _of_calls(db: AsyncSession, orgs: Collection[int], refs: Collection[str]) -> dict[tuple[int, str], bool]:
    """Those of these calls that are listed, and whether they were trimmed."""
    out: dict[tuple[int, str], bool] = {}
    ordered = sorted(refs)
    for start in range(0, len(ordered), _REFS_PER_STATEMENT):
        for org_id, ref, trimmed in (await db.execute(select(
                CallRecordRemoval.org_id, CallRecordRemoval.call_ref, CallRecordRemoval.trimmed).where(
                CallRecordRemoval.org_id.in_(orgs),
                CallRecordRemoval.call_ref.in_(ordered[start:start + _REFS_PER_STATEMENT])))).all():
            out[org_id, ref] = trimmed or out.get((org_id, ref), False)
    return out


async def removed(db: AsyncSession, calls: Collection[tuple[int, str]]) -> dict[tuple[int, str], bool]:
    """Those of these calls, all kept as objects, that an erasure of named calls reaches, and whether with their request: the
    listed ones, and any made on behalf of a trimmed one, a later one included, since that was erased
    whole. A call that only lost its answer, since that was a child's, leaves its other children alone."""
    if not calls:
        return {}
    refs = {ref for _, ref in calls}
    listed = await _of_calls(db, {org_id for org_id, _ in calls}, refs | ancestors(refs))
    out = {}
    for org_id, ref in calls:
        whole = any(listed.get((org_id, one)) for one in (ref, *ancestors([ref])))
        if whole or (org_id, ref) in listed:
            out[org_id, ref] = whole
    return out


def origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""


def erase_from(call: CallRecord, *, trim: bool) -> None:
    """What an erasure does to the row of an unlinked and, with `trim`, trimmed call, on one that it has
    not reached: written after it, or read from a copy outside this database."""
    call.archive_key_hash = call.archive_content_hash = call.served_content_hash = None
    call.request_text = None
    if trim:
        call.path, call.params_hash = origin(call.path or ""), None
        call.error_request = None if call.error_request is None else ERROR_EVIDENCE_ERASED
        call.error_response = None if call.error_response is None else ERROR_EVIDENCE_ERASED


async def erased(db: AsyncSession, calls: Collection[tuple[int, str, datetime | None]]) -> set[tuple[int, str]]:
    """Which of these calls, each with its team and when it began, nothing may be kept of: the team is
    gone, or erased what it stored after the call began, or the call was erased. The answer holds
    for what has committed: a caller that stores something of the call must also ask after it."""
    if not calls:
        return set()
    orgs = {org_id for org_id, _, _ in calls}
    there = set((await db.execute(select(Org.id).where(Org.id.in_(orgs)))).scalars())
    before = dict((await db.execute(select(CallObjectCutoff.org_id, CallObjectCutoff.before).where(
        CallObjectCutoff.org_id.in_(orgs)))).all())
    gone = await removed(db, [(org_id, ref) for org_id, ref, _ in calls])
    return {(org_id, ref) for org_id, ref, began_at in calls
            if org_id not in there or (org_id, ref) in gone
            or (began_at is not None and org_id in before and began_at < before[org_id])}
