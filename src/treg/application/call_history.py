"""A team's call history: its recent calls as `/calls` lists them, and one call's stored answer as
`/calls/{id}/result` returns it, for any surface that reads them."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, load_only, undefer
from sqlmodel import select

from .. import archive, audit
from ..config import get_settings
from ..domain import asynctasks
from ..domain.catalog import reported_charge
from ..domain.catalog import store as catalog_store
from ..domain.governance.access import pinned_tag_predicates
from ..domain.governance.usage import day_start_utc
from ..domain.identity.access import Caller
from ..ids import PG_INT64_MAX
from ..infra.db import admin_session_maker, get_report_session
from ..infra.object_store import ObjectStoreError
from ..models import AsyncTaskRecord, CallRecord, CallTask, Media, Org
from ..timeutil import utcnow_naive
from . import asynctasks as async_task_app
from . import end_users as end_user_app
from . import call_objects, media, old_calls
from .call import service as call_service
from .call import suppression_answer
from .call.evidence import platform_answer_mask

RESULT_PAGE_MAX_CHARS = 2_097_152

# A call's id is given when its row is written, which can be this long after its `created_at`: only
# within this of the line can an old call have a higher id than a recent one.
_WRITTEN_LATE = timedelta(hours=1)


class CallNotFound(Exception):
    pass


def async_charged(c: CallRecord, task: dict | None) -> int | None:
    """What hit the balance, once the task record is known: nothing yet while pending, the settled
    figure at a terminal state. Without a task record the audit row's own column stands."""
    if task is None:
        return c.cost_charged_micro
    return None if task["status"] == "pending" else task["settled_micro"]


def observed_micro(c: CallRecord) -> int | None:
    return reported_charge.shown_micro(
        catalog_store.load().by_id.get(c.endpoint_id or ""), c.cost_observed_micro)


def call_row(c: CallRecord, task: dict | None, *, has_stored_answer: bool = False) -> dict:
    return {
        "id": c.id,
        "user_email": c.user_email,
        "tool_name": c.tool_name,
        "method": c.method,
        "path": c.path,
        "status_code": c.status_code,
        "kind": c.kind,
        "client": c.client,
        "api_key_id": c.api_key_id,
        "api_key_name": c.api_key_name,
        "api_key_prefix": c.api_key_prefix,
        # Marketplace telemetry — all null for a plain tool call (see models.CallRecord). Kept in
        # the same row a caller already reads, so "what did this cost me" needs no second endpoint.
        "endpoint_id": c.endpoint_id,
        "provider": c.provider,
        "credential_tier": c.credential_tier,
        # The archive answered instead of the vendor; the money columns are still identical to
        # a live call on purpose (docs/context/architecture/archive.md).
        "cached": c.cached,
        # This row's own archive link, terminal snapshot or answer copy. A routed read checks its child separately.
        "has_result": c.archive_key_hash is not None or (
            has_stored_answer and c.credential_tier == "platform" and 200 <= c.status_code < 300
        ),
        "cost_estimated_micro": c.cost_estimated_micro,
        "cost_observed_micro": observed_micro(c),
        "cost_charged_micro": async_charged(c, task),
        "duration_ms": c.duration_ms,
        "response_bytes": c.response_bytes,
        "params_hash": c.params_hash,
        # non-null = treg said no before anything went upstream (see models.CallRecord) — the
        # one field that tells "the provider failed" apart from "we refused" in `treg audit`.
        "refused_by": c.refused_by,
        # The caller's own tags (X-Treg-Meta), for a builder reconciling this row against their
        # records. Money is NOT invoiced from here — see the ledger-backed usage endpoint.
        "call_ref": c.call_ref,
        "budget_dim": c.budget_dim,
        "budget_val": c.budget_val,
        "tags": c.tags,
        "created_at": c.created_at.isoformat(),
        # Present only on a metered async submission: settlement state, and the artifact once the
        # task succeeded (a time-limited URL, or the CLI command that retrieves it).
        "async_task": task,
    }


async def stored_answer_refs(db: AsyncSession | None, caller: Caller, rows: list[CallRecord]) -> set[str]:
    if caller.org.archive_opt_out_at is not None:
        return set()
    endpoints = catalog_store.load().by_id
    refs = [c.call_ref for c in rows if c.call_ref and c.credential_tier == "platform"
            and 200 <= c.status_code < 300 and not c.archive_key_hash
            and not call_service.answer_copy_forbidden(endpoints.get(c.endpoint_id))]
    return await media.stored_answers(db, caller.org_id, refs)


