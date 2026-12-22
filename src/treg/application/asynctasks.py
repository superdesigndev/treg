"""Orchestrate deferred settlement for metered asynchronous provider tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import timedelta

import httpx
from urllib.parse import parse_qs, quote, urlsplit
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from .. import archive, audit, call_events as event_sink, oauth_providers
from ..config import TREG_USER_AGENT
from ..domain.governance.access import pinned_tag_predicates
from ..domain import asynctasks
from ..domain import money as ledger
from ..domain.catalog import store as catalog_store
from ..domain.catalog.results import classify, has_result_rules, verdict
from ..domain.money import settlement
from ..infra.db import session_maker
from ..infra import credential_cipher, money_admission
from ..infra.money_session import money_session
from ..infra.upstream.relay import relay
from ..models import AsyncResourceRecord, AsyncTaskRecord, CallTask, EndUserJob, Hold, Org, Tool
from ..timeutil import utcnow_naive
from . import call_events as call_event_app
from . import team_accounts as team_accounts_app
from .call import cost as call_cost, keyslots, suppression, suppression_answer, suppression_paid
from .call.evidence import AnswerMask, platform_answer_mask
from .call.resolve import _host_of
from .call.types import CallFailure, ResolutionFailed, UpstreamRequest


log = logging.getLogger("treg.asynctasks")
DEFAULT_LIMIT = 50
GLOBAL_CONCURRENCY = 8
PROVIDER_CONCURRENCY = 2
POLL_TIMEOUT_S = 10
PROCESS_TIMEOUT_S = 30
# Of a row's PROCESS_TIMEOUT_S, the time admission leaves for the settlement session itself.
SETTLEMENT_SESSION_S = 10
CLAIM_LEASE_S = 60
# Terminal task JSON is small; a provider that streams more than this is not answering a poll.
MAX_POLL_BODY_BYTES = 2 * 1024 * 1024


# A release that is no terminal answer of the provider's: the reason on its ledger entry, and
# what the task row says.
_WITHHELD = {
    "opted_out": ("async_task_opted_out",
                  "result withheld: it names a person on the people opt-out list, or could not be "
                  "read to check; hold released"),
    "route_failed": ("routed_call_failed", "the routed call that waited for this task failed; hold released"),
}
WITHHELD_ERROR = _WITHHELD["opted_out"][1]


# A routed child's task waits this long for its routed call before the worker may poll it: the
# routed call's own waits are shorter, so the worker does not settle a task the router may release.
ROUTED_HOLD_S = 300


def _json_value(value: object) -> object:
    """Detach catalog objects from YAML scalar types before storing them in a JSON column."""
    return json.loads(json.dumps(value, default=lambda item: item.isoformat()))


async def defer_submission(mk, body: bytes, org_id: int, *, tags: dict | None = None,
                           submission_charge_micro: int | None = None, routed: bool = False) -> int:
    """Persist the pending task before allowing the request path to leave its hold open.

    `submission_charge_micro` is what the provider reported charging for the submission itself
    (DataForSEO bills at task_post and its task_get answers report no cost). An `observed` basis
    freezes it. A usage basis can instead freeze the catalog's charge for data returned with the
    submission, which settlement adds to the terminal usage meter. `routed`: its routed call
    closes it (`JobHold`), so the worker waits `ROUTED_HOLD_S` before its first poll."""
    now = utcnow_naive()
    basis = call_cost.persisted(dict(mk.settlement_basis), mk.cost_terms)
    submission = settlement.non_deferred_charge_micro(basis, json.loads(body))
    if submission:
        basis["submission_charge_micro"] = submission
    if ((basis.get("amount") or {}).get("kind") == "observed"
            and isinstance(submission_charge_micro, int)
            and not isinstance(submission_charge_micro, bool) and submission_charge_micro >= 0):
        basis["submission_charge_micro"] = submission_charge_micro
    # The request path has already established that this body is JSON and carries the task id
    # (`_submission_accepted`); a failure here is a programming error and surfaces as one.
    extracted = asynctasks.extract_submission(mk.async_descriptor or {}, json.loads(body))
    task_id, poll_url, error = extracted.task_id, extracted.poll_url, ""
    due = now + min(timedelta(seconds=ROUTED_HOLD_S if routed else 60), asynctasks.max_age(mk.async_descriptor))
    async with session_maker() as db:
        hold = await db.get(Hold, mk.call_id)
        if hold is None:
            raise RuntimeError("async submission hold disappeared before persistence")
        row = AsyncTaskRecord(
            call_id=str(mk.call_id), org_id=org_id, provider=mk.provider,
            tags=dict(tags) if tags else None,
            endpoint_id=mk.endpoint_id, task_id=task_id, poll_url=poll_url,
            reserved_micro=hold.amount_micro, descriptor=_json_value(mk.async_descriptor or {}),
            settlement_basis=_json_value(basis),
            created_at=now, next_check_at=due, error=error, key_slot=mk.key_slot,
        )
        db.add(row)
        if task_id is not None:
            poll = (row.descriptor or {}).get("poll") or {}
            if poll.get("endpoint"):
                await _remember_resource(db, row, f"poll:{poll['endpoint']}", task_id)
            result = (row.descriptor or {}).get("result") or {}
            if (result.get("fetch")
                    and (result.get("fetch_param") or {}).get("value_from")
                    == (row.descriptor or {}).get("id_from")):
                await _remember_resource(db, row, f"fetch:{result['fetch']}", task_id)
        await db.commit()
    mk.call_id = None
    return int(hold.amount_micro)


async def remember_relayed_task(call_id: str, org_id: int, endpoint_id: str, descriptor: dict,
                                submission: bytes, tags: dict | None,
                                *, accepted: bool = True) -> None:
    """Write the `CallTask` for an async answer treg relayed: the task it names, read with the
    descriptor (none when it names none, or when the answer is not an `accepted` submission: an
    id beside a failed `expect` names no job treg recorded ownership of, and an
    `answered_on_submission` answer started no job), and the answer's digest."""
    task_id = poll_url = None
    try:
        document = json.loads(submission)
        if accepted and asynctasks.answered_on_submission(descriptor, document) is None:
            found = asynctasks.extract_submission(descriptor or {}, document)
            task_id, poll_url = found.task_id, found.poll_url
    except (ValueError, asynctasks.ExtractionError):
        task_id = poll_url = None
    await _write_call_task(call_id, org_id, endpoint_id, descriptor, task_id, poll_url,
                           hashlib.sha256(submission).hexdigest(), tags)


