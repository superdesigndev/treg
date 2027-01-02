"""The hub runner, JSON road: the graph, the waves, the steps.

A run is `POST /call/<team>.<name>` with the inputs as a JSON body. The runner resolves the
manifest's references into a graph, starts every ready step (four at a time), and runs each
step as an ordinary treg call through `execute_call` — the same gates, the same key injection,
the same reserve-and-settle, under a child hold `{run}:s{n}`. This module owns no money and no
key: it only decides what to call next and reads the answers back into scope.

Two teams meet in one run: the CALLER (identity and money) and the MAKER (the tools the recipe
names). A catalog step runs as the caller: their balance, their rules, their key if they have
one for the provider, else treg's. A step on one of the maker's own tools runs as the maker:
their registered key, unmetered, their tool. That is how a shared recipe can use a key the
caller never holds.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import select

from ... import audit, jsontext
from ...domain.catalog import store as catalog_store
from ...domain.hub import graph as hub_graph
from . import sandbox
from ...domain.hub import manifest as hub_manifest
from ...domain.hub import refs
from ...infra.db import session_maker
from ...infra import money_admission
from ...infra.money_session import money_session
from ...models import HubRun, HubTool, Org
from ..call.types import (
    SUPPRESSION_REFUSALS,
    CallContext,
    CallFailure,
    CallInput,
    ResolutionFailed,
    UpstreamResponse,
)
from ..call import allowance as call_allowance
from ..call import suppression as call_suppression
from ..call import suppression_answer
from ..call.reserve import balance_recovery, reserve_admission
from ..call.settle import hold_admission_wait_s

RUN_MAX_COST_HEADER = "X-Treg-Run-Max-Cost"
DEFAULT_RUN_MAX_COST_MICRO = 1_000_000      # $1.00 for the whole run, seller price included later
MAX_PARALLEL = 4                            # steps in flight at once inside one run
_DROP_FROM_CHILD = frozenset({b"content-length", b"content-type", b"transfer-encoding",
                              b"idempotency-key", b"host",
                              # The RUNNER reads every step's bytes itself (a script gets `json`
                              # and `text`), so a step must never be answered compressed: the
                              # caller's accept-encoding is dropped and identity is asked below.
                              b"accept-encoding"})
# Refusals that are the same for every step: no point starting anything else.
_GLOBAL_REFUSALS = frozenset({"insufficient_balance", "tag_spend_cap_reached", "end_user_spend_cap_reached",
                              "platform_daily_cap_reached", "member_spend_cap_reached",
                              "daily_cap_reached"})
_STEPS_STOP = _GLOBAL_REFUSALS | SUPPRESSION_REFUSALS


class _Bytes:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def stream(self):
        yield self._data

    async def read(self) -> bytes:
        return self._data


@dataclass
class _Step:
    """One unit against the caps: a plain step, or one item of a repeated step."""
    name: str
    spec: dict[str, Any]
    ref: str                    # the child call_ref
    wave: int
    item: int | None = None
    item_value: Any = None


class RunStopped(Exception):
    """The run must not start anything new: a step failed, a cap was hit, or a global refusal."""

    def __init__(self, kind: str, status: int, detail: dict) -> None:
        super().__init__(kind)
        self.kind, self.status, self.detail = kind, status, detail


class InputError(ValueError):
    def __init__(self, field: str, rule: str) -> None:
        super().__init__(f"{field}: {rule}")
        self.field, self.rule = field, rule


def coerce_inputs(specs: dict[str, dict[str, Any]], given: dict[str, Any]) -> dict[str, Any]:
    """The manifest's contract applied once, in the runner (Crawl4AI lesson 6): defaults filled,
    types checked, ints clamped to min..max, unknown inputs and missing required ones refused."""
    for key in given:
        if key not in specs:
            raise InputError(key, "not an input of this tool")
    out: dict[str, Any] = {}
    for key, spec in specs.items():
        if key not in given or given[key] is None:
            if "default" in spec:
                out[key] = spec["default"]
                continue
            raise InputError(key, "required (it has no default)")
        v = given[key]
        typ = spec["type"]
        try:
            if typ == "string":
                v = v if isinstance(v, str) else json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            elif typ == "int":
                if isinstance(v, bool):
                    raise ValueError
                v = int(v)
                v = max(spec.get("min", -(2**31)), min(int(spec["max"]), v))
            elif typ == "float":
                if isinstance(v, bool):
                    raise ValueError
                v = float(v)
                if not math.isfinite(v):
                    raise ValueError
            elif typ == "bool":
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
            elif typ == "list":
                v = v if isinstance(v, list) else json.loads(v) if isinstance(v, str) else [v]
                if not isinstance(v, list):
                    raise ValueError
            elif typ == "object":
                v = v if isinstance(v, dict) else json.loads(v) if isinstance(v, str) else None
                if not isinstance(v, dict):
                    raise ValueError
        except (ValueError, TypeError):
            raise InputError(key, f"must be a {typ}") from None
        out[key] = v
    return out


def masked(specs: dict[str, dict[str, Any]], inputs: dict[str, Any]) -> dict[str, Any]:
    return {k: ("***" if specs.get(k, {}).get("secret") else v) for k, v in inputs.items()}


async def run_hub_tool(
    parent: CallContext, tool: HubTool, body_bytes: bytes, upstream_client: httpx.AsyncClient,
    execute_child, *, audit_client: str = "",
) -> tuple[UpstreamResponse, int]:
    """Execute one run under `parent`. Returns (the JSON reply, total charged to the caller)."""
    manifest = tool.manifest
    run_id = parent.call_ref
    started = time.monotonic()
    try:
        given = (json.loads(body_bytes or b"{}", parse_constant=_no_constants)
                 if body_bytes.strip() else {})
    except (ValueError, RecursionError):
        raise ResolutionFailed("hub_input_invalid", status_code=422, detail={
            "error": "hub_input_invalid", "field": "body",
            "rule": "a JSON object of inputs (finite numbers, a sane depth)"}) from None
    if not isinstance(given, dict):
        raise ResolutionFailed("hub_input_invalid", status_code=422, detail={
            "error": "hub_input_invalid", "field": "body", "rule": "a JSON object of inputs"})
    if not given and parent.input.query_items:
        given = dict(parent.input.query_items)
    try:
        inputs = coerce_inputs(manifest["inputs"], given)
    except InputError as exc:
        raise ResolutionFailed("hub_input_invalid", status_code=422, detail={
            "error": "hub_input_invalid", "field": exc.field, "rule": exc.rule}) from exc
    ceiling = _ceiling(parent.input.options.run_max_cost, manifest["limits"].get("cost_usd"))
    maker = await _maker_snapshot(parent, tool)
    catalog = catalog_store.load()
    own_tools = {u for u in manifest["uses"] if "." not in u}
    if own_tools:
        # A maker's own tool pointed at treg itself is a relay to other hub tools. Refused when the
        # tool is added; checked again here for a tool added before that.
        from . import points_at_treg
        from ...models import Tool
        async with session_maker() as s:
            urls = (await s.execute(select(Tool.base_url).where(
                Tool.org_id == tool.org_id, Tool.name.in_(sorted(own_tools))))).scalars().all()
        if any(points_at_treg(u) for u in urls):
            raise ResolutionFailed("hub_not_runnable", status_code=424, detail={
                "error": "hub_not_runnable", "message": "one of this tool's own tools points at treg itself; "
                "a hub tool may not relay to other hub tools"})
    pricing = hub_manifest.pricing_micro(manifest)
    # The hold is the most the maker can earn on this run: a recipe's fixed price, or a script's
    # `max_price_usd` (the cap on its ctx.charge lines, which the caller saw before the run).
    reserve_micro = pricing["price_micro"] + pricing["max_charge_micro"]
    price_reserved_at = time.monotonic()
    price_held = await _reserve_price(parent, tool, run_id, reserve_micro)
    if price_held > ceiling:
        await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                           reserved_at=price_reserved_at, success=False, reason="hub_run_max_cost")
        raise ResolutionFailed("hub_run_failed", status_code=402, detail={
            "error": "hub_run_max_cost", "max_cost_micro": ceiling, "price_micro": price_held,
            "run_id": run_id, "charged_micro": 0, "trace": [],
            "message": f"the tool's own price ({price_held} µ$) already passes {RUN_MAX_COST_HEADER}"})
    async def _after_reserve():
        if tool.kind == "script":
            return await _run_script_road(parent, tool, inputs, ceiling, maker, catalog, own_tools,
                                          upstream_client, execute_child, started, audit_client,
                                          price_held, pricing, price_reserved_at)
        g = hub_graph.build(manifest["steps"])
        wall_deadline = started + manifest["limits"]["wall_s"]

        scope: dict[str, Any] = {"input": inputs}
        trace: list[dict[str, Any]] = []
        spent = 0
        counted = 0
        stop: RunStopped | None = None
        done: set[str] = set()
        sem = asyncio.Semaphore(MAX_PARALLEL)
        running: dict[asyncio.Task, str] = {}

        async def one_call(step: _Step) -> tuple[_Step, dict[str, Any], Any]:
            """One child call. Returns (step, trace entry, answer)."""
            async with sem:
                spec = step.spec
                item_scope = dict(scope)
                if step.item is not None:
                    item_scope[spec["as"]] = step.item_value
                if spec.get("skip_if_empty") and refs.is_empty(
                        refs.resolve(spec["skip_if_empty"], item_scope, g.positions)):
                    entry = _entry(step, "skipped", None, 0, 0, key=None)
                    return step, entry, None
                call = spec["call"]
                target = call.split("/", 1)[0]
                ep = None if target in own_tools else catalog.by_id.get(call)
                inp = refs.resolve(spec.get("input", {}), item_scope, g.positions)
                path_params = _step_path_params(ep, inp)
                method = (spec.get("method") or (ep["method"] if ep else "GET")).upper()
                as_who = maker if target in own_tools else parent.input.caller
                child = CallContext(input=_child_input(parent, call, method, inp, as_who),
                                    call_ref=step.ref, meta=parent.meta)
                t0 = time.monotonic()
                try:
                    response = await execute_child(child, upstream_client)
                except CallFailure as exc:
                    ms = int((time.monotonic() - t0) * 1000)
                    entry = _entry(step, "failed", exc.status_code, ms, 0, key=None,
                                   error=_short(exc.detail), path_params=path_params, child=child)
                    if exc.kind in _STEPS_STOP:
                        entry["global"] = exc.kind
                    return step, entry, exc
                raw, truncated = await _read(response)
                ms = int((time.monotonic() - t0) * 1000)
                charged, key = _child_cost(response, catalog_step=target not in own_tools)
                ok = 200 <= response.status < 300 and not truncated
                try:
                    answer = json.loads(raw) if raw else None
                except ValueError:
                    answer = raw.decode("utf-8", "replace")
                if truncated:
                    answer = {"error": "answer_too_large", "message": f"the step's answer passed {MAX_BODY_BYTES} bytes"}
                entry = _entry(step, "ok" if ok else "failed", response.status, ms, charged, key=key,
                               error=None if ok else _short(answer), path_params=path_params, child=child)
                return step, entry, answer if ok else _StepFailed(response.status, answer)

        def estimate(spec: dict[str, Any]) -> int:
            target = spec["call"].split("/", 1)[0]
            if target in own_tools:
                return 0
            ep = catalog.by_id.get(spec["call"])
            cv = catalog.cost_view(ep.get("cost"), ep.get("provider")) if ep else None
            usd = (cv or {}).get("usd")
            return int(round(float(usd) * 1_000_000)) if usd else 0

        def units_for(name: str) -> list[_Step]:
            spec = g.steps[name]
            wave = g.wave[name]
            idx = g.order.index(name)
            if spec.get("for_each"):
                items = refs.resolve(spec["for_each"], scope, g.positions)
                items = items if isinstance(items, list) else ([] if items is None else [items])
                return [_Step(name, spec, f"{run_id}:s{idx}.{i}", wave, i, v) for i, v in enumerate(items)]
            return [_Step(name, spec, f"{run_id}:s{idx}", wave)]

        pending_units: dict[str, list[_Step]] = {}
        results: dict[str, list[Any]] = {}
        try:
            while True:
                if stop is None:
                    for name in g.order:
                        if name in done or name in pending_units:
                            continue
                        if not g.parents[name] <= done:
                            continue
                        units = units_for(name)
                        pending_units[name] = []
                        results[name] = [None] * len(units)
                        if not units:                 # a repeat over nothing: the step is done, empty
                            done.add(name)
                            scope[name] = []
                            continue
                        for u in units:
                            if counted + 1 > manifest["limits"]["steps"]:
                                stop = RunStopped("hub_step_cap", 424, {
                                    "error": "hub_step_cap", "step": name,
                                    "message": f"the run would pass its step cap ({manifest['limits']['steps']})"})
                                break
                            est = estimate(u.spec)
                            if price_held + spent + _reserved(running, pending_units, estimate) + est > ceiling:
                                stop = RunStopped("hub_run_max_cost", 402, {
                                    "error": "hub_run_max_cost", "step": name, "max_cost_micro": ceiling,
                                    "message": f"the next step would pass {RUN_MAX_COST_HEADER}"})
                                break
                            counted += 1
                            task = asyncio.create_task(one_call(u))
                            running[task] = name
                            pending_units[name].append(u)
                        if stop is not None:
                            break
                if not running:
                    break
                left = wall_deadline - time.monotonic()
                if left <= 0:
                    for task in running:
                        task.cancel()
                    stop = RunStopped("hub_wall_clock", 424, {
                        "error": "hub_wall_clock",
                        "message": f"the run passed its {manifest['limits']['wall_s']} s wall clock"})
                    break
                finished, _ = await asyncio.wait(set(running), return_when=asyncio.FIRST_COMPLETED, timeout=left)
                if not finished:
                    continue
                for task in finished:
                    name = running.pop(task)
                    step, entry, answer = task.result()
                    trace.append(entry)
                    spent += entry["cost_micro"]
                    failed = isinstance(answer, (_StepFailed, CallFailure))
                    if failed and not step.spec.get("allow_fail"):
                        if stop is None:
                            stop = RunStopped("hub_step_failed", 424, {
                                "error": "hub_step_failed", "step": step.name, "status": entry.get("status"),
                                **({"message": "a refusal that applies to every step"} if entry.get("global") else {})})
                        if isinstance(answer, CallFailure) and entry.get("global"):
                            stop = RunStopped(answer.kind, answer.status_code, {
                                "error": answer.kind, "step": step.name, "detail": answer.detail})
                        answer = None
                    elif failed:
                        entry["outcome"] = "failed_allowed"
                        answer = None
                    slot = step.item if step.item is not None else 0
                    results[name][slot] = answer
                    if len([t for t, n in running.items() if n == name]) == 0:
                        done.add(name)
                        scope[name] = results[name] if step.spec.get("for_each") else results[name][0]
        except asyncio.CancelledError:
            raise

        trace.sort(key=lambda e: (e["wave"], e["name"], e.get("item") or 0))
        ms_total = int((time.monotonic() - started) * 1000)
        if stop is not None:
            await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                               reserved_at=price_reserved_at, success=False, reason=stop.kind)
            if stop.kind in SUPPRESSION_REFUSALS:
                trace = [{k: v for k, v in e.items() if k != "error"} for e in trace]
            detail = {**stop.detail, "run_id": run_id, "recipe": f"{tool.tool_id}@{tool.version}",
                      "charged_micro": spent, "price_micro": 0, "trace": trace}
            await _record(tool, parent, run_id, "failed" if stop.kind == "hub_step_failed" else "stopped",
                          counted, spent, ms_total,
                          {} if stop.kind in SUPPRESSION_REFUSALS else masked(manifest["inputs"], inputs),
                          trace, error=detail)
            _audit_parent(parent, tool, stop.status, spent, audit_client)
            raise ResolutionFailed("hub_run_failed", status_code=stop.status, detail=_public_detail(detail))

        output = refs.resolve(manifest["output"], scope, g.positions)
        earned = await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                                    reserved_at=price_reserved_at, success=True,
                                    actual=0 if _empty_answer(output, list(output)) else None)
        body_out = {
            "run_id": run_id, "recipe": f"{tool.tool_id}@{tool.version}", "output": output,
            "usage": {"cost_micro": spent + earned, "steps_micro": spent, "price_micro": earned,
                      "steps": counted, "ms": ms_total},
            "trace": _public_trace(trace), "log": [],
        }
        await _record(tool, parent, run_id, "ok", counted, spent, ms_total,
                      masked(manifest["inputs"], inputs), trace, price=earned, output=output)
        _audit_parent(parent, tool, 200, spent + earned, audit_client)
        return _json(body_out, 200, {"X-Treg-Run-Id": run_id, "X-Treg-Steps": str(counted)}), spent + earned


    # The seller's price: one extra hold `{run}:price` on the CALLER
    # at run start, settled to the MAKER as `earned` credit on success, released on failure. Not
    # charged when the caller IS the maker (their own tool, and the publish check run), so the check
    # never costs the seller their own price.


    # The price hold closes exactly once on EVERY path. The success paths settle it themselves
    # (a second close is a no-op); anything else releases it here: a refusal, a client
    # disconnect, and a crash, which becomes a 424 with a plain name instead of a 500 with an
    # open hold.
    try:
        return await _after_reserve()
    except (CallFailure, asyncio.CancelledError):
        await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                           reserved_at=price_reserved_at, success=False, reason="hub_run_stopped")
        raise
    except Exception as exc:
        await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                           reserved_at=price_reserved_at, success=False, reason="hub_run_crashed")
        raise ResolutionFailed("hub_run_failed", status_code=424, detail={
            "error": "hub_run_crashed", "run_id": run_id, "recipe": f"{tool.tool_id}@{tool.version}",
            "kind": type(exc).__name__, "charged_micro": 0, "price_micro": 0, "trace": [],
            "message": "the run could not finish; the maker's log has the detail"}) from exc

async def _reserve_price(parent: CallContext, tool: HubTool, run_id: str, reserve_micro: int) -> int:
    """Open the price hold for `reserve_micro`: a recipe's fixed price, or a script's cap on its
    ctx.charge lines (the most the maker can earn on this run; the rest is refunded at settle). Returns
    the amount held (0 when nothing is owed). Raises ResolutionFailed 402 `hub_price_unaffordable` when the
    caller cannot afford it."""
    from ...domain import money as ledger
    caller = parent.input.caller
    if reserve_micro <= 0 or caller.org_id == tool.org_id:
        return 0  # no session and no balance row
    for retry in (True, False):
        short = None
        async with (
            reserve_admission(caller.org_id),
            money_session(session_maker()) as s,
        ):
            try:
                await ledger.reserve_in_transaction(
                    s, caller.org_id, tool.tool_id, reserve_micro, call_id=f"{run_id}:price",
                    meta={"tier": "hub_price", "tool_id": tool.tool_id, "version": tool.version,
                          "maker_org_id": tool.org_id}, tags=dict(getattr(parent.meta, "tags", {}) or {}))
            except ledger.InsufficientBalance as exc:
                await s.rollback()
                short = exc
            else:
                await s.commit()
                return reserve_micro
        # The team's allowance counter holds money the balance does not show; outside the
        # session, since giving it back takes the team's money admission itself.
        if retry:
            onto = await call_allowance.onto_balance_or_short(caller.org_id, short.required_micro)
            if onto.moved:
                continue
            shown = onto.shown_micro
        else:
            shown = await call_allowance.shown_when_short(caller.org_id)
        balance = short.balance_micro if shown is None else shown
        raise ResolutionFailed("hub_price_unaffordable", status_code=402, detail={
            "error": "insufficient_balance", "tool_id": tool.tool_id,
            "balance_micro": balance, "price_micro": reserve_micro,
            "recovery": balance_recovery(caller.org),
            "message": f"this tool can cost up to ${reserve_micro / 1e6:.6g} per run from its "
                       f"maker, before its steps; your balance is ${balance / 1e6:.4f}"})
    raise AssertionError("unreachable")


async def _close_price(tool: HubTool, run_id: str, held: int, *, success: bool, reason: str = "",
                       actual: int | None = None, payer_org_id: int | None = None,
                       reserved_at: float | None = None) -> int:
    """Settle the price to the maker (success) or give it back to the caller (failure). `actual` is
    the real price for a variable-price tool: that much is paid to the maker and the rest of the held
    amount is refunded to the caller. `None` settles the full held amount (a flat price). Returns
    what the maker earned."""
    if held <= 0:
        return 0  # no session and no balance row
    from ...domain import money as ledger
    # A positive seller payment keeps the hub lease (payer only). A failure or a zero actual
    # refunds the price hold; that balance update takes the release lease. Not both.
    operation = "hub" if success and (actual is None or actual > 0) else "release"
    async with (
        money_admission.admit(
            money_admission.require_balance_orgs([payer_org_id]), operation=operation,
            max_wait_s=hold_admission_wait_s([reserved_at])),
        money_session(session_maker()) as s,
    ):
        if success:
            earned = await ledger.settle_to_in_transaction(
                s, f"{run_id}:price", tool.org_id, actual_micro=actual,
                meta={"tool_id": tool.tool_id, "version": tool.version, "run_id": run_id})
        else:
            earned = 0
            await ledger.release_in_transaction(s, f"{run_id}:price", reason=reason or "hub_run_failed",
                                                meta={"tool_id": tool.tool_id, "run_id": run_id})
        await s.commit()
    return earned


class _StepFailed:
    def __init__(self, status: int, body: Any) -> None:
        self.status, self.body = status, body


def _reserved(running: dict, pending: dict, estimate) -> int:
    """Estimates of the units still in flight: the ceiling check must count what is already out."""
    names = list(running.values())
    return sum(estimate(pending[n][-1].spec) for n in names if pending.get(n)) if names else 0


MAX_RUN_MAX_COST_MICRO = 1_000_000_000   # $1,000: above it the header is a mistake, not a budget


def _ceiling(raw: str | None, tool_default_usd: float | None = None) -> int:
    """The run's spending ceiling: the caller's `X-Treg-Run-Max-Cost` when sent, else the tool's own
    `limits.cost_usd` (its maker knows what one run costs), else $1.00."""
    if not raw:
        if tool_default_usd:
            return int(round(float(tool_default_usd) * 1_000_000))
        return DEFAULT_RUN_MAX_COST_MICRO
    try:
        value = float(raw)
        if not math.isfinite(value) or value < 0 or value * 1_000_000 > MAX_RUN_MAX_COST_MICRO:
            raise ValueError(raw)
        return int(round(value * 1_000_000))
    except (ValueError, OverflowError):
        raise ResolutionFailed("hub_input_invalid", status_code=422, detail={
            "error": "hub_input_invalid", "field": RUN_MAX_COST_HEADER,
            "rule": "a dollar amount between 0 and 1000, e.g. 0.50"}) from None


def _no_constants(name: str):
    raise ValueError(f"{name} is not a JSON number")


def _public_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """A failure as the CALLER reads it: the same fields, the trace in its public shape."""
    return {**detail, "trace": _public_trace(detail.get("trace") or [])}


def _public_trace(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What a CALLER may read of a trace: waves, steps, outcome, status, cost, time, whose key.
    Not what each step called (the maker's recipe) and not an upstream error body (round 4 q10,
    round 5 q7). The full trace stays on the run row for the maker."""
    out = []
    for e in trace:
        if e.get("outcome") == "charged":
            out.append(dict(e))         # a ctx.charge line: the label is written for the caller
            continue
        call = str(e.get("call", ""))
        kind = "a catalog tool" if "." in call.split("/", 1)[0] else "the maker's own tool"
        out.append({k: v for k, v in e.items() if k not in ("call", "error", "path_params", "catalog_children")} | {"call": kind})
    return out


