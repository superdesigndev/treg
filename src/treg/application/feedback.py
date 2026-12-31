"""Accept a report in one transaction, independently of best-effort call auditing."""

import asyncio
import time
from datetime import datetime, timedelta
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from .. import audit, ratestore
from . import end_users, old_calls, review_offers, review_targets
from ..domain import feedback, money
from ..domain.feedback import marks, reviews, verdicts
from ..domain.governance.access import pinned_tag_predicates
from ..domain.identity.access import Caller
from ..feedback_contract import FeedbackCategory, MarkBasis, MarkVerdict, ReviewUsefulness
from ..ids import PG_INT32_MAX, SPONSORED_CALL_PREFIX, is_sponsored_call_id
from ..infra.db import session_maker
from ..models import CallCharge, CallMark, CallRecord, LedgerEntry
from ..timeutil import utcnow_naive

RATE_MAX = 30
RATE_WINDOW_S = 3600
RATE_NAMESPACE = "feedback"


def _clip_text(value: Any, limit: int) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if len(text) <= limit:
        return value
    for end in range(limit, limit // 2, -1):
        if text[end].isspace():
            return text[:end].rstrip()
    return text[:limit].rstrip()


CallReference = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$",
)]
ReviewReason = Annotated[str, StringConstraints(min_length=1), BeforeValidator(lambda v: _clip_text(v, 200))]
MarkNote = Annotated[str, StringConstraints(min_length=1), BeforeValidator(lambda v: _clip_text(v, 500))]


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    category: FeedbackCategory
    message: str = Field(min_length=1, max_length=2000)
    call_ids: list[CallReference] = Field(default_factory=list, max_length=100)
    endpoint_id: str | None = Field(default=None, min_length=1, max_length=200,
                                    pattern=r"^[a-zA-Z0-9_.-]+$")

    @field_validator("call_ids")
    @classmethod
    def distinct_call_ids(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))


class MarkItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    verdict: MarkVerdict
    # A position in the answer as the caller saw it (0-based); omitted means the whole answer.
    index: int | None = Field(default=None, ge=0, le=100_000)
    field: str | None = Field(default=None, min_length=1, max_length=120,
                              pattern=r"^[A-Za-z0-9_.\[\]-]+$")


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    call_id: CallReference
    usefulness: ReviewUsefulness
    reason: ReviewReason | None = None
    # The rows the reviewer found wrong (or right), stored as a mark tied to this review. Its
    # basis defaults to the reviewer's impression: a review is a judgement after use, not a check.
    rows: list[MarkItem] = Field(default_factory=list, max_length=200)
    basis: MarkBasis = "impression"


class StopAskingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MarkIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    call_id: CallReference
    basis: MarkBasis
    items: list[MarkItem] = Field(default_factory=list, max_length=200)
    checked: int | None = Field(default=None, ge=0, le=100_000)
    evidence_call_id: CallReference | None = None
    note: MarkNote | None = None
    replaces: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def says_something(self) -> "MarkIn":
        # An empty mark is only a withdrawal of an earlier one.
        if not self.items and self.replaces is None:
            raise ValueError("items is required unless the mark replaces an earlier one")
        return self


class FeedbackRateLimited(Exception):
    pass


