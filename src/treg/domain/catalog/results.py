"""Conservative result evidence for cache admission. Never rewrites provider bytes."""
from dataclasses import dataclass
import json
import logging
from typing import Literal

from .. import plugins
from . import outcome
from .routing import health
from .routing.synthetic import ROUTED_KIND


@dataclass(frozen=True)
class Result:
    state: Literal["found", "empty", "error", "unknown"]
    reason: str
    # A 2xx that names its own error AND that the adapter judges empty: nothing was found. Kept
    # beside `state` so cache admission still reads `error`, while the hit verdict reads a miss.
    empty: bool = False

    @property
    def hit(self) -> bool | None:
        # A 200 whose body names its own error (`errors: [{"error": "page_not_found"}]`) and carries
        # nothing found is a miss for the hit verdict; one that names an error beside real results
        # (one failed page of several) stays undecided. The state stays `error` for cache admission.
        if self.state == "error" and self.empty:
            return False
        return {"found": True, "empty": False}.get(self.state)


def has_result_rules(endpoint_id: str) -> bool:
    """Only verified, configured hit/miss adapters opt into result-aware cache behavior: the
    miss is the row's own rule, for a 2xx or a 4xx status, beside a verified adapter."""
    from .store import load

    adapter = load().adapters.get(endpoint_id)
    if adapter is None or not adapter.verified:
        return False
    return isinstance((load().by_id.get(endpoint_id) or {}).get("miss"), dict)


def hit_source(endpoint_id: str) -> Literal["adapter", "outcome", "none"]:
    """What decides this endpoint's hit rate, answer by answer.

    `adapter`: the recorded `hit`, with a per-success provider's reported charge behind it.
    A row whose miss is an error status, with neither of those, has a `hit` on its misses only: read
    alone they publish 0% for a tool that works. There the row's own declaration decides
    (`outcome`), if its `hit` means something was found: the row says what an empty 2xx looks like,
    or its price already counts every 2xx as a find. Else `none`: no rate rather than a guess."""
    from .store import load

    row = load().by_id.get(endpoint_id) or {}
    miss, per_success = row.get("miss"), (row.get("cost") or {}).get("type") == "per_success"
    if (row.get("kind") == ROUTED_KIND or row.get("async") or has_result_rules(endpoint_id)
            or not isinstance(miss, dict) or not miss.get("status")
            or (per_success and row.get("settle"))):
        return "adapter"
    return "outcome" if per_success or outcome.declares_miss(row) else "none"


def verdict(endpoint_id: str, status: int, body: bytes) -> str | None:
    """The contract's verdict word for one answer (`valid`, `catch_all`, `verified`...), or None.

    None when the endpoint's verified adapter records no verdict, the call failed, the body is not
    JSON, or the answer does not fill the contract's required output. A provider word the adapter
    does not map is also None, logged so the gap is seen rather than counted as something else.
    """
    if not 200 <= status < 300:
        return None
    from .store import load

    # Runs inside the call's audit step: whatever goes wrong here costs the word, never the call.
    try:
        adapter = load().adapters.get(endpoint_id)
        if adapter is None or not adapter.verified or not adapter.records_verdict:
            return None
        doc = json.loads(body)
        raw = adapter.verdict_raw(doc) if isinstance(doc, (dict, list)) else None
        word = adapter.verdict_word(raw)
    except Exception:  # noqa: BLE001 - an unreadable body or a failing expression is no verdict
        return None
    if raw is not None and word is None:
        logging.getLogger("treg.catalog").warning(
            "unmapped verdict word %r from %s; add it to the adapter's `verdicts`", raw[:40], endpoint_id)
    return word


def _expect_failure(endpoint_id: str, doc: object) -> str | None:
    from .store import load

    return outcome.expect_failure(load().by_id.get(endpoint_id) or {}, doc)


def _error_rule_match(endpoint_id: str, doc: object) -> str | None:
    from .store import load

    return outcome.error_rule_match(load().by_id.get(endpoint_id) or {}, doc)


def fails_expect(endpoint_id: str, body: bytes) -> str | None:
    """`path=value` when a 2xx body fails the endpoint's own `expect` success rule, else None.

    The provider said, inside a 2xx, that this request failed (a DataForSEO task status other than
    20000 under a 20000 envelope). The caller is told, the answer is never archived or called
    found, and the charge is untouched: settle still bills what the provider reported. An endpoint
    without a rule, or a body that is not JSON, is not judged here."""
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError, UnicodeDecodeError, TypeError):
        return None
    return _expect_failure(endpoint_id, doc)


