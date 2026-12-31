"""The bulkhead: three pools against one database, and the wiring that keeps them apart.

Found live 2026-09-03 — one admin browser tab polling `/admin/archive/panel` held a third of the
single 15-slot pool for two hours, and ~10,300 real `/call/` requests were refused as saturated.
Sizing would not have prevented it and neither would a semaphore: a semaphore bounds only the module
that remembers to take one (`audit.py` did, `archive.py` did not), while a pool bounds every module
routed to it. So these tests pin the ROUTING — which maker each class of work reaches for — because
that is the part a future writer can silently get wrong.

`EXPECTED_MAKERS` below is a closed set on purpose: a module that starts opening sessions has to be
classified here, so "nobody thought about which pool this belongs on" fails rather than defaults.
"""

from __future__ import annotations

import ast
import functools
import pathlib

import pytest
from fastapi import routing as fastapi_routing

from treg import bootstrap
from treg.infra import db as infra_db

SRC = pathlib.Path(infra_db.__file__).parent.parent   # src/treg/

API, ADMIN, BACKGROUND = "session_maker", "admin_session_maker", "background_session_maker"

# Every module that opens a session, and the pool(s) it is allowed to reach for. Modules with two
# entries genuinely serve two classes of work and each is justified where it is imported.
EXPECTED_MAKERS: dict[str, set[str]] = {
    # Request path.
    "api.py": {API}, "mcp.py": {API}, "routers/resources.py": {API},
    # A staff read of one call's object. The team's own reads take the session of their route.
    "application/call_history.py": {ADMIN},
    # Caller cache misses read on the API pool. Key usage writes use the background pool.
    "application/callers.py": {API, BACKGROUND},
    # The CLI's judged search: the caller and the hub's reader in short sessions, closed before the judge.
    "routers/catalog.py": {API},
    "application/agent_payments.py": {API},
    # A view's reads of its caller: a short session opened after the route's own answer is complete.
    "routers/view.py": {API},
    # The sponsored service's caller read on a cache miss: `require_member`, closed before the team facts.
    "routers/sponsored.py": {API},
    "application/auth.py": {API}, "application/billing.py": {API}, "application/connect.py": {API},
    "application/end_users.py": {API},
    "application/old_calls.py": {API},
    "application/old_calls_check.py": {"read_session_maker"},
    # SSO reads/writes close before WorkOS and Stripe requests; the callback and webhook use
    # short API-pool transactions on the request path.
    "application/enterprise_sso.py": {API},
    "routers/enterprise_sso.py": {API},
    "application/asynctasks.py": {API},
    # Organization resource CRUD uses short API-pool transactions around, never during, upstream I/O.
    "application/provider_resources.py": {API},
    # Interactive paid runs: short transactions between legs, never across upstream waits.
    "application/arena.py": {API},
    "application/web_arena.py": {API},
    "application/web_arena_quality.py": {API},
    "application/web_arena_publications.py": {API},
    # Request previews read a short snapshot; scheduled call folding uses the worker process.
    "application/web_arena_calls.py": {API},
    # `/table/`: one short read of a hub tool's manifest, after the call's answer is fully read.
    "application/table.py": {API},
    # `/tasks/`: one primary-key read, closed before the look's poll goes on the call road.
    "application/tasks.py": {API},
    # Snapshot read on the request path; its evidence readers run in the `treg-worker` process.
    "application/arena_insights.py": {API},
    "application/shadow.py": {API},
    "application/arena_verification_insights.py": {API},  # explicit aggregate publication, no worker

    # Synchronous intake, and the catalog's cached verdict fold; admin reads use get_admin_session.
    "application/feedback.py": {API},
    # One small aggregate of callreview per worker every ten minutes (targeted review invitations).
    "application/review_targets.py": {API},
    "application/public_skills.py": {API},  # one short read: did the team turn public skills off
    "application/review_offers.py": {API},  # one write when a person turns review offers off or on
    "application/suppression.py": {ADMIN},  # staff adds and reads of the opt-out list
    "application/media.py": {API},  # `treg host`: one short write, one short read, no upstream wait
    "application/catalog_find.py": {API},  # one rate-limit write, committed before the judge call
    "application/catalog_search.py": {API},  # the hub read and the per-caller judge cap, each closed before the judge

    # Referral page journeys use API; authenticated affiliate administration stays in ADMIN.
    "application/referrals.py": {API, ADMIN}, "application/signup.py": {API},
    # What a call gateway polls, and staff moving a team there: neither may take a slot from a call.
    "application/gateway_export.py": {ADMIN}, "application/gateway_teams.py": {ADMIN},
    # Staff create, change and list promo campaigns; the landing page reads one on the caller's session.
    "application/promo_campaigns.py": {ADMIN},
    "application/onboard/__init__.py": {API},
    # The first-run lookup: a short write per finished step, never across a GitHub, LLM or call wait.
    "application/onboard/first_run.py": {API},
    "application/call/authorize.py": {API}, "application/call/idempotency.py": {API, BACKGROUND, "read_session_maker"},
    "application/call/intake.py": {API}, "application/call/overflow_budget.py": {API},
    "application/call/reserve.py": {API}, "application/call/resolve.py": {API},
    "application/call/team_config.py": {API},
    "application/call/route.py": {API}, "application/call/service.py": {API},
    "application/call/settle.py": {API},
    "application/call/allowance.py": {API},  # refills and charge inserts are part of the call that needs them
    "application/call/trial.py": {API},  # a trial place is taken and returned by the call itself
    "application/call/sponsored.py": {API},  # a sponsored caller's team facts and deny rules, one read
    # Once per team, beside a free call: its slot is never one the calls need.
    "application/call/first_free_call.py": {BACKGROUND},
    "application/team_accounts.py": {API},  # a team account's row, short sessions closed before the provider is asked
    "application/team_account_events.py": {API},  # one provider event: a short write, closed before the email
    "application/team_account_sweep.py": {API},  # the hourly sweep's short deletes and counts, one batch each
    "application/hub/runner.py": {API},   # a run lives inside the caller's /call/; its record write is part of that request
    "domain/capacity/marks.py": {API}, "domain/capacity/routes_view.py": {API},
    "domain/capacity/view.py": {API},
    # `treg-worker` is its own process; it shares the API pool because nothing else is running in it.
    # `archive retain --dry-run` only reads, so it reads the replica when one is configured.
    "worker.py": {API, "read_session_maker"},
    # Runs only inside `treg-worker catalog stats`; same reasoning as `worker.py`.
    "application/catalog_stats.py": {API}, "application/catalog_stats_clickhouse.py": {API},
    "application/call_usage_rollup_clickhouse.py": {API},
    # Runs only inside `treg-worker catalog refusals` and only reads: the replica when configured.
    "application/catalog_refusals.py": {"read_session_maker"},
    # Runs only inside `treg-worker billing autotopup-blocked` and only reads: the replica when configured.
    "application/autotopup_watch.py": {"read_session_maker"},
    # Runs only inside the same command, after the read: one short mark read and write per email,
    # neither held across the send.
    "application/autotopup_notice.py": {API},
    # `treg-worker lifecycle`: the scan and the usage figures read the replica when configured; the
    # claim and the send-time check are short API-pool sessions, never held across the send. The
    # unsubscribe route's one UPDATE uses the API pool too.
    "application/lifecycle_email.py": {API, "read_session_maker"},
    # Runs only inside `treg-worker reviews judge`; same reasoning as `worker.py`. No session is held
    # across a Jev request.
    "application/review_judge.py": {API},
    # Runs only inside `treg-worker reviews body-pilot`; same reasoning as `worker.py`. Reads only,
    # and no session is held across an archive read or a Jev request.
    "application/review_body_pilot.py": {API},
    # Read only by the review judge, pilot and audit, which run only inside `treg-worker reviews`;
    # same reasoning as `worker.py`. One short read per review, closed before the archive read.
    "application/review_answers.py": {API},
    # One lookup by key before and after the object read of a single call, closed around that read.
    "application/call_objects.py": {API},
    # Runs only inside `treg-worker`; same reasoning as `worker.py`. No session is open around storage.
    "application/call_object_worker.py": {API},
    "application/call_object_erasure.py": {API},
    "application/call_object_check.py": {"read_session_maker", API},
    # Off-request: the queue for uploads that failed, and the check of those that landed.
    "application/call_object_writer.py": {BACKGROUND},
    # Runs only inside `treg-worker reviews body-audit`; same reasoning as `worker.py`.
    "application/review_body_audit.py": {API},
    # Runs only inside `treg-worker spend rollup`; same reasoning as `worker.py`.
    "application/key_spend_rollup.py": {API, "read_session_maker"},
    # Runs only inside `treg-worker usage rollup` and `usage keep-last-seen`; same reasoning as `worker.py`.
    "application/call_usage_rollup.py": {API, "read_session_maker"},
    # Runs only inside `treg-worker tagspend rollup`; same reasoning as `worker.py`.
    "application/tag_spend_rollup.py": {API},
    "application/db_watch.py": {API},  # scheduled worker only
    # `refresh` runs only inside `treg-worker rankings refresh`; the page reads one saved row.
    "application/rankings.py": {API},
    # Short reads and single writes per request, each closed before any picture storage I/O; the
    # activity fold runs only inside `treg-worker showcase activity`, same reasoning as `worker.py`.
    "application/showcase.py": {API},
    "application/images.py": {API},
    # Runs only inside `treg-worker admin purge-evidence`; same reasoning as `worker.py`.
    "application/evidence_retention.py": {API},
    # Runs only inside `treg-worker admin reencrypt-credentials`; same reasoning as `worker.py`.
    "application/credential_reencrypt.py": {API},
    # Runs only inside `treg-worker admin rotate-fernet`; same reasoning as `worker.py`.
    "application/fernet_rotation.py": {API},
    # Runs only inside `treg-worker` and `python -m treg upgrade`; same reasoning as `worker.py`.
    # The backfill's replica lag check reads the replica.
    "application/call_record_partitions.py": {API, "read_session_maker"},
    # Off-request writers.
    "audit.py": {BACKGROUND},
    "application/allowance_sweep.py": {BACKGROUND},
    "application/affiliates.py": {BACKGROUND},
    # Request-shaped: the owner delete route and `treg-worker admin erase-archive`, in short
    # transactions with the connection released around object I/O (archive.md, "Opting out").
    "application/archive_erasure.py": {API},
    # Runs only behind `/admin/users/{id}`, one staff request at a time, with no session open
    # around object I/O.
    "application/account_deletion.py": {ADMIN},
    # Runs only inside `treg-worker admin erase-call-data`; same reasoning as `worker.py`.
    "application/call_data_erasure.py": {API},
    "application/archive_retention.py": {API},
    "bootstrap.py": {BACKGROUND},
    # `lookup` is on the API pool inside a caller's /call/; every write here is background.
    "archive.py": {API, BACKGROUND},
    # Request fallbacks use API, the admin viewer keeps ADMIN, and observation/initialization
    # share archive's background budget. R2 I/O holds none of these connections.
    "archive_bodies.py": {API, ADMIN, BACKGROUND},
}