async def remember_routed_task(call_id: str, org_id: int, endpoint_id: str, descriptor: dict,
                               task_id: str, poll_url: str | None, tags: dict | None) -> None:
    """Write the `CallTask` for a routed pending answer: the task its child started, under the
    parent's call id."""
    await _write_call_task(call_id, org_id, endpoint_id, descriptor, task_id, poll_url, None, tags)


async def _write_call_task(call_id: str, org_id: int, endpoint_id: str, descriptor: dict,
                           task_id: str | None, poll_url: str | None, digest: str | None,
                           tags: dict | None) -> None:
    async with session_maker() as db:
        db.add(CallTask(call_id=call_id, org_id=org_id, endpoint_id=endpoint_id,
                        descriptor=_json_value(descriptor or {}), task_id=task_id,
                        poll_url=poll_url, submission_sha256=digest,
                        tags=dict(tags) if tags else None, created_at=utcnow_naive()))
        await db.commit()


def _result_id(descriptor: dict, document: object) -> str | None:
    fetch = asynctasks.artifact(descriptor, document).get("fetch")
    return str(fetch["value"]) if fetch and fetch.get("value") not in (None, "") else None


def _dotted(document: object, path: str) -> list[object]:
    """Every value a `produces` path names. A numeric part indexes a list and `*` takes each
    item, so one DataForSEO submission of several tasks (`tasks.*.id`) owns every task it made."""
    values = [document]
    for part in path.split("."):
        found: list[object] = []
        for value in values:
            if isinstance(value, dict) and part in value:
                found.append(value[part])
            elif isinstance(value, list) and part == "*":
                found.extend(value)
            elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
                found.append(value[int(part)])
        values = found
    return values


async def _remember_resource(db, row: AsyncTaskRecord, kind: str, resource_id: str) -> None:
    exists = (await db.execute(select(AsyncResourceRecord.id).where(
        AsyncResourceRecord.org_id == row.org_id,
        AsyncResourceRecord.provider == row.provider,
        AsyncResourceRecord.resource_kind == kind,
        AsyncResourceRecord.resource_id == resource_id,
    ))).scalar_one_or_none()
    if exists is None:
        db.add(AsyncResourceRecord(
            org_id=row.org_id, provider=row.provider, resource_kind=kind,
            resource_id=resource_id, source_call_id=row.call_id,
            tags=dict(row.tags) if row.tags else None, key_slot=row.key_slot,
        ))


async def remember_platform_resources(
    org_id: int, provider: str, call_id: str, rule: dict, body: bytes,
    *, tags: dict | None = None, key_slot: str | None = None,
) -> int:
    """Persist opaque ids a successful call created on treg's shared provider account."""
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 0
    resources = {
        (str(item.get("kind") or ""), str(value))
        for item in rule.get("produces") or []
        if isinstance(item, dict)
        for value in _dotted(document, str(item.get("path") or ""))
        if isinstance(value, (str, int)) and not isinstance(value, bool) and value != ""
    }
    if not resources:
        return 0
    added = 0
    async with session_maker() as db:
        for kind, resource_id in resources:
            exists = (await db.execute(select(AsyncResourceRecord.id).where(
                AsyncResourceRecord.org_id == org_id,
                AsyncResourceRecord.provider == provider,
                AsyncResourceRecord.resource_kind == kind,
                AsyncResourceRecord.resource_id == resource_id,
            ))).scalar_one_or_none()
            if exists is None:
                db.add(AsyncResourceRecord(
                    org_id=org_id, provider=provider, resource_kind=kind,
                    resource_id=resource_id, source_call_id=call_id,
                    tags=dict(tags) if tags else None, key_slot=key_slot,
                ))
                added += 1
        await db.commit()
    return added


def _polled_by(provider: str, endpoint_id: str) -> list[dict]:
    """The async descriptors this endpoint polls for."""
    return [descriptor for ep in catalog_store.load().endpoints
            if ep.get("provider") == provider and (descriptor := ep.get("async") or {})
            and (descriptor.get("poll") or {}).get("endpoint") == endpoint_id]


def reads_job(mk) -> bool | None:
    """Whether this row reads a job another call started, by its id: None when it does not, True
    for a result fetch, False for a status poll."""
    required = str(((mk.resource_ownership or {}).get("requires") or {}).get("kind") or "")
    fetches = any((descriptor.get("result") or {}).get("fetch") == mk.endpoint_id
                  for ep in catalog_store.load().endpoints
                  if ep.get("provider") == mk.provider and (descriptor := ep.get("async") or {}))
    if fetches or required.startswith("fetch:"):
        return True
    if required or _polled_by(mk.provider, mk.endpoint_id):
        return False
    return None


def names_jobs(mk) -> bool:
    """Whether this endpoint's answer can name a job, task or result that another call reads by id."""
    rule = mk.resource_ownership or {}
    return bool(mk.async_descriptor or rule.get("produces") or rule.get("returns")
                or _polled_by(mk.provider, mk.endpoint_id))


def jobs_named(mk, document: object) -> set[tuple[str, str]]:
    """The (kind, id) of every job, task and result this answer names. The kinds are those
    `resource_ownership.requires` and the async descriptors use."""
    rule = mk.resource_ownership or {}
    jobs = set()
    for item in (rule.get("produces") or []) + (rule.get("returns") or []):
        for value in _dotted(document, item["path"]):
            found = (parse_qs(urlsplit(str(value)).query).get(item["query"], [])
                     if item.get("query") else [value])
            jobs |= {(item["kind"], str(v)) for v in found
                     if isinstance(v, (str, int)) and not isinstance(v, bool) and v != ""}
    descriptor = mk.async_descriptor or {}
    # A submission that started no job names none, whatever id stands beside its answer.
    if descriptor and asynctasks.answered_on_submission(descriptor, document) is None:
        try:
            task_id = asynctasks.extract_submission(descriptor, document).task_id
        except asynctasks.ExtractionError:
            task_id = None
        if task_id is not None:
            result = descriptor.get("result") or {}
            jobs.add((f"poll:{(descriptor.get('poll') or {}).get('endpoint')}", task_id))
            if (result.get("fetch_param") or {}).get("value_from") == descriptor.get("id_from"):
                jobs.add((f"fetch:{result.get('fetch')}", task_id))
    for answered in [descriptor, *_polled_by(mk.provider, mk.endpoint_id)]:
        if (result_id := _result_id(answered, document)) is not None:
            jobs.add((f"fetch:{answered['result']['fetch']}", result_id))
    return jobs


