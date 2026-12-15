"""The tool hub's maker routes.

Behind TREG_HUB_ENABLED: with the flag off every route here answers 404, so the surface does not
exist until the whole hub lands. Phase 1: publish (validate + store) and read back. The check run,
versions and the run road arrive with the runner.
"""

from __future__ import annotations

from typing import Any

import json

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import case
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..application import hub as hub_app
from ..application.call.resolve import END_USER_HEADER
from ..application.call.types import CallerSnapshot, ClientInfo, Origin
from ..application.hub.runner import RUN_MAX_COST_HEADER
from ..config import get_settings
from ..domain.hub import ManifestError
from ..domain.identity.access import Caller, _require_can_register, require_member, require_superadmin
from ..infra.db import get_admin_session, get_session
from ..models import HubTool
from . import call_request
from .responses import hub as H

app = APIRouter()


def _require_hub(caller: Caller | None = None) -> None:
    """404 when the hub is off, or on but not for this caller (`TREG_HUB_TEAMS`, `TREG_HUB_USERS`): a
    reader outside both lists sees exactly what it sees with the flag off."""
    if not hub_app.enabled_for(caller.org.slug if caller is not None else None,
                               caller.email if caller is not None else None):
        raise HTTPException(status_code=404, detail="Not Found")


def _refuse_end_user(request: Request) -> None:
    refuse_end_user(END_USER_HEADER in request.headers)


def refuse_end_user(end_user: bool) -> None:
    """Publishing runs the recipe on the team's own accounts, and a test run is kept where the whole
    team reads it, so neither may be asked for in an end user's name (`end_user`)."""
    if end_user:
        raise HTTPException(status_code=422, detail={
            "error": "end_user_unsupported",
            "message": f"{END_USER_HEADER} does not work on hub tools; call a catalog tool by its id"})


class PublishIn(BaseModel):
    """The four files a maker ships, as fields. Same shape as the folder, one request."""

    model_config = ConfigDict(extra="forbid")

    manifest: dict[str, Any]
    script: str | None = Field(default=None, max_length=200_000)
    check: dict[str, Any]
    readme: str = Field(min_length=1, max_length=4000)
    data: str | None = Field(default=None, max_length=50_000_000)   # data.csv, read by the script as ctx.data


async def publish(body: PublishIn, caller: Caller, db: AsyncSession, *, origin: Origin, app: Any,
                  tool_id: str | None = None) -> dict:
    """`POST /hub/tools`'s answer, or `PUT /hub/tools/{tool_id}`'s with `tool_id`, for `caller`
    asking from `origin`, as whom the check runs on the running `app` (`hub_app.run_check`).
    Raises the routes' `HTTPException`."""
    if tool_id is not None:
        base, _ = hub_app.split_id(tool_id)
        if isinstance(body.manifest, dict) and body.manifest.get("name") != base.split(".", 1)[-1]:
            raise HTTPException(status_code=422, detail={
                "error": "manifest_invalid", "field": "name",
                "rule": f"must be {base.split('.', 1)[-1]!r} to update {base!r}"})
    return await _publish(body, caller, db, origin=origin, app=app, must_exist=tool_id is not None)