def _maker_names(tree: ast.AST) -> set[str]:
    """Both spellings. `from ...infra.db import session_maker` is the common one, but `application/
    auth.py` reaches it as `database.session_maker` off a module import — a form the first version
    of this guard missed entirely, which is the whole failure mode it exists to prevent."""
    names = {alias.name
             for node in ast.walk(tree)
             if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("db")
             for alias in node.names if alias.name.endswith("session_maker")}
    names |= {node.attr for node in ast.walk(tree)
              if isinstance(node, ast.Attribute) and node.attr.endswith("session_maker")}
    return names


@functools.cache
def _modules_opening_sessions() -> dict[str, ast.AST]:
    out = {}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        if _maker_names(tree):
            out[path.relative_to(SRC).as_posix()] = tree
    return out


def test_every_module_that_opens_a_session_is_classified():
    """The guard that outlives this PR. A new module reaching for a pool must say which one and be
    listed above; the previous version of this test was parametrized over a single file and would
    have noticed none of it."""
    assert set(_modules_opening_sessions()) == set(EXPECTED_MAKERS)


@pytest.mark.parametrize("module_file", sorted(EXPECTED_MAKERS))
def test_each_module_reaches_only_for_its_own_pools(module_file):
    assert _maker_names(_modules_opening_sessions()[module_file]) == EXPECTED_MAKERS[module_file]


