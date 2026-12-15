"""A team's call history: its recent calls as `/calls` lists them, and one call's stored answer as
`/calls/{id}/result` returns it, for any surface that reads them."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlmodel import select

from .. import archive, audit
from ..domain import asynctasks
from ..domain.governance.access import pinned_tag_predicates
from ..domain.governance.usage import _day_start_utc as day_start_utc
from ..domain.identity.access import Caller
from ..ids import PG_INT32_MAX
from ..models import AsyncTaskRecord, CallRecord
from ..timeutil import utcnow_naive
from . import asynctasks as async_task_app
from . import end_users as end_user_app
from .call import service as call_service
from .call import suppression_answer

RESULT_PAGE_MAX_CHARS = 2_097_152


class CallNotFound(Exception):
    pass


def async_charged(c: CallRecord, task: dict | None) -> int | None:
    """What hit the balance, once the task record is known: nothing yet while pending, the settled
    figure at a terminal state. Without a task record the audit row's own column stands."""
    if task is None:
        return c.cost_charged_micro
    return None if task["status"] == "pending" else task["settled_micro"]


def call_row(c: CallRecord, task: dict | None, *, has_terminal: bool = False) -> dict:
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
        # The archive holds this call's answer: `GET /calls/{id}/result` can show it. False
        # for own-key/own-tool calls (never stored), failures, and calls made while recording
        # was off.
        "has_result": c.archive_key_hash is not None or (
            has_terminal and c.credential_tier == "platform" and 200 <= c.status_code < 300
        ),
        "cost_estimated_micro": c.cost_estimated_micro,
        "cost_observed_micro": c.cost_observed_micro,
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


async def recent(db: AsyncSession, caller: Caller, *, limit: int = 50, days: int | None = None,
                 before_id: int | None = None, api_key_id: int | None = None,
                 end_user: str | None = None) -> list[dict]:
    """The caller's team's recent calls, newest first; with `end_user`, only that end user's of the
    last 7 days. `db` is a report session (`infra.db.get_report_session`)."""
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
    if end_user is not None:
        q = q.where(CallRecord.created_at >= utcnow_naive() - timedelta(days=end_user_app.CALL_LIST_DAYS))
    if days is not None:
        q = q.where(CallRecord.created_at >= day_start_utc() - timedelta(days=max(1, min(days, 365)) - 1))
    if before_id is not None:
        q = q.where(CallRecord.id < before_id)
    if api_key_id is not None:
        q = q.where(CallRecord.api_key_id == api_key_id)
    rows = (await db.execute(q.order_by(CallRecord.id.desc()).limit(limit))).scalars().all()
    # A metered async submission audited its RESERVE as the charge. The task record is the account
    # of what happened afterwards (settled, refunded, timed out) and what the caller bought.
    await db.close()  # release the request session before terminal archive object I/O
    stored_terminal: set[str] = set()
    tasks = await async_task_app.views_for(
        caller.org_id, [c.call_ref for c in rows if c.call_ref and c.credential_tier == "platform"],
        pinned_tags=caller.membership.pinned_tags, stored_ids=stored_terminal)
    return [call_row(c, tasks.get(c.call_ref),
                                     has_terminal=bool(c.call_ref and c.call_ref in stored_terminal))
            for c in rows]


