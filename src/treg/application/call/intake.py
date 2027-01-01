"""Caller metadata intake for proxied calls."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession

from ...infra.db import session_maker
from ...domain.governance import access as access_policy
from ...domain.governance import budgets as budget_policy
from ...domain.identity.access import Caller
from ...caller_metadata import _META_KEY_RE
from .idempotency import (
    _claim_idempotent,
    _idempotency_key,
    _lost_claim,
    _raw_request_fingerprint,
    _replay_idempotent,
    _request_fingerprint,
    resolve_archived_replay,
    _scoped_idempotency_key,
)
from .authorize import check_saved_access
from .types import CallInput, IdempotentReplay, IntakeFailed


# A builder reselling treg through one token stamps their OWN ids on each call —
# `X-Treg-Meta: customer=cust_8123, workspace=ws_9` — so they can attribute, budget and invoice their
# users. Deliberately a HEADER and not a tool argument: a model asked to pass an id drops it somewhere
# in a chain, and a figure you cannot reconcile is worse than no figure. The builder's backend already
# sets Authorization on this request; this is the same call site.
META_HEADER = "x-treg-meta"
_META_MAX_HEADER = 512


class TagLimits(NamedTuple):
    """What the pre-flight pass found on a call's tags: any limit, and a limit that counts calls."""

    limited: bool
    counted: bool


@dataclass(frozen=True)
class CallMeta:
    """The parsed tag bag for one call. Built ONCE per request (see call_tool) and read by everyone —
    idempotency scope, budgets, the ledger and the audit row. A second parse site would be a second
    chance to disagree about who pays."""

    tags: dict[str, str]
    primary_dim: str = budget_policy.DEFAULT_PRIMARY_DIM
    # A tag budget may limit this call. False only once the pre-flight pass found none for any of
    # its tags (`reserve._enforce_tag_budgets`).
    tag_limited: bool = True
    # One of those limits counts calls (`calls_per_day`). False only once the pre-flight pass found
    # none: only then may a tagged call take from the allowance.
    tag_counted: bool = True
    # The end user the call names (`EndUser.id`), for the audit row.
    end_user_id: int | None = None
    # What that end user may spend on treg's keys per UTC day. None = no limit.
    end_user_cap_micro: int | None = None

    @property
    def primary_val(self) -> str:
        return self.tags.get(self.primary_dim, "")


_NO_META = CallMeta(tags={})

# The tag that counts an end user's spend in the ledger, by `EndUser.id`. No caller can send it: a
# tag key has no hyphen.
END_USER_TAG = "end-user"


def for_end_user(meta: CallMeta, end_user_id: int, cap_micro: int | None) -> CallMeta:
    return replace(meta, end_user_id=end_user_id, end_user_cap_micro=cap_micro,
                   tags={**meta.tags, END_USER_TAG: str(end_user_id)})


def _tag_telemetry(meta: CallMeta) -> dict:
    """The tag and end-user columns of an audit row, built the one way — the refusal path and the success path
    both write them and had drifted apart once already.

    `budget_dim` stays blank unless the PRIMARY dimension actually carries a value: a call tagged
    only on some other key must not claim a primary it never had, or a report grouped by the indexed
    column would attribute it to the empty value.
    """
    return {"budget_dim": meta.primary_dim if meta.primary_val else "",
            "budget_val": meta.primary_val,
            "tags": {k: v for k, v in meta.tags.items() if k != END_USER_TAG} or None,
            "end_user_id": meta.end_user_id}


def _parse_call_meta(raw_header: str | None, caller: Caller | None = None) -> CallMeta:
    """`X-Treg-Meta: k=v, k=v` → a validated bag. No header means today's behaviour exactly.

    REFUSES rather than repairs. A tag that is silently dropped or truncated is usage that leaves the
    builder's invoice without anyone noticing, and a truncated id can merge two of their users into one
    line — so an oversized value is a 422, never a `[:128]`.

    A PINNED token (Membership.pinned_tags) wins over the header for the dimensions it names: a token
    handed to one customer's machine must not be able to bill another customer. Naming a different
    value for a pinned dimension is a 403 rather than a silent override — a builder debugging their
    integration needs to see the disagreement, not discover it in a month of misattributed invoices.
    """
    pinned = (caller.membership.pinned_tags if caller is not None else None) or {}
    raw = (raw_header or "").strip()
    if not raw:
        # An unpinned caller with no header is untagged; a pinned one still attributes to its pin, so
        # a builder can hand out a scoped token and never touch the header at all.
        return CallMeta(tags=dict(pinned), primary_dim=budget_policy.primary_dim_of(caller)) if pinned else _NO_META
    if len(raw.encode()) > _META_MAX_HEADER:
        raise IntakeFailed(
            "metadata_invalid", status_code=422,
            detail=f"X-Treg-Meta is limited to {_META_MAX_HEADER} bytes")
    tags: dict[str, str] = {}
    for segment in raw.split(","):
        raw_key, sep, raw_value = segment.partition("=")
        if not sep or not _META_KEY_RE.match(raw_key.strip().lower()):
            # The SHAPE of the segment, which only this parser can report — everything past here is
            # the shared storage-key rule.
            raise IntakeFailed(
                "metadata_invalid", status_code=422,
                detail=(f"X-Treg-Meta must be `key=value` pairs; keys are 1-32 chars of [a-z0-9_] "
                        f"(got {segment.strip()!r})"))
        try:
            key, value = budget_policy.validate_tag_pair(
                raw_key, raw_value, where="X-Treg-Meta")
        except budget_policy.BudgetPolicyError as exc:
            raise IntakeFailed(
                "metadata_invalid", status_code=exc.status_code,
                detail=exc.detail) from exc
        if key in tags:
            raise IntakeFailed(
                "metadata_invalid", status_code=422,
                detail=f"X-Treg-Meta names {key!r} twice")
        tags[key] = value
    if len(tags) > budget_policy.META_MAX_KEYS:
        raise IntakeFailed(
            "metadata_invalid", status_code=422,
            detail=(f"X-Treg-Meta is limited to {budget_policy.META_MAX_KEYS} keys "
                    f"(got {len(tags)})"))
    for dim, pinned_val in pinned.items():
        if tags.get(dim, pinned_val) != pinned_val:
            raise IntakeFailed(
                "metadata_pin_mismatch", status_code=403,
                detail=(f"this token is pinned to {dim}={pinned_val!r} "
                        f"and cannot bill {tags[dim]!r}"))
        tags[dim] = pinned_val
    return CallMeta(tags=tags, primary_dim=budget_policy.primary_dim_of(caller))