def test_the_three_pools_are_separate_engines_on_a_real_database():
    """On Postgres each class of work gets its own connections; on sqlite there is no pool to
    protect and file-level write locks cannot be shared, so all three alias one engine."""
    engines = {infra_db._engine, infra_db._admin_engine, infra_db._background_engine}
    assert len(engines) == (1 if infra_db._is_sqlite else 3)


def test_the_background_pool_fits_every_consumer_not_just_the_throttled_ones():
    """Sizing the pool below its real concurrent demand makes the bounds fight: the loser waits
    `pool_timeout` and then DROPS its row, which for audit is the failure evidence a burst just
    produced.

    The first version of this test asserted `pool_size >= audit_sem + archive_sem` and passed at 8
    while four more consumers — including `adsconv`, which holds a slot across two Google round
    trips — drew on the same slots. A guard that names a property it does not check is worse than
    no guard, so this walks `BACKGROUND_CONSUMERS` and the two semaphores must match their entries."""
    from treg import archive, audit
    from treg.application import call_object_writer
    from treg.application.call import first_free_call, idempotency

    consumers = infra_db.BACKGROUND_CONSUMERS
    assert consumers["first_free_call._record"] == first_free_call.MAX_WRITES
    assert consumers["idempotency._start_storing"] == idempotency.MAX_STORING_WRITES
    assert consumers["call_object_writer"] == call_object_writer.MAX_WRITES
    assert consumers["audit._flush"] == audit._MAX_CONCURRENT_WRITES
    assert consumers["archive._store/_touch"] == archive._MAX_CONCURRENT_WRITES
    assert infra_db.POOL_SPECS["background"]["pool_size"] >= sum(consumers.values())


