---
title: Enforced import boundaries
status: shipped
sources:
  - pyproject.toml
  - src/treg/domain/plugins/__init__.py
  - src/treg/domain/suppression/__init__.py
  - .github/workflows/ci.yml
  - src/treg/application/__init__.py
  - src/treg/application/call/__init__.py
  - src/treg/application/call/access.py
  - src/treg/application/call/authorize.py
  - src/treg/application/call/idempotency.py
  - src/treg/application/call/overflow.py
  - src/treg/application/call/overflow_budget.py
  - src/treg/application/call/route.py
  - src/treg/domain/catalog/routing/__init__.py
  - src/treg/application/call/intake.py
  - src/treg/application/call/resolve.py
  - src/treg/application/call/reserve.py
  - src/treg/application/call/settle.py
  - src/treg/application/call/evidence.py
  - src/treg/application/call/service.py
  - src/treg/application/call/types.py
  - src/treg/client_identity.py
  - src/treg/domain/__init__.py
  - src/treg/domain/governance/__init__.py
  - src/treg/domain/governance/access.py
  - src/treg/domain/governance/archive_objects.py
  - src/treg/domain/governance/budgets.py
  - src/treg/domain/governance/teams.py
  - src/treg/domain/governance/usage.py
  - src/treg/domain/identity/__init__.py
  - src/treg/domain/identity/access.py
  - src/treg/domain/connections/__init__.py
  - src/treg/domain/connections/authorization.py
  - src/treg/domain/connections/oauth_flow.py
  - src/treg/domain/connections/refresh.py
  - src/treg/domain/money/__init__.py
  - src/treg/domain/feedback/__init__.py
  - src/treg/domain/asynctasks/__init__.py
  - src/treg/domain/capacity/__init__.py
  - src/treg/infra/upstream/__init__.py
  - src/treg/infra/upstream/injectors.py
  - src/treg/infra/upstream/relay.py
  - src/treg/infra/upstream/aggregators/__init__.py
  - src/treg/infra/upstream/limiter.py
  - tests/test_call_architecture.py
  - tests/test_import_lightness.py
  - tests/test_router_queries.py
  - tests/test_domain_interfaces.py
related:
  - architecture/composition.md
  - architecture/money.md
  - interface/cli.md
---

# Enforced import boundaries

The contracts are `[tool.importlinter]` in `pyproject.toml`, which is the complete list; CI runs
`uv run --locked lint-imports` in the `test` job. AGENTS.md states the layering and the sanctioned
domain edges. This fragment records only what the contracts and tests cannot say.

## Lightweight CLI

- The lightweight CLI contract forbids *direct* server-extra imports from the named modules.
  Indirect imports are allowed because optional proxy dependencies load lazily inside internal
  modules; `TYPE_CHECKING` imports are excluded because they never load at runtime.
- The two lazy, function-local server imports (`treg.cli -> cryptography` for the optional proxy,
  `treg.localrun -> sqlmodel` for the server-side grant path) are in `ignore_imports`, with unmatched
  ignores raised as errors so a renamed edge cannot leave a stale exception.
- An ignore covers a whole module edge, so it cannot catch either import moving to module scope.
  `tests/test_import_lightness.py` closes that gap by importing every lightweight module in a fresh
  subprocess and asserting no server dependency root is loaded.
- `treg.domain.asynctasks` is a stdlib-only leaf shared with the light CLI (`cli.await_async_task`
  uses its terminal classification) so the CLI awaiter and the settlement worker cannot disagree
  about what "done" means. It is on the lightness list as well as under its contract.
- `treg.routers.views` is response shape the server renders and the light CLI prints: stdlib and
  `toon_format` only, so it is on the lightweight contract, and so is `treg.routers` itself, whose
  `__init__` the CLI imports on the way. The server glue that runs those views is
  `treg.routers.view`, outside the contract.
- The R2 SDK (`obstore`) ships only in `[server]`; `infra.object_store.open_r2` loads it lazily.
- The phone number library (`phonenumbers`) ships only in `[server]`; `application.suppression`
  and `application.phone_keys` load it lazily. The second keys a number for staff add and for the answer
  rule, so the call path never imports the staff module. The suppression domain contract forbids it, so the request check reads phones without
  it ([suppression](suppression.md)).