@dataclass(frozen=True)
class IntakeResult:
    idempotency_key: str
    fingerprint: str
    replay: IdempotentReplay | None
    claim: tuple[int, str, str] | None
    meta: CallMeta | None = None


async def prepare_call_intake(
    *,
    meta: CallMeta,
    idempotency_header: str | None,
    method: str,
    rest: str,
    raw_query: str,
    read_body: Callable[[], Awaitable[bytes]],
    caller: Caller,
    enforce_tag_budgets: Callable[[Caller, CallMeta, AsyncSession], Awaitable[TagLimits]],
    call_ref: str,
    surface: str | None = None,
    end_user: str = "",
    variant: str | None = None,
    call_input: CallInput | None = None,
) -> IntakeResult:
    """Run the pre-resolve gates in their frozen order using bounded transactions."""
    # Blocked status and the per-tag call count, BEFORE the replay below: a blocked user must neither
    # take an idempotency lock nor be handed an answer this team cached before they were blocked.
    async with session_maker() as db:
        limits = await enforce_tag_budgets(caller, meta, db)
        await db.commit()
    # This pass decides, never an earlier one a child inherited with its parent's meta.
    if meta.tags and (meta.tag_limited, meta.tag_counted) != tuple(limits):
        meta = replace(meta, tag_limited=limits.limited, tag_counted=limits.counted)

    # A retry the caller has labelled: answer it from what we already returned, before resolving
    # anything or reaching a provider. Nothing happens without the header.
    # Scoped by the primary tag: two of a builder's users WILL both send `retry-1`, and without
    # this the second would be served the first's stored response.
    key = _scoped_idempotency_key(
        _idempotency_key(idempotency_header), meta, pinned_tags=caller.membership.pinned_tags,
        end_user=end_user)
    if not key:
        return IntakeResult("", "", None, None, meta)

    body = await read_body()
    fingerprint = _request_fingerprint(method, rest, body, raw_query, variant)
    async with session_maker() as db:
        raw_fingerprint = _raw_request_fingerprint(method, rest, body, raw_query, variant)
        replay = await _replay_idempotent(
            key, fingerprint, caller, db, raw_fingerprint=raw_fingerprint, surface=surface)
        if replay is None:
            # Claim it now, before anything reaches a provider. Two retries can arrive together and both
            # miss the lookup above; the unique constraint is what makes the loser wait instead of making
            # a second upstream call. A check-then-act in Python would leave exactly the window this
            # feature exists to close — the same reasoning as the conditional UPDATE in ledger.reserve.
            if not await _claim_idempotent(key, fingerprint, rest, caller, db, call_ref=call_ref,
                                           surface=surface):
                raise await _lost_claim(key, fingerprint, caller, db, raw_fingerprint=raw_fingerprint,
                                        surface=surface)
    if replay is not None:
        # Outside the session on purpose: a trimmed row's bytes may come from object storage.
        replay = await resolve_archived_replay(replay, key)
        if access_policy.restricted(caller):
            # Only the restored routed answer identifies which providers contributed.
            async with session_maker() as db:
                await check_saved_access(
                    caller, db, rest, catalog_only=bool(call_input and call_input.catalog_only), method=method,
                    query=call_input.query_items if call_input else (), end_user=bool(end_user),
                    authorization_method=call_input.options.authorization_method if call_input else "",
                    replay=replay.body, request_body=body,
                    request_headers=({k.decode("latin-1").lower(): v.decode("latin-1")
                                      for k, v in call_input.raw_headers} if call_input else {}),
                    replay_metered=bool(replay.charged_micro > 0 or replay.body or replay.answer_copy))
        return IntakeResult(key, fingerprint, replay, None, meta)
    return IntakeResult(key, fingerprint, None, (caller.membership.id, key, call_ref), meta)