def _background_sites(tree):
    from collections import Counter
    class Sites(ast.NodeVisitor):
        def __init__(self):
            self.functions = []
            self.sites = Counter()
        def visit_AsyncFunctionDef(self, node):
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()
        visit_FunctionDef = visit_AsyncFunctionDef
        def visit_Name(self, node):
            if node.id == BACKGROUND and self.functions:
                self.sites[".".join(self.functions)] += 1
        def visit_Attribute(self, node):
            if node.attr == BACKGROUND and self.functions:
                self.sites[".".join(self.functions)] += 1
            self.generic_visit(node)
    visitor = Sites()
    visitor.visit(tree)
    return visitor.sites


BACKGROUND_SITES = {
    "application/callers.py:write_last_used": "api_keys last used",
    "bootstrap.py:_lifespan.lifespan": "adsconv.worker",
    "bootstrap.py:create_app": "catalog observation refresh",
    "audit.py:_write_batch": "audit._flush",
    "audit.py:_delete_rowless": "audit._flush",
    "archive.py:_store_first": "archive._store/_touch",
    "archive.py:_store_locked": "archive._store/_touch",
    "archive.py:_touch_write": "archive._store/_touch",
    "archive.py:_object_being_deleted": "archive._store/_touch",
    "archive.py:_ignored_matches": "archive._store/_touch",
    "archive.py:_read_change_body": "archive._store/_touch",
    "archive.py:flush_stats": "archive._store/_touch",
    "archive_bodies.py:_db_fallback": "archive._store/_touch",
    "archive.py:prune_once": "archive.prune_worker",
    "application/call_object_writer.py:_handed_over": "call_object_writer",
    "application/call_object_writer.py:_check_landed": "call_object_writer",
    "application/allowance_sweep.py:worker": "allowance_sweep.worker",
    "application/affiliates.py:worker": "affiliates.worker",
    "application/call/first_free_call.py:_record": "first_free_call._record",
    "application/call/idempotency.py:_store_idempotent._finish._write": "idempotency._start_storing",
}


