"""`treg-worker` — the scheduled, server-side maintainer commands (the `worker` profile).

    treg-worker capacity sweep [--only provider,...] [--json]
    treg-worker overflow sync [--live]          # seed (+ live aggregator catalogs) → overflow_route
    treg-worker overflow verify [--all] [--max-usd 0.02]   # weekly re-verify of enabled routes
    treg-worker idempotency prune [--dry-run]       # expired completed replay answers
    treg-worker archive retain [--dry-run]           # delete archive questions no one asked for in N days
    treg-worker archive call-objects [--max-seconds 600]   # upload and delete the call objects still to do (every few minutes)
    treg-worker archive check-call-objects --endpoint ID [--since T] [--until T] [--limit 1000]   # compare calls with their objects (read-only)
    treg-worker asynctasks settle [--limit 50]       # complete deferred metered-call holds
    treg-worker agentpay reconcile [--limit 50]      # resolve agent payments whose settlement went unanswered
    treg-worker agentpay stripe-address --network tempo|base   # one-time setup for settlement `stripe`
    treg-worker web-arena collect                    # fold new calls into the Web Arena provider totals
    treg-worker catalog stats [--max-rows 500000]    # fold new audit rows into per-day endpoint stats
    treg-worker catalog refusals                     # what counting provider 429s would change in reliability (read-only)
    treg-worker billing autotopup-blocked [--min-refusals 20]   # paying teams their own auto top-up refuses (hourly)
    treg-worker lifecycle free-credit-used-up [--limit 200] [--lookback-hours 3]   # owners of unpaid teams out of free credit (hourly)
    treg-worker lifecycle balance-refused [--dry-run]   # owners of refused teams with a saved card and auto top-up off (hourly)
    treg-worker lifecycle second-day [--dry-run]     # owners whose team called on one day, two days ago (every 5 minutes)
    treg-worker lifecycle second-day-results         # who called again in the 7 days after: emailed against not emailed
    treg-worker spend rollup [--max-rows 50000]      # fold new ledger settles into per-key daily spend
    treg-worker usage rollup [--max-rows 500000]     # fold new audit rows into per-member daily call counts
    treg-worker usage keep-last-seen [--on-primary]  # keep the last activity of members and teams idle since before that
    treg-worker tagspend rollup [--max-days 40]      # roll closed days of settled tag spend into per-tag daily sums
    treg-worker db long-queries [--min-seconds 120]  # statements and transactions still open on the database (every minute)
    treg-worker showcase activity                    # add new calls to the /showcase activity rows (hourly)
    treg-worker rankings refresh                     # rebuild the public /rankings boards from the day stats (hourly)
    treg-worker media sweep                          # delete public pictures nothing uses any more (daily)
    treg-worker reviews judge [--max-seconds 600]    # Jev: new review reasons' privacy and codes (hourly)
    treg-worker reviews body-pilot [--sample 200]    # dry run: code negative reviews with the answer in view
    treg-worker reviews body-audit --pairs ID:R=B,...  # Claude blind-checks the pilot's changed codes
    treg-worker jev xboost [--posts 60] [--min-likes 150]   # the /jev launch-radar demo: X posts <24h -> jev
    treg-worker admin purge-evidence [--batch-size 5000]  # blank expired error evidence past 14-day retention
    treg-worker admin purge-ad-clicks                      # delete email-to-click stash rows past 90 days
    treg-worker admin erase-archive --org <id>             # erase what an opted-out team stored in the archive
    treg-worker admin find-call-data --org <id> [--days 30] < values  # a team's calls carrying given values
    treg-worker admin erase-call-data --org <id> --call <id>... [--execute <fp>]  # erase those calls' stored data
    treg-worker admin revoke-refund <payment_intent>       # revoke a refunded top-up's unspent credit now
    treg-worker admin card-sync --org <id> [--org <id>] [--apply]  # adopt a newer portal card treg missed
    treg-worker admin reencrypt-credentials [--dry-run]    # re-seal stored Fernet credentials under KMS
    treg-worker admin rotate-fernet [--dry-run]            # re-encrypt Fernet payloads under the first key
    treg-worker admin erase-archive --org <id> --dry-run   # count what that would remove; delete nothing
    treg-worker admin erase-archive --org <id> --include-sole-public  # also public answers only that team paid for
    treg-worker enterprise reconcile [--org <id>]          # repair missed Directory Sync removals
    treg-worker enterprise cleanup [--org <id>]            # remove WorkOS setup after paid SSO ends
    treg-worker enterprise purge-audit [--days 400]        # delete expired SSO audit evidence

Not the light `treg` CLI: these need the server extra (DB, platform keys in the env) and make
outbound calls to third parties, so they run as Render cron jobs with the server's env — never as
dataplane lifespan work (refactor plan §2.2). The worker never originates a money movement. It may
complete a hold opened by the request path, settling or releasing it with full call and org attribution,
and it may complete an agent payment the request path verified but could not confirm: the `topup` for
a transfer the chain shows landed, under the same reference the request would have used.

The audit-table analytics commands exist so that no web process walks `callrecord` next to the money path:
each is a bounded incremental pass over the audit table that a cron repeats, and the request path
reads only what they published.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys


def _need_server() -> None:
    try:
        import sqlalchemy  # noqa: F401
    except ImportError as exc:  # a base install has no DB stack
        print("treg-worker needs the server extra: pip install 'treg[server]'", file=sys.stderr)
        raise SystemExit(2) from exc


async def _capacity_sweep(args) -> int:
    from .infra.db import session_maker, verify_db
    from .domain.capacity.sweep import run_sweep

    await verify_db()
    only = {p.strip() for p in (args.only or "").split(",") if p.strip()} or None
    async with session_maker() as db:
        result = await run_sweep(db, only=only)
    if args.json:
        print(json.dumps({p: s.to_json() for p, s in result.states.items()}, indent=2))
    else:
        print(f"{'provider':<22}{'remaining':>14}  unit / state")
        for p, s in result.states.items():
            rem = "—" if s.remaining is None else f"{s.remaining:,.2f}"
            print(f"{p:<22}{rem:>14}  {s.unit} · {s.health}" + (f" · {s.note}" if s.note else ""))
        if result.unknown_policies:
            print(f"\nunclassified policies (capacity_type/funding_mode = unknown): "
                  f"{', '.join(result.unknown_policies)}", file=sys.stderr)
    return 0


def _our_endpoints() -> list[dict]:
    from . import oauth_providers
    from .domain.catalog import store as catalog_store
    cat = catalog_store.load()
    out = []
    for ep in cat.endpoints:
        prov = oauth_providers.get(ep["provider"])
        if prov is None or not prov.base_url:
            continue
        out.append({"endpoint_id": ep["id"], "provider": ep["provider"],
                    "method": (ep.get("method") or "GET").upper(), "path": ep["path"],
                    "base_url": prov.base_url})
    return out


async def _overflow_sync(args) -> int:
    from .config import get_settings
    from .infra.db import session_maker, verify_db
    from .domain.capacity import routes as R
    from .domain.catalog import store as catalog_store

    await verify_db()
    candidates = R.load_seed()
    if args.live:
        import httpx
        from .infra.upstream.aggregators import catalogs
        s = get_settings()
        async with httpx.AsyncClient(timeout=60) as c:
            orth = await catalogs.orthogonal_apis(c, s.overflow_key_orthogonal) if s.overflow_key_orthogonal else []
        seeded = {(x["endpoint_id"], x["aggregator"]): x for x in candidates}
        for row in R.match_catalogs(_our_endpoints(), orthogonal_apis=orth):
            key = (row["endpoint_id"], row["aggregator"])
            if key in seeded:
                seeded[key].update({k: row[k] for k in ("agg_slug", "agg_path", "agg_price_usd") if row.get(k) is not None})
            else:
                seeded[key] = {**row, "matched_at": None, "verified_at": None}
        candidates = list(seeded.values())
    async with session_maker() as db:
        result = await R.apply_sync(db, candidates, catalog=catalog_store.load())
        await db.commit()
    print(f"overflow routes: {result.rows} rows, {result.enabled} enabled")
    for reason, n in sorted(result.disabled.items(), key=lambda kv: -kv[1]):
        print(f"  disabled · {reason}: {n}")
    return 0


RENEW_MAX_USD = 1.00
"""Per-route price cap for RENEWING a route that is enabled or was stamped before. The 2¢ default
`--max-usd` is a discovery cap for never-verified pairs under `--all`; held to it, a scheduled run
skips every stamped route priced above 2¢, and those decay off with no run ever able to bring them
back."""
VERIFY_BUDGET_USD = 15.00
"""What one verify run may spend in total (relay fee + direct comparison), whatever the caps say."""


def _verify_plan(rows, *, all_rows: bool, only: set[str] | None, max_usd: float,
                 renew_max_usd: float) -> list[tuple[object, float]]:
    """Which routes this run visits, in order, each with the price cap it is held to. Renewals
    (enabled or previously stamped) come first, oldest stamp first, so the route nearest its 7-day
    decay is reached before the budget is; never-verified pairs follow only under `--all`."""
    renew, discover = [], []
    for r in rows:
        if only and r.provider not in only:
            continue
        if r.enabled or r.last_verified_at:
            renew.append(r)
        elif all_rows:
            discover.append(r)
    renew.sort(key=lambda r: (r.last_verified_at is not None, r.last_verified_at or 0, r.endpoint_id))
    discover.sort(key=lambda r: r.endpoint_id)
    return [(r, renew_max_usd) for r in renew] + [(r, max_usd) for r in discover]


async def _overflow_verify(args) -> int:
    import httpx
    from sqlalchemy import select
    from .config import get_settings, platform_setting_name
    from . import oauth_providers
    from .infra.db import session_maker, verify_db
    from .domain.capacity import verify as V
    from .domain.catalog import store as catalog_store
    from .models import OverflowRoute
    from .timeutil import utcnow_naive

    await verify_db()
    s = get_settings()
    cat = catalog_store.load()
    by_id = cat.by_id
    async with session_maker() as db:
        rows = (await db.execute(select(OverflowRoute))).scalars().all()
    only = {p.strip() for p in (getattr(args, "only", None) or "").split(",") if p.strip()}
    renew_max_usd = getattr(args, "renew_max_usd", RENEW_MAX_USD)
    budget_usd = getattr(args, "budget_usd", VERIFY_BUDGET_USD)
    todo = _verify_plan(rows, all_rows=args.all, only=only or None,
                        max_usd=args.max_usd, renew_max_usd=renew_max_usd)
    keys = {"orthogonal": s.overflow_key_orthogonal, "monid": s.overflow_key_monid}
    tally = {"passed": 0, "failed": 0, "aggregator": 0, "inconclusive": 0}
    skipped, over_budget, spent_usd, key_failures = 0, 0, 0.0, []
    # One SHORT transaction per route. A single session held open across every network round-trip
    # autoflushes each row's UPDATE on the next `db.get`, and the row locks pile up until a lock
    # timeout kills the run.
    async with httpx.AsyncClient(timeout=60) as c:
        for r, cap in todo:
            ep = by_id.get(r.endpoint_id)
            key = keys.get(r.aggregator)
            tr = (ep or {}).get("test_request")
            usd = (r.agg_price_micro or 0) / 1e6
            if not ep or not key or not tr or usd > cap:
                skipped += 1
                continue
            direct = None
            prov = oauth_providers.get(ep["provider"])
            pkey = getattr(s, platform_setting_name(ep["provider"]), "")
            # The run budget bounds what one run may spend: the relay's fee plus, when we hold the
            # vendor key, the direct comparison at the same list price. A route that does not fit
            # is skipped, not the rest of the run - a cheaper route further down may still fit.
            est_usd = usd * (2 if prov is not None and pkey else 1)
            if spent_usd + est_usd > budget_usd:
                over_budget += 1
                continue
            spent_usd += est_usd
            hdrs = {}
            if prov is not None and pkey:
                url = prov.base_url.rstrip("/") + "/" + ep["path"].lstrip("/")
                for k, v in (tr.get("pathParams") or {}).items():
                    url = url.replace("{" + k + "}", str(v))
                q = {k: str(v) for k, v in (tr.get("queryParams") or {}).items()}
                if prov.token_location == "query":
                    q[prov.token_param] = (prov.token_format or "{secret}").format(secret=pkey)
                else:
                    hdrs[prov.token_header] = (prov.token_format or "{secret}").format(secret=pkey)
                for name, value in prov.required_headers:
                    hdrs[name] = value
                if prov.needs_extra_credential and prov.platform_extra_setting:
                    extra = getattr(s, prov.platform_extra_setting, "")
                    if extra:
                        hdrs[prov.extra_credential_header] = extra
                body = tr.get("body")
                direct = (url, q, __import__("json").dumps(body).encode() if body is not None else None)
                if body is not None:
                    hdrs["Content-Type"] = "application/json"
            v = await V.verify_route(c, r, key=key, direct=direct, test_request=tr, direct_headers=hdrs)
            if v.failure in ("aggregator_auth", "aggregator_balance"):
                key_failures.append(v.note)  # OUR key or OUR prepaid balance: someone here must act
            async with session_maker() as db:
                row = await db.get(OverflowRoute, (r.endpoint_id, r.aggregator))
                if row is None:
                    skipped += 1
                    continue
                verdict = V.verdict(v)
                tally[verdict] += 1
                if verdict == "passed" or (verdict == "inconclusive" and v.direct_dry and v.relay_ok):
                    # Our own key dry and the relay served: the shape cannot be checked for OUR
                    # reason; without the stamp `overflow sync` would decay the route after 7 days -
                    # exactly while our account is dry, when it is needed. Any other inconclusive
                    # (no key, 401, a stale test_request) is not evidence and does not stamp.
                    row.last_verified_at = v.verified_at or utcnow_naive()
                elif verdict == "failed" and row.enabled:
                    row.enabled, row.disabled_reason = False, f"re-verify failed: {v.note}"[:200]
                row.updated_at = utcnow_naive()
                await db.commit()
            print(f"{verdict:<12} {r.endpoint_id} via {r.aggregator} "
                  f"direct={v.direct_status} relay={v.relay_status} cost={v.cost_micro} {v.note}")
    attempted = sum(tally.values())
    print(f"verified {tally['passed']}, failed {tally['failed']}, inconclusive {tally['inconclusive']}, "
          f"aggregator errors {tally['aggregator']}, skipped {skipped}, over budget {over_budget} "
          f"(~${spent_usd:.2f} of ${budget_usd:g})")
    # A failed ROUTE is a result (its row is disabled with the reason). A failed RUN is one that
    # could not verify: our key or our balance refused on any route, every attempt lost to the
    # aggregator's side (a host down for the whole run, not one timeout), or nothing attempted at
    # all (ops/capacity.md). A vendor pool dry on the aggregator's side (VENDOR_DRY) is theirs to
    # refill: counted under aggregator errors, never a failed run on its own.
    if attempted == 0 or key_failures or tally["aggregator"] == attempted:
        print("overflow verify: run failed - check aggregator keys, balances and the route table", file=sys.stderr)
        return 1
    return 0


async def _deliver_owed_freezes() -> None:
    """A command that settled a call past its hold (the async settle tick, a hub check's child
    calls) left its team's allowance freeze to a task of its own. The process ends with the
    command, so it waits here, a bounded time and before the store is closed."""
    if "treg.application.call.allowance" not in sys.modules:
        return  # the command never touched the call runtime: nothing can be owed
    try:
        lost = await sys.modules["treg.application.call.allowance"].deliver_owed_freezes()
    except Exception:  # noqa: BLE001 - preserve the command's result/failure
        return
    if lost:
        print(f"{lost} allowance freeze(s) did not reach the store before exit", file=sys.stderr)


async def _asynctasks_settle(args) -> int:
    import logging
    from contextlib import AsyncExitStack

    from . import call_events
    from .infra.db import verify_db
    from .application.asynctasks import settle_due
    from .application.call import keyslots
    from .bootstrap import archive_object_store

    keyslots.check_accounts()  # polls use treg's accounts: an unusable one refuses to start
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(archive_object_store())
        except Exception as exc:  # noqa: BLE001 - settlement must proceed if object storage fails to open
            detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            logging.getLogger("treg.asynctasks").warning("archive object store unavailable: %s", detail)
        await verify_db()
        try:
            result = await settle_due(limit=args.limit)
        finally:
            await call_events.drain()  # the terminal events this tick observed
    print(json.dumps(result.__dict__, sort_keys=True))
    return 0


async def _team_accounts_sweep(args) -> int:
    import httpx

    from .application import team_account_sweep
    from .infra.db import verify_db

    await verify_db()
    async with httpx.AsyncClient() as client:
        result = await team_account_sweep.sweep(client, limit=args.limit)
    print(json.dumps(result, sort_keys=True))
    return 1 if team_account_sweep.failed(result) else 0


async def _agentpay_reconcile(args) -> int:
    from .application import agent_payments
    from .bootstrap import configure_agent_payments
    from .infra.db import verify_db

    await verify_db()
    configure_agent_payments()
    if not agent_payments.enabled():
        print(json.dumps({"skipped": "agent payments are off"}))
        return 0
    result = await agent_payments.reconcile(limit=args.limit)
    print(json.dumps(result.__dict__, sort_keys=True))
    return 0


async def _agentpay_stripe_address(args) -> int:
    from .application import agent_payments

    address = await agent_payments.create_stripe_deposit_address(args.network)
    print(json.dumps({k: address.get(k) for k in ("id", "network", "address", "supported_tokens",
                                                   "livemode")}, sort_keys=True))
    return 0


async def _hub_check(args) -> int:
    """The scheduled health check (docs/context/architecture/hub.md): every
    live tool's newest version runs its check.json once as its maker. The verdict lands on the
    row; health is derived from the last three runs. Cron it every 6 hours."""
    import httpx
    from sqlalchemy import select
    from .application.hub import enabled as hub_enabled
    from .application.hub.health import check_as_maker
    from .infra.db import session_maker, verify_db
    from .models import HubTool
    from .application.call import keyslots
    keyslots.check_accounts()  # checks make platform calls: an unusable account refuses to start
    await verify_db()
    if not hub_enabled():
        print("hub is off (TREG_HUB_ENABLED); nothing to check")
        return 0
    out = []
    async with httpx.AsyncClient(timeout=200.0) as upstream:
        async with session_maker() as db:
            q = select(HubTool).where(HubTool.status == "live").order_by(HubTool.tool_id, HubTool.version.desc())
            if args.only:
                q = q.where(HubTool.tool_id == args.only)
            rows = (await db.execute(q)).scalars().all()
            seen: set[str] = set()
            for row in rows:
                if row.tool_id in seen:
                    continue
                seen.add(row.tool_id)
                v = await check_as_maker(db, row, upstream)
                await db.commit()
                out.append({"tool_id": row.tool_id, "version": row.version, "check": v.get("status"),
                            "run_id": v.get("run_id"), "charged_micro": v.get("charged_micro", 0),
                            "error": (v.get("error") or {}).get("error") or (v.get("error") or {}).get("message")})
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        for o in out:
            print(f"{o['tool_id']}@{o['version']}  {o['check']}  run {o['run_id']}  {o['charged_micro']} µ$"
                  + (f"  {o['error']}" if o["error"] else ""))
        print(f"{len(out)} tool(s) checked")
    return 0 if all(o["check"] == "passed" for o in out) else 1


async def _shadow_collect(args) -> int:
    from .infra.db import verify_db
    from .application import shadow
    from .bootstrap import archive_object_store

    async with archive_object_store():
        await verify_db()
        result = await shadow.collect(max_seconds=args.max_seconds)
    print(shadow.dumps(result))
    return 0


async def _reviews_judge(args) -> int:
    import logging
    from contextlib import AsyncExitStack

    from .infra.db import verify_db
    from .application import review_judge
    from .bootstrap import archive_object_store

    async with AsyncExitStack() as stack:
        # Answers in object storage need its credentials. A cron without them still judges, from
        # the reasons alone: an answer it cannot read counts as one not on file.
        try:
            await stack.enter_async_context(archive_object_store())
        except RuntimeError as exc:
            logging.getLogger("treg.review_judge").warning("archive object store unavailable: %s", exc)
        await verify_db()
        print(review_judge.dumps(await review_judge.run(max_seconds=args.max_seconds)))
    return 0


async def _reviews_body_pilot(args) -> int:
    from .infra.db import verify_db
    from .application import review_body_pilot, review_judge
    from .bootstrap import archive_object_store

    async with archive_object_store():
        await verify_db()
        result = await review_body_pilot.run(sample=args.sample, batch=args.batch, budget=args.budget,
                                             max_seconds=args.max_seconds)
    print(review_judge.dumps(result))
    return 0


async def _reviews_body_audit(args) -> int:
    from .infra.db import verify_db
    from .application import review_body_audit, review_judge
    from .bootstrap import archive_object_store

    pairs = review_body_audit.parse_pairs(args.pairs)
    async with archive_object_store():
        await verify_db()
        result = await review_body_audit.run(
            pairs=pairs, model=args.model, max_usd=args.max_usd, usd_per_mtok_in=args.usd_per_mtok_in,
            usd_per_mtok_out=args.usd_per_mtok_out, budget=args.budget, max_tokens=args.max_tokens)
    print(review_judge.dumps(result))
    return 0


def _compare_collect() -> int:
    # Keep this command as a no-op until scheduled compare-collect jobs are retired.
    print(json.dumps({"status": "removed"}))
    return 0


async def _shadow_report(args) -> int:
    from .infra.db import verify_db
    from .application import shadow

    await verify_db()
    print(shadow.dumps(await shadow.report(days=args.days)))
    return 0


async def _web_arena_totals(args) -> int:
    from .infra.db import verify_db
    from .application.web_arena_publications import refresh_live
    await verify_db()
    print(json.dumps(await refresh_live(), sort_keys=True))
    return 0


async def _web_arena_collect(args) -> int:
    from .infra.db import verify_db
    from .application import web_arena, web_arena_calls, web_arena_publications
    await verify_db()
    result = {}
    if web_arena.enabled() or await web_arena_calls.seeded():
        result = {"web_arena_calls": await web_arena_calls.collect(),
                  "web_arena": await web_arena_publications.refresh_live_if_due()}
    print(json.dumps(result, sort_keys=True))
    return 0


async def _web_arena_seed(args) -> int:
    from .infra.db import verify_db
    from .application.web_arena_publications import seed_recent
    await verify_db()
    print(json.dumps(await seed_recent(), sort_keys=True))
    return 0


async def _catalog_stats(args) -> int:
    from .infra.db import verify_db
    from .application.catalog_stats_clickhouse import run

    await verify_db()
    result = await run(max_rows=args.max_rows, max_dirty_buckets=args.max_dirty_buckets,
                       max_repair_seconds=args.max_repair_seconds,
                       bucket_timeout_s=args.bucket_timeout_seconds)
    print(json.dumps(result, sort_keys=True))
    return 0


async def _catalog_refusals(args) -> int:
    from .infra.db import verify_db
    from .application.catalog_refusals import compare

    await verify_db()
    for line in await compare():
        print(json.dumps(line))
    return 0


async def _showcase_activity(args) -> int:
    from .infra.db import verify_db
    from .application.showcase import refresh_activity

    await verify_db()
    print(json.dumps(await refresh_activity(), sort_keys=True))
    return 0


async def _rankings_refresh(args) -> int:
    from .infra.db import verify_db
    from .application.rankings import refresh
    from .bootstrap import configure_provider_labels

    configure_provider_labels()   # the boards print display names ("Crawl4AI"), as the web app does
    await verify_db()
    print(json.dumps(await refresh(), sort_keys=True))
    return 0


async def _media_sweep(args) -> int:
    from .infra.db import verify_db
    from .application.images import sweep

    await verify_db()
    print(json.dumps(await sweep(), sort_keys=True))
    return 0


async def _spend_rollup(args) -> int:
    from .infra.db import verify_db
    from .application.key_spend_rollup import refresh

    await verify_db()
    result = await refresh(max_rows=args.max_rows, max_recount_seconds=args.max_recount_seconds)
    print(json.dumps(result, sort_keys=True))
    return 0


async def _tagspend_rollup(args) -> int:
    from .infra.db import verify_db
    from .application.tag_spend_rollup import refresh

    await verify_db()
    print(json.dumps(await refresh(max_days=args.max_days), sort_keys=True))
    return 0


async def _db_long_queries(args) -> int:
    from .application.db_watch import watch

    print(json.dumps(await watch(args.min_seconds)))
    return 0


async def _billing_reconcile(args) -> int:
    """Exit 1 and alert when a paid top-up is missing from the ledger; exit 0 when every one matches."""
    from datetime import datetime, timedelta, timezone
    from .application import billing
    from .config import get_settings
    from .infra import slack
    from .infra.db import verify_db

    webhook = get_settings().ops_slack_webhook_url
    until = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=args.grace_minutes)
    try:
        await verify_db()
        report = await billing.reconcile_topups(since=until - timedelta(hours=args.hours), until=until)
    except Exception as exc:
        if webhook:
            await slack.post(webhook, f"treg-worker billing reconcile failed: {type(exc).__name__}: {exc}")
        raise
    print(json.dumps(report, sort_keys=True))
    if not report["gaps"]:
        return 0
    if webhook:
        await slack.post(webhook, billing.reconcile_alert(report))
    return 1


async def _billing_autotopup_blocked(args) -> int:
    """Post the paying teams whose auto top-up is held against their wish (a declined card, a limit):
    those that started this hour every run, and every one still refused once a day at
    `--digest-hour`. The JSON report keeps every team, the ones that chose auto top-up off included.
    Then each posted team's owner is emailed when `autotopup_notice` allows; its outcome goes to stderr."""
    import sys
    from datetime import datetime, timezone
    from .application import autotopup_notice, autotopup_watch
    from .config import get_settings
    from .infra import slack
    from .infra.db import verify_db

    await verify_db()
    blocked = await autotopup_watch.find_blocked(min_refusals=args.min_refusals)
    print(json.dumps(autotopup_watch.to_json(blocked), sort_keys=True, default=str))
    digest = datetime.now(timezone.utc).hour == args.digest_hour
    to_post = [b for b in blocked if b.posted and (digest or b.new)]
    webhook = get_settings().ops_slack_webhook_url
    if to_post and webhook:
        await slack.post(webhook, autotopup_watch.alert(to_post))
    try:
        emails = await autotopup_notice.email_owners([b for b in blocked if b.posted])
    except Exception as exc:  # noqa: BLE001 — the owner email never fails the operator alert
        emails = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps({"owner_emails": emails}, sort_keys=True), file=sys.stderr)
    return 0