async def remember_end_user_jobs(mk, org_id: int, end_user_id: int, body: bytes) -> None:
    """Record the jobs an answer named to an end user: only that end user may read them by id."""
    try:
        jobs = jobs_named(mk, json.loads(body))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    if not jobs:
        return
    async with session_maker() as db:
        known = set((await db.execute(select(EndUserJob.kind, EndUserJob.resource_id).where(
            EndUserJob.org_id == org_id, EndUserJob.end_user_id == end_user_id,
            EndUserJob.provider == mk.provider,
            EndUserJob.resource_id.in_({resource_id for _, resource_id in jobs}),
        ))).tuples())
        if jobs <= known:
            return
        db.add_all(EndUserJob(org_id=org_id, end_user_id=end_user_id, provider=mk.provider,
                              kind=kind, resource_id=resource_id) for kind, resource_id in jobs - known)
        try:
            await db.commit()
        except IntegrityError:  # a poll at the same moment wrote the same rows
            await db.rollback()


async def observe_owned_poll(call_id: str, status_code: int, body: bytes, *,
                             answers_allowed: bool = False, kept: bytes | None = None) -> str:
    """Apply a live, org-authorized poll to its original task; never charge the poll itself.

    `answers_allowed`: the polling team (the task's owner) has not opted out of the archive, so
    the terminal call event may carry answer columns. `kept`: the answer without the rows the
    people opt-out cut, which the archive keeps instead; the money reads `body`."""
    if not 200 <= status_code < 300:
        return "noop"
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "noop"
    async with session_maker() as db:
        row = await db.get(AsyncTaskRecord, call_id)
        if row is None or row.status != asynctasks.PENDING:
            return "noop"
        snapshot = row.model_copy()
    outcome = asynctasks.classify_terminal(snapshot.descriptor, document)
    if outcome not in ("success", "failure", "billed_failure"):
        return "noop"
    return await _finish_terminal(
        snapshot, outcome, document, status_code, body, utcnow_naive(), require_usage=True,
        answers_allowed=answers_allowed, kept=kept)


async def withhold_owned_poll(call_id: str, *, outcome: str = "opted_out",
                              release: bool = True) -> str | None:
    """A task whose result enforce mode withheld from the caller who read it: released if still
    pending and `release` (`_finish` locks the row and requires PENDING, so a racing worker or
    second poll releases it once). Returns the task's status afterwards, None when there is no
    such task, and `withheld` when this call released it."""
    async with session_maker() as db:
        row = await db.get(AsyncTaskRecord, call_id)
        if row is None:
            return None
        snapshot = row.model_copy()
    if snapshot.status != asynctasks.PENDING or not release:
        return snapshot.status
    settled: dict = {}
    result = await _finish_balance(snapshot.org_id, "release", call_id, outcome, None, utcnow_naive(),
                                   settled=settled)
    _terminal_event(snapshot, result, outcome, charged_micro=settled.get("micro"))
    _record_terminal(snapshot, settled)
    if result == asynctasks.RELEASED:
        return "withheld"
    async with session_maker() as db:
        row = await db.get(AsyncTaskRecord, call_id)
        return row.status if row is not None else None


@dataclass
class JobHold:
    """A routed child's async task in enforce mode: its hold stays open for the routed call,
    which settles it when it answers and releases it when it fails, as for its other children
    (`close_jobs`). `terminal` is the finished poll treg saw for it, when it finished in time:
    (status, body, the body without opted-out rows or None, answers_allowed). `billable` and
    `epoch` mirror `settle.DeferredSettle`, so the router's lists treat both alike."""

    call_id: str
    terminal: tuple[int, bytes, bytes | None, bool] | None = None
    charge_micro: int | None = None
    billable: bool = True
    epoch: None = None


async def _due_now(call_id: str) -> None:
    async with session_maker() as db:
        await db.execute(update(AsyncTaskRecord).where(
            AsyncTaskRecord.call_id == call_id, AsyncTaskRecord.status == asynctasks.PENDING,
        ).values(next_check_at=utcnow_naive()))
        await db.commit()


async def terminal_charge(call_id: str, status_code: int, body: bytes) -> int | None:
    """What the task will settle at on this finished poll, without settling it; None when the
    answer is not a finished one."""
    if not 200 <= status_code < 300:
        return None
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    async with session_maker() as db:
        row = await db.get(AsyncTaskRecord, call_id)
        if row is None or row.status != asynctasks.PENDING:
            return None
        snapshot = row.model_copy()
    outcome = asynctasks.classify_terminal(snapshot.descriptor, document)
    if outcome == "failure":
        return 0
    if outcome not in ("success", "billed_failure"):
        return None
    try:
        return ledger.with_margin(int(call_cost.settle_terminal(snapshot.settlement_basis, outcome, document)))
    except Exception:  # noqa: BLE001 - a basis the settle reads differently settles at the reserve
        return snapshot.reserved_micro


async def close_jobs(jobs: list[JobHold], *, charge: bool) -> None:
    """Close each routed child's task once: settled from its finished poll when the routed call
    answered, left to the worker when it never finished in time, released otherwise. Never
    raises: a task left open is settled or released by the worker."""
    for job in jobs:
        try:
            if charge and job.billable:
                if job.terminal is not None:
                    status, body, kept, answers_allowed = job.terminal
                    await observe_owned_poll(job.call_id, status, body, answers_allowed=answers_allowed,
                                             kept=kept)
                else:
                    await _due_now(job.call_id)
                continue
            await withhold_owned_poll(job.call_id, outcome="route_failed")
        except Exception:
            log.warning("could not close the task of routed child %s; the worker will", job.call_id,
                        exc_info=True)