class SponsoredCallNamed(Exception):
    """A request named a sponsored call, which treg keeps no record of; refused before any read."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


SPONSORED_NOT_REVIEWABLE = (f"Sponsored calls (call ids starting {SPONSORED_CALL_PREFIX}) cannot be "
                            "reviewed or marked: treg keeps no record of them.")


async def submit(
    *, org_id: int, user_email: str, category: FeedbackCategory, message: str,
    call_ids: list[str], endpoint_id: str | None, team_since: datetime, pinned_tags: dict | None = None,
) -> int:
    # A sponsored call is kept nowhere, so its id is stored as named and never looked up.
    lookup = [ref for ref in call_ids if not is_sponsored_call_id(ref)]
    line = old_calls.line()
    async with session_maker() as db:
        await _spend(db, RATE_NAMESPACE, org_id, RATE_MAX)
        # Only look inside this team. Missing audit rows and delayed reports remain reportable;
        # unknown references never grant access or count as verified attribution.
        verified: set[str] = set()
        if lookup:
            # A pinned reporter verifies only against its own pin's rows, like every other read.
            verified.update((await db.execute(select(CallRecord.call_ref).where(
                CallRecord.org_id == org_id, CallRecord.call_ref.in_(lookup), *_since(line),
                *pinned_tag_predicates(CallRecord.tags, pinned_tags),
            ))).scalars())
            # A charge still queued, read before the ledger so a fold in between cannot hide it.
            verified.update((await db.execute(select(CallCharge.call_id).where(
                CallCharge.org_id == org_id, CallCharge.call_id.in_(lookup),
                *pinned_tag_predicates(CallCharge.meta["tags"], pinned_tags),
            ))).scalars())
            verified.update((await db.execute(select(LedgerEntry.call_id).where(
                LedgerEntry.org_id == org_id, LedgerEntry.call_id.in_(lookup),
                # The reserve entry carries `meta.tags`, or for an allowance call its settle
                # entry, so a pinned reporter matches on them.
                *([LedgerEntry.kind.in_(("reserve", "settle")),
                   *pinned_tag_predicates(LedgerEntry.meta["tags"], pinned_tags)] if pinned_tags else []),
            ))).scalars())
            if unknown := [ref for ref in lookup if ref not in verified]:
                verified |= await money.holdless_calls(db, org_id, unknown, pinned_tags)
            unknown = [ref for ref in lookup if ref not in verified]
            if line is not None and unknown:
                await db.close()   # gives the allowance back: a 503 spends nothing, no connection waits
                verified |= await old_calls.on_file(
                    old_calls.Scope(org_id, team_since, pinned_tags, None), line, unknown)
                await _spend(db, RATE_NAMESPACE, org_id, RATE_MAX)
        row = feedback.add(
            db, org_id=org_id, user_email=user_email, category=category, message=message,
            call_ids=call_ids, verified_call_ids=[ref for ref in call_ids if ref in verified],
            endpoint_id=endpoint_id, tags=dict(pinned_tags) if pinned_tags else None,
        )
        await db.flush()
        feedback_id = row.id
        await db.commit()
        return feedback_id


class ReviewCallNotFound(Exception):
    pass


class ReviewOwnTool(Exception):
    pass


async def _spend(db, namespace: str, org_id: int, allowance: int) -> None:
    """One hit of the team's hourly allowance, in the transaction that saves what it is spent on."""
    await ratestore.sweep(db, namespace)
    if not await ratestore.rate_check(db, namespace, [(str(org_id), allowance)], RATE_WINDOW_S):
        await db.commit()
        raise FeedbackRateLimited


def _since(line: datetime | None) -> list:
    """What keeps a read of `CallRecord` here to the calls that are not old."""
    return [CallRecord.created_at >= line] if line is not None else []


async def _attributable_call(db, *, org_id: int, call_id: str, pinned_tags: dict | None,
                             line: datetime | None, team_since: datetime, end_user: str | None = None) -> CallRecord:
    """The caller's own audit record of a catalog call, under the same read scope as `/calls`.

    A pinned caller may only name a call carrying its pin, so a foreign reference is a 404 rather
    than an oracle for another customer's calls."""
    record = (await db.execute(select(CallRecord).where(
        CallRecord.org_id == org_id, CallRecord.call_ref == call_id, *_since(line),
        *pinned_tag_predicates(CallRecord.tags, pinned_tags),
        *end_users.call_predicates(org_id, end_user),
    ).order_by(CallRecord.id.asc()).limit(1))).scalar_one_or_none()
    if record is None and line is not None:
        await db.close()  # the first read of its request: nothing is held, and no connection may be
        record = await old_calls.by_ref(old_calls.Scope(org_id, team_since, pinned_tags, end_user), line, call_id)
    if record is None:
        # The ledger can verify provenance while audit is delayed, but cannot establish
        # status/provider/cache state. Wait for that evidence rather than inventing it.
        raise ReviewCallNotFound
    if not record.endpoint_id:
        raise ReviewOwnTool
    # A maker's word on its own hub tool is not a buyer's.
    from ..models import HubTool
    if (await db.execute(select(HubTool.id).where(
            HubTool.tool_id == record.endpoint_id, HubTool.org_id == org_id).limit(1))).first() is not None:
        raise ReviewOwnTool
    return record