async def result(db: AsyncSession, caller: Caller, call_id: str, *, offset: int | None = None,
                 limit: int | None = None, end_user: str | None = None,
                 keep_reported_charge: str | None = None) -> dict:
    """What one of the caller's team's calls asked and what came back, the archive's copy (see
    `GET /calls/{call_id}/result`). Raises `CallNotFound`."""
    # Row ids are 32-bit ints; longer or larger all-digit strings still check call_ref (32-char hex).
    match = (
        CallRecord.id == row_id
        if call_id.isascii() and call_id.isdigit() and len(call_id) <= 10 and (row_id := int(call_id)) <= PG_INT32_MAX
        else CallRecord.call_ref == call_id
    )
    of_end_user = end_user_app.call_predicates(caller.org_id, end_user)
    row = (await db.execute(
        select(CallRecord)
        .options(defer(CallRecord.error_request), defer(CallRecord.error_response))
        .where(CallRecord.org_id == caller.org_id, match,
               *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags), *of_end_user))).scalars().first()
    if row is None:
        raise CallNotFound
    out = {"id": row.id, "call_ref": row.call_ref, "endpoint_id": row.endpoint_id,
           "provider": row.provider, "credential_tier": row.credential_tier,
           "method": row.method, "path": row.path, "status_code": row.status_code,
           "cached": row.cached, "created_at": row.created_at.isoformat() if row.created_at else None,
           "stored": False, "note": None, "request": None, "response": None}
    if not row.archive_key_hash or not row.archive_content_hash:
        if row.call_ref and row.credential_tier == "platform" and 200 <= row.status_code < 300:
            task_status, task_error, task_descriptor = (await db.execute(
                select(AsyncTaskRecord.status, AsyncTaskRecord.error, AsyncTaskRecord.descriptor).where(
                    AsyncTaskRecord.org_id == caller.org_id, AsyncTaskRecord.call_id == row.call_ref,
                    *pinned_tag_predicates(AsyncTaskRecord.tags, caller.membership.pinned_tags),
                ))).one_or_none() or (None, None, None)
            if task_status == asynctasks.PENDING:
                out["note"] = "not stored yet: the async task is still pending"
                return out
            if task_status == asynctasks.RELEASED and task_error == async_task_app.WITHHELD_ERROR:
                out["note"] = _WITHHELD["opted_out"]
                return out
            if task_status == asynctasks.RELEASED:
                out["note"] = "not stored: the async task failed, so there is no terminal answer on file"
                return out
            if task_status == asynctasks.TIMED_OUT:
                out["note"] = "not stored: the async task timed out before producing a terminal answer"
                return out
            if task_status == asynctasks.SETTLED:
                await db.close()
                answers = await archive.load_terminal_snapshots([(row.call_ref, row.endpoint_id)])
                if (terminal := answers.get(row.call_ref)) is None:
                    out["note"] = "not stored: the async task settled and no terminal answer is on file"
                    return out
                status, raw = terminal
                # AsyncTaskRecord only exists for metered platform calls; CallRecord.cost_charged_micro is backfilled asynchronously.
                masked = call_service.stored_answer_for_caller(
                    row.provider, row.endpoint_id, raw,
                    keep_reported_charge, metered=True,
                )
                try:
                    text = masked.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                watched = suppression_answer.task_row(task_descriptor, row.endpoint_id)
                checked = await suppression_answer.check_stored(
                    watched["id"] if watched else row.endpoint_id, None, status, "application/json", text,
                    job_endpoint_id=row.endpoint_id)
                if text is not None and checked.text is None:
                    out["note"] = _WITHHELD[checked.why]
                    return out
                out["stored"] = True
                out["response"] = {"status_code": status, "media_type": "application/json",
                                   "body_text": checked.text, "size_bytes": len(masked)}
                if checked.removed:
                    out["response"]["opted_out_rows"] = checked.removed
                if offset is not None or limit is not None:
                    _page_result(out, offset or 0, limit or RESULT_PAGE_MAX_CHARS)
                return out
        if row.credential_tier == "routed" and row.call_ref:
            since = await audit.child_rows_since(db, row)
            children = (await db.execute(
                select(CallRecord.id, CallRecord.call_ref, CallRecord.endpoint_id, CallRecord.provider,
                       CallRecord.status_code, CallRecord.archive_key_hash)
                .where(CallRecord.org_id == caller.org_id,
                       CallRecord.created_at >= since,
                       CallRecord.created_at <= row.created_at,
                       CallRecord.call_ref.startswith(f"{row.call_ref}:", autoescape=True),
                       *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags), *of_end_user)
                .order_by(CallRecord.id))).all()
            out["children"] = [{"id": c.id, "call_ref": c.call_ref, "endpoint_id": c.endpoint_id,
                                "provider": c.provider, "status_code": c.status_code,
                                "has_result": c.archive_key_hash is not None} for c in children]
            out["note"] = ("not stored here: a routed call's answer is its child calls'; read one "
                           "with GET /calls/<child call_ref>/result" if children else
                           "not stored here: a routed call's answer is its child calls', and none "
                           "is on file")
        elif row.credential_tier != "platform":
            out["note"] = ("not stored: calls on your own tools are relayed without being kept, "
                           "and an own-key answer is kept only when it fit the archive's size "
                           "cap while recording was on")
        elif not (200 <= row.status_code < 300):
            out["note"] = "not stored: the call failed, so there is no answer on file"
        else:
            out["note"] = "not stored: recording was off when this call was made"
        return out
    key_hash, body_hash = row.archive_key_hash, row.archive_content_hash
    await db.close()
    found = await archive.resolve_result(key_hash, body_hash)
    if found is None:
        out["note"] = "expired: this answer is no longer on file"
        return out
    out |= found
    if not found["stored"]:
        out["note"] = ("hash-only: the provider's licence or the size cap did not allow keeping "
                       "the bytes")
    elif (text := (found.get("response") or {}).get("body_text")) is not None:
        out["response"]["body_text"] = call_service.stored_answer_for_caller(
            row.provider, row.endpoint_id, text.encode("utf-8"),
            keep_reported_charge,
            metered=row.cost_charged_micro is not None and 200 <= row.status_code < 300,
        ).decode("utf-8")
        checked = await suppression_answer.check_stored(
            row.endpoint_id, out["request"], row.status_code, out["response"].get("media_type"),
            out["response"]["body_text"])
        if checked.text is None:
            out.update(stored=False, request=None, response=None, note=_WITHHELD[checked.why])
            return out
        out["response"]["body_text"] = checked.text
        if checked.removed:
            out["response"]["opted_out_rows"] = checked.removed
    if offset is not None or limit is not None:
        _page_result(out, offset or 0, limit or RESULT_PAGE_MAX_CHARS)
    return out


_WITHHELD = {
    "opted_out": ("withheld: this answer names a person who asked not to have their contact details "
                  "shared through treg"),
    "unchecked": ("withheld: treg could not check this answer against its people opt-out list just "
                  "now; try again in a few seconds"),
}


def _page_result(out: dict, start: int, size: int) -> None:
    response = out.get("response") or {}
    if (text := response.get("body_text")) is None:
        return
    end = min(start + size, len(text))
    response.update(body_text=text[start:end], offset=start, total_chars=len(text),
                    next_offset=end if end < len(text) else None)
    if start > 0:
        out["request"] = None