async def views_for(
    org_id: int, call_ids: list[str], *, pinned_tags: dict | None = None, answers: bool = True,
    stored_ids: set[str] | None = None,
) -> dict[str, dict]:
    """The task's own account of each metered async call, keyed by call id, for activity displays.

    The audit row froze the reserve as "charged" at submission; this is where the display learns
    what actually happened (settled amount, refund, 24-hour fallback) and what the caller bought.
    Terminal JSON comes from the archive; a settled task whose recording was shed still reports its
    money truthfully, only without a link. With `answers=False` only money and status are read: no
    terminal answer is loaded or masked, and no link is derived.
    """
    if not call_ids:
        return {}
    async with session_maker() as db:
        rows = (await db.execute(
            select(AsyncTaskRecord).where(
                AsyncTaskRecord.org_id == org_id,
                *pinned_tag_predicates(AsyncTaskRecord.tags, pinned_tags),
                AsyncTaskRecord.call_id.in_(list(call_ids))))).scalars().all()
    if not rows:
        return {}
    documents = await archive.load_terminal_responses(
        [(row.call_id, row.endpoint_id) for row in rows
         if row.status == asynctasks.SETTLED]) if answers else {}
    if stored_ids is not None:
        stored_ids.update(documents)
    views: dict[str, dict] = {}
    masks: dict[str, AnswerMask] = {}
    for row in rows:
        view = {
            "status": row.status, "task_id": row.task_id,
            "reserved_micro": row.reserved_micro, "settled_micro": row.settled_micro,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
            "error": row.error or None,
            "result_url": None, "fetch_command": None,
            "ttl_note": ((row.descriptor.get("result") or {}).get("ttl_note") or None),
        }
        body = documents.get(row.call_id)
        if body is not None:
            if row.provider not in masks:
                masks[row.provider] = platform_answer_mask(row.provider)
            body = masks[row.provider].answer(body)
            body = await _checked_terminal(row, body)
            try:
                found = asynctasks.artifact(row.descriptor, json.loads(body)) if body is not None else {}
            except ValueError:
                found = {}
            view["result_url"] = found.get("result_url")
            fetch = found.get("fetch")
            if fetch:
                view["fetch_command"] = asynctasks.fetch_command(fetch)
        views[row.call_id] = view
    return views


async def _checked_terminal(row: AsyncTaskRecord, body: bytes) -> bytes | None:
    """Enforce mode: an archived terminal answer as a reader may see it now, checked as the worker
    checks it, its direct result links replaced; None when it is withheld or cannot be checked."""
    watched = suppression_answer.task_row(row.descriptor, row.endpoint_id)
    if watched is None:
        return body
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    checked = await suppression_answer.check_stored(
        watched["id"], None, 200, "application/json", text, job_endpoint_id=row.endpoint_id)
    return checked.text.encode("utf-8") if checked.text is not None else None


@dataclass(frozen=True)
class TickResult:
    claimed: int = 0
    settled: int = 0
    released: int = 0
    backed_off: int = 0
    timed_out: int = 0


async def _due_candidates(limit: int, now) -> list[tuple[str, str]]:
    async with session_maker() as db:
        return list((await db.execute(
            select(AsyncTaskRecord.call_id, AsyncTaskRecord.provider)
            .where(AsyncTaskRecord.status == asynctasks.PENDING,
                   AsyncTaskRecord.next_check_at <= now)
            .order_by(AsyncTaskRecord.next_check_at, AsyncTaskRecord.call_id)
            .limit(limit)
        )).all())


async def _claim_due(call_id: str, now) -> int | None:
    """Claim only after a network slot is available; attempts is the fencing token."""
    async with session_maker() as db:
        attempt = (await db.execute(update(AsyncTaskRecord).where(
            AsyncTaskRecord.call_id == call_id,
            AsyncTaskRecord.status == asynctasks.PENDING,
            AsyncTaskRecord.next_check_at <= now,
        ).values(attempts=AsyncTaskRecord.attempts + 1,
                 next_check_at=now + timedelta(seconds=CLAIM_LEASE_S))
          .returning(AsyncTaskRecord.attempts))).scalar_one_or_none()
        await db.commit()
        return attempt


def _poll_target(row: AsyncTaskRecord) -> tuple[str, str, list[tuple[str, str]], bytes]:
    poll = row.descriptor.get("poll") or {}
    if row.poll_url:
        return "GET", row.poll_url, [], b""
    endpoint_id = poll.get("endpoint")
    endpoint = catalog_store.load().by_id.get(endpoint_id)
    if not endpoint:
        raise RuntimeError(f"poll endpoint {endpoint_id!r} is not catalogued")
    provider = oauth_providers.get(row.provider)
    if provider is None or not provider.base_url:
        raise RuntimeError(f"provider {row.provider!r} is not relayable")
    url = provider.base_url.rstrip("/") + "/" + endpoint["path"].lstrip("/")
    query: list[tuple[str, str]] = []
    param = poll.get("param") or {}
    if param.get("in") == "body":
        _, document = asynctasks.poll_inputs(param, row.task_id)
        return str(endpoint.get("method") or "POST"), url, query, json.dumps(document).encode()
    if param:
        # The declared location decides, never a coincidental placeholder; a path value is
        # percent-encoded so a provider-controlled task id cannot add URL syntax.
        name, value = str(param.get("name") or ""), str(row.task_id)
        if param.get("in") == "pathParams":
            marker = "{" + name + "}"
            if marker not in url:
                raise RuntimeError(f"poll endpoint {endpoint_id!r} has no {marker} placeholder")
            url = url.replace(marker, quote(value, safe=""))
        else:
            query.append((name, value))
    return str(endpoint.get("method") or "GET"), url, query, b""