_PATH_PARAM_RE = re.compile(r"\{([^}]+)\}")


def _step_path_params(ep: dict | None, *sources: dict[str, Any] | None) -> dict[str, str] | None:
    if not ep:
        return None
    names = _PATH_PARAM_RE.findall(ep.get("path") or "")
    if not names:
        return None
    merged: dict[str, str] = {}
    for src in sources:
        if not isinstance(src, dict):
            continue
        for name in names:
            if name not in merged and src.get(name) is not None:
                v = src[name]
                merged[name] = v if isinstance(v, str) else json.dumps(v)
    return merged or None


def _entry(step: _Step, outcome: str, status: int | None, ms: int, cost: int, *, key: str | None,
           error: Any = None, path_params: dict[str, str] | None = None,
           child: CallContext | None = None) -> dict[str, Any]:
    e: dict[str, Any] = {"wave": step.wave, "name": step.name, "call": step.spec["call"],
                         "outcome": outcome, "status": status, "ms": ms, "cost_micro": cost, "key": key}
    if step.item is not None:
        e["item"] = step.item
    if error is not None:
        e["error"] = error
    if path_params:
        e["path_params"] = path_params
    if child and child.route_attempts:
        e["catalog_children"] = sorted({attempt.input.raw_rest for attempt, tier in child.route_attempts
                                        if (tier or attempt.credential_tier) != "tool"})
    return e