async def recent(caller: Caller, *, limit: int = 50, days: int | None = None,
                 before_id: int | None = None, api_key_id: int | None = None,
                 end_user: str | None = None) -> list[dict]:
    """The caller's team's recent calls, newest first; with `end_user`, only that end user's of the
    last 7 days. Reads on a report session, so it raises `infra.db.ReportBusy`."""
    limit = max(1, min(limit, 500))
    # The failure-evidence columns are not in the response below and are not fetched either: they are
    # the two wide columns on this table, this endpoint returns up to 500 rows, and a column nobody
    # reads should not cross the wire. Deferring also means adding them to the payload later has to be
    # a deliberate edit in two places, not an accident in one.
    # Keep owned free polling in diagnostic audit, but out of Activity before applying the limit.
    q = (select(CallRecord)
         .options(defer(CallRecord.error_request), defer(CallRecord.error_response))
         .where(CallRecord.org_id == caller.org_id, CallRecord.kind != "async_poll",
                *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags),
                *end_user_app.call_predicates(caller.org_id, end_user)))
    since = None
    if end_user is not None:
        since = utcnow_naive() - timedelta(days=end_user_app.CALL_LIST_DAYS)
        q = q.where(CallRecord.created_at >= since)
    if days is not None:
        first_day = day_start_utc() - timedelta(days=max(1, min(days, 365)) - 1)
        q = q.where(CallRecord.created_at >= first_day)
        since = max(since or first_day, first_day)
    if before_id is not None:
        q = q.where(CallRecord.id < before_id)
    if api_key_id is not None:
        q = q.where(CallRecord.api_key_id == api_key_id)
    async with asynccontextmanager(get_report_session)() as db:
        rows = list((await db.execute(q.order_by(CallRecord.id.desc()).limit(limit))).scalars())
        await db.close()  # release the request session before terminal archive object I/O
        line = old_calls.line()
        # Rows that come before every old call in this order, whatever ClickHouse holds.
        ahead = 0 if line is None else sum(c.created_at >= line + _WRITTEN_LATE for c in rows)
        if line is None or ahead == limit or (since is not None and since >= line):
            return await _call_rows(caller, rows)
    # Outside the report session: waiting for ClickHouse must not take a slot from other reports. The
    # query above has no line, which would keep it from stopping at its limit on the id index.
    rows = [c for c in rows if c.created_at >= line] + await old_calls.newest_by_id(
        old_calls.Scope.of(caller, end_user), line,
        limit=limit - ahead, since=since, before_id=before_id, api_key_id=api_key_id)
    rows.sort(key=lambda c: c.id, reverse=True)
    return await _call_rows(caller, rows[:limit])


async def _call_rows(caller: Caller, rows: list[CallRecord]) -> list[dict]:
    # A metered async submission audited its RESERVE as the charge. The task record is the account
    # of what happened afterwards (settled, refunded, timed out) and what the caller bought.
    stored = await stored_answer_refs(None, caller, rows)
    tasks = await async_task_app.views_for(
        caller.org_id, [c.call_ref for c in rows if c.call_ref and c.credential_tier == "platform"],
        pinned_tags=caller.membership.pinned_tags, stored_ids=stored)
    return [call_row(c, tasks.get(c.call_ref), has_stored_answer=c.call_ref in stored)
            for c in rows]