def _check_call(maker: CallerSnapshot, origin: Origin, app: Any) -> hub_app.CheckCall:
    """A check run's call on `app`'s call road, as `maker` from `origin`, attributed to `hub-check`
    and capped at $5 (`RUN_MAX_COST_HEADER`)."""
    async def call(rest: str, inputs: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        from .. import mcp_calls   # mcp_calls imports routers.call, which imports the hub's runner
        request = mcp_calls.REQUESTS.build_request("POST", f"/call/{rest}", json=inputs,
                                                   headers={RUN_MAX_COST_HEADER: "5.00"})
        response = (await mcp_calls.call_as(request, maker, client=ClientInfo(name="hub-check"),
                                            origin=origin, app=app)).response
        try:
            body = response.json()
        except ValueError:
            body = {"text": response.text[:600]}
        return response.status_code, body, dict(response.headers)
    return call


async def _publish(body: PublishIn, caller: Caller, db: AsyncSession, *, origin: Origin, app: Any,
                   must_exist: bool) -> dict:
    _require_hub(caller)
    maker = CallerSnapshot.capture(caller)
    _require_can_register(caller)
    if must_exist:
        name = body.manifest.get("name") if isinstance(body.manifest, dict) else None
        exists = (await db.execute(select(HubTool.id).where(
            HubTool.org_id == caller.org_id, HubTool.name == name).limit(1))).scalar_one_or_none()
        if exists is None:
            raise HTTPException(status_code=404, detail=f"your team has no hub tool named {name!r}; POST /hub/tools creates one")
    # A team whose name reads as treg, as official, or as a catalog provider publishes only by a
    # superadmin: its tools would pass for ours or theirs. Teams made before
    # the name rule keep their name; this stops their tools.
    from ..application.signup import reserved_team_names
    from ..domain.governance.teams import reserved_reason
    why = reserved_reason(caller.org.slug, reserved_team_names()) or reserved_reason(caller.org.name, reserved_team_names())
    if why and not caller.user.is_superadmin:
        raise HTTPException(status_code=403, detail={"error": "team_name_reserved", "rule": why +
                            "; rename the team (treg org rename) before publishing a hub tool"})
    # The serving version's price before this publish: a new version's recipe.json replaces it, which
    # would silently undo a `treg hub price`.
    name = body.manifest.get("name") if isinstance(body.manifest, dict) else None
    before = (await db.execute(select(HubTool).where(
        HubTool.org_id == caller.org_id, HubTool.name == name, HubTool.status == "live")
        .order_by(HubTool.version.desc()).limit(1))).scalars().first() if name else None
    before_label = hub_app.price_label(before.manifest) if before is not None else None
    try:
        published = await hub_app.publish(
            db, org=caller.org, maker_email=caller.email,
            manifest=body.manifest, script=body.script, check=body.check, readme=body.readme,
            data=body.data,
        )
    except ManifestError as exc:
        raise HTTPException(status_code=422, detail={
            "error": "manifest_invalid", "field": exc.field, "rule": exc.rule,
        }) from None
    # The row must be visible to the check run's own request before it starts: commit first.
    await db.commit()
    row = (await db.execute(select(HubTool).where(
        HubTool.tool_id == published.tool_id, HubTool.version == published.version))).scalars().one()
    # Non-negotiable 3: no database connection is held while the check's upstream calls run.
    # The select above autobegan a transaction; end it (objects stay usable: expire_on_commit=False).
    await db.commit()
    verdict = await hub_app.run_check(db, row, call=_check_call(maker, origin, app))
    await db.commit()
    out = {"tool_id": published.tool_id, "version": published.version, "status": row.status,
           "kind": published.kind, "check": verdict}
    after_label = hub_app.price_label(row.manifest)
    if before_label is not None and before_label != after_label:
        out["price_note"] = (f"this version's price comes from recipe.json: {before_label} -> {after_label}. "
                             "A price set with `treg hub price` does not carry over to a new version.")
    if row.status == "live":
        out["call"] = f"POST /call/{published.tool_id}"
        out["page"] = f"{get_settings().public_url.rstrip('/')}/hub/{published.tool_id}"
    elif row.status == "review":
        # Say what callers get NOW: with every approved version retired, nothing.
        serving = (await db.execute(select(HubTool.version).where(
            HubTool.tool_id == published.tool_id, HubTool.status == "live").order_by(HubTool.version.desc()).limit(1))).scalar_one_or_none()
        now = (f"callers keep version {serving} until this one is approved" if serving is not None
               else "no version serves callers until this one is approved")
        out["message"] = (f"passed its check and waits for treg's review: treg approved {published.tool_id} "
                          f"before, so {now}. Try it yourself with POST /call/{published.tool_id}@{published.version}.")
    return out


@app.post("/hub/tools", status_code=201, response_model=H.HubPublished, response_model_exclude_unset=True)
async def publish_hub_tool(
    body: PublishIn, request: Request, caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Create (or add a version to) a hub tool: validate the four files, store the version, run
    check.json once for real on the maker's balance. Live on pass; `failed` with the reason on
    fail — the version is kept so the maker can read what happened."""
    _refuse_end_user(request)
    return await publish(body, caller, db, origin=call_request.origin(request), app=request.app)


@app.put("/hub/tools/{tool_id}", response_model=H.HubPublished, response_model_exclude_unset=True)
async def update_hub_tool(
    tool_id: str, body: PublishIn, request: Request, caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """A new version of an existing tool of yours (the same body as POST). The newest live
    version serves by default; `<id>@N` pins an older one for 30 days after a newer one lands."""
    _refuse_end_user(request)
    return await publish(body, caller, db, origin=call_request.origin(request), app=request.app, tool_id=tool_id)


@app.get("/hub/tools/mine", response_model=list[H.MyHubToolVersion], response_model_exclude_unset=True)
async def my_hub_tools(
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> list[dict]:
    """Every version of the team's tools, newest first, each with its derived health and the
    tool's last-30-day numbers (runs by others, earned) so the dashboard list needs one call."""
    _require_hub(caller)
    return await hub_app.mine(db, caller)


@app.get("/hub/runs/{run_id}", response_model=H.HubRunView, response_model_exclude_unset=True)
async def hub_run(
    run_id: str, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """One finished run. The CALLER's team sees what it paid, the inputs, the trace and the
    output. The MAKER's team sees the run of its tool: inputs (secret inputs masked), the trace,
    the script's log lines and the failure's error body, never the caller's identity or the
    output. Anyone else: 404."""
    _require_hub(caller)
    from ..application.hub import health as hub_health
    from ..models import HubRun
    row = (await db.execute(select(HubRun).where(HubRun.run_id == run_id))).scalars().first()
    if row is None:
        raise HTTPException(status_code=404, detail="no such run")
    is_caller = row.caller_org_id == caller.org_id
    is_maker = row.maker_org_id == caller.org_id
    if not (is_caller or is_maker):
        raise HTTPException(status_code=404, detail="no such run")
    out = {"run_id": row.run_id, "tool_id": row.tool_id, "version": row.version, "status": row.status,
           "started_at": row.started_at.isoformat(), "finished_at": row.finished_at.isoformat() if row.finished_at else None,
           "duration_ms": row.duration_ms, "steps": row.steps, "inputs": row.inputs, "trace": row.trace,
           "usage": {"cost_micro": row.cost_micro + row.price_micro, "steps_micro": row.cost_micro,
                     "price_micro": row.price_micro},
           "you_are": "caller" if is_caller else "maker",
           "kind": ("scheduled check" if row.caller_email == hub_health.CHECK_EMAIL else
                    "maker's run" if row.caller_org_id == row.maker_org_id else "caller's run")}
    if is_caller:
        out["output"] = row.output
        out["caller_email"] = row.caller_email
        # the caller never reads an upstream error body: strip it from every trace entry
        out["trace"] = [{k: v for k, v in s.items() if k != "error"} for s in (row.trace or [])]
        if row.error:
            e = dict(row.error)
            # a caller sees the failing step's name, status and the tool's own name, never the
            # upstream error body; the maker reads the full error in their log
            e.pop("log", None)
            for s in e.get("trace", []) or []:
                s.pop("error", None)
            out["error"] = e
    if is_maker:
        out["trace"] = row.trace
        out["log"] = row.log
        out["error"] = row.error
    return out


@app.get("/hub/tools/{tool_id}", response_model=H.HubToolVersion, response_model_exclude_unset=True)
async def get_hub_tool(
    tool_id: str, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """One version, the newest unless the id carries `@N`. Any status: the maker sees their own
    unchecked and failed versions; other teams see only live ones (the public page is phase 7)."""
    _require_hub(caller)
    base, pin = hub_app.split_id(tool_id)
    q = select(HubTool).where(HubTool.tool_id == base)
    if pin is not None:
        q = q.where(HubTool.version == pin)
    row = (await db.execute(q.order_by(HubTool.version.desc()).limit(1))).scalars().first()
    if row is None or (row.org_id != caller.org_id and row.status != "live"):
        raise HTTPException(status_code=404, detail=f"no hub tool {tool_id!r}")
    out = hub_app.view(row, (await hub_app.listings_of(db, [base])).get(base))
    if row.org_id != caller.org_id:
        out.pop("listing")                       # the request and the admin's reason are the maker's
    if row.org_id == caller.org_id:
        out["script"] = row.script
        out["check"] = row.check
        out["readme"] = row.readme
    else:
        # another team reads the public contract only: not the maker's tools, not who
        # published, not the check's trace
        for k in ("uses", "created_by", "check_result"):
            out.pop(k, None)
        out["made_of"] = len(row.manifest.get("uses", []))
        out["readme"] = row.readme
    return out


class RunIn(PublishIn):
    """A dry run of a folder: the four files plus the inputs. Nothing is stored; every step is
    real and charged to the maker (`treg hub run .`)."""

    inputs: dict[str, Any] = Field(default_factory=dict)


@app.post("/hub/run")
async def run_hub_folder(
    body: RunIn, request: Request, caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> Response:
    _require_hub(caller)
    _refuse_end_user(request)
    _require_can_register(caller)
    from ..application.call.service import create_call_context, execute_call
    from ..application.call.types import CallFailure, CallInput, CallerSnapshot
    from ..application.hub import limits as hub_limits
    from ..application.hub import runner as hub_runner
    from . import call_request
    from .call import AnswerResponse, _translate_call_failure

    try:
        row = await hub_app.transient(db, org=caller.org, maker_email=caller.email,
                                      manifest=body.manifest, script=body.script,
                                      check=body.check, readme=body.readme, data=body.data)
    except ManifestError as exc:
        raise HTTPException(status_code=422, detail={
            "error": "manifest_invalid", "field": exc.field, "rule": exc.rule}) from None
    payload = json.dumps(body.inputs).encode()
    relayed, client, options = call_request.split(
        (k, v) for k, v in request.headers.raw if k.lower() not in (b"content-length", b"content-type"))
    call_input = CallInput(
        method="POST", raw_rest=f"{row.tool_id}@0", raw_headers=relayed,
        query_items=(), raw_query="", body=_Bytes(payload),
        caller=CallerSnapshot.capture(caller), origin=call_request.origin(request), client=client,
        options=options, catalog_only=False)
    context = create_call_context(call_input)
    await db.commit()
    try:
        with hub_limits.slot(caller.org_id):
            response, charged = await hub_runner.run_hub_tool(
                context, row, payload, request.app.state.http, execute_call,
                audit_client="hub-run")
    except hub_limits.TeamBusy as busy:
        raise HTTPException(status_code=429, detail={
            "error": "hub_busy", "active": busy.active, "max": hub_limits.MAX_RUNS_PER_TEAM,
            "retry_after_s": hub_limits.RETRY_AFTER_S}) from None
    except CallFailure as exc:
        raise _translate_call_failure(exc) from exc
    out = AnswerResponse(response)
    out.headers["X-Treg-Cost-Micro"] = str(charged)
    out.headers["X-Treg-Call-Id"] = context.call_ref
    return out


class _Bytes:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def stream(self):
        yield self._data

    async def read(self) -> bytes:
        return self._data


@app.get("/hub/tools/{tool_id}/earnings", response_model=H.HubEarnings,
         responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}}})
async def hub_tool_earnings(
    tool_id: str, days: int = 90, format: str = "json",
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> Response:
    """The seller's view: per day, runs,
    successes, failures and what was earned, for one of the team's tools. Counts and amounts only;
    never who called. `format=csv` for a download."""
    _require_hub(caller)
    from datetime import timedelta
    from sqlalchemy import func
    from ..application.hub import health as hub_health
    from ..models import HubRun
    from ..timeutil import utcnow_naive
    base, _ = hub_app.split_id(tool_id)
    owned = (await db.execute(select(HubTool.id).where(
        HubTool.tool_id == base, HubTool.org_id == caller.org_id).limit(1))).scalar_one_or_none()
    if owned is None:
        raise HTTPException(status_code=404, detail=f"your team has no hub tool {base!r}")
    days = max(1, min(days, 365))
    since = utcnow_naive() - timedelta(days=days)
    day = func.date(HubRun.started_at)
    rows = (await db.execute(
        select(day.label("day"), func.count(HubRun.id),
               func.sum(case((HubRun.status == "ok", 1), else_=0)),
               func.sum(case((HubRun.status != "ok", 1), else_=0)),
               func.coalesce(func.sum(HubRun.price_micro), 0))
        # Sales only: the maker's own runs (the publish check, their own tests) carry no price and
        # would inflate the run count of a view that answers "what did this tool sell".
        .where(HubRun.tool_id == base, HubRun.maker_org_id == caller.org_id,
               HubRun.caller_org_id != caller.org_id,
               HubRun.started_at >= since, HubRun.version > 0, hub_health.counts_as_run())
        .group_by(day).order_by(day.desc()))).all()
    # avg_price_micro: what one successful run earned on average (earned / ok). With a variable
    # price (a script's ctx.charge lines) this is how the maker sees where the price lands.
    # 0 on a day with no successful run.
    table = [{"day": str(d), "runs": int(n), "ok": int(ok or 0), "failed": int(bad or 0),
              "earned_micro": int(earned),
              "avg_price_micro": int(round(int(earned) / int(ok))) if int(ok or 0) else 0}
             for d, n, ok, bad, earned in rows]
    total = sum(r["earned_micro"] for r in table)
    total_ok = sum(r["ok"] for r in table)
    if format == "csv":
        lines = ["day,runs,ok,failed,earned_usd,avg_price_usd"] + [
            f"{r['day']},{r['runs']},{r['ok']},{r['failed']},{r['earned_micro'] / 1e6:.6f},"
            f"{r['avg_price_micro'] / 1e6:.6f}" for r in table]
        return Response("\n".join(lines) + "\n", media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{base}-earnings.csv"'})
    return JSONResponse({"tool_id": base, "days": days, "earned_micro": total,
                         "runs": sum(r["runs"] for r in table),
                         "avg_price_micro": int(round(total / total_ok)) if total_ok else 0,
                         "by_day": table})


@app.delete("/hub/tools/{tool_id}", response_model=H.HubRetired)
async def retire_hub_tool(
    tool_id: str, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Retire every version of one of your team's tools: off the call road at once, the rows kept
    (earnings and run history stay readable)."""
    _require_hub(caller)
    _require_can_register(caller)
    base, _ = hub_app.split_id(tool_id)
    n = await hub_app.retire(db, org_id=caller.org_id, tool_id=base)
    if n == 0:
        raise HTTPException(status_code=404, detail=f"your team has no live hub tool {base!r}")
    await db.commit()
    return {"tool_id": base, "status": "retired", "versions": n}


class PriceIn(BaseModel):
    """One PATCH, three knobs of the newest live version, none bumps the version: the seller's
    price, and the two distribution switches. At least one."""
    model_config = ConfigDict(extra="forbid")
    price_usd: float | None = None
    listed: bool | None = None
    public_log: bool | None = None


@app.patch("/hub/tools/{tool_id}", response_model=H.HubSettingsChanged, response_model_exclude_unset=True)
async def set_hub_tool_price(
    tool_id: str, body: PriceIn, caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Change the seller's price and/or the listing switches of the newest live version; applies
    to later runs, no version bump. The reply carries exactly the fields that were set."""
    _require_hub(caller)
    _require_can_register(caller)
    if body.price_usd is None and body.listed is None and body.public_log is None:
        raise HTTPException(status_code=422, detail={"error": "manifest_invalid", "field": "body",
                                                     "rule": "give price_usd, listed or public_log"})
    base, _ = hub_app.split_id(tool_id)
    row = None
    try:
        if body.price_usd is not None:
            row = await hub_app.set_price(db, org_id=caller.org_id, tool_id=base, price_usd=body.price_usd)
        if body.listed is not None or body.public_log is not None:
            row = await hub_app.set_flags(db, org_id=caller.org_id, tool_id=base, maker_email=caller.email,
                                          listed=body.listed, public_log=body.public_log)
    except ManifestError as exc:
        raise HTTPException(status_code=422, detail={"error": "manifest_invalid", "field": exc.field, "rule": exc.rule}) from None
    if row is None:
        raise HTTPException(status_code=404, detail=f"your team has no live hub tool {base!r}")
    await db.commit()
    out: dict = {"tool_id": base, "version": row.version}
    if body.price_usd is not None:
        out["pricing"] = hub_app.stored_pricing({"price_usd": row.price_micro / 1_000_000, **row.manifest})
        out["price_label"] = hub_app.price_label(row.manifest)
        pending = (await hub_app.listings_of(db, [base])).get(base)
        if pending is not None and pending.pending_pricing:
            out["pending_price_usd"] = pending.pending_pricing["price_usd"]
            out["message"] = "the tool is listed, so the new price waits for treg's review; the price above serves until then"
    if body.listed is not None:
        out.update(hub_app.listing_view((await hub_app.listings_of(db, [base])).get(base)))
    if body.public_log is not None:
        out["public_log"] = bool(row.public_log)
    return out


@app.get("/hub/tools/{tool_id}/health", response_model=H.HubToolHealth)
async def hub_tool_health(
    tool_id: str, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """The maker's health view: the derived state, the last check, and the last runs."""
    _require_hub(caller)
    from ..application.hub import health as hub_health
    from ..models import HubRun
    base, pin = hub_app.split_id(tool_id)
    q = select(HubTool).where(HubTool.tool_id == base, HubTool.org_id == caller.org_id)
    if pin is not None:
        q = q.where(HubTool.version == pin)
    row = (await db.execute(q.order_by(HubTool.version.desc()).limit(1))).scalars().first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"your team has no hub tool {base!r}")
    h = await hub_health.health_of(db, row.tool_id, row.version, row.check_result)
    runs = (await db.execute(select(HubRun).where(HubRun.tool_id == row.tool_id, HubRun.version == row.version)
                             .order_by(HubRun.started_at.desc()).limit(20))).scalars().all()
    return {"tool_id": row.tool_id, "version": row.version, "status": row.status,
            "health": h.state, "fails_in_a_row": h.fails_in_a_row, "last_run_at": h.last_run_at,
            "last_check": row.check_result,
            "runs": [{"run_id": r.run_id, "at": r.started_at.isoformat(), "status": r.status,
                      "kind": "scheduled check" if r.caller_email == hub_health.CHECK_EMAIL else
                              ("maker's run" if r.caller_org_id == r.maker_org_id else "caller's run"),
                      "steps": r.steps, "cost_micro": r.cost_micro, "price_micro": r.price_micro,
                      "ms": r.duration_ms, "error": (r.error or {}).get("error") if r.error else None}
                     for r in runs]}


# Listing review: a maker's `treg hub list` is a request;
# a superadmin approves or rejects it here. Only an approved tool is in catalog search.

class ListingDecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(pattern="^(approve|reject)$")
    reason: str = Field(default="", max_length=500)
    # On approve: the catalog job it sits beside. Omitted = the one its manifest proposes; "" = none.
    capability: str | None = Field(default=None, max_length=200)


@app.get("/admin/hub/listings", response_model=list[H.HubListingRequest], response_model_exclude_unset=True)
async def admin_hub_listings(
    state: str = "requested", admin: str = Depends(require_superadmin),
    db: AsyncSession = Depends(get_admin_session),
) -> list[dict]:
    """The review queue: listing requests in `state` (requested | approved | rejected), oldest first."""
    if not hub_app.enabled() or state not in ("requested", "approved", "rejected"):
        raise HTTPException(status_code=404, detail="Not Found")
    return await hub_app.pending_listings(db, state)


@app.post("/admin/hub/listings/{tool_id}", response_model=H.HubListingDecision, response_model_exclude_unset=True)
async def admin_hub_listing_decide(
    tool_id: str, body: ListingDecisionIn, admin: str = Depends(require_superadmin),
    db: AsyncSession = Depends(get_admin_session),
) -> dict:
    """Approve (the tool enters search, beside the providers of its capability) or reject (it leaves
    search; the maker reads the reason). A rejection needs a reason: the maker has to know what to fix."""
    if not hub_app.enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    if body.decision == "reject" and not body.reason.strip():
        raise HTTPException(status_code=422, detail={"error": "reason_required",
                                                     "rule": "say why, in words the maker can act on"})
    try:
        lst = await hub_app.decide_listing(db, tool_id=tool_id, approve=body.decision == "approve",
                                           reason=body.reason, admin_email=admin, capability=body.capability)
    except ManifestError as exc:
        raise HTTPException(status_code=422, detail={"error": "capability_invalid", "field": exc.field, "rule": exc.rule}) from None
    if lst is None:
        raise HTTPException(status_code=404, detail=f"no listing request for {tool_id!r}")
    await db.commit()
    return {"tool_id": tool_id, **hub_app.listing_view(lst)}


# Updates to an approved tool: a new version or a price change waits here. Approve makes
# it serve everyone; reject keeps the approved one and tells the maker why.

class UpdateDecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(pattern="^(approve|reject)$")
    reason: str = Field(default="", max_length=500)


@app.get("/admin/hub/updates", response_model=list[H.HubPendingUpdate])
async def admin_hub_updates(
    admin: str = Depends(require_superadmin), db: AsyncSession = Depends(get_admin_session),
) -> list[dict]:
    """The update queue: each approved tool with a version or a price waiting, what serves now
    beside what would replace it."""
    if not hub_app.enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    return await hub_app.pending_updates(db)


@app.post("/admin/hub/updates/{tool_id}", response_model=H.HubListingDecision, response_model_exclude_unset=True)
async def admin_hub_update_decide(
    tool_id: str, body: UpdateDecisionIn, admin: str = Depends(require_superadmin),
    db: AsyncSession = Depends(get_admin_session),
) -> dict:
    if not hub_app.enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    if body.decision == "reject" and not body.reason.strip():
        raise HTTPException(status_code=422, detail={"error": "reason_required",
                                                     "rule": "say why, in words the maker can act on"})
    lst = await hub_app.decide_update(db, tool_id=tool_id, approve=body.decision == "approve",
                                      reason=body.reason, admin_email=admin)
    if lst is None:
        raise HTTPException(status_code=404, detail=f"no update waiting for {tool_id!r}")
    await db.commit()
    return {"tool_id": tool_id, **hub_app.listing_view(lst)}