async def _lifecycle_free_credit_used_up(args) -> int:
    from .application import lifecycle_email
    from .infra.db import verify_db

    await verify_db()
    print(json.dumps(await lifecycle_email.run(limit=args.limit, lookback_s=args.lookback_hours * 3600),
                     sort_keys=True))
    return 0


async def _lifecycle_balance_refused(args) -> int:
    from .application import lifecycle_email
    from .infra.db import verify_db

    await verify_db()
    print(json.dumps(await lifecycle_email.run_refused(
        limit=args.limit, lookback_s=args.lookback_hours * 3600, dry_run=args.dry_run), sort_keys=True))
    return 0


async def _lifecycle_second_day(args) -> int:
    from .application import lifecycle_email
    from .infra.db import verify_db

    await verify_db()
    print(json.dumps(await lifecycle_email.run_second_day(limit=args.limit, dry_run=args.dry_run),
                     sort_keys=True))
    return 0


async def _lifecycle_second_day_results(args) -> int:
    from .application import lifecycle_email
    from .infra.db import verify_db

    await verify_db()
    print(json.dumps(await lifecycle_email.second_day_results(), sort_keys=True))
    return 0


async def _usage_rollup(args) -> int:
    from .infra.db import verify_db
    from .application import call_record_partitions
    from .application.call_usage_rollup_clickhouse import run

    await verify_db()
    # This cron reads `callrecord` every few minutes, so it also keeps the table's coming week
    # partitions in place and drops the expired ones. A failure here, or an expired week that must
    # stay, does not stop the fold; the next run tries again, and the run exits 1 so a scheduler's
    # failure alert names it. A drop that only waited too long for a lock is no failure: it logs a
    # warning.
    upkeep_failed = False
    try:
        upkeep_failed = (await call_record_partitions.maintain())["kept"] is not None
    except Exception:
        import logging
        upkeep_failed = True
        logging.getLogger("treg.worker").error("callrecord partition upkeep failed", exc_info=True)
    print(json.dumps(await run(max_rows=args.max_rows), sort_keys=True))
    return 1 if upkeep_failed else 0