async def result(db: AsyncSession, caller: Caller, call_id: str, *, offset: int | None = None,
                 limit: int | None = None, end_user: str | None = None,
                 keep_reported_charge: str | None = None) -> dict:
    """What one of the caller's team's calls asked and what came back, the archive's copy (see
    `GET /calls/{call_id}/result`). Raises `CallNotFound`."""
    # Row ids are 64-bit ints; longer or larger all-digit strings still check call_ref (32-char hex).
    row_id = int(call_id) if call_id.isascii() and call_id.isdigit() and len(call_id) <= 19 else None
    if row_id is not None and row_id > PG_INT64_MAX:
        row_id = None
    match = CallRecord.id == row_id if row_id is not None else CallRecord.call_ref == call_id
    line = old_calls.line()
    old_scope = old_calls.Scope.of(caller, end_user)
    scope = (CallRecord.org_id == caller.org_id,
             *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags),
             *end_user_app.call_predicates(caller.org_id, end_user),
             *([CallRecord.created_at >= line] if line is not None else []))
    row = (await db.execute(
        select(CallRecord)
        .options(defer(CallRecord.error_request), defer(CallRecord.error_response),
                 undefer(CallRecord.request_text))
        .where(*scope, match))).scalars().first()
    if row is None and line is not None:
        await db.close()  # no connection while ClickHouse answers
        row = await (old_calls.by_id(old_scope, line, row_id, request_text=True) if row_id is not None
                     else old_calls.by_ref(old_scope, line, call_id, request_text=True))
    if row is None:
        raise CallNotFound
    out = {"id": row.id, "call_ref": row.call_ref, "endpoint_id": row.endpoint_id,
           "provider": row.provider, "credential_tier": row.credential_tier,
           "method": row.method, "path": row.path, "status_code": row.status_code,
           "cached": row.cached, "created_at": row.created_at.isoformat() if row.created_at else None,
           "stored": False, "note": None, "request": None, "response": None}
    source = row
    routed = row.credential_tier == "routed" and bool(row.call_ref)
    if routed:
        source = await _served_child(db, caller, row, scope, out, line, old_scope)
        if source is None:
            return out
    await _read_answer(db, caller, source, out, keep_reported_charge,
                       expected_hash=row.served_content_hash if routed else None)
    if routed and out["stored"]:
        out.update(served_call_ref=source.call_ref, served_endpoint_id=source.endpoint_id,
                   served_provider=source.provider,
                   note="The response is the served child call's raw provider answer. "
                        "It excludes the routed output and _treg envelope.")
    if offset is not None or limit is not None:
        _page_result(out, offset or 0, limit or RESULT_PAGE_MAX_CHARS)
    return out


async def staff_answer(db: AsyncSession, org_id: int, row_id: int) -> dict | None:
    """What one call kept as an object asked and got, for staff, by the id of its row: attempts can share
    a call ref. None when the team has no such call or the call is not kept so. treg's own credentials
    are masked as in `GET /admin/archive/body`."""
    line = old_calls.line()
    row = (await db.execute(
        select(CallRecord)
        .options(defer(CallRecord.error_request), defer(CallRecord.error_response), undefer(CallRecord.request_text))
        .where(CallRecord.org_id == org_id, CallRecord.id == row_id,
               *([CallRecord.created_at >= line] if line is not None else [])))).scalars().first()
    team_since = None if row is not None or line is None else await db.scalar(select(Org.created_at).where(Org.id == org_id))
    await db.close()  # no connection while ClickHouse or object storage answers
    if team_since is not None:
        row = await old_calls.by_id(old_calls.Scope(org_id, team_since, pinned_tags=None, end_user=None), line, row_id,
                                    request_text=True, session_factory=admin_session_maker)
    if row is None or row.request_text is None:
        return None
    out = {"org_id": org_id, "id": row.id, "call_ref": row.call_ref, "endpoint_id": row.endpoint_id,
           "created_at": row.created_at.isoformat(), "stored": False, "note": None, "request": None, "response": None}
    try:
        frame = await call_objects.read(row, session_factory=admin_session_maker)
    except call_objects.Unreachable:
        return out | {"note": _UNREACHABLE}
    if frame is None:
        return out | {"note": _MAY_STILL_COME if call_objects.may_still_come(row.created_at) else
                      "expired: this answer is no longer on file"}
    found = call_objects.as_result(frame)
    if (text := found["response"]["body_text"]) is not None:
        found["response"]["body_text"] = platform_answer_mask(row.provider).answer(text.encode("utf-8")).decode("utf-8")
    notes = [f"the {what} is not UTF-8 text and is not shown" for what, body, shown in (
        ("request", frame.request.data, found["request"]["body_text"]), ("answer", frame.answer.data, text)) if body and shown is None]
    if not found["stored"]:
        notes.append("the bytes of this answer were not kept")
    return out | found | {"note": "; ".join(notes) or None}


def _pending_note(ref: str) -> str:
    return ("The routed call returned while the task was still pending. "
            f"Check progress with task_status(call_id={ref!r}) or GET /tasks/{ref}.")