async def answering_child(db, *, parent: CallRecord, line: datetime | None,
                          team_since: datetime) -> CallRecord | None:
    """The routed call's last successful attempt in its own team: the vendor a review of the call
    is attributed to. Not necessarily the one whose answer was returned: with X-Treg-Route-Confirm
    the confirmer is credited, an upgrade returns another vendor's answer, and a miss returns none.
    The route's `served_by` is in the answer and the call event, not on the audit rows.

    A waterfall attempt is `<call>:r<n>`; an async attempt's polls are `<call>:r<n>:p<k>` on the
    provider's job endpoint, which is not what was asked, so they are left out. Read only within
    the parent's run (`audit.child_rows_since`): a team whose call has no successful attempt would
    otherwise be read back to its first call."""
    call_id = parent.call_ref
    since = await audit.child_rows_since(db, parent)
    escaped = call_id.replace("/", "//").replace("%", "/%").replace("_", "/_")
    recent = (await db.execute(select(CallRecord).where(
        CallRecord.org_id == parent.org_id,
        CallRecord.created_at >= (since if line is None else max(since, line)),
        CallRecord.created_at <= parent.created_at,
        CallRecord.call_ref.startswith(f"{call_id}:r", autoescape=True),
        CallRecord.call_ref.not_like(f"{escaped}:r%:%", escape="/"),
        CallRecord.status_code >= 200, CallRecord.status_code < 300,
    ).order_by(CallRecord.created_at.desc(), CallRecord.id.desc()).limit(1))).scalar_one_or_none()
    if recent is not None or line is None or since >= line:
        return recent
    await db.close()
    old = await old_calls.children(old_calls.Scope(parent.org_id, team_since, None, None), line, parent, since)
    attempts = [c for c in old if 200 <= c.status_code < 300
                and c.call_ref.startswith(f"{call_id}:r") and ":" not in c.call_ref[len(call_id) + 2:]]
    return max(attempts, key=lambda c: (c.created_at, c.id), default=None)


async def submit_review(
    *, org_id: int, user_email: str, call_id: str, usefulness: ReviewUsefulness, team_since: datetime,
    reason: str | None = None, client: str = "", pinned_tags: dict | None = None,
    rows: list[dict] | None = None, basis: MarkBasis = "impression",
    end_user: str | None = None,
) -> tuple[int, bool, int | None]:
    """Return (review_id, inserted, mark_id); attribution never comes from the caller.

    `rows` (the rows the reviewer judged, mark items) become one mark tied to the review in the
    same transaction and spend the team's mark allowance; a repeated review of the same call keeps
    the first, records no rows and returns the first one's mark id."""
    if is_sponsored_call_id(call_id):
        raise SponsoredCallNamed(SPONSORED_NOT_REVIEWABLE)
    line = old_calls.line()
    async with session_maker() as db:
        record = await _attributable_call(
            db, org_id=org_id, call_id=call_id, pinned_tags=pinned_tags, line=line,
            team_since=team_since, end_user=end_user)
        endpoint_id, provider, routed_via = record.endpoint_id, record.provider, None
        # The endpoint the invitation was targeted by (application/call/invite.review_endpoint):
        # a routed call with no successful child had none.
        targeted = endpoint_id
        if record.credential_tier == "routed":
            targeted = None
            routed_via = record.endpoint_id
            child = await answering_child(db, parent=record, line=line, team_since=team_since)
            if child is not None and child.endpoint_id:
                endpoint_id, provider = child.endpoint_id, child.provider
                targeted = endpoint_id
        invited = (200 <= record.status_code < 300 and not record.cached
                   and record.credential_tier in ("platform", "routed")
                   and review_targets.sampled(call_id, targeted, org_id))
        existing = await reviews.get(db, call_id, org_id)
        if existing is not None:
            return existing.id, False, await marks.of_review(
                db, org_id, existing.id, *pinned_tag_predicates(CallMark.tags, pinned_tags))
        if rows:
            # Rows are marks: they spend the team's mark allowance, as `/marks` does.
            await _spend(db, MARK_NAMESPACE, org_id, MARK_RATE_MAX)
        # Keep the savepoint open until the application's commit, mirroring money.topup:
        # releasing the first savepoint can commit early with SQLite's deferred BEGIN.
        nested = await db.begin_nested()
        try:
            row = reviews.add(
                db, org_id=org_id, user_email=user_email, call_id=call_id,
                endpoint_id=endpoint_id, provider=provider, routed_via=routed_via,
                invited=invited, client=client, usefulness=usefulness, reason=reason,
            )
            await db.flush()
        except IntegrityError:
            await nested.rollback()
            existing = await reviews.get(db, call_id, org_id)
            if existing is None:
                raise
            return existing.id, False, await marks.of_review(
                db, org_id, existing.id, *pinned_tag_predicates(CallMark.tags, pinned_tags))
        review_id, mark_id = row.id, None
        if rows:
            tags = dict(pinned_tags) if pinned_tags else None
            payload = {"basis": basis, "items": rows, "checked": None, "evidence_call_id": None,
                       "note": None, "replaces": None}
            mark = marks.add(
                db, org_id=org_id, user_email=user_email, call_id=call_id,
                endpoint_id=record.endpoint_id, provider=record.provider,
                credential_tier=record.credential_tier, client=client, evidence_verified=False,
                content_hash=marks.content_hash(call_id, {**payload, "tags": tags,
                                                          "review_id": review_id}),
                tags=tags, review_id=review_id, **payload,
            )
            await db.flush()
            mark_id = mark.id
        await db.commit()
    return review_id, True, mark_id