async def _usage_keep_last_seen(args) -> int:
    from .infra.db import verify_db
    from .application.call_usage_rollup import keep_last_seen

    await verify_db()
    try:
        out = await keep_last_seen(on_primary=args.on_primary)
    except RuntimeError as exc:
        print(f"usage keep-last-seen: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, sort_keys=True))
    return 1 if out["skipped"] else 0


async def _jev_xboost(args) -> int:
    import httpx

    from .infra.db import session_maker, verify_db
    from .application import jev_xboost
    from . import ratestore

    await verify_db()
    async with httpx.AsyncClient() as http:
        run = await jev_xboost.run_daily(http, topics=args.topic or None, max_posts=args.posts, min_likes=args.min_likes)
    async with session_maker() as db:
        previous = await ratestore.kv_get(db, jev_xboost.KV_NS, jev_xboost.KV_KEY) or {}
        run["manual"] = (previous.get("manual") or [])[:jev_xboost.MANUAL_CAP]   # visitors' verdicts survive the daily run
        await ratestore.kv_put(db, jev_xboost.KV_NS, jev_xboost.KV_KEY, run, ttl_s=jev_xboost.KV_TTL_S)
        await db.commit()
    print(json.dumps({k: run[k] for k in ("ran_at", "posts_found", "seconds", "costs", "calls")}, sort_keys=True),
          f"judged={len(run['posts'])}")
    return 0


async def _admin_purge_evidence(args) -> int:
    """Blank failed-call evidence past the 14-day retention window (application/evidence_retention)."""
    from .application import evidence_retention
    from .infra.db import verify_db

    await verify_db()
    result = await evidence_retention.purge(batch_size=args.batch_size)
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("error") else 0


async def _admin_callrecord_partitions(args) -> int:
    """Create the coming week partitions of `callrecord`; with retention on, drop the expired."""
    from .application import call_record_partitions
    from .infra.db import verify_db

    await verify_db()
    result = await call_record_partitions.maintain()
    print(json.dumps(result, sort_keys=True))
    return 1 if result["kept"] else 0


async def _admin_callrecord_backfill(args) -> int:
    """Copy `--days` of call records into the partitioned table. No `verify_db()`: it may run
    from a checkout of a later release while the schema is still at alembic 0165."""
    from .application import call_record_partitions

    result = await call_record_partitions.backfill(
        args.days, batch_rows=args.batch_rows, max_seconds=args.max_seconds,
        pause=args.pause_seconds, max_replica_lag=args.max_replica_lag)
    print(json.dumps(result, sort_keys=True))
    if result.get("refused"):
        print(f"callrecord-backfill: {result['refused']}; nothing was done", file=sys.stderr)
        return 2
    if result.get("busy"):
        print("callrecord-backfill: another backfill is running; nothing was done", file=sys.stderr)
        return 1
    if result.get("waiting"):
        print(f"callrecord-backfill: {result['waiting']} transactions older than this run stayed open, or "
              "hide it (this role needs pg_read_all_stats, and they track_activities on); nothing was copied, run it again",
              file=sys.stderr)
        return 1
    return 0


async def _admin_old_calls_check(args) -> int:
    """Compare old calls here and in ClickHouse; 1 on any difference or failed read."""
    from .application import old_calls_check
    from .infra.db import verify_db

    await verify_db()
    result = await old_calls_check.check(orgs=args.org or [], teams=args.teams, limit=args.limit)
    print(json.dumps(result, sort_keys=True))
    return int(any(result[k] for k in ("before_team", "missing", "unexpected", "out_of_order", "unavailable", "different_fields")))


async def _admin_purge_ad_clicks(args) -> int:
    """Delete email-to-click stash rows past the 90-day lookup window (application/signup)."""
    from .application import signup
    from .infra.db import verify_db

    await verify_db()
    print(json.dumps(await signup.purge_expired_ad_clicks(), sort_keys=True))
    return 0


async def _archive_call_objects(args) -> int:
    """Upload and delete the call objects still to do (application/call_object_worker). `open` counts
    what is left: an erasure is complete only once its deletes are not in it. 1 if a step failed,
    or if there is work and no bucket."""
    from .application import call_object_worker
    from .infra.db import verify_db

    await verify_db()
    result = await call_object_worker.run(max_seconds=args.max_seconds)
    print(json.dumps(result, sort_keys=True))
    return int(bool(result["failed"] or result.get("error")))


async def _archive_check_call_objects(args) -> int:
    """Read the objects of one endpoint's newest calls and compare them with their rows
    (application/call_object_check). Counts only. 1 when an object is missing, parked or not its
    row's, and when there was no call to compare."""
    from datetime import timedelta

    from .application import call_object_check, call_objects
    from .infra.db import verify_db
    from .timeutil import utcnow_naive

    await verify_db()
    # A younger call may still be on its way in another process.
    until = args.until or utcnow_naive() - call_objects.UPLOADED_WITHIN
    result = await call_object_check.run(
        args.endpoint, since=args.since or until - timedelta(hours=1), until=until, limit=args.limit)
    print(json.dumps(result, sort_keys=True))
    return int(bool(result["failed"] or result.get("error")))


async def _admin_erase_archive(args) -> int:
    """Erase what one opted-out team stored in the archive (application/archive_erasure): the
    answer to an erasure request. Refuses a team still in the archive; opt it out first.
    `--dry-run` counts what would go, opted out or not, and touches neither rows nor objects.
    Calls kept as one object each come first (application/call_object_erasure): the command clears their
    rows, and `archive call-objects` deletes the objects.
    Progress after each committed batch goes to stderr as one JSON line; the result to stdout."""
    from . import bootstrap
    from .application import archive_erasure, call_object_erasure
    from .infra.db import verify_db

    await verify_db()
    sole_public = getattr(args, "include_sole_public", False)
    not_asked = {"not_asked": "calls that only ClickHouse has: TREG_OLD_CALLS_REQUEST_TEXT is off, which is right only "
                 "where no call was ever kept as an object"} if call_object_erasure.old_calls_not_asked() else {}
    if getattr(args, "dry_run", False):
        counted = await archive_erasure.count_org(args.org, include_sole_public=sole_public)
        try:
            calls = await call_object_erasure.kept(args.org)
            counted |= {} if calls is None else {"call_objects": {"calls": len(calls), **not_asked}}
        except call_object_erasure.Refused as exc:
            counted["error"] = str(exc)
        print(json.dumps(counted, sort_keys=True))
        return int("error" in counted)
    def progress(totals: dict) -> None:
        print(json.dumps({"progress": totals}, sort_keys=True), file=sys.stderr, flush=True)

    try:
        cleared = await call_object_erasure.erase_archive(args.org, progress=progress)
        async with bootstrap.archive_object_store():
            result = await archive_erasure.erase_org(args.org, include_sole_public=sole_public,
                                                     progress=progress)
    except (archive_erasure.NotOptedOut, call_object_erasure.Refused) as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 1
    if cleared is not None:
        result["call_objects"] = {"calls": cleared, "objects": "still to be deleted by `treg-worker archive "
                                  "call-objects`: done once its `open` has no teams", **not_asked}
    print(json.dumps(result, sort_keys=True))
    return 0


async def _admin_erase_call_data(args) -> int:
    """Erase the personal data stored for specific calls of one team (application/call_data_erasure).
    A dry run unless `--execute <fingerprint>` repeats the dry run's fingerprint."""
    from . import bootstrap
    from .application import call_data_erasure
    from .infra.db import verify_db

    await verify_db()
    call_ids, review_ids, mark_ids = args.call or [], args.review or [], args.mark or []
    if not call_ids and not review_ids and not mark_ids:
        print(json.dumps({"error": "at least one --call, --review, or --mark is required"}))
        return 1
    if args.execute:
        async with bootstrap.archive_object_store():
            result = await call_data_erasure.execute(
                args.org, call_ids, args.execute, review_ids=review_ids, mark_ids=mark_ids)
    else:
        result = await call_data_erasure.dry_run(
            args.org, call_ids, review_ids=review_ids, mark_ids=mark_ids)
    print(json.dumps(result.to_json(), sort_keys=True))
    return 1 if result.errors else 0


async def _admin_find_call_data(args) -> int:
    """List the team's calls whose stored request carries the values read from stdin, one per
    line (application/call_data_erasure.find_calls). Values never go on the command line, where
    shell history and process lists keep them, and never into the output."""
    from .application import call_data_erasure
    from .infra.db import verify_db

    await verify_db()
    values = [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]
    result = await call_data_erasure.find_calls(args.org, values, days=args.days)
    print(json.dumps(result, sort_keys=True))
    return 1 if "error" in result else 0


async def _admin_reencrypt_credentials(args) -> int:
    """Re-seal stored Fernet credentials under KMS (application/credential_reencrypt)."""
    from .application import credential_reencrypt
    from .infra.db import verify_db

    await verify_db()
    try:
        result = await credential_reencrypt.reencrypt(batch_size=args.batch_size, dry_run=args.dry_run)
    except credential_reencrypt.KmsWritesOff as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("error") else 0


async def _admin_rotate_fernet(args) -> int:
    """Re-encrypt stored Fernet payloads under TREG_SECRET_KEY's first key (application/fernet_rotation)."""
    from .application import fernet_rotation
    from .infra.db import verify_db

    await verify_db()
    result = await fernet_rotation.rotate(batch_size=args.batch_size, dry_run=args.dry_run)
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("error") else 0


async def _archive_retain(args) -> int:
    """Delete archive questions no one asked for (application/archive_retention). Does nothing
    unless TREG_ARCHIVE_RETENTION_ENABLED; `--dry-run` counts what would go either way."""
    from . import bootstrap
    from .application import archive_retention
    from .infra.db import verify_db

    await verify_db()
    from .infra.db import read_session_maker

    options = dict(dry_run=args.dry_run, days=args.days, batch=args.batch_size,
                   pause_s=args.pause_seconds, max_seconds=args.max_seconds,
                   max_keys=args.max_keys, after=args.after)
    if args.dry_run:
        # A dry run only reads: on the replica when one is configured, never the primary's load.
        result = await archive_retention.run(**options, session_factory=read_session_maker)
    else:
        async with bootstrap.archive_object_store():
            result = await archive_retention.run(**options)
    print(json.dumps(result, sort_keys=True))
    return 1 if result["stopped"] in ("error", "failures") else 0


async def _admin_revoke_refund(args) -> int:
    """Revoke a refunded top-up's unspent credit from the refunded total Stripe reports now: for a
    missed `charge.refunded` webhook, or a shortfall that calls in flight held at the time."""
    from .application import billing
    from .infra.db import verify_db

    await verify_db()
    print(json.dumps(await billing.revoke_refunded_payment(args.payment_intent), sort_keys=True))
    return 0


async def _admin_card_sync(args) -> int:
    """Adopt each team's newer Stripe default card that treg never heard of. Reports only unless
    `--apply`; one JSON line per team."""
    from .application import billing
    from .infra.db import verify_db

    await verify_db()
    failed = 0
    for org_id in args.org:
        try:
            result = await billing.sync_card_from_stripe(org_id, apply=args.apply)
        except Exception as e:  # noqa: BLE001 — one team's Stripe error must not stop the rest
            failed += 1
            result = {"org_id": org_id, "action": "error", "error": type(e).__name__}
        print(json.dumps(result, sort_keys=True))
    return 1 if failed else 0


async def _enterprise_reconcile(args) -> int:
    """Bounded full-roster repair; run periodically, independent of webhook delivery."""
    import time
    import httpx
    from sqlmodel import select
    from .application import enterprise_sso
    from .config import get_settings
    from .infra import workos
    from .infra.db import session_maker, verify_db
    from .models import EnterpriseSSO

    await verify_db()
    key = get_settings().workos_api_key
    if not key:
        print(json.dumps({"error": "WorkOS API key is not configured"}))
        return 1
    async with session_maker() as db:
        statement = select(EnterpriseSSO).where(
            EnterpriseSSO.plan == "sso_directory",
            EnterpriseSSO.subscription_status.in_(("active", "trialing", "past_due")),
        )
        if args.org:
            statement = statement.where(EnterpriseSSO.org_id == args.org)
        targets = [(row.org_id, row.workos_org_id, row.directory_id, row.directory_active) for row in
                   (await db.execute(statement)).scalars().all() if row.workos_org_id]
    results = []
    failed = False
    async with httpx.AsyncClient() as client:
        for org_id, workos_org_id, known_directory_id, was_active in targets:
            observed_at_ms = int(time.time() * 1000)
            try:
                directories = await workos.directories_for_organization(
                    client, key=key, organization=workos_org_id)
                active = [row for row in directories if row.get("state") == "linked"
                          and row.get("organization_id") == workos_org_id]
                if not active:
                    removed = await enterprise_sso.deactivate_directory_from_api(
                        org_id, workos_org_id)
                    results.append({"org_id": org_id, "roster_size": 0,
                                    "memberships_removed": removed})
                    continue
                if len(active) != 1 or not isinstance(active[0].get("id"), str):
                    raise enterprise_sso.EnterpriseSSOError("expected one active directory")
                directory_id = active[0]["id"]
                if was_active and known_directory_id != directory_id:
                    raise enterprise_sso.EnterpriseSSOError("directory changed; review required")
                roster = await workos.directory_users(client, key=key, directory=directory_id)
                result = await enterprise_sso.reconcile_directory(
                    org_id, directory_id, roster, observed_at_ms,
                    verified_workos_org_id=workos_org_id)
                results.append({"org_id": org_id, **result})
            except (workos.WorkOSError, enterprise_sso.EnterpriseSSOError):
                failed = True
                results.append({"org_id": org_id, "error": "reconciliation failed; no partial roster applied"})
    print(json.dumps({"results": results}, sort_keys=True))
    return 1 if failed else 0


async def _enterprise_cleanup(args) -> int:
    """Retry canceled-team WorkOS teardown without holding a DB connection over HTTP."""
    from sqlmodel import select
    from .application import billing
    from .infra import workos
    from .infra.db import session_maker, verify_db
    from .models import EnterpriseSSO

    await verify_db()
    async with session_maker() as db:
        statement = select(EnterpriseSSO.org_id).where(
            EnterpriseSSO.subscription_status.in_(("canceled", "incomplete_expired")),
            EnterpriseSSO.workos_cleanup_completed_at.is_(None),
        )
        if args.org:
            statement = statement.where(EnterpriseSSO.org_id == args.org)
        targets = (await db.execute(statement.order_by(EnterpriseSSO.org_id))).scalars().all()
    results = []
    failed = False
    for org_id in targets:
        try:
            results.append(await billing.cleanup_canceled_workos(org_id))
        except (billing.EnterpriseBillingError, workos.WorkOSError):
            failed = True
            results.append({"org_id": org_id, "error": "WorkOS cleanup failed; retry required"})
    print(json.dumps({"results": results}, sort_keys=True))
    return 1 if failed else 0


async def _enterprise_purge_audit(args) -> int:
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import delete
    from .infra.db import session_maker, verify_db
    from .models import EnterpriseSSOAudit

    await verify_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.days)).replace(tzinfo=None)
    async with session_maker() as db:
        result = await db.execute(delete(EnterpriseSSOAudit).where(
            EnterpriseSSOAudit.created_at < cutoff))
        await db.commit()
    print(json.dumps({"audit_rows_deleted": result.rowcount, "retention_days": args.days}))
    return 0