def _short(v: Any) -> Any:
    s = v if isinstance(v, str) else jsontext.dumps(v, default=str)
    return s[:300]


_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_SCRIPT_HEADER_DENY = frozenset({"authorization", "cookie", "host", "content-length", "transfer-encoding",
                                 "connection", "idempotency-key", "apikey"})


def _child_input(parent: CallContext, call: str, method: str, inp: dict[str, Any], as_who,
                 extra_query: dict[str, Any] | None = None,
                 extra_headers: dict[str, str] | None = None) -> CallInput:
    has_body = method in ("POST", "PUT", "PATCH")
    payload = jsontext.dumps_bytes(inp) if has_body else b""
    drop = set(_DROP_FROM_CHILD) | {k.lower().encode("latin-1") for k in (extra_headers or {})}
    headers = [(k, v) for k, v in parent.input.raw_headers if k.lower() not in drop]
    headers += [(k.lower().encode("latin-1"), v.encode("latin-1", "replace")) for k, v in (extra_headers or {}).items()
                if k.lower() != "accept-encoding"]
    headers.append((b"accept-encoding", b"identity"))
    if has_body:
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    q = (extra_query or {}) if has_body else inp
    items = tuple((k, v if isinstance(v, str) else json.dumps(v)) for k, v in q.items() if v is not None)
    return CallInput(method=method, raw_rest=call, raw_headers=tuple(headers), query_items=items,
                     raw_query=urlencode(items), body=_Bytes(payload), caller=as_who,
                     origin=parent.input.origin, client=parent.input.client,
                     options=replace(parent.input.options, idempotency_key=None, run_max_cost=None),
                     catalog_only=False, child_of=parent.call_ref)