async def _poll(row: AsyncTaskRecord, client: httpx.AsyncClient) -> tuple[int, bytes]:
    provider = oauth_providers.get(row.provider)
    if provider is None:
        raise RuntimeError(f"provider {row.provider!r} is not registered")
    method, url, query, body = _poll_target(row)
    # The query travels as `query_items`: the relay composes the upstream URL from those (it
    # forwards a URL's own query string nowhere), so a query-parameter poll (MiniMax v1
    # `?task_id=`) appended to the URL would reach the provider empty.
    # The task exists only on the account that accepted it (`keyslots`); a retired account
    # raises here and the row fails like any other unreachable poll.
    account = keyslots.pinned(row.provider, owners=(row.key_slot,))
    poll_endpoint = (row.descriptor.get("poll") or {}).get("endpoint") or row.endpoint_id
    tool = Tool(org_id=row.org_id, name=row.endpoint_id, owner="treg-worker",
                base_url=provider.base_url, host=_host_of(provider.base_url),
                bindings=keyslots.bindings(row.provider, account, poll_endpoint))
    team_account = next((str(b["team_account"]) for b in tool.bindings if b.get("team_account")), "")

    async def payload():
        if body:
            yield body

    headers = ((b"content-type", b"application/json"),
               (b"content-length", str(len(body)).encode())) if body else ()
    request = UpstreamRequest(method=method, raw_headers=headers, query_items=tuple(query),
                              body_stream=payload, has_body=bool(body))
    with credential_cipher.call_scope():
        if team_account:
            # The task lives on the team's own sub-account (team-accounts.md): poll with its key.
            credential_cipher.hold_team_key(team_account, await team_accounts_app.key_for(
                row.org_id, team_account, None, may_open=False))
        response = await relay(request, url, tool, [], client, force_identity=True)
    try:
        chunks, size = [], 0
        async for chunk in response.body_stream:
            size += len(chunk)
            if size > MAX_POLL_BODY_BYTES:
                raise ValueError(f"poll response exceeds {MAX_POLL_BODY_BYTES} bytes")
            chunks.append(chunk)
        return response.status, b"".join(chunks)
    finally:
        await response.close()


async def _finish(call_id: str, outcome: str, document: object | None, now, *,
                  require_usage: bool = False, expected_attempt: int | None = None,
                  terminal_hit: bool | None = None, terminal_verdict: str | None = None,
                  settled: dict | None = None) -> str:
    """`settled`, when given, receives the amount the task closed at (`micro`), for the call
    event; only a transition out of PENDING fills it."""
    async with money_session(session_maker()) as db:
        row = await db.get(AsyncTaskRecord, call_id, with_for_update=True)
        if row is None or row.status != asynctasks.PENDING:
            return "noop"
        if expected_attempt is not None and row.attempts != expected_attempt:
            return "noop"
        # The 24-hour bound, not a descriptor's shorter `max_age`: that one only ends polling. A
        # finished answer seen while the row is still pending is a delivered answer and settles.
        if outcome in ("success", "failure", "billed_failure") and asynctasks.expired(row.created_at, now):
            outcome = "timed_out"
        if outcome in ("success", "failure", "billed_failure", "timed_out", "account_retired",
                       *_WITHHELD) and await db.get(Hold, call_id) is None:
            # The request path already closed this hold (cancelled at the commit boundary, or
            # reaped): there is no money left to move, and a row "settled" at zero would lie.
            row.status = asynctasks.RELEASED
            row.settled_micro = 0
            row.error = "hold was already closed before the terminal state"
            row.completed_at = now
            await db.commit()
            if settled is not None:
                settled["micro"] = 0
            log.warning("async task %s reached %s but its hold was already closed", call_id, outcome)
            return "closed_hold"
        if outcome in ("success", "billed_failure"):
            evidence = {"terminal": document}
            if outcome == "success":
                row.result_id = _result_id(row.descriptor, document)
                fetch = (row.descriptor or {}).get("result") or {}
                if row.result_id is not None and fetch.get("fetch"):
                    await _remember_resource(db, row, f"fetch:{fetch['fetch']}", row.result_id)
            unobserved = (row.settlement_basis["amount"]["kind"] == "usage"
                          and settlement.usage_evidence(row.settlement_basis, evidence) is None)
            if unobserved and require_usage:
                # A caller may see completion before the provider publishes its final usage.
                # Retain fetch ownership, but leave money and the worker's due time untouched.
                await db.commit()
                return "awaiting_usage"
            raw = call_cost.settle_terminal(row.settlement_basis, outcome, document)
            if unobserved:
                row.error = "usage field missing from the terminal response; settled at the reserve"
                log.error("ASYNC USAGE UNOBSERVED: call %s on %s succeeded but %s carried no usage "
                          "figure; settled at the reserve - check the provider's response shape",
                          row.call_id, row.provider, row.endpoint_id)
            row.settled_micro = await ledger.settle_in_transaction(db, row.call_id, raw, meta={
                "provider": row.provider, "cost_source": row.settlement_basis["amount"]["kind"],
                "async_task": True, "terminal_outcome": outcome,
                **({"reconcile_review": True} if unobserved else {}),
            })
            row.status = asynctasks.SETTLED
            row.hit = terminal_hit
            row.verdict = terminal_verdict
            if outcome == "billed_failure" and not row.error:
                row.error = "provider reported a billable terminal failure"
        elif outcome == "failure":
            await ledger.release_in_transaction(db, row.call_id, reason="async_task_failed",
                                                meta={"provider": row.provider, "async_task": True})
            row.settled_micro = 0
            row.status = asynctasks.RELEASED
            row.hit = terminal_hit
        elif outcome == "timed_out":
            # No terminal state within the task's window (24 hours, or the descriptor's `max_age`)
            # means treg does not know whether the caller got anything. The platform absorbs that
            # uncertainty: the hold goes back to the team in full, the upstream charge (if any) is
            # treg's, and the row is flagged for a human.
            # Charging the reserve here would bill a customer for an outcome nobody observed.
            await ledger.release_in_transaction(db, row.call_id, reason="async_task_timed_out",
                                                meta={"provider": row.provider, "async_task": True,
                                                      "reconcile_review": True})
            row.settled_micro = 0
            row.status = asynctasks.TIMED_OUT
            row.error = "terminal state not observed within the polling window; hold released, platform absorbs"
            log.error("ASYNC TASK TIMED OUT: call %s on %s (%s) had no terminal state in its window; "
                      "released %d micro-USD to the team, platform absorbs the upstream charge - "
                      "check whether the provider changed its status field",
                      row.call_id, row.provider, row.endpoint_id, row.reserved_micro)
        elif outcome in _WITHHELD:
            # Enforce mode withheld the result (it names a person on the people opt-out list, or
            # cannot be read to check), or the routed call that waited for it failed: the team is
            # charged nothing for the job, and treg absorbs what the provider billed.
            reason, error = _WITHHELD[outcome]
            await ledger.release_in_transaction(db, row.call_id, reason=reason,
                                                meta={"provider": row.provider, "async_task": True})
            row.settled_micro = 0
            row.status = asynctasks.RELEASED
            row.error = error
        elif outcome == "account_retired":
            # The treg account that accepted the task is no longer configured, so no poll can ever
            # observe it. Waiting out the deadline would only keep the team's balance held: release
            # in full now, the platform absorbs any upstream charge, and a human reconciles.
            await ledger.release_in_transaction(db, row.call_id, reason="async_task_account_retired",
                                                meta={"provider": row.provider, "async_task": True,
                                                      "reconcile_review": True})
            row.settled_micro = 0
            row.status = asynctasks.RELEASED
            row.error = f"treg account {row.key_slot!r} is no longer configured; hold released, platform absorbs"
            log.error("ASYNC TASK ON A RETIRED ACCOUNT: call %s on %s/%s released %d micro-USD to the "
                      "team; the task cannot be polled again", row.call_id, row.provider,
                      row.key_slot, row.reserved_micro)
        else:
            row.consecutive_failures = row.consecutive_failures + 1 if outcome == "poll_error" else 0
            due = (asynctasks.next_failure_check(now, row.consecutive_failures)
                   if row.consecutive_failures else asynctasks.next_check(now, row.attempts))
            row.next_check_at = min(due, row.created_at + asynctasks.max_age(row.descriptor))
            await db.commit()
            return "backed_off"
        row.completed_at = now
        # the call package imports this module
        from .call import allowance as allowance_runtime

        overran = await allowance_runtime.overran(
            db, row.org_id, row.settled_micro or 0, row.reserved_micro)
        await db.commit()
        # A settlement past its hold may have used the team's last credit; calls admitted
        # from the team's allowance counter do not meet the balance gate (money.md).
        frozen = allowance_runtime.freeze(row.org_id) if overran else None
        if settled is not None:
            settled["micro"] = row.settled_micro
        if frozen is not None:
            await asyncio.shield(frozen)
        return row.status