async def _served_child(db: AsyncSession, caller: Caller, parent: CallRecord, scope: tuple,
                        out: dict, line: datetime | None, old_scope: old_calls.Scope) -> CallRecord | None:
    """Only a unique, visible child with an intact parent link can supply the routed raw answer."""
    since = await audit.child_rows_since(db, parent)
    children = (await db.execute(
        select(CallRecord)
        .options(load_only(CallRecord.id, CallRecord.org_id, CallRecord.call_ref, CallRecord.endpoint_id, CallRecord.provider,
                           CallRecord.status_code, CallRecord.archive_key_hash, CallRecord.archive_content_hash,
                           CallRecord.credential_tier, CallRecord.cost_charged_micro, CallRecord.created_at,
                           CallRecord.request_text))
        .where(*scope, CallRecord.created_at >= since, CallRecord.created_at <= parent.created_at,
               CallRecord.call_ref.startswith(f"{parent.call_ref}:", autoescape=True))
        .order_by(CallRecord.id))).scalars().all()
    if line is not None and since < line:   # the parent is old, or ran across the line
        await db.close()
        children = sorted([*children, *await old_calls.children(
                              old_scope, line, parent, since, request_text=True)],
                          key=lambda c: c.id)
    stored = await stored_answer_refs(db, caller, children)
    out["children"] = [{"id": c.id, "call_ref": c.call_ref, "endpoint_id": c.endpoint_id,
                        "provider": c.provider, "status_code": c.status_code,
                        "has_result": c.archive_key_hash is not None or c.call_ref in stored} for c in children]
    if parent.status_code < 200 or parent.status_code >= 400:
        out["note"] = "not stored: the routed call failed"
        return None
    pins = caller.membership.pinned_tags
    if parent.status_code == 202 or await db.scalar(select(CallTask.call_id).where(
            CallTask.call_id == parent.call_ref, CallTask.org_id == caller.org_id,
            CallTask.submission_sha256.is_(None), CallTask.task_id != "",
            *pinned_tag_predicates(CallTask.tags, pins))):
        out["note"] = _pending_note(parent.call_ref)
        return None
    if not parent.served_call_ref:
        # A nested verification can still be pending after the main call answered.
        attempts = [c.call_ref for c in children if c.call_ref.removeprefix(f"{parent.call_ref}:r").isdigit()]
        if attempts and await db.scalar(select(AsyncTaskRecord.call_id).where(
                AsyncTaskRecord.org_id == caller.org_id, AsyncTaskRecord.call_id.in_(attempts),
                AsyncTaskRecord.status == asynctasks.PENDING,
                *pinned_tag_predicates(AsyncTaskRecord.tags, pins)).limit(1)):
            out["note"] = _pending_note(parent.call_ref)
        elif 200 <= parent.status_code < 300 and parent.route_cost_hit is False:
            out["note"] = "not stored: the routed call was a miss and returned no linked provider answer"
        else:
            out["note"] = ("No provider answer was linked to this routed call. "
                           "Read an individual child with GET /calls/<child call_ref>/result." if children else
                           "No provider answer was linked to this routed call and no child calls are on file.")
        return None
    matching = [c for c in children if c.call_ref == parent.served_call_ref]
    if not parent.served_content_hash or len(matching) != 1 or not 200 <= matching[0].status_code < 300:
        out["note"] = _UNAVAILABLE
        return None
    return matching[0]


_UNAVAILABLE = "The served child's answer is unavailable. No stored copy could be verified against the routed answer."


def _delivered_as(row: CallRecord, found: dict, keep_reported_charge: str | None,
                  expected_hash: str | None) -> bool:
    """Whether the archived answer, without its row's `provider_cost`, is the one delivered."""
    text = found["response"]["body_text"]
    return text is not None and archive.content_hash(call_service.stored_answer_for_caller(
        row.provider, row.endpoint_id, text.encode("utf-8"), keep_reported_charge,
        metered=True)) == expected_hash


async def answer_copy(caller: Caller, result: dict) -> Media | None:
    """Find a copy only for an authorized, direct platform result after closing the history session."""
    if (not result.get("call_ref") or result.get("credential_tier") != "platform"
            or not 200 <= result["status_code"] < 300 or caller.org.archive_opt_out_at is not None):
        return None
    ep = catalog_store.load().by_id.get(result.get("endpoint_id"))
    if call_service.answer_copy_forbidden(ep):
        return None
    return await media.find_answer(result["call_ref"], org_id=caller.org_id)