async def _maker_snapshot(parent: CallContext, tool: HubTool):
    """The caller's snapshot re-pointed at the maker's team for the maker's own tools: same
    person, same client, the MAKER's tools and keys (unmetered, so no money follows this)."""
    caller = parent.input.caller
    if tool.org_id == caller.org_id:
        return caller
    async with session_maker() as s:
        org = await s.get(Org, tool.org_id)
    if org is None:
        raise ResolutionFailed("hub_not_runnable", status_code=404, detail={
            "error": "hub_not_runnable", "message": "the maker's team no longer exists"})
    from ..call.types import UserSnapshot
    # The maker's call log must not name the caller: the own-tool step audits as
    # "hub-caller:<caller org>", the way the scheduled check audits as "hub-check".
    # The caller's key is theirs, not the maker's: its id, name and prefix stay out of the maker's
    # log too.
    return replace(caller,
                   membership=replace(caller.membership, org_id=tool.org_id, tool_access=None,
                                      project_access=None),
                   user=UserSnapshot(id=caller.user.id, email=f"hub-caller:{caller.org_id}"),
                   api_key_id=None, api_key_name=None, api_key_prefix=None, api_key_generation=None,
                   org=replace(caller.org, id=org.id, slug=org.slug, demo=org.demo, on_gateway=org.on_gateway))