def fails_outcome(endpoint_id: str, body: bytes) -> str | None:
    """`path=value` when a 2xx body fails the endpoint's outcome rules, else None.

    The provider said, inside a 2xx, that this request failed: either the `expect` success rule
    does not hold (a DataForSEO task status other than 20000), or the `error` rule holds (a
    HarvestAPI response with an error field). Used for direct calls where both rule types indicate
    a failure. For routing, use `fails_expect` alone since some providers (SerpApi, Hunter) use
    error-shaped responses for empty answers."""
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError, UnicodeDecodeError, TypeError):
        return None
    return _expect_failure(endpoint_id, doc) or _error_rule_match(endpoint_id, doc)


def _declared_miss(endpoint_id: str, status: int, body: bytes) -> bool:
    """The endpoint's own `miss: {status, when?}` block: the error status a provider answers when
    it looked and found nothing (limadata 404, prospeo 400 NO_MATCH). The router reads the same
    block through the same function, so a waterfall's miss and the recorded hit agree."""
    from .routing.contracts import declared_miss
    from .store import load

    endpoint = load().by_id.get(endpoint_id)
    try:
        return endpoint is not None and declared_miss(endpoint, status, body)
    except Exception:  # noqa: BLE001 - a predicate failure is no verdict
        return False


def _judged(endpoint: dict, status: int, body: bytes, doc: object) -> Result:
    """A row's 2xx answer through its one outcome declaration, in the result vocabulary."""
    answer = plugins.Answer(status=status, headers={}, raw=body, body=doc)
    judged = outcome.judge(endpoint, status, doc, answer=answer)
    if judged.cause == "expect":
        return Result("error", "expect_failed")
    if judged.cause == "error":
        return Result("error", "provider_error", empty=outcome.miss_holds(endpoint, doc, answer=answer))
    if not isinstance(doc, (dict, list)):
        return Result("unknown", "invalid_shape")
    return Result("empty", "adapter_miss") if judged.state == "miss" else Result("found", "adapter_hit")


FAILED = "failed"   # `CallRecord.outcome`: the provider's own failure under a status that is not a 5xx


def judged_outcome(endpoint_id: str, status: int, body: bytes, *, routed_child: bool = False) -> str | None:
    """What a row's own declaration says of one answer, for reliability: `not_found` when its
    `not_found` rule holds, else `outcome.judge`'s `hit`, `miss` or `error`, a non-2xx its `miss`
    rule lists included. `failed` for the provider's declared own-failure answer
    (`routing.health.failure_body`), where no declaration decides and only for a routed job's child (`routed_child`): a direct caller's own request can draw it.
    None for a routed call's own answer, which its children decide. Needs no adapter: the row's
    declaration is the whole judgement."""
    from .store import load

    endpoint = load().by_id.get(endpoint_id)
    if endpoint is None or endpoint["kind"] == ROUTED_KIND:
        return None
    failed = FAILED if routed_child and health.failure_body(endpoint.get("provider"), status, body) else None
    try:
        doc = json.loads(body) if body else None
    except (ValueError, RecursionError, UnicodeDecodeError, TypeError):
        doc = None
    try:
        if outcome.not_found(endpoint, status, doc):
            return "not_found"
        answer = plugins.Answer(status=status, headers={}, raw=body, body=doc)
        judged = outcome.judge(endpoint, status, doc, answer=answer)
    except Exception:  # noqa: BLE001 - a rule that cannot be read is no judgement; the status rule stands
        return None
    return failed if judged.state == "error" and judged.cause == "status" else judged.state


def classify(endpoint_id: str, status: int, body: bytes) -> Result:
    """`endpoint_id` may be a stored row's, so a
    tool's former id is judged by the rules written for the tool."""
    from .store import load

    endpoint_id = load().id_of(endpoint_id)
    if not 200 <= status < 300:
        # A declared miss is an answer ("nobody has it"), not a failure: without this every miss
        # of a provider that errors its misses stayed undecided, and its hit rate read 100%.
        if _declared_miss(endpoint_id, status, body):
            return Result("empty", "declared_miss")
        return Result("error", "http_error")
    if not has_result_rules(endpoint_id):
        return Result("unknown", "unsupported_endpoint")
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        return Result("unknown", "invalid_json")
    return _judged(load().by_id.get(endpoint_id) or {}, status, body, doc)