MARK_RATE_MAX = 300
MARK_NAMESPACE = "mark"


class MarkReplacesUnknown(Exception):
    pass


async def submit_mark(
    *, org_id: int, user_email: str, call_id: str, basis: MarkBasis, items: list[dict], team_since: datetime,
    checked: int | None = None, evidence_call_id: str | None = None, note: str | None = None,
    replaces: int | None = None, client: str = "", pinned_tags: dict | None = None,
    end_user: str | None = None,
) -> tuple[int, bool]:
    """Return (mark_id, inserted). Append-only; an identical retry returns the original.

    Attribution is the called endpoint as audited; row indexes stay the caller's claim and are
    not resolved to a routed child here. A replaced mark must be this team's, on the same call."""
    if is_sponsored_call_id(call_id):
        raise SponsoredCallNamed(SPONSORED_NOT_REVIEWABLE)
    if replaces is not None and replaces > PG_INT32_MAX:
        raise MarkReplacesUnknown
    payload = {"basis": basis, "items": items, "checked": checked,
               "evidence_call_id": evidence_call_id, "note": note, "replaces": replaces}
    tags = dict(pinned_tags) if pinned_tags else None
    # The pin is part of the identity: two pins' identical marks never collapse into one receipt.
    digest = marks.content_hash(call_id, {**payload, "tags": tags})
    line = old_calls.line()
    async with session_maker() as db:
        # Scope first: a receipt for a call this caller cannot read would disclose that call.
        record = await _attributable_call(
            db, org_id=org_id, call_id=call_id, pinned_tags=pinned_tags, line=line,
            team_since=team_since, end_user=end_user)
        existing = await marks.by_hash(db, org_id, digest)
        if existing is not None:
            return existing.id, False
        await _spend(db, MARK_NAMESPACE, org_id, MARK_RATE_MAX)
        if replaces is not None:
            earlier = await marks.get(db, replaces, org_id,
                                      *pinned_tag_predicates(CallMark.tags, pinned_tags))
            if earlier is None or earlier.call_id != call_id:
                raise MarkReplacesUnknown
        evidence_verified = False
        if evidence_call_id:
            evidence_verified = (await db.execute(select(CallRecord.id).where(
                CallRecord.org_id == org_id, CallRecord.call_ref == evidence_call_id, *_since(line),
                *pinned_tag_predicates(CallRecord.tags, pinned_tags),
                *end_users.call_predicates(org_id, end_user),
            ).limit(1))).first() is not None
            if line is not None and not evidence_verified:
                await db.close()   # as in `submit`
                evidence_verified = bool(await old_calls.on_file(
                    old_calls.Scope(org_id, team_since, pinned_tags, end_user), line, [evidence_call_id]))
                await _spend(db, MARK_NAMESPACE, org_id, MARK_RATE_MAX)
        nested = await db.begin_nested()
        try:
            row = marks.add(
                db, org_id=org_id, user_email=user_email, call_id=call_id,
                endpoint_id=record.endpoint_id, provider=record.provider,
                credential_tier=record.credential_tier, client=client,
                evidence_verified=evidence_verified, content_hash=digest,
                tags=tags, **payload,
            )
            await db.flush()
        except IntegrityError:
            await nested.rollback()
            existing = await marks.by_hash(db, org_id, digest)
            if existing is None:
                raise
            return existing.id, False
        mark_id = row.id
        await db.commit()
        return mark_id, True

VERDICTS_TTL_S = 30 * 60
VERDICTS_RETRY_S = 5 * 60   # after a failed refresh
_verdicts: tuple[float, dict[str, dict]] | None = None
_verdicts_lock = asyncio.Lock()
_verdicts_refresh: asyncio.Task | None = None


async def _fold_verdicts() -> dict[str, dict]:
    async with session_maker() as db:
        rows = await verdicts.since(db, utcnow_naive() - timedelta(days=verdicts.WINDOW_DAYS))
    return await asyncio.to_thread(verdicts.summarize, rows)


async def _refresh_verdicts() -> None:
    global _verdicts
    assert _verdicts is not None
    try:
        fold = await _fold_verdicts()
    except Exception:  # noqa: BLE001 - keep serving the previous fold on any refresh failure
        _verdicts = (time.monotonic() - VERDICTS_TTL_S + VERDICTS_RETRY_S, _verdicts[1])
        return
    _verdicts = (time.monotonic(), fold)