- The payment protocol SDK (`mpp` from `pympp`) ships only in `[server]` and may be imported only by
  `treg.infra.agent_payments.tempo` and `treg.infra.agent_payments.x402`; bootstrap builds the
  concrete rails ([agent payments](agent-payments.md)).

## The layers contract

`routers`, `mcp`, `mcp_calls` and `mcp_files` are one layer joined by `:`, not `|`: the MCP server is an adapter
like the routes and shares their views and translation, so they may import each other. What the
contract forbids is `application` or `domain` importing any of them.

## Where older code still breaks the rules

Each list below may shrink and must not grow.

- **Domain edges.** The independence contract's `ignore_imports` holds the four sanctioned edges
  (AGENTS.md) as package wildcards and every tolerated edge as one exact import, so a second import
  between the same two domains still fails. Two tolerated edges run through top-level modules:
  `identity.health` reaches `connections` through `treg.health`, and `tools.bindings` imports the
  CLI's `treg.localrun`.
- **A domain on FastAPI.** `identity.access` holds the request dependencies (`require_member` and
  friends), the one domain module the web-framework contract excuses.
- **Routers that query.** `tests/test_router_queries.py` lists the adapters that still build
  queries; a router may take an `AsyncSession` to hand down, but anything else from `sqlalchemy` or
  `sqlmodel` fails it.
- **Infra importing inward.** `infra` is in no layers contract because `infra.upstream.relay`
  imports `application.call.types`, and `infra.catalog_observations`, `infra.route_quality`,
  `infra.imaging`, `infra.oauth_refresh` and `infra.upstream.aggregators` import a domain.

## Why some contracts look stricter than needed

- `treg.domain.money` cannot import `treg.audit`: money correctness must never flow through the
  best-effort audit path, which drops rows under load.
- The catalog contract forbids `treg.oauth_providers` because that module imports
  `domain.connections`, and the indirect-import allowance would otherwise let the catalog reach a
  sibling domain unseen. Provider display names arrive through
  `bootstrap.configure_provider_labels` instead, and the pricer a price table is quoted with
  (the call runtime's, which reads `domain.money`) through `bootstrap.configure_table_price`.
  `treg.mcp` loads the catalog at import, so it wires the same pricer just before.
- `treg.domain.plugins` holds a provider's pure functions that catalog rows name
  ([catalog-schema](catalog-schema.md)). Replay runs them, so its contract forbids every I/O path:
  models, infra, config and the network, database and storage clients. The catalog domain calls
  them when a row's outcome rule names one (`domain.catalog.outcome`), the one sanctioned edge into
  this domain.
- `treg.domain.suppression` (the people opt-out rules) is a leaf: beside the standard library it
  imports only the pure `treg.jsonspans`. It forbids config,
  models, infra and every sibling domain, the catalog included. The list holds only digests, so
  the rules that normalize and key an identifier must be testable alone and must not drift between
  the staff add and the call check: the key, the endpoint's `people_data` row and its LinkedIn
  identity fields arrive as arguments from `application`, never read here.
- Domain contracts exist only for packages that exist; do not add placeholder domains to make a
  future boundary look active.
- `treg.archive` has no contract of its own, and the call application imports it.

## Guards in tests

`tests/test_call_architecture.py` pins what import-linter cannot: the call runtime's write
allowlist, and that the money primitives used inside a call transaction never `db.commit` or
`db.rollback` (the lazy stale-hold reap keeps its own committing boundary). Both carry mutation
self-checks. The allowlist includes the archive body PUT and the post-relay provider-resource
ownership writes because each must be made by the call that received the provider's successful
response, outside any DB transaction.

`tests/test_domain_interfaces.py` pins a domain's interface, which import-linter cannot see: code
outside a domain imports or reads no `_` name of it, and reaches a domain subpackage only through
its `__init__` or a module `ENTRY_MODULES` names. A subpackage added later is closed until listed.
A helper another domain or layer needs is public; drop its underscore rather than reach past it.

The `test-postgres` CI job runs the whole suite on Postgres because SQLite's permissive adapter
hides naive-UTC datetime mistakes that asyncpg rejects.