async def _read_copy(caller: Caller, row: CallRecord, out: dict, keep_reported_charge: str | None) -> None:
    copy = await answer_copy(caller, out)
    if copy is None:
        return
    mime = copy.content_type
    text = None
    if (copy.size <= get_settings().archive_max_body_bytes
            and (mime == "application/json" or mime.endswith("+json") or mime.startswith("text/"))):
        try:
            chunks = await media.open_body(copy)
            if chunks is None:
                return
            body = b"".join([part async for part in chunks])
            text = call_service.stored_answer_for_caller(
                row.provider, row.endpoint_id, body, keep_reported_charge, metered=True).decode("utf-8")
        except (media.MediaUnavailable, ObjectStoreError):
            return
        except UnicodeDecodeError:
            pass
    out.update(stored=True, note=None, response=None)
    if text is not None:
        out["response"] = {"status_code": row.status_code, "media_type": mime,
                           "body_text": text, "size_bytes": copy.size}
    else:
        out.update(download_url=media.answer_url(copy), content_type=mime, size_bytes=copy.size,
                   expires_at=copy.expires_at.isoformat() + "Z")


async def _read_answer(db: AsyncSession, caller: Caller, row: CallRecord, out: dict,
                       keep_reported_charge: str | None, *, expected_hash: str | None) -> None:
    """Read a direct call or the served child, verifying delivery before any caller-specific changes."""
    routed = expected_hash is not None
    in_object = row.request_text is not None
    archived = in_object or (row.archive_key_hash and row.archive_content_hash)
    task = None
    if (routed or not archived) and row.call_ref and row.credential_tier == "platform" and 200 <= row.status_code < 300:
        task = (await db.execute(
            select(AsyncTaskRecord.status, AsyncTaskRecord.error, AsyncTaskRecord.descriptor).where(
                AsyncTaskRecord.org_id == caller.org_id, AsyncTaskRecord.call_id == row.call_ref,
                *pinned_tag_predicates(AsyncTaskRecord.tags, caller.membership.pinned_tags),
            ))).one_or_none()
    if task and task.status == asynctasks.PENDING:
        out["note"] = _pending_note(out["call_ref"]) if routed else "not stored yet: the async task is still pending"
        return
    if task and task.status == asynctasks.RELEASED:
        out["note"] = (_WITHHELD["opted_out"] if task.error == async_task_app.WITHHELD_ERROR else
                       "not stored: the async task failed, so there is no terminal answer on file")
        return
    if task and task.status == asynctasks.TIMED_OUT:
        out["note"] = "not stored: the async task timed out before producing a terminal answer"
        return

    await db.close()
    endpoint_id = row.endpoint_id
    job_endpoint_id = None
    private = routed and reported_charge.private_path_of(catalog_store.load().by_id.get(endpoint_id or ""))
    if archived and (not routed or private or row.archive_content_hash == expected_hash):
        diagnostics = {}
        if in_object:
            try:
                frame = await call_objects.read(row)
                found = None if frame is None else call_objects.as_result(frame)
                note = _MAY_STILL_COME if found is None and call_objects.may_still_come(row.created_at) else None
            except call_objects.Unreachable:
                found, note = None, _UNREACHABLE
            if note:
                out["note"] = note
                if not routed:
                    await _read_copy(caller, row, out, keep_reported_charge)
                return
        elif routed:
            found = await archive.resolve_result(row.archive_key_hash, row.archive_content_hash,
                                                 verify=True, diagnostics=diagnostics)
        else:
            found = await archive.resolve_result(row.archive_key_hash, row.archive_content_hash)
        if found is None:
            out["note"] = ("expired: the served child's answer is no longer on file" if routed else
                           "expired: this answer is no longer on file")
            if not routed:
                await _read_copy(caller, row, out, keep_reported_charge)
            return
        if not found["stored"]:
            if not routed:
                out.update(found)
            out["note"] = (_UNAVAILABLE if diagnostics.get("cache_body_fallback_reason") == "hash_mismatch" else
                           "hash-only: the provider's licence or the size cap did not allow keeping the bytes")
            if not routed:
                await _read_copy(caller, row, out, keep_reported_charge)
            return
        if private and row.archive_content_hash != expected_hash and not _delivered_as(row, found, keep_reported_charge, expected_hash):
            out["note"] = _UNAVAILABLE
            return
        out.update(found)
        status = row.status_code
        if (text := (out.get("response") or {}).get("body_text")) is not None:
            text = call_service.stored_answer_for_caller(
                row.provider, row.endpoint_id, text.encode("utf-8"), keep_reported_charge,
                metered=row.cost_charged_micro is not None and 200 <= status < 300,
            ).decode("utf-8")
    elif task and task.status == asynctasks.SETTLED:
        answers = await archive.load_terminal_snapshots([(row.call_ref, row.endpoint_id)])
        if (terminal := answers.get(row.call_ref)) is None:
            out["note"] = "not stored: the async task settled and no terminal answer is on file"
            return
        status, raw = terminal
        if routed and archive.content_hash(raw) != expected_hash:
            out["note"] = _UNAVAILABLE
            return
        # AsyncTaskRecord is metered even before the audit charge is backfilled.
        masked = call_service.stored_answer_for_caller(
            row.provider, row.endpoint_id, raw, keep_reported_charge, metered=True)
        try:
            text = masked.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if watched := suppression_answer.task_row(task.descriptor, row.endpoint_id):
            endpoint_id = watched["id"]
        job_endpoint_id = row.endpoint_id
        out.update(stored=True, response={"status_code": status, "media_type": "application/json",
                                          "body_text": text, "size_bytes": len(masked)})
    else:
        if routed:
            out["note"] = (_UNAVAILABLE if archived else
                           "not stored: no recording of the served child's answer is on file")
        elif row.credential_tier != "platform":
            out["note"] = ("not stored: calls on your own tools are relayed without being kept, "
                           "and an own-key answer is kept only when it fit the archive's size "
                           "cap while recording was on")
        elif not (200 <= row.status_code < 300):
            out["note"] = "not stored: the call failed, so there is no answer on file"
        else:
            out["note"] = "not stored: recording was off when this call was made"
            await _read_copy(caller, row, out, keep_reported_charge)
        return
    if text is None:
        if routed:
            out.update(stored=False, request=None, response=None,
                       note="The served child's answer cannot be read as UTF-8 text.")
        else:
            await _read_copy(caller, row, out, keep_reported_charge)
        return
    checked = await suppression_answer.check_stored(
        endpoint_id, out["request"], status, out["response"].get("media_type"), text,
        job_endpoint_id=job_endpoint_id)
    if checked.text is None:
        out.update(stored=False, request=None, response=None, note=_WITHHELD[checked.why])
        return
    out["response"]["body_text"] = checked.text
    if checked.removed:
        out["response"]["opted_out_rows"] = checked.removed