async def endpoint_verdicts() -> dict[str, dict]:
    """Every endpoint's published verdicts (`domain.feedback.verdicts`), one fold per process every
    `VERDICTS_TTL_S`. The whole window is read at once: the catalog asks for a platform's worth of
    endpoints per page, and one small table scan serves every page. Only the first fold is waited
    on; after that an expired fold is served while the next one is read in the background, so no
    catalog page waits on the database. A failed first fold raises; the caller decides what no
    fold at all means."""
    global _verdicts, _verdicts_refresh
    if _verdicts is None:
        async with _verdicts_lock:
            if _verdicts is None:
                _verdicts = (time.monotonic(), await _fold_verdicts())
        return _verdicts[1]
    if time.monotonic() - _verdicts[0] >= VERDICTS_TTL_S and (_verdicts_refresh is None or _verdicts_refresh.done()):
        _verdicts_refresh = asyncio.create_task(_refresh_verdicts())
    return _verdicts[1]


def forget_endpoint_verdicts() -> None:
    global _verdicts, _verdicts_lock, _verdicts_refresh
    if _verdicts_refresh is not None:
        _verdicts_refresh.cancel()
    _verdicts, _verdicts_lock, _verdicts_refresh = None, asyncio.Lock(), None


class Refused(Exception):
    """A feedback act refused, with the status and detail every surface answers it with."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def feedback_from(caller: Caller, body: FeedbackIn) -> dict:
    """File `body` as the caller."""
    try:
        feedback_id = await submit(
            org_id=caller.org_id, user_email=caller.email, team_since=caller.org.created_at,
            pinned_tags=caller.membership.pinned_tags, **body.model_dump(),
        )
    except FeedbackRateLimited:
        raise Refused(429, "Too many feedback reports. Try again later.") from None
    return {"feedback_id": feedback_id, "status": "received"}


async def review_from(caller: Caller, body: ReviewIn, *, client: str, end_user: str | None) -> tuple[dict, bool]:
    """Record `body` as the caller's review; with whether it is new."""
    values = body.model_dump()
    values["rows"] = [{k: v for k, v in row.items() if v is not None} for row in values["rows"]]
    try:
        review_id, inserted, mark_id = await submit_review(
            org_id=caller.org_id, user_email=caller.email, client=client,
            team_since=caller.org.created_at,
            pinned_tags=caller.membership.pinned_tags, end_user=end_user, **values,
        )
    except ReviewCallNotFound:
        raise Refused(404, _CALL_NOT_FOUND) from None
    except ReviewOwnTool:
        raise Refused(400, "Reviews require a catalog call, not a team's own tool or its own hub tool.") from None
    except FeedbackRateLimited:
        raise Refused(429, "Too many marks; nothing was saved. Retry later, or review without rows.") from None
    except SponsoredCallNamed as exc:
        raise Refused(400, exc.message) from None
    if inserted:
        await review_offers.answered(caller.user.id)
    out = {"review_id": review_id, "status": "received" if inserted else "already_reviewed"}
    if mark_id is not None:
        out["mark_id"] = mark_id
    return out, inserted


async def stop_asking(caller: Caller, _body: StopAskingIn) -> dict:
    await review_offers.set_enabled(caller.user.id, False)
    return {"status": "offers_off"}


async def mark_from(caller: Caller, body: MarkIn, *, client: str, end_user: str | None) -> tuple[dict, bool]:
    """Record `body` as the caller's mark; with whether it is new."""
    values = body.model_dump()
    values["items"] = [{k: v for k, v in item.items() if v is not None} for item in values["items"]]
    try:
        mark_id, inserted = await submit_mark(
            org_id=caller.org_id, user_email=caller.email, client=client,
            team_since=caller.org.created_at,
            pinned_tags=caller.membership.pinned_tags, end_user=end_user, **values,
        )
    except FeedbackRateLimited:
        raise Refused(429, "Too many marks. Try again later.") from None
    except ReviewCallNotFound:
        raise Refused(404, _CALL_NOT_FOUND) from None
    except ReviewOwnTool:
        raise Refused(400, "Marks require a catalog call, not a team's own tool or its own hub tool.") from None
    except MarkReplacesUnknown:
        raise Refused(404, "replaces must name an earlier mark of this team on the same call.") from None
    except SponsoredCallNamed as exc:
        raise Refused(400, exc.message) from None
    return {"mark_id": mark_id, "status": "received" if inserted else "already_received"}, inserted


_CALL_NOT_FOUND = "Call record not found in this team; it may not be written yet. Retry shortly."