MAX_BODY_BYTES = 1_000_000   # a step's answer the runner keeps; beyond it the stream is closed


async def _read(response: UpstreamResponse) -> tuple[bytes, bool]:
    """A step's answer, at most MAX_BODY_BYTES; (bytes, truncated). The runner reads answers
    into the server's memory, so a maker's own server answering 1 GB must not become 1 GB
    here (8.1 review)."""
    chunks: list[bytes] = []
    size = 0
    truncated = False
    async for chunk in response.body_stream:
        if size + len(chunk) > MAX_BODY_BYTES:
            chunks.append(chunk[:MAX_BODY_BYTES - size])
            truncated = True
            break
        chunks.append(chunk)
        size += len(chunk)
    await response.close()
    return b"".join(chunks), truncated


def _child_cost(response: UpstreamResponse, *, catalog_step: bool) -> tuple[int, str]:
    """What treg charged for a child call and whose key served it. The X-Treg-Cost-Micro header
    is read ONLY on a catalog step, where treg's own code wrote it; on an own-tool step the
    upstream is the maker's server and could write the header itself (8.1 review), so it is
    never read: an own-tool step costs the caller nothing, by rule 1."""
    if not catalog_step:
        return 0, "team"
    raw = _header(response, "X-Treg-Cost-Micro")
    if raw is None:
        return 0, "team"
    try:
        return max(0, int(raw)), "treg"
    except ValueError:
        return 0, "treg"