def _answer_budget(value: str) -> int:
    from .domain.feedback.body_view import MIN_BUDGET

    n = int(value)
    if n < MIN_BUDGET:
        raise argparse.ArgumentTypeError(f"must be >= {MIN_BUDGET}")
    return n


def _utc_moment(value: str):
    """An ISO time as UTC with no offset, the form the database holds."""
    from datetime import UTC, datetime

    at = datetime.fromisoformat(value)
    return at if at.tzinfo is None else at.astimezone(UTC).replace(tzinfo=None)


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def _nonnegative_int(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return n


def _positive_seconds(value: str) -> float:
    n = float(value)
    if not (math.isfinite(n) and n > 0):
        raise argparse.ArgumentTypeError("must be a finite number above 0")
    return n


IDEMPOTENCY_RUN_LOCK_KEY = 0x6964656D  # "idem"
TRIM_CURSOR_NS, TRIM_CURSOR_KEY = "idempotency", "trim_after"
TRIM_CURSOR_TTL_S = 3 * 24 * 3600


async def _idempotency_prune(args) -> int:
    """One prune pass, then one trim pass from where the last one stopped. A run that finds another
    still going exits at once (`"stopped": "busy"`; PostgreSQL only). The trim's place is kept in
    `Ephemeral` (namespace `idempotency`) after every page it commits; a lost one only means the
    next pass starts from the front. A dry run never moves it."""
    from dataclasses import asdict
    import logging

    from . import ratestore
    from .infra.db import only_one_run, session_maker, verify_db
    from .application.call.idempotency import prune_expired_idempotency, trim_archived_answers

    trim_after = getattr(args, "trim_after", None)
    trim_max_seconds = getattr(args, "trim_max_seconds", None)
    if trim_after is not None and trim_after < 0:
        raise ValueError("--trim-after must be >= 0")
    if trim_max_seconds is not None and not (math.isfinite(trim_max_seconds) and trim_max_seconds > 0):
        raise ValueError("--trim-max-seconds must be a finite number above 0")

    async def save_place(resume_after: int) -> None:
        async with session_maker() as db:
            await ratestore.kv_put(db, TRIM_CURSOR_NS, TRIM_CURSOR_KEY, {"after": resume_after},
                                   ttl_s=TRIM_CURSOR_TTL_S)
            await db.commit()

    await verify_db()
    logging.basicConfig(level=logging.INFO)
    async with only_one_run(IDEMPOTENCY_RUN_LOCK_KEY) as alone:
        if not alone:
            print(json.dumps({"stopped": "busy"}, sort_keys=True))
            return 0
        result = await prune_expired_idempotency(
            batch_size=args.batch_size, pause_s=args.pause_seconds,
            max_batches=args.max_batches, dry_run=args.dry_run,
        )
        out = asdict(result)
        if not getattr(args, "skip_trim", False):
            # Live rows whose answer the archive holds byte for byte drop their own copy.
            after = trim_after
            if after is None:
                async with session_maker() as db:
                    after = int((await ratestore.kv_get(db, TRIM_CURSOR_NS, TRIM_CURSOR_KEY) or {})
                                .get("after", 0))
            trim = await trim_archived_answers(
                batch_size=args.batch_size, pause_s=args.pause_seconds,
                max_batches=args.max_batches, dry_run=args.dry_run,
                after=after, max_seconds=trim_max_seconds,
                on_progress=None if args.dry_run else save_place,
            )
            out["trim"] = asdict(trim)
    print(json.dumps(out, default=str, sort_keys=True))
    return 0 if result.complete else 1


async def _run_command(args) -> int:
    from . import analytics
    from .infra import kv
    from .infra.db import announce_process
    from .infra.money_admission_reporting import emit_snapshot
    from .infra.money_trace_runner import money_trace_lifespan

    announce_process("worker")

    # In particular, async hold settlement runs here without any web application's lifespan.
    try:
        async with money_trace_lifespan(role="worker"):
            try:
                return await args.fn(args)
            finally:
                try:
                    emit_snapshot(role="worker", shutdown=True)
                    from .domain.capacity import rate_observe
                    from .infra import provider_rate
                    rate_observe.flush()
                    await provider_rate.drain()
                except Exception:  # noqa: BLE001 - preserve the command's result/failure
                    pass
                finally:
                    await _deliver_owed_freezes()
                    await kv.close()
    finally:
        try:
            # The trace lifespan also queues lease/trace exit summaries. Drain once after all
            # producers stop; a short worker must not queue its tail after its final send.
            async with asyncio.timeout(1):
                await analytics.drain()
        except Exception:  # noqa: BLE001 - local exit summaries remain the fallback evidence
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="treg-worker", description=__doc__)
    sub = ap.add_subparsers(dest="group", required=True)
    cap = sub.add_parser("capacity", help="platform vendor-account capacity")
    capsub = cap.add_subparsers(dest="cmd", required=True)
    sweep = capsub.add_parser("sweep", help="collect balances/quotas → snapshots → latest state")
    sweep.add_argument("--only", help="comma-separated providers (default: all)")
    sweep.add_argument("--json", action="store_true")
    sweep.set_defaults(fn=_capacity_sweep)
    ov = sub.add_parser("overflow", help="aggregator overflow routes")
    ovsub = ov.add_subparsers(dest="cmd", required=True)
    sync = ovsub.add_parser("sync", help="seed (+ live aggregator catalogs) → overflow_route, derive enabled")
    sync.add_argument("--live", action="store_true", help="also fetch the aggregators' catalogs (needs keys)")
    sync.set_defaults(fn=_overflow_sync)
    ver = ovsub.add_parser("verify", help="re-verify routes with a cheap call (spends money; needs keys)")
    ver.add_argument("--all", action="store_true", help="every row, not only enabled/previously verified")
    ver.add_argument("--only", help="comma-separated providers (default: all)")
    ver.add_argument("--max-usd", type=float, default=0.02,
                     help="per-route price cap for never-verified routes (discovery under --all)")
    ver.add_argument("--renew-max-usd", type=float, default=RENEW_MAX_USD,
                     help="per-route price cap for routes already enabled or previously verified")
    ver.add_argument("--budget-usd", type=float, default=VERIFY_BUDGET_USD,
                     help="stop attempting routes once the run's estimated spend would exceed this")
    ver.set_defaults(fn=_overflow_verify)
    tasks = sub.add_parser("asynctasks", help="deferred asynchronous task settlement")
    tasksub = tasks.add_subparsers(dest="cmd", required=True)
    settle = tasksub.add_parser("settle", help="poll due tasks and complete their existing holds")
    settle.add_argument("--limit", type=int, default=50)
    settle.set_defaults(fn=_asynctasks_settle)
    tacc = sub.add_parser("team-accounts", help="treg's per-team accounts at providers")
    taccsub = tacc.add_subparsers(dest="cmd", required=True)
    tsweep = taccsub.add_parser(
        "sweep", aliases=["close"],
        help="close deleted teams' provider accounts, apply missed provider events, delete old "
             "ones; exits 1 when a close has kept failing for a day")
    tsweep.add_argument("--limit", type=_positive_int, default=50,
                        help="accounts of deleted teams to close per run")
    tsweep.set_defaults(fn=_team_accounts_sweep)
    pay = sub.add_parser("agentpay", help="agent payments (MPP, x402)")
    paysub = pay.add_subparsers(dest="cmd", required=True)
    rec = paysub.add_parser("reconcile", help="credit or fail payments whose settlement went unanswered; "
                                              "close expired credit proofs, crediting any settled anyway; "
                                              "record settled payments to Stripe when they settle there")
    rec.add_argument("--limit", type=_positive_int, default=50)
    rec.set_defaults(fn=_agentpay_reconcile)
    addr = paysub.add_parser("stripe-address", help="create a Stripe crypto deposit address (prints it)")
    addr.add_argument("--network", choices=("tempo", "base"), required=True)
    addr.set_defaults(fn=_agentpay_stripe_address)
    hub = sub.add_parser("hub", help="the tool hub")
    hubsub = hub.add_subparsers(dest="cmd", required=True)
    chk = hubsub.add_parser("check", help="run every live hub tool's check.json once, as its maker (spends the maker's balance at step prices)")
    chk.add_argument("--only", help="one tool id (default: every live tool, newest version)")
    chk.add_argument("--json", action="store_true")
    chk.set_defaults(fn=_hub_check)
    sh = sub.add_parser("shadow", help="the shadow provider run (off unless shadow_provider is set)")
    shsub = sh.add_subparsers(dest="cmd", required=True)
    shc = shsub.add_parser("collect", help="pair new served calls with the shadow provider's answers")
    shc.add_argument("--max-seconds", type=float, default=110.0)
    shc.set_defaults(fn=_shadow_collect)
    shr = shsub.add_parser("report", help="print the comparison report as JSON")
    shr.add_argument("--days", type=int, default=1)
    shr.set_defaults(fn=_shadow_report)
    cmp = sub.add_parser("compare", help="compatibility command for retired comparisons")
    cmpsub = cmp.add_subparsers(dest="cmd", required=True)
    cmpc = cmpsub.add_parser("collect", help="compatibility no-op")
    cmpc.add_argument("--max-seconds", type=float)
    cmpc.set_defaults(fn=_compare_collect)
    reviews = sub.add_parser("reviews", help="agent reviews of call results")
    revsub = reviews.add_subparsers(dest="cmd", required=True)
    revj = revsub.add_parser("judge", help="ask Jev whether new review reasons name a person and what "
                             "negative ones blame (off without typesafe_api_key)")
    revj.add_argument("--max-seconds", type=float, default=600.0)
    revj.set_defaults(fn=_reviews_judge)
    revp = revsub.add_parser("body-pilot", help="dry run: code recent negative reviews with the call's "
                             "request and answer in view and compare with the reason-only codes; "
                             "writes nothing, prints aggregates only")
    revp.add_argument("--sample", type=_positive_int, default=200)
    revp.add_argument("--batch", type=_positive_int, default=5)
    revp.add_argument("--budget", type=_answer_budget, default=4000, help="characters of each answer Jev reads")
    revp.add_argument("--max-seconds", type=float, default=1200.0)
    revp.set_defaults(fn=_reviews_body_pilot)
    reva = revsub.add_parser("body-audit", help="Claude, blind, picks between the reason-only and the body "
                             "coding of reviews the body pilot changed; writes nothing, prints aggregates "
                             "and review ids only (off without ai_gateway_api_key)")
    reva.add_argument("--pairs", required=True,
                      help="review_id:REASON[:SECONDARY]=BODY[:SECONDARY],... the pilot's two codings")
    reva.add_argument("--model", default="anthropic/claude-opus-5-5")
    reva.add_argument("--max-usd", type=float, default=5.0, help="no request starts once spend reaches this")
    reva.add_argument("--usd-per-mtok-in", type=float, default=4.0)
    reva.add_argument("--usd-per-mtok-out", type=float, default=20.0)
    reva.add_argument("--budget", type=_answer_budget, default=4000, help="characters of each answer shown")
    reva.add_argument("--max-tokens", type=_positive_int, default=4000)
    reva.set_defaults(fn=_reviews_body_audit)
    web_arena = sub.add_parser("web-arena", help="Web Arena saved leaderboard totals")
    websub = web_arena.add_subparsers(dest="cmd", required=True)
    totals = websub.add_parser("totals", help="publish content-free Web provider totals")
    totals.set_defaults(fn=_web_arena_totals)
    collect = websub.add_parser("collect", help="fold new calls into the Web provider totals, and publish them when due")
    collect.set_defaults(fn=_web_arena_collect)
    seed = websub.add_parser("seed", help="resume a bounded ten-day Web observation seed")
    seed.set_defaults(fn=_web_arena_seed)
    catalog = sub.add_parser("catalog", help="catalog read models derived from the audit table")
    catalogsub = catalog.add_subparsers(dest="cmd", required=True)
    stats = catalogsub.add_parser("stats", help="fold new audit rows into per-endpoint, per-day reliability stats")
    stats.add_argument("--max-rows", type=int, default=500_000,
                       help="audit rows to consume in one run; the next run resumes from the cursor")
    stats.add_argument("--max-dirty-buckets", type=int, default=20,
                       help="maximum endpoint/day corrections to attempt in one run (zero pauses repairs)")
    stats.add_argument("--max-repair-seconds", type=float, default=60.0,
                       help="time in which a late-terminal correction may start a slice, after the append fold")
    stats.add_argument("--bucket-timeout-seconds", type=float, default=10.0,
                       help="timeout for one slice of an endpoint/day; a failure keeps the slices before it")
    stats.set_defaults(fn=_catalog_stats)
    refusals = catalogsub.add_parser(
        "refusals", help="print the tools and jobs that would move if provider 429s on treg's key counted; "
                         "changes nothing")
    refusals.set_defaults(fn=_catalog_refusals)
    showcase = sub.add_parser("showcase", help="the /showcase leaderboard's read models")
    showcasesub = showcase.add_subparsers(dest="cmd", required=True)
    activity = showcasesub.add_parser("activity", help="add each approved app's new calls to its weekly activity rows")
    activity.set_defaults(fn=_showcase_activity)
    ranks = sub.add_parser("rankings", help="the public /rankings page's read model")
    rankssub = ranks.add_subparsers(dest="cmd", required=True)
    rrefresh = rankssub.add_parser("refresh", help="rebuild every board from the per-day endpoint stats and save it")
    rrefresh.set_defaults(fn=_rankings_refresh)
    media = sub.add_parser("media", help="picture files in the public media bucket")
    mediasub = media.add_subparsers(dest="cmd", required=True)
    media_sweep = mediasub.add_parser("sweep", help="delete public pictures no team, person or app uses any more")
    media_sweep.set_defaults(fn=_media_sweep)
    spend = sub.add_parser("spend", help="spend read models derived from the ledger")
    spendsub = spend.add_subparsers(dest="cmd", required=True)
    rollup = spendsub.add_parser("rollup", help="fold new ledger settles into per-key, per-tool, per-day spend")
    rollup.add_argument("--max-rows", type=_positive_int, default=50_000,
                        help="settle entries to fold in one run; the next run resumes from the cursor")
    rollup.add_argument("--max-recount-seconds", type=float, default=60.0,
                        help="time one run spends on the daily recount; the next run resumes it")
    rollup.set_defaults(fn=_spend_rollup)
    tagspend = sub.add_parser("tagspend", help="tag spend read models derived from the tag rows")
    tagspendsub = tagspend.add_subparsers(dest="cmd", required=True)
    trollup = tagspendsub.add_parser("rollup", help="roll closed UTC days of settled tag spend into per-tag daily sums")
    trollup.add_argument("--max-days", type=_positive_int, default=40,
                         help="days to roll up in one run; the next run resumes from the cursor")
    trollup.set_defaults(fn=_tagspend_rollup)
    dbp = sub.add_parser("db", help="database health")
    dbsub = dbp.add_subparsers(dest="cmd", required=True)
    longq = dbsub.add_parser("long-queries", help="print the client statements and transactions still open after --min-seconds")
    longq.add_argument("--min-seconds", type=float, default=120.0)
    longq.set_defaults(fn=_db_long_queries)
    bill = sub.add_parser("billing", help="prepaid balance top-ups")
    billsub = bill.add_subparsers(dest="cmd", required=True)
    breconcile = billsub.add_parser("reconcile", help="check every top-up Stripe collected against the ledger")
    breconcile.add_argument("--hours", type=_positive_int, default=48,
                            help="how far back to look, ending --grace-minutes ago")
    breconcile.add_argument("--grace-minutes", type=_positive_int, default=30,
                            help="leave the newest payments to their in-flight webhook")
    breconcile.set_defaults(fn=_billing_reconcile)
    bblocked = billsub.add_parser("autotopup-blocked",
                                  help="alert on paying teams their own auto top-up settings are refusing")
    bblocked.add_argument("--min-refusals", type=_positive_int, default=20,
                          help="refusals for balance in the last hour before a team is reported")
    bblocked.add_argument("--digest-hour", type=int, choices=range(24), default=9,
                          help="UTC hour whose run also lists teams already reported, once a day")
    bblocked.set_defaults(fn=_billing_autotopup_blocked)
    lifecycle = sub.add_parser("lifecycle", help="lifecycle email to team owners")
    lifecyclesub = lifecycle.add_subparsers(dest="cmd", required=True)
    lfree = lifecyclesub.add_parser("free-credit-used-up",
                                    help="email owners of teams that never bought credit and ran out of free credit")
    lfree.add_argument("--limit", type=_positive_int, default=200, help="emails to send in one run at most")
    lfree.add_argument("--lookback-hours", type=_positive_int, default=3,
                       help="balance refusals this recent count; longer once to catch up a backlog")
    lfree.set_defaults(fn=_lifecycle_free_credit_used_up)
    lrefused = lifecyclesub.add_parser("balance-refused",
                                       help="email owners of paying teams refused for balance with a saved card and auto top-up off")
    lrefused.add_argument("--limit", type=_positive_int, default=200, help="emails to send in one run at most")
    lrefused.add_argument("--lookback-hours", type=_positive_int, default=3,
                          help="balance refusals this recent count")
    lrefused.add_argument("--dry-run", action="store_true", help="count who would be emailed; send and write nothing")
    lrefused.set_defaults(fn=_lifecycle_balance_refused)
    lsecond = lifecyclesub.add_parser("second-day",
                                      help="email owners of new teams that called on one day only, two days ago")
    lsecond.add_argument("--limit", type=_positive_int, default=200, help="emails to send in one run at most")
    lsecond.add_argument("--dry-run", action="store_true",
                         help="count the teams due in the last 24 hours, per group; send and write nothing")
    lsecond.set_defaults(fn=_lifecycle_second_day)
    lresults = lifecyclesub.add_parser("second-day-results",
                                       help="who called again within 7 days, emailed teams against the comparison group")
    lresults.set_defaults(fn=_lifecycle_second_day_results)
    usage = sub.add_parser("usage", help="call-count read models derived from the audit table")
    usagesub = usage.add_subparsers(dest="cmd", required=True)
    urollup = usagesub.add_parser("rollup", help="fold new audit rows into per-member, per-tool, per-day call counts")
    urollup.add_argument("--max-rows", type=_positive_int, default=500_000,
                         help="audit rows to fold in one run; the next run resumes from the cursor")
    urollup.set_defaults(fn=_usage_rollup)
    ulast = usagesub.add_parser(
        "keep-last-seen", help="keep the last activity of members and teams idle since before the usage history "
                               "began, before callrecord lets their rows go")
    ulast.add_argument("--on-primary", action="store_true",
                       help="read the primary: for a small database without a replica")
    ulast.set_defaults(fn=_usage_keep_last_seen)
    jev = sub.add_parser("jev", help="the /jev landing-page demos")
    jevsub = jev.add_subparsers(dest="cmd", required=True)
    xb = jevsub.add_parser("xboost", help="launch posts on X from the last 24h -> forensics -> jev; stores the run for /jev")
    xb.add_argument("--topic", action="append", help="search phrase (repeatable); default is the AI-product set")
    xb.add_argument("--posts", type=int, default=60, help="cap on posts judged, by views")
    xb.add_argument("--min-likes", type=int, default=150)
    xb.set_defaults(fn=_jev_xboost)
    admin = sub.add_parser("admin", help="admin maintenance tasks")
    adminsub = admin.add_subparsers(dest="cmd", required=True)
    purge = adminsub.add_parser("purge-evidence", help="blank expired error evidence past the 14-day retention window")
    purge.add_argument("--batch-size", type=_positive_int, default=5000,
                       help="rows to update per transaction (default 5000)")
    purge.set_defaults(fn=_admin_purge_evidence)
    clicks = adminsub.add_parser("purge-ad-clicks", help="delete email-to-click stash rows past 90 days")
    clicks.set_defaults(fn=_admin_purge_ad_clicks)
    parts = adminsub.add_parser("callrecord-partitions",
                                help="create the coming week partitions of callrecord; drop the expired when retention is on")
    parts.set_defaults(fn=_admin_callrecord_partitions)
    backfill = adminsub.add_parser("callrecord-backfill",
                                   help="copy recent call records into callrecord_partitioned; run again to resume")
    backfill.add_argument("--days", type=_positive_int, required=True, help="how many days of history to copy")
    backfill.add_argument("--batch-rows", type=_positive_int, default=5_000,
                          help="rows per transaction (default 5000)")
    backfill.add_argument("--pause-seconds", type=float, default=0.5,
                          help="sleep between batches (default 0.5)")
    backfill.add_argument("--max-replica-lag", type=float, default=None,
                          help="wait between batches while the read replica is more seconds behind than this")
    backfill.add_argument("--max-seconds", type=float, default=None,
                          help="stop after this long; the next run resumes")
    backfill.set_defaults(fn=_admin_callrecord_backfill)
    old_calls = adminsub.add_parser("old-calls-check",
                                    help="compare old calls here and in ClickHouse; prints counts, never a call")
    old_calls.add_argument("--org", type=_positive_int, action="append", help="a team to compare (repeatable)")
    old_calls.add_argument("--teams", type=_positive_int, default=20, help="random teams without --org (default 20)")
    old_calls.add_argument("--limit", type=_positive_int, default=200, help="newest old calls per list (default 200)")
    old_calls.set_defaults(fn=_admin_old_calls_check)
    erase = adminsub.add_parser("erase-archive", help="erase what an opted-out team stored in the archive")
    erase.add_argument("--org", type=_positive_int, required=True, help="the team's org id")
    erase.add_argument("--dry-run", action="store_true",
                       help="count the keys, snapshots, bodies and marks that would go; delete nothing")
    erase.add_argument("--include-sole-public", action="store_true",
                       help="also erase public answers only this team paid for; shared ones stay")
    erase.set_defaults(fn=_admin_erase_archive)
    erase_call = adminsub.add_parser("erase-call-data",
                                     help="erase the personal data stored for specific calls of one team")
    erase_call.add_argument("--org", type=_positive_int, required=True, help="the team's org id")
    erase_call.add_argument("--call", action="append", metavar="CALL_ID",
                            help="call_ref or numeric callrecord id (repeatable); its child calls, "
                                 "reviews and marks come with it")
    erase_call.add_argument("--review", type=_positive_int, action="append", metavar="ID",
                            help="one more review id to delete (repeatable)")
    erase_call.add_argument("--mark", type=_positive_int, action="append", metavar="ID",
                            help="one more mark id to delete (repeatable)")
    erase_call.add_argument("--execute", metavar="FINGERPRINT",
                            help="erase, if the dry run's fingerprint still matches; without it, dry run only")
    erase_call.set_defaults(fn=_admin_erase_call_data)
    find_call = adminsub.add_parser("find-call-data",
                                    help="list a team's calls whose stored request carries values read from stdin")
    find_call.add_argument("--org", type=_positive_int, required=True, help="the team's org id")
    find_call.add_argument("--days", type=_positive_int, default=30,
                           help="how far back to look (default 30, at most 400)")
    find_call.set_defaults(fn=_admin_find_call_data)
    reseal = adminsub.add_parser("reencrypt-credentials",
                                 help="re-seal stored Fernet credentials under KMS")
    reseal.add_argument("--batch-size", type=_positive_int, default=200,
                        help="credentials per batch (default 200)")
    reseal.add_argument("--dry-run", action="store_true",
                        help="count what would be re-sealed or flagged; write nothing, call no KMS")
    reseal.set_defaults(fn=_admin_reencrypt_credentials)
    rotate = adminsub.add_parser("rotate-fernet",
                                 help="re-encrypt stored Fernet payloads under TREG_SECRET_KEY's first key")
    rotate.add_argument("--batch-size", type=_positive_int, default=200,
                        help="rows per batch (default 200)")
    rotate.add_argument("--dry-run", action="store_true", help="count what would be re-encrypted; write nothing")
    rotate.set_defaults(fn=_admin_rotate_fernet)
    revoke = adminsub.add_parser("revoke-refund", help="revoke a refunded top-up's unspent credit")
    revoke.add_argument("payment_intent", help="the refunded top-up's Stripe PaymentIntent id (pi_...)")
    revoke.set_defaults(fn=_admin_revoke_refund)
    cardsync = adminsub.add_parser("card-sync",
                                   help="adopt a team's newer Stripe default card that treg missed")
    cardsync.add_argument("--org", type=_positive_int, action="append", required=True,
                          help="team id; repeat for several")
    cardsync.add_argument("--apply", action="store_true", help="write the change (default: report only)")
    cardsync.set_defaults(fn=_admin_card_sync)
    enterprise = sub.add_parser("enterprise", help="enterprise identity maintenance")
    enterprisesub = enterprise.add_subparsers(dest="cmd", required=True)
    reconcile = enterprisesub.add_parser("reconcile", help="repair missed WorkOS Directory Sync changes")
    reconcile.add_argument("--org", type=_positive_int, help="one team id (default: every connected team)")
    reconcile.set_defaults(fn=_enterprise_reconcile)
    cleanup = enterprisesub.add_parser("cleanup", help="remove WorkOS setup after paid SSO ends")
    cleanup.add_argument("--org", type=_positive_int, help="one team id (default: every canceled team)")
    cleanup.set_defaults(fn=_enterprise_cleanup)
    purge_audit = enterprisesub.add_parser("purge-audit", help="delete expired enterprise access evidence")
    purge_audit.add_argument("--days", type=_positive_int, default=400)
    purge_audit.set_defaults(fn=_enterprise_purge_audit)
    arch = sub.add_parser("archive", help="archive row maintenance")
    archsub = arch.add_subparsers(dest="cmd", required=True)
    retain = archsub.add_parser("retain", help="delete archive questions no one asked for in N days")
    retain.add_argument("--dry-run", action="store_true",
                        help="count the keys, snapshots, marks and objects that would go; delete nothing")
    retain.add_argument("--days", type=_positive_int, help="default TREG_ARCHIVE_RETENTION_DAYS (30)")
    retain.add_argument("--batch-size", type=_positive_int,
                        help="key ids per batch, at most 10000; default TREG_ARCHIVE_RETENTION_BATCH (1000)")
    retain.add_argument("--pause-seconds", type=float, help="sleep between batches")
    retain.add_argument("--max-seconds", type=float, help="time budget for this run")
    retain.add_argument("--max-keys", type=_positive_int,
                        help="keys deleted per run at most; default TREG_ARCHIVE_RETENTION_MAX_KEYS (200000)")
    retain.add_argument("--after", type=int, help="start after this key id instead of the saved cursor")
    retain.set_defaults(fn=_archive_retain)
    objects = archsub.add_parser("call-objects", help="upload and delete the call objects still to do")
    objects.add_argument("--max-seconds", type=_positive_int, default=600, help="start nothing new after this long")
    objects.set_defaults(fn=_archive_call_objects)
    check = archsub.add_parser("check-call-objects", help="compare one endpoint's calls with their objects (read-only)")
    check.add_argument("--endpoint", required=True, help="an exact endpoint id")
    check.add_argument("--since", type=_utc_moment, help="ISO time, UTC; default: an hour before --until")
    check.add_argument("--until", type=_utc_moment, help="ISO time, UTC; default: ten minutes ago")
    check.add_argument("--limit", type=_positive_int, default=1000, help="the newest calls, one object read each")
    check.set_defaults(fn=_archive_check_call_objects)

    idem = sub.add_parser("idempotency", help="expired replay-cache maintenance")
    idemsub = idem.add_subparsers(dest="cmd", required=True)
    prune = idemsub.add_parser("prune", help="delete completed answers past their 24-hour window")
    prune.add_argument("--dry-run", action="store_true")
    prune.add_argument("--batch-size", type=int, default=200)
    prune.add_argument("--pause-seconds", type=float, default=0.25)
    prune.add_argument("--max-batches", type=int, default=10000)
    prune.add_argument("--skip-trim", action="store_true",
                       help="only delete expired rows; keep live rows' copies of archived answers")
    prune.add_argument("--trim-max-seconds", type=_positive_seconds, default=1500.0,
                       help="stop the trim after this long; the next run resumes (default 1500)")
    prune.add_argument("--trim-after", type=_nonnegative_int,
                       help="start the trim after this id instead of the saved cursor")
    prune.set_defaults(fn=_idempotency_prune)
    args = ap.parse_args(argv)
    if args.fn is _compare_collect:
        return _compare_collect()
    _need_server()
    return asyncio.run(_run_command(args))


if __name__ == "__main__":
    raise SystemExit(main())