def test_every_background_session_site_is_named_in_the_consumer_list():
    actual = {f"{module}:{function}": count
              for module, tree in _modules_opening_sessions().items()
              for function, count in _background_sites(tree).items()}
    assert actual == {site: 1 for site in BACKGROUND_SITES}
    assert set(BACKGROUND_SITES.values()) <= infra_db.BACKGROUND_CONSUMERS.keys()


def test_the_spec_is_what_the_engines_were_actually_built_with():
    """The spec is only documentation unless it reaches SQLAlchemy."""
    if infra_db._is_sqlite:
        pytest.skip("sqlite pools are not sized")
    for name, engine in (("api", infra_db._engine), ("admin", infra_db._admin_engine),
                         ("background", infra_db._background_engine)):
        assert engine.pool.size() == infra_db.POOL_SPECS[name]["pool_size"], name
        assert engine.pool._max_overflow == infra_db.POOL_SPECS[name]["max_overflow"], name


def _override(raw: str) -> dict[str, dict[str, int]]:
    base = {"admin": {"pool_size": 2, "max_overflow": 0}}
    return infra_db._apply_overrides({k: dict(v) for k, v in base.items()}, raw)


def test_a_bad_override_is_ignored_rather_than_fatal():
    """This knob gets reached for during an incident, by someone in a hurry. A typo in it must not
    be what stops the server from booting — but the good half of the line still applies."""
    patched = _override("admin.pool_size=9,nonsense,ghost.pool_size=4")
    assert patched["admin"]["pool_size"] == 9


@pytest.mark.parametrize("raw", ["admin.poolsize=16", "admin.pool_sizes=16", "admin.x=4"])
def test_a_misspelled_override_field_is_rejected_not_invented(raw):
    """`specs[pool][field] = ...` happily creates a key nothing reads. The previous version of this
    test used `admin.x=y`, which passed only because `int("y")` raises — it never checked the field
    name at all. An operator who mistypes mid-incident must not be left believing they resized it."""
    assert _override(raw) == {"admin": {"pool_size": 2, "max_overflow": 0}}


@pytest.mark.parametrize("raw,field", [
    ("admin.pool_size=0", "pool_size"),
    ("admin.pool_size=-1", "pool_size"),
    ("admin.max_overflow=-1", "max_overflow"),
])
def test_an_override_cannot_smuggle_in_unlimited_connections(raw, field):
    """SQLAlchemy reads `pool_size=0` and `max_overflow=-1` as UNLIMITED, not as "off" — and
    `pool_size=0` silently sets `_max_overflow=-1` too. Someone typing `-1` to mean "no overflow"
    would uncap connections against the ~100 ceiling: the 2026-08-15 outage, entered through the
    knob added to prevent outages."""
    assert _override(raw)["admin"][field] == {"pool_size": 2, "max_overflow": 0}[field]


def test_the_admin_gate_and_its_handlers_share_one_dependency():
    """FastAPI caches dependencies per request BY IDENTITY, so a gate on `get_session` under a
    handler on `get_admin_session` puts admin traffic back on the API pool through the back door.
    The symptom would be a doubled connection count, not a failure — hence a test."""
    app = bootstrap.create_app()
    admin_routes = [r for r in app.routes
                    if isinstance(r, fastapi_routing.APIRoute) and r.path.startswith("/admin")]
    assert admin_routes, "expected /admin routes to be mounted"
    offenders = []
    for route in admin_routes:
        makers = {d.call for d in route.dependant.dependencies}
        makers |= {d.call for parent in route.dependant.dependencies for d in parent.dependencies}
        if infra_db.get_session in makers:
            offenders.append(route.path)
    assert offenders == []