def _header(response: UpstreamResponse, name: str) -> str | None:
    wanted = name.lower().encode("latin-1")
    for k, v in response.raw_headers:
        if k.lower() == wanted:
            return v.decode("latin-1")
    return None


async def _record(tool: HubTool, parent: CallContext, run_id: str, status: str, steps: int,
                  cost: int, ms: int, inputs: dict, trace: list, error: dict | None = None,
                  log: list | None = None, price: int = 0, output: dict | None = None) -> None:
    from datetime import datetime, timezone
    caller = parent.input.caller
    async with session_maker() as s:
        s.add(HubRun(run_id=run_id, tool_id=tool.tool_id, version=tool.version,
                     caller_org_id=caller.org_id, maker_org_id=tool.org_id, caller_email=caller.email,
                     status=status, steps=steps, cost_micro=cost, price_micro=price, duration_ms=ms, inputs=inputs,
                     trace=trace, log=log or [], error=error, output=output,
                     finished_at=datetime.now(timezone.utc).replace(tzinfo=None)))
        await s.commit()


def _audit_parent(parent: CallContext, tool: HubTool, status: int, charged: int, client: str) -> None:
    c = parent.input.caller
    audit.record_call(org_id=c.org_id, user_email=c.email, tool_name=tool.tool_id, method="POST",
                      path=f"/call/{tool.tool_id}", status_code=status, client=client,
                      telemetry={"call_ref": parent.call_ref, "endpoint_id": tool.tool_id,
                                 "provider": "hub", "credential_tier": "hub",
                                 "cost_charged_micro": charged})