_MAY_STILL_COME = "not stored yet: this answer may still be on its way to storage; try again in a few minutes"
_UNREACHABLE = "unreachable: the storage of this answer did not respond; try again in a few seconds"
_WITHHELD = {
    "opted_out": ("withheld: this answer names a person who asked not to have their contact details "
                  "shared through treg"),
    "unchecked": ("withheld: treg could not check this answer against its people opt-out list just "
                  "now; try again in a few seconds"),
}


def unavailable_reason(result: dict) -> str | None:
    if result.get("stored"):
        return None
    note = result.get("note")
    if not isinstance(note, str):
        return "other"
    for prefix, reason in (
        ("expired:", "expired"),
        ("hash-only:", "hash_only"),
        ("withheld:", "withheld"),
        ("not stored yet:", "pending"),
        ("unreachable:", "unreachable"),
        ("The routed call returned while the task was still pending", "pending"),
        ("not stored: the routed call was a miss", "routed_miss"),
        ("No provider answer was linked to this routed call", "not_linked"),
        ("The served child's answer ", "unverified"),
        ("not stored:", "not_stored"),
    ):
        if note.startswith(prefix):
            return reason
    return "other"


def _page_result(out: dict, start: int, size: int) -> None:
    response = out.get("response") or {}
    if (text := response.get("body_text")) is None:
        return
    end = min(start + size, len(text))
    response.update(body_text=text[start:end], offset=start, total_chars=len(text),
                    next_offset=end if end < len(text) else None)
    if start > 0:
        out["request"] = None
