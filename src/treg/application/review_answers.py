"""The vendor answer a review was written about, from the archive, shortened for a judge to read.

Used by the hourly judge (`review_judge`), the body pilot and the body audit alike, so every judge
of a review's answer sees the same thing.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timezone
from urllib.parse import parse_qsl

from sqlalchemy.orm import undefer
from sqlmodel import select

from .. import archive
from . import call_objects
from .call import suppression_answer
from .call.evidence import platform_answer_mask
from ..config import get_settings
from ..domain.catalog import reported_charge
from ..domain.catalog import store as catalog_store
from ..domain.feedback import body_view
from ..infra.db import session_maker
from ..models import CallRecord

log = logging.getLogger("treg.review_answers")

REQUEST_BUDGET = 800


@dataclass(frozen=True)
class Answer:
    """`read`: `found` is the answer as delivered. `absent`: by the call row or the bytes
    themselves, no answer can ever be shown, so the reason is all a judge has. `unreadable`: not
    read now, for any other reason (the archive not written yet, the answer kept only as a hash or
    gone, a failed or refused read, object storage not configured here, the database unreachable,
    a corrupt snapshot); the caller tries again later and keeps the reason codes after its last
    try, so none of these needs telling apart, and none ends the upgrade at once."""
    state: str
    found: dict | None = None


ABSENT = Answer("absent")
UNREADABLE = Answer("unreadable")


async def answer_of(r) -> Answer:
    """The answer the reviewed direct call got (`r.routed_via` is None; routed reviews are never
    read: their rows cannot prove which attempt's answer was returned).

    `absent` only on facts that will not change: the call row has no archive link (nothing was
    recorded), it came through `/table` (`CallRecord.surface`: a reshaped answer), it predates
    `review_answer_surface_since`, the stored bytes are not UTF-8 text, or (in enforce mode) the
    question or the answer names a person on the people opt-out list. Bytes that no longer match
    the call's content hash are a damaged copy, unreadable like any failed read."""
    try:
        async with session_maker() as db:
            record = (await db.execute(select(CallRecord).options(undefer(CallRecord.request_text)).where(
                CallRecord.org_id == r.org_id, CallRecord.call_ref == r.call_id,
            ).order_by(CallRecord.id.asc()).limit(1))).scalar_one_or_none()
        if record is None:
            return UNREADABLE
        in_object = record.request_text is not None
        if not in_object and (record.archive_key_hash is None or record.archive_content_hash is None):
            return ABSENT
        since = get_settings().review_answer_surface_since
        if since is not None and since.tzinfo is not None:  # call rows hold naive UTC
            since = since.astimezone(timezone.utc).replace(tzinfo=None)
        if record.surface is not None or (since is not None and record.created_at < since):
            return ABSENT
        if in_object:
            frame = await call_objects.read(record)
            found = None if frame is None else call_objects.as_result(frame)
        else:
            found = await archive.resolve_result(record.archive_key_hash, record.archive_content_hash,
                                                 prefer_bytes=True, verify=True)
        if found is None or not found["stored"]:
            return UNREADABLE
        text = found["response"]["body_text"]
        if text is None or "\x00" in text:  # not UTF-8 text, or text in another encoding
            return ABSENT
        checked = await suppression_answer.check_stored(
            record.endpoint_id, found.get("request"), record.status_code,
            found["response"].get("media_type"), text)
        if checked.why == "unchecked":
            return UNREADABLE
        if checked.text is None or checked.removed:  # names a person on the opt-out list: never sent
            return ABSENT
        return Answer("read", as_delivered(found, record.status_code, record.endpoint_id,
                                           record.cost_charged_micro, provider=record.provider))
    except Exception:  # tried again later; the reason codes stand after the last try
        log.warning("review answer not read: review %s", r.id, exc_info=True)
        return UNREADABLE


def as_delivered(found: dict, status_code: int, endpoint_id: str | None, charged: int | None, *,
                 provider: str | None = None) -> dict:
    """The archived answer as the reviewed call delivered it: that call's own status (one stored
    body can answer several calls with different statuses), treg's own credentials for `provider`
    masked as every reader of the archive masks them (a copy kept before the archive did, sent to
    an outside judge model), and, for a metered 2xx answer, without the provider's reported charge
    the endpoint declares. Whether this call's delivery kept it depended on settings and a request
    header that are not on file, so it is always left out: a field the caller may not have seen
    never takes part in a judgement."""
    response = dict(found["response"], status_code=status_code)
    if response.get("body_text") is not None:
        response["body_text"] = platform_answer_mask(provider).answer(
            response["body_text"].encode("utf-8")).decode("utf-8")
    if charged is not None and 200 <= status_code < 300:
        endpoint = catalog_store.load().by_id.get(endpoint_id or "")
        body = response["body_text"].encode("utf-8")
        body = reported_charge.without(reported_charge.path_of(endpoint), body)
        body = reported_charge.without_private(endpoint, body)
        response["body_text"] = body.decode("utf-8")
    return dict(found, response=response)


def request_url(url: str) -> str:
    """The archived request URL with its query parameters sorted. The archive keys a question by
    its sorted query, so the URL it kept is the first call's: this call may have sent the same
    parameters, repeated ones included, in another order. Sorted, the order shown is plainly not
    the caller's (`review_codes.body_code_question` says so)."""
    base, mark, query = url.partition("?")
    if not mark:
        return url
    return base + "?" + "&".join(sorted(query.split("&"), key=lambda part: parse_qsl(part, keep_blank_values=True)))


class _Unprovable(ValueError):
    pass


def _exact(raw: str):
    raise _Unprovable(raw)


def _no_object(pairs: list):
    raise _Unprovable("object")


def request_body(text: str | None) -> str | None:
    """The archived request body when it is provably this call's, else None. No request body is
    on the call row, so the proof is the archive key alone. The key holds a JSON body by its
    parsed form (`archive._body_digest`, which reads a leading byte order mark too), and the body
    kept is the first call's: another call shares the key with a body whose fractional or
    non-finite numbers round to the same floats, or whose objects repeat a key (the last value
    wins), so a JSON body holding a fractional number or any object is not shown. Integers,
    strings and lists parse exactly, and a body that is not JSON is keyed by its bytes."""
    if text is None:
        return None
    try:  # parsed as the digest parses it: the bytes, so a byte order mark is JSON too
        json.loads(text.encode("utf-8"), parse_float=_exact, parse_constant=_exact,
                   object_pairs_hook=_no_object)
    except _Unprovable:
        return None
    except (ValueError, RecursionError):
        return text
    return text


def _shown(body: str | None) -> str | None:
    return None if body is None else body_view.shrink(body, REQUEST_BUDGET)


def view(i: int, r, found: dict, capability: str, budget: int) -> dict:
    req, res = found["request"], found["response"]
    return {
        "i": i, "usefulness": r.usefulness, "reason": r.reason.strip(), "endpoint": r.endpoint_id,
        "capability": capability, "routed": r.routed_via is not None,
        "request": {"method": req["method"],
                    "url": body_view.shrink(request_url(req["url"]), REQUEST_BUDGET),
                    "body": _shown(request_body(req["body_text"]))},
        # Only what this call's delivery is known to have had: its own status and the body. The
        # stored media type and size describe whichever call first fetched these bytes.
        "response": {"status_code": res["status_code"], "body": body_view.shrink(res["body_text"], budget)},
    }