def _json(value, status: int, headers: dict[str, str]) -> UpstreamResponse:
    body = jsontext.dumps_bytes(value, separators=(",", ":"))

    async def _one():
        yield body

    async def _closed():
        return None
    raw = [(b"content-length", str(len(body)).encode()), (b"content-type", b"application/json")]
    raw += [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    return UpstreamResponse(status, tuple(raw), _one(), _closed)


async def _run_script_road(parent, tool, inputs, ceiling, maker, catalog, own_tools,
                           upstream_client, execute_child, started, audit_client, price_held=0,
                           pricing=None, price_reserved_at=None):

    manifest = tool.manifest
    run_id = parent.call_ref
    uses = set(manifest["uses"])
    trace: list[dict[str, Any]] = []
    log: list[str] = []
    spent = 0
    counted = 0
    watched = False   # a ctx.call went to a people catalog tool
    fields = manifest["output"]["fields"]

    def estimate_for(call: str) -> int:
        target = call.split("/", 1)[0]
        if target in own_tools:
            return 0
        ep = catalog.by_id.get(call)
        cv = catalog.cost_view(ep.get("cost"), ep.get("provider")) if ep else None
        usd = (cv or {}).get("usd")
        return int(round(float(usd) * 1_000_000)) if usd else 0

    # The maker's own tools named in `uses`, with their base URLs: a full URL in ctx.call resolves
    # to `<tool>/<path>` when it starts with one of them, and is refused for any other host - the
    # sandbox never reaches a host the manifest did not name.
    bases: dict[str, str] = {}
    if own_tools:
        from ...models import Tool
        async with session_maker() as s:
            rows = (await s.execute(select(Tool.name, Tool.base_url).where(
                Tool.org_id == tool.org_id, Tool.name.in_(own_tools)))).all()
        bases = {name: (base or "").rstrip("/") for name, base in rows}

    def from_url(url: str) -> tuple[str, dict[str, str]]:
        from urllib.parse import parse_qsl, urlsplit
        for name, base in sorted(bases.items(), key=lambda kv: -len(kv[1])):
            if base and (url == base or url.startswith(base + "/") or url.startswith(base + "?")):
                rest = url[len(base):]
                u = urlsplit(rest if rest.startswith("/") else "/" + rest)
                return f"{name}{u.path}", dict(parse_qsl(u.query, keep_blank_values=True))
        raise sandbox.SandboxError("refused", f"{url!r} is not under a tool in `uses`; register the host as a tool and name it")

    async def execute(req: sandbox.CallRequest) -> dict[str, Any]:
        nonlocal spent, counted, watched
        call = req.target
        url_query: dict[str, str] = {}
        if call.startswith("http://") or call.startswith("https://"):
            call, url_query = from_url(call)
        target = call.split("/", 1)[0]
        if any(part in ("..", ".") for part in call.split("?", 1)[0].split("/")):
            raise sandbox.SandboxError("refused", "a call path may not contain `..` segments")
        if not (call in uses or (target in own_tools and "/" in call) or target in uses and target in own_tools):
            raise sandbox.SandboxError("refused", f"{call!r} is not in the manifest's `uses`")
        if target not in own_tools and call not in catalog.by_id:
            raise sandbox.SandboxError("refused", f"{call!r} is not a catalog id")
        if counted + 1 > manifest["limits"]["steps"]:
            raise sandbox.SandboxError("refused", f"the run would pass its step cap ({manifest['limits']['steps']})")
        est = estimate_for(call)
        if price_held + spent + est > ceiling:
            raise sandbox.SandboxError("refused", f"the next call would pass {RUN_MAX_COST_HEADER}")
        counted += 1
        n = counted - 1
        opts = req.opts
        ep = None if target in own_tools else catalog.by_id.get(call)
        watched = watched or call_suppression.watches(ep)
        method = str(opts.get("method") or (ep["method"] if ep else "GET")).upper()
        query = {**url_query, **(opts.get("query") if isinstance(opts.get("query"), dict) else {})}
        body = opts.get("body")
        inp = body if (isinstance(body, dict) and method in ("POST", "PUT", "PATCH")) else query
        if method in ("POST", "PUT", "PATCH") and not isinstance(inp, dict):
            inp = {}
        as_who = maker if target in own_tools else parent.input.caller
        step = _Step(name=f"call{n + 1}", spec={"call": call}, ref=f"{run_id}:s{n}", wave=n)
        # Headers a script sets on ctx.call ride to the upstream (a PostgREST `Accept-Profile`, a
        # vendor's `Accept`), minus the ones that carry identity or framing: those are treg's.
        raw_headers = opts.get("headers") if isinstance(opts.get("headers"), dict) else {}
        for k in raw_headers:
            if not _HEADER_NAME_RE.match(str(k)):
                raise sandbox.SandboxError("refused", f"header {str(k)[:40]!r}: a name of ASCII token characters")
        extra_headers = {str(k): str(v) for k, v in raw_headers.items()
                         if str(k).lower() not in _SCRIPT_HEADER_DENY and not str(k).lower().startswith("x-treg-")}
        child = CallContext(input=_child_input(parent, call, method, inp, as_who,
                                               extra_query=query if inp is not query else None,
                                               extra_headers=extra_headers),
                            call_ref=step.ref, meta=parent.meta)
        path_params = _step_path_params(ep, query, inp if isinstance(inp, dict) else None)
        t0 = time.monotonic()
        try:
            response = await execute_child(child, upstream_client)
        except asyncio.CancelledError:
            # the script's own `timeout_s` on this call: the child's compensation released its
            # hold; record the step so the run log shows what was tried, then let the cancel go on
            ms = int((time.monotonic() - t0) * 1000)
            trace.append(_entry(step, "timeout", 0, ms, 0, key=None, error=f"no answer in {ms} ms (timeout_s)",
                                path_params=path_params))
            raise
        except CallFailure as exc:
            ms = int((time.monotonic() - t0) * 1000)
            trace.append(_entry(step, "failed", exc.status_code, ms, 0, key=None, error=_short(exc.detail),
                                path_params=path_params))
            if exc.kind in _GLOBAL_REFUSALS:
                raise sandbox.SandboxError("refused", f"{exc.kind}: a refusal that applies to every call") from exc
            return {"status": exc.status_code, "headers": {}, "json": exc.detail if isinstance(exc.detail, dict) else None,
                    "text": str(exc.detail)[:4000]}
        raw, truncated = await _read(response)
        ms = int((time.monotonic() - t0) * 1000)
        charged, key = _child_cost(response, catalog_step=target not in own_tools)
        spent += charged
        ok = 200 <= response.status < 300
        try:
            doc = None if truncated else (json.loads(raw) if raw else None)
        except ValueError:
            doc = None
        trace.append(_entry(step, "ok" if ok else "failed", response.status, ms, charged, key=key,
                            error=None if ok else _short(doc if doc is not None else raw[:300].decode("utf-8", "replace")),
                            path_params=path_params, child=child))
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in response.raw_headers
                   if not k.lower().startswith(b"x-treg-")}
        # `cost_usd` is what this call charged the caller, so a script can keep its own budget: the
        # x-treg-* headers above are treg's and stay hidden, but the amount is the script's business.
        return {"status": response.status, "headers": headers, "json": doc,
                "text": raw[:MAX_TEXT].decode("utf-8", "replace"), "truncated": truncated,
                "cost_usd": charged / 1_000_000}

    data_rows = _csv_rows(tool.data) if getattr(tool, "data", None) else None
    charges: list[dict[str, Any]] = []
    charge_cap = int((pricing or {}).get("max_charge_micro") or 0)
    try:
        output = await sandbox.run_script(tool.script or "", inputs, wall_s=manifest["limits"]["wall_s"],
                                          execute=execute, log=log, data=data_rows,
                                          charges=charges, max_charge_micro=charge_cap)
    except sandbox.SandboxError as exc:
        ms_total = int((time.monotonic() - started) * 1000)
        await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                           reserved_at=price_reserved_at, success=False, reason="hub_script_failed")
        detail = {"error": "hub_script_failed", "kind": exc.kind, "message": exc.message,
                  "run_id": run_id, "recipe": f"{tool.tool_id}@{tool.version}",
                  "charged_micro": spent, "price_micro": 0, "trace": trace, "log": log}
        await _record(tool, parent, run_id, "failed", counted, spent, ms_total,
                      masked(manifest["inputs"], inputs), trace, error=detail, log=log)
        _audit_parent(parent, tool, 424, spent, audit_client)
        raise ResolutionFailed("hub_run_failed", status_code=424, detail=_public_detail(detail)) from exc
    missing = [f for f in fields if f not in output]
    ms_total = int((time.monotonic() - started) * 1000)
    if missing:
        await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                           reserved_at=price_reserved_at, success=False, reason="hub_output_invalid")
        detail = {"error": "hub_output_invalid", "missing": missing, "run_id": run_id,
                  "recipe": f"{tool.tool_id}@{tool.version}", "charged_micro": spent,
                  "price_micro": 0, "trace": trace, "log": log,
                  "message": "run(ctx) returned an object without the fields the manifest declares"}
        await _record(tool, parent, run_id, "failed", counted, spent, ms_total,
                      masked(manifest["inputs"], inputs), trace, error=detail, log=log)
        _audit_parent(parent, tool, 424, spent, audit_client)
        raise ResolutionFailed("hub_run_failed", status_code=424, detail=_public_detail(detail))
    withheld = await _withheld_output(tool, output, watched)
    if withheld is not None:
        await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                           reserved_at=price_reserved_at, success=False, reason=withheld.kind)
        trace = [{k: v for k, v in e.items() if k != "error"} for e in trace]
        detail = {"error": withheld.kind, "message": _withheld_message(withheld),
                  "run_id": run_id, "recipe": f"{tool.tool_id}@{tool.version}",
                  "charged_micro": spent, "price_micro": 0, "trace": trace, "log": []}
        await _record(tool, parent, run_id, "stopped", counted, spent, ms_total, {}, trace, error=detail)
        _audit_parent(parent, tool, withheld.status_code, spent, audit_client)
        raise ResolutionFailed("hub_run_failed", status_code=withheld.status_code, detail=_public_detail(detail),
                               retry_after_s=withheld.retry_after_s)
    # ctx.charge lines ARE the script's price: each one a trace entry the caller reads (note,
    # amount), their sum settled to the maker from the hold and the rest refunded. The sandbox kept
    # the sum under the cap the caller saw; a run that failed above never reaches here, so its
    # charges are released.
    charged_micro = sum(c["micro"] for c in charges)
    for i, c in enumerate(charges):
        trace.append({"wave": counted + i, "name": f"charge{i + 1}", "call": c["label"] or "charge",
                      "outcome": "charged", "status": None, "ms": 0, "cost_micro": c["micro"], "key": "team"})
    # An answer with every declared field empty earns no seller price, whatever the script
    # charged. Its lines stay in the trace.
    empty = _empty_answer(output, fields)
    earned = await _close_price(tool, run_id, price_held, payer_org_id=parent.input.caller.org_id,
                                reserved_at=price_reserved_at, success=True,
                                actual=0 if empty else min(charged_micro, price_held))
    body_out = {"run_id": run_id, "recipe": f"{tool.tool_id}@{tool.version}", "output": output,
                "usage": {"cost_micro": spent + earned, "steps_micro": spent, "price_micro": earned,
                          **({"charged_micro": charged_micro} if charges else {}),
                          "steps": counted, "ms": ms_total}, "trace": _public_trace(trace), "log": log}
    await _record(tool, parent, run_id, "ok", counted, spent, ms_total,
                  masked(manifest["inputs"], inputs), trace, log=log, price=earned, output=output)
    _audit_parent(parent, tool, 200, spent + earned, audit_client)
    return _json(body_out, 200, {"X-Treg-Run-Id": run_id, "X-Treg-Steps": str(counted)}), spent + earned