async def _finish_balance(org_id: int | None, operation: str, call_id: str, outcome: str,
                          document: object | None, now, *, deadline: float | None = None,
                          **kwargs) -> str:
    """Admit one balance-row finish, then open its session. Not used around a second admit.
    `deadline` is the worker row's loop-time deadline; admission keeps the session's share of it."""
    orgs = money_admission.require_balance_orgs([org_id])
    max_wait_s = (None if deadline is None else
                  deadline - asyncio.get_running_loop().time() - SETTLEMENT_SESSION_S)
    async with money_admission.admit(orgs, operation=operation, max_wait_s=max_wait_s):
        return await _finish(call_id, outcome, document, now, **kwargs)


def _terminal_event(snapshot: AsyncTaskRecord, result: str, outcome: str, *,
                    status_code: int | None = None, body: bytes | None = None,
                    hit: bool | None = None, verdict_word: str | None = None,
                    answers_allowed: bool = False, charged_micro: int | None = None) -> None:
    """The task's `async_terminal` call event, linked to its `async_submit` by `call_ref`.

    Called with what `_finish` returned, and only a transition out of PENDING emits: `_finish`
    makes that transition once, under the task row's lock, whichever of the caller's poll and the
    worker observes the answer first, so each task has exactly one terminal event."""
    if result not in asynctasks.TERMINAL_STATUSES and result != "closed_hold":
        return
    call_event_app.emit(
        "async_terminal", org_id=snapshot.org_id, endpoint_id=snapshot.endpoint_id,
        call_ref=snapshot.call_id, answer_status=status_code if outcome == "success" else None,
        answer_body=body if outcome == "success" else None, answers_allowed=answers_allowed,
        provider=snapshot.provider, credential_tier="platform", status_code=status_code,
        hit=hit, verdict=verdict_word, served_by=snapshot.endpoint_id,
        cost_charged_micro=charged_micro,
        async_outcome="closed_hold" if result == "closed_hold" else outcome)


def _record_terminal(snapshot: AsyncTaskRecord, settled: dict, *,
                     hit: bool | None = None, verdict: str | None = None) -> None:
    """Copy what the task closed at onto its submission's call record. `settled` is filled only by
    the transition out of PENDING, so each task writes it once."""
    if settled.get("micro") is None and hit is None:
        return
    audit.record_async_call_terminal(snapshot.call_id, snapshot.endpoint_id, snapshot.org_id,
                                     hit=hit, verdict=verdict, charged_micro=settled.get("micro"))


async def _answers_allowed(db, org_id: int | None) -> bool:
    """Whether the task owner's events may carry answer columns (no archive opt-out). Read on a
    session the caller already holds, before any network I/O, and only when events are on."""
    if not event_sink.enabled() or org_id is None:
        return False
    try:
        org = await db.get(Org, org_id)
    except Exception:
        log.warning("could not read the archive opt-out of org %s; event sent without answers",
                    org_id, exc_info=True)
        return False
    return org is not None and org.archive_opt_out_at is None


def terminal_judgement(endpoint_id: str, outcome: str, status_code: int,
                       body: bytes) -> tuple[bool | None, str | None]:
    """The hit and verdict word a task's terminal outcome records. Pure: reads only this
    checkout's catalog."""
    # A confirmed terminal failure produced no contact for this attempt. Count it in
    # routing's P(hit); pending and timed-out jobs still have no known verdict.
    hit = (classify(endpoint_id, status_code, body, terminal=True).hit if outcome == "success" else
           False if has_result_rules(endpoint_id) else None)
    # Only a finished answer carries a verdict word; a failure has nothing to judge.
    word = verdict(endpoint_id, status_code, body) if outcome == "success" else None
    return hit, word