MAX_TEXT = 1_000_000

_WITHHELD_TEXT = ("The tool's output names a person who has asked not to have their contact details "
                  "shared through treg. treg withheld it and did not take the tool's price; the steps "
                  "that ran are charged.")


async def _withheld_output(tool: HubTool, output: Any, watched: bool) -> CallFailure | None:
    """Enforce mode: a script's final output checked against the opt-out list before its price is
    taken, since a script can build a value from parts. Any listed person stops the run, cut or
    not. With the list not trusted, a run that asked a people tool stops too; another passes."""
    if not suppression_answer.enforce_mode():
        return None
    if call_suppression.trusted_list() is None and not watched:
        return None
    try:
        checked = await suppression_answer.check_answer(
            {"id": tool.tool_id, "people_data": True}, jsontext.dumps_bytes(output),
            content_type="application/json", content_encoding="", own_key=False)
    except CallFailure as exc:
        return exc
    return suppression_answer.opted_out(own_key=False) if checked.removed else None


def _withheld_message(failure: CallFailure) -> str:
    if failure.kind == "opted_out_answer":
        return _WITHHELD_TEXT
    detail = failure.detail if isinstance(failure.detail, dict) else {}
    return str(detail.get("message") or failure.kind)


def _empty_answer(output: Any, fields: list[str]) -> bool:
    """True when every declared output field came back empty: None, "", [], {}."""
    if not isinstance(output, dict) or not fields:
        return False
    return all(output.get(f) in (None, "", [], {}) for f in fields)


def _csv_rows(text: str) -> list[dict[str, str]]:
    """The uploaded CSV as rows keyed by its header row, parsed once per run in the parent so the
    engine gets JSON, never a parser to write."""
    import csv
    import io
    reader = csv.DictReader(io.StringIO(text))
    return [dict(r) for r in reader]