async def _finish_terminal(snapshot: AsyncTaskRecord, outcome: str, document: object,
                           status_code: int, body: bytes, now, *, require_usage: bool = False,
                           expected_attempt: int | None = None,
                           answers_allowed: bool = False, deadline: float | None = None,
                           kept: bytes | None = None) -> str:
    """One settlement and evidence path for caller polling and the recovery worker. `kept`, when
    the people opt-out cut rows: settled and judged from `body`, archived as `kept`, and the call
    event carries no answer."""
    terminal_hit, terminal_verdict = terminal_judgement(
        snapshot.endpoint_id, outcome, status_code, body)
    # The snapshot only selects admission. _finish rechecks the locked row and remains the
    # authority for charging; a release inside an already-admitted success scope is not a second admit.
    # Missing usage skips admission only when a non-expired success or billed failure will
    # keep the hold. A failure, and any already-expired terminal state, releases it.
    usage_missing = (require_usage and snapshot.settlement_basis["amount"]["kind"] == "usage"
                     and settlement.usage_evidence(
                         snapshot.settlement_basis, {"terminal": document}) is None)
    expired = asynctasks.expired(snapshot.created_at, now)
    retains_hold = (usage_missing and outcome in ("success", "billed_failure") and not expired)
    settled: dict = {}
    finish_args = dict(require_usage=require_usage, expected_attempt=expected_attempt,
                       terminal_hit=terminal_hit, terminal_verdict=terminal_verdict,
                       settled=settled)
    if retains_hold:
        # Task-row update only: the hold stays, and the balance row is not touched.
        result = await _finish(snapshot.call_id, outcome, document, now, **finish_args)
    elif outcome in ("success", "billed_failure") and not expired:
        result = await _finish_balance(
            snapshot.org_id, "async", snapshot.call_id, outcome, document, now, deadline=deadline,
            **finish_args)
    else:
        result = await _finish_balance(
            snapshot.org_id, "release", snapshot.call_id, outcome, document, now, deadline=deadline,
            **finish_args)
    expected = asynctasks.SETTLED if outcome in ("success", "billed_failure") else asynctasks.RELEASED
    _terminal_event(snapshot, result, outcome if result == expected else result,
                    status_code=status_code, body=body if kept is None else None,
                    hit=terminal_hit if result == expected else None,
                    verdict_word=terminal_verdict if result == expected else None,
                    answers_allowed=answers_allowed, charged_micro=settled.get("micro"))
    _record_terminal(snapshot, settled,
                     hit=terminal_hit if result == expected else None,
                     verdict=terminal_verdict if result == expected else None)
    if result == expected:
        # Only the winning finalizer records evidence; a late poll cannot replace the result
        # whose usage was charged. Archive failure cannot undo the committed money transaction.
        if kept is not None:
            body = kept
        try:
            if (catalog_store.load().by_id.get(snapshot.endpoint_id) or {}).get("echoes_credential"):
                body = platform_answer_mask(snapshot.provider).answer(body)
            await archive.store_terminal_response(
                snapshot.call_id, snapshot.provider, snapshot.endpoint_id, status_code, body)
        except Exception:
            log.exception("could not archive terminal evidence for %s", snapshot.call_id)
    return result


async def _process(call_id: str, client: httpx.AsyncClient, attempt: int, *,
                   deadline: float | None = None) -> str:
    now = utcnow_naive()
    async with session_maker() as db:
        row = await db.get(AsyncTaskRecord, call_id)
        if row is None or row.status != asynctasks.PENDING or row.attempts != attempt:
            return "noop"
        if row.error:
            if not asynctasks.expired(row.created_at, now, row.descriptor):
                return "backed_off"
        snapshot = row.model_copy()
        answers_allowed = await _answers_allowed(db, snapshot.org_id)
    if asynctasks.expired(snapshot.created_at, now, snapshot.descriptor):
        settled: dict = {}
        result = await _finish_balance(
            snapshot.org_id, "release", call_id, "timed_out", None, now, expected_attempt=attempt,
            settled=settled, deadline=deadline)
        _terminal_event(snapshot, result, "timed_out", charged_micro=settled.get("micro"))
        _record_terminal(snapshot, settled)
        return result
    try:
        async with asyncio.timeout(POLL_TIMEOUT_S):
            status, body = await _poll(snapshot, client)
        if not 200 <= status < 300:
            try:
                pending_document = json.loads(body)
            except (ValueError, TypeError):
                pending_document = None
            if asynctasks.is_pending_response(snapshot.descriptor, status, pending_document):
                return await _finish(call_id, "progress", pending_document, utcnow_naive(),
                                     expected_attempt=attempt)
            log.warning("async poll for call %s returned HTTP %s; backing off", call_id, status)
            return await _finish(call_id, "poll_error", None, utcnow_naive(), expected_attempt=attempt)
        kept = None
        if (watched := _answer_watched(snapshot)) is not None:
            try:
                checked = await suppression_answer.check_answer(
                    watched, body, content_type="application/json", content_encoding="", own_key=False,
                    job_endpoint_id=snapshot.endpoint_id)
            except CallFailure as exc:
                if exc.kind not in _RELEASES:
                    # The list is not trusted, or the check ran out of time: the job waits, and is
                    # never settled or archived unchecked.
                    log.warning("async result of call %s not checked (%s); backing off", call_id, exc.kind)
                    return await _finish(call_id, "poll_error", None, utcnow_naive(), expected_attempt=attempt)
                return await _withhold(snapshot, attempt, deadline)
            kept = checked.body if checked.changed else None
        document = json.loads(body)
        outcome = asynctasks.classify_terminal(snapshot.descriptor, document)
        if outcome in ("success", "failure", "billed_failure"):
            return await _finish_terminal(snapshot, outcome, document, status, body, utcnow_naive(),
                                          expected_attempt=attempt, answers_allowed=answers_allowed,
                                          deadline=deadline, kept=kept)
        return await _finish(call_id, outcome, document, utcnow_naive(), expected_attempt=attempt)
    except money_admission.AdmissionRefused:
        raise
    except ResolutionFailed as exc:
        if exc.kind != "platform_account_retired":
            log.warning("async poll failed for call %s: %s: %s", call_id, type(exc).__name__, exc)
            return await _finish(call_id, "poll_error", None, utcnow_naive(), expected_attempt=attempt)
        # Retired: released below, outside the handler, so a failing release is handled alone.
    except Exception as exc:  # noqa: BLE001 - one row's failure must never abort the tick
        # relay() raises GatewayFailed (an unset platform key, an SSRF refusal), httpx raises its
        # own, JSON raises ValueError: all mean "no evidence this tick". Back off and say why; the
        # deadline still ends it, and the whole tick keeps serving the other rows.
        log.warning("async poll failed for call %s: %s: %s", call_id, type(exc).__name__, exc)
        return await _finish(call_id, "poll_error", None, utcnow_naive(), expected_attempt=attempt)
    try:
        settled: dict = {}
        result = await _finish_balance(snapshot.org_id, "release", call_id, "account_retired",
                                       None, utcnow_naive(), expected_attempt=attempt,
                                       settled=settled, deadline=deadline)
        _terminal_event(snapshot, result, "account_retired", charged_micro=settled.get("micro"))
        _record_terminal(snapshot, settled)
        return result
    except money_admission.AdmissionRefused:
        raise
    except Exception:
        log.exception("could not release async task %s on a retired account", call_id)
        return "backed_off"


# A result withheld for good (a listed person who cannot be cut out, or an answer that cannot be
# read) releases its job; a check that could not run now leaves it to wait.
_RELEASES = frozenset({"opted_out_answer", "suppression_answer_unreadable"})


def _answer_watched(row: AsyncTaskRecord) -> dict | None:
    """The row the task's result is checked as in enforce mode: its poll row, else its own."""
    return suppression_answer.task_row(row.descriptor, row.endpoint_id)


async def _withhold(snapshot: AsyncTaskRecord, attempt: int, deadline: float | None) -> str:
    """The worker withheld this task's result: released, nothing archived, counted as an answer
    treg paid for and withheld."""
    settled: dict = {}
    result = await _finish_balance(snapshot.org_id, "release", snapshot.call_id, "opted_out", None,
                                   utcnow_naive(), expected_attempt=attempt, settled=settled,
                                   deadline=deadline)
    _terminal_event(snapshot, result, "opted_out", charged_micro=settled.get("micro"))
    _record_terminal(snapshot, settled)
    if result == asynctasks.RELEASED:
        suppression_answer.count_job(snapshot.endpoint_id, "worker", paid_before=False)
        try:
            await suppression_paid.note(snapshot.org_id, snapshot.endpoint_id, "", remember=False)
        except Exception:
            log.warning("could not count the withheld result of %s", snapshot.call_id, exc_info=True)
    return result


async def settle_due(*, limit: int = DEFAULT_LIMIT, client: httpx.AsyncClient | None = None) -> TickResult:
    """Claim one worker tick and process network waits under global and provider caps."""
    now = utcnow_naive()
    candidates = await _due_candidates(limit, now)
    if not candidates:
        return TickResult()
    # Load the catalog before any poll starts, in a thread: `_poll_target` reads it, and the first
    # read in a fresh worker process parses every provider file. Inside a poll that parse would
    # block the event loop past POLL_TIMEOUT_S; after this the polls read the cached catalog and
    # their timeout measures the provider alone.
    await asyncio.to_thread(catalog_store.load)
    if suppression_answer.enforce_mode() and not suppression.loaded():
        # Enforce mode checks each result before it is settled or archived: read the list once
        # before the first poll (a list that does not load leaves every people task waiting).
        await suppression.warm()
    global_sem = asyncio.Semaphore(GLOBAL_CONCURRENCY)
    provider_sems: dict[str, asyncio.Semaphore] = {}
    owned = client is None
    client = client or httpx.AsyncClient(timeout=POLL_TIMEOUT_S, headers={"User-Agent": TREG_USER_AGENT})
    claimed = 0

    async def run(call_id: str, provider: str) -> str:
        nonlocal claimed
        sem = provider_sems.setdefault(provider, asyncio.Semaphore(PROVIDER_CONCURRENCY))
        async with sem, global_sem:
            attempt = None
            try:
                async with asyncio.timeout(PROCESS_TIMEOUT_S) as scope:
                    attempt = await _claim_due(call_id, utcnow_naive())
                    if attempt is None:
                        return "noop"
                    claimed += 1
                    return await _process(call_id, client, attempt, deadline=scope.when())
            except TimeoutError:
                if attempt is None:
                    return "backed_off"
                return await _finish(call_id, "poll_error", None, utcnow_naive(),
                                     expected_attempt=attempt)

    try:
        results = await asyncio.gather(*(run(*item) for item in candidates), return_exceptions=True)
    finally:
        if owned:
            await client.aclose()
    outcomes = []
    for (call_id, _), result in zip(candidates, results):
        if isinstance(result, BaseException):  # _process already guards; this is the last net
            log.error("async task %s: tick-level failure: %s", call_id, result, exc_info=result)
            outcomes.append("backed_off")
        else:
            outcomes.append(result)
    return TickResult(
        claimed=claimed, settled=outcomes.count(asynctasks.SETTLED),
        released=outcomes.count(asynctasks.RELEASED),
        backed_off=outcomes.count("backed_off"), timed_out=outcomes.count(asynctasks.TIMED_OUT),
    )


def _kept_request(basis: dict) -> bool:
    return bool(((basis.get("amount") or {}).get("request"))
                or ((basis.get("terms") or {}).get("request")))


def _without_request(basis: dict) -> dict:
    out = dict(basis)
    for part in ("amount", "terms"):
        if isinstance(out.get(part), dict) and out[part].get("request"):
            out[part] = {**out[part], "request": {}}
    return out


async def requests_kept_for(db, org_id: int, call_refs: list[str]) -> tuple[list[str], list[str]]:
    """An erasure request (application/call_data_erasure.py) -> (finished tasks among `call_refs`
    whose settlement basis still holds the request, tasks not finished yet)."""
    if not call_refs:
        return [], []
    rows = (await db.execute(
        select(AsyncTaskRecord.call_id, AsyncTaskRecord.status, AsyncTaskRecord.settlement_basis)
        .where(AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.call_id.in_(call_refs)))).all()
    kept = sorted(c for c, status, basis in rows
                  if status in asynctasks.TERMINAL_STATUSES and _kept_request(basis or {}))
    running = sorted(c for c, status, _ in rows if status not in asynctasks.TERMINAL_STATUSES)
    return kept, running


async def erase_requests(db, org_id: int, call_refs: list[str]) -> int:
    """Blank the request a finished task's settlement basis froze, in `db` (no commit) -> rows
    changed. The price rule and every amount stay; a finished task never settles again."""
    if not call_refs:
        return 0
    rows = (await db.execute(
        select(AsyncTaskRecord.call_id, AsyncTaskRecord.settlement_basis)
        .where(AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.call_id.in_(call_refs),
               AsyncTaskRecord.status.in_(asynctasks.TERMINAL_STATUSES)))).all()
    changed = 0
    for call_id, basis in rows:
        if not _kept_request(basis or {}):
            continue
        await db.execute(update(AsyncTaskRecord).where(AsyncTaskRecord.call_id == call_id)
                         .values(settlement_basis=_without_request(basis))
                         .execution_options(synchronize_session=False))
        changed += 1
    return changed
