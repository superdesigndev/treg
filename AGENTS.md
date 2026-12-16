# tools-registry (`treg`) - guide for every coding agent

<!-- Editors: CLAUDE.md imports this file; Codex and Cursor read it directly. -->

treg is the tool catalog for an agent: one base URL, one token, and the agent can call a curated
catalog of external endpoints plus its own team's tools without ever holding an API key. The
load-bearing mechanic is a proxy that makes the caller's **real upstream request**, injects the
credential server-side when one is required, and relays the answer verbatim. A catalog endpoint
explicitly verified as public can instead relay with no injected credential. We never model an
upstream API.

## Public repository

Everything committed here is public, comments and commit messages included. Describe the hosted
treg.to service only by mechanism, never by its numbers, dates, hosts, instance counts or
schedules. If a private checkout exists at `../treg-internal`, read its `AGENTS.md` before
changing production behavior.

## Non-negotiables

Everything else in this file is guidance; these are the contract, and they win over any other passage.

1. A team's own key always wins over treg's, is never metered, and is never routed or overflowed,
   with three exceptions. The own-key fallback, on by default (`own_key_fallback` in the team's
   settings; `TREG_OWN_KEY_FALLBACK=false` turns it off for all): a root catalog call the team's own
   key fails (401, 402, 403, 429, or read as out of money or allowance) is sent once more as a
   separate metered child (`{call_ref}:fallback`) on treg's key, relayed unaltered and marked
   `X-Treg-Served-Via: own-key-fallback`. The own-key credit hold, off by default
   (`TREG_OWN_KEY_CREDIT_HOLD_S`): after a streak of out-of-credit answers on one own key for one
   endpoint, treg answers that key's next calls there itself with a typed 402, before sending. The
   people opt-out refusal on every key, off by default (`TREG_SUPPRESSION_ENABLED`,
   [suppression](docs/context/architecture/suppression.md)); an answer on such a tool is checked
   too (rule 4). Their exact conditions live in
   [proxy-model](docs/context/architecture/proxy-model.md). An operator's exact org/endpoint call
   allowance applies to every credential tier and counts admitted logical calls, not money
   ([org-endpoint-quota](docs/context/architecture/org-endpoint-quota.md)).
2. A hold (the balance `reserve` sets aside for one call) is settled or released exactly once, on
   every path: timeout, cancellation and exceptions included. A call of a team on the money
   allowance takes its reservation from the allowance instead, and that take is charged or given
   back exactly once on the same paths ([money](docs/context/architecture/money.md)).
3. A request holds zero database connections while upstream, object-storage, KMS or payment-rail
   (chain or facilitator) I/O is in flight. Keep `reserve` and `settle` separate; read archive
   pointers, close the session, then fetch bytes; verify or settle a payment, then open the session;
   end the transaction before a credential is opened or sealed.
4. Plain `/call/` is a faithful relay of the caller's real request and the upstream's real answer.
   Never add upstream-specific modeling. Every change treg makes is one of the cases below; each
   case's exact rules, bounds and switches live in
   [proxy-model](docs/context/architecture/proxy-model.md), and a new case goes there and is named
   here.
   - To the request: the injected credential (on treg's shared key, one of treg's accounts for the
     provider, among those serving the endpoint and fixed for anything that account created; with companions such as Meta's
     `appsecret_proof` or a credential path segment); the transport headers listed in
     `src/treg/infra/upstream/relay.py`; on treg's shared key only, the re-scoped
     `Idempotency-Key`, treg's own `User-Agent` and the `client_header` and `partner_header` values
     the provider file names; the `ceiling_param` query pair, never over a caller's own value; and
     a keyless agent payment's credential, consumed and removed (a request carrying any treg
     credential is never read for a payment). A credential binding with `location: "json"`
     reserializes the body: never use it with an upstream that signs or hashes the raw body.
   - To the answer: injected credentials the provider echoes are masked, always in an error body
     and in any other answer only on a row marked `echoes_credential`. On an unmarked row a 2xx
     that quotes a credential reaches the caller as received and, on treg's key, is archived as
     received (stored copies are masked when read); marking the row is the remedy. Also: platform
     tokens (`issued_token`) on an end user's connection are masked; upstream copies of treg's own
     `X-Treg-Hint`, `X-Treg-Hint-Text`, `X-Treg-Review`, `X-Treg-Result-State`, `X-Treg-Routed-Tool`
     and `X-Treg-Sponsored-Outcome` are removed; the reported-charge member is removed behind
     `TREG_STRIP_REPORTED_CHARGE`; and, on treg's shared key only, an answer saying treg's account
     is out of money or allowance becomes the uncharged typed 503 `provider_capacity_unavailable`.
     A team's own key is relayed unchanged.
   - On a `people_data` row, only while `TREG_SUPPRESSION_ANSWER_MODE` is `enforce`: an answer
     naming someone on the people opt-out list is changed or withheld before a caller, replay or
     archive sees it. A listed row in a list of people is removed, every other byte as sent, and
     `X-Treg-Opted-Out-Rows` counts them. Any other case is withheld whole (451 `opted_out_answer`,
     or a typed 502/503) and the hold is released. A job's direct result link (`result_links`)
     becomes a note unless a known non-people row started it. A changed answer costs the normal
     price; no total or paging key is rewritten. An own-key answer there is read whole up to 8 MiB.
     Overflow answers, hub script output and async results are checked; a withheld child ends a
     routed call, free; an uncharged job is released
     ([suppression](docs/context/architecture/suppression.md)).
   - An answer treg must read for settlement or ownership evidence is read whole up to a bound; one
     past it fails uncharged, never a successful prefix.
   - Routed endpoints and overflow wrap a child's answer and say so; they never alter it. They are
     the only two cases where treg chooses a provider. Routing headers live in
     [catalog](docs/context/architecture/catalog.md).
   - `/table/` and `/tasks/{call_id}` never change what `/call/` returns; only enforce mode's
     people opt-out check does, as above.
5. Balances change only through money's six entries: grant, topup, reserve, settle, release,
   revoke. `revoke` only takes back the unspent credit of one top-up Stripe refunded (and its
   bonus, in proportion), never another payment's block and never below the unheld balance.
   There is no adjustment entry; an ops correction is a grant.
6. Every new way into a call and every new team-level control fills its column or row of
   `src/treg/application/call/controls.py`, a reason per cell, and `tests/test_call_controls.py`
   passes.

**Changing an invariant means editing this file in the same PR.** Routed endpoints once shipped
while this file still said "no router", and agents built against a constitution that was wrong.
This file states each invariant and names its cases; bounds, headers, switches and per-subsystem
detail go in the fragment, never here (`tests/test_agents_md.py` caps its size).

## Where the truth lives

- **Design docs are fragments.** `docs/context/` holds one per subsystem, each naming its
  `src/treg/*` sources in frontmatter; `docs/context/README.md` is the generated index and the
  start. Read the fragment before changing an area (the `tools-registry-context` skill in
  `.agents/skills/` loads it).
- **Before pushing:** `bash .agents/skills/tools-registry-context/scripts/drift.sh` lists the
  fragments naming the sources you changed. Fix what your change made false, in the same commit.
  Add a sentence only if the next person would otherwise change the code wrongly; code and tests
  show the rest.
- **Agent-facing files are the product's front door**, not documentation: `src/treg/web/llms.txt`
  and `src/treg/web/skill.md` (installed into every agent by `install.sh`). They, `README.md` and
  this file must agree on how treg works; a behavior change asks whether all four move.
- **Two files move together** or they drift: `src/treg/web/tutorial.js` (the only interactive
  source) and its hand-kept prose mirror `src/treg/web/tutorial.md`.
- `README.md` is the overview and quickstart, `USAGE.md` the CLI reference, `CONTRIBUTING.md` the
  dev setup, `SECURITY.md` required reading before touching the proxy, runners, auth or secrets.

## Architecture

### Four layers

`routers/` -> `application/` -> `domain/` -> `infra/`. Imports point inward only.

| Layer | Owns | Never |
|---|---|---|
| `routers/` | HTTP and MCP translation in, response shape out | business rules, query orchestration, money |
| `application/` | use-case sequencing, transaction boundaries, compensation, cross-domain composition | empty wrappers around one-domain CRUD |
| `domain/` | rules explainable and testable alone, by subsystem under `src/treg/domain/` | routers, application, concrete SDKs |
| `infra/` | DB engine and sessions, crypto, upstream relay and SSRF, ratestore, the shared key-value store, email, Stripe | decisions |

- Domains do not import each other, with four sanctioned edges: `governance -> identity`,
  `tools -> connections`, `capacity -> catalog` (read-only), `catalog -> plugins` (the functions its
  rows name). `identity` and `money` are leaves.
  import-linter enforces the layering (`[tool.importlinter]` in `pyproject.toml`, run by CI);
  `docs/context/architecture/import-boundaries.md` explains each contract.
- `bootstrap.py` alone knows concrete implementations. `api.py` is the legacy `all`-role
  entrypoint, not where logic goes. `audit.py` is best-effort and drops rows under load, so nothing
  that must persist goes through it; `analytics` is read-only.

### Writes

- **Session discipline.** The application use case opens the session and is the only place that
  commits; domain functions never commit or roll back. A commit mid-flow silently breaks
  compensation, and no import rule can catch it. Money's public `reserve`, `settle` and `release`
  commit by design; a few other domain commits remain. Do not add another; move one out when you
  touch it.
- **Table ownership.** One writer module per table; cross-domain reads are fine. Three recorded
  exceptions: only money writes `org.balance_micro`, the daily-spend counter (`spent_today_*`) and
  the auto-top-up fields; the call runtime may persist an OAuth token refresh into `secret`; audit
  writes `callrecord`, domains only read it (`application/evidence_retention.py` also updates it,
  blanking the two evidence columns past retention or on an erasure request, with the erased
  call's archive pointers, params hash and the path part of its upstream URL).
- **Named only-writers.** `domain/referrals.py` (the referral affiliate flag and its events),
  `application/showcase.py` (the `Showcase*` tables), `application/images.py` (the avatar keys),
  `application/lifecycle_email.py` (`LifecycleEmail` and the opt-out mark) and
  `application/agent_payments.py` (`AgentPayment`). The private admin is the only runtime writer of
  `FeedbackHandling` and acts on showcase only through `/admin/showcase/*`. Each one's fragment
  says what it owns.
- **The call runtime is self-contained.** `src/treg/application/call/` depends on no management
  code (routes, login, OAuth consent, Stripe top-up), reads only membership, deny rules,
  credentials, catalog prices, balances and the people opt-out list (plus, when a policy extension
  asks `call_admission`, the team's first owner and whether it ever bought credit), and writes
  only what `tests/test_call_architecture.py` allowlists. Extend the test's allowlist in the same
  PR as any new write, and expect the reviewer to ask why.
- **The tool hub** (`application/hub/`, behind `TREG_HUB_ENABLED`) runs a maker's recipe as ordinary
  calls, each step through `execute_call` under its own hold; the seller's price settles to the
  maker through `money.settle_to_in_transaction`, the only cross-team money movement. A script runs
  in a separate process with no network; `ctx.call` is its only road out. See
  `docs/context/architecture/hub.md`.
- **Signup credit.** Once per new verified user and once per inbox (aliases share one), enforced by
  a user-level atomic claim plus a `SignupPromoClaim` row committed with the grant. Team deletion
  never restores eligibility; an invitation code is not email proof.
- **Policy extensions restrict, except the sponsor points** (`src/treg/policy.py`): `signup_credit`
  may defer that grant and `call_admission` may refuse a call treg's own money would pay for; a slow
  or failing one allows, and a call on the team's own credential is never asked. The sponsor points
  let a deployment's extension grant a sponsored call the deployment or a sponsor pays for, only on
  endpoints it lists one by one in pools, which must pass treg's public scope rule or treg does not
  start; they fail closed and get the same `CallAdmissionContext` (`funding="sponsored"`). See
  `docs/context/architecture/policy-extensions.md`.
- **Money.** Everything is **integer micro-USD** - never floats, never cents. The Stripe SDK lives
  only in `infra/stripe.py`, orchestration in `application/billing.py`, and `reconcile.py` is
  read-only. See `docs/context/architecture/money.md`.
- **The archive is keyed by whose question it is.** An own-credential answer reaches other teams
  only where the endpoint declares `cache.sharing: public`; a provider's storage licence never
  decides that. A team that opted out (`Org.archive_opt_out_at`) and a call on an end user's
  connection are neither served from nor recorded into it; erasing what is stored is a separate
  act, never a side effect of the switch. See `docs/context/architecture/archive.md`.

### Security guards that look redundant on purpose

`expose_dev_code` (dev OTP only on a local sqlite database, `config.py`), the call-time SSRF check
(`infra/upstream/ssrf.py`), the fail-loud missing-Fernet-key check in `verify_db`, and
the unconditional `POST /run` denial (`api.py`). The server holds no CLI execution code; the route
only tells old clients so. Do not bring it back: an executable allow-list and rlimits are not an
isolation boundary. Read the fragment before touching any of them.

## Development

```bash
uv run --frozen python -m pytest -q tests/test_x.py   # while working: the files you touch
uv run --with pytest-xdist pytest -n auto -q   # once, before opening the PR (SQLite)
uv run --frozen python -m pytest -q            # serial: debugging one test, or order
uv run treg --help                             # the CLI from this checkout
uv run python -m treg                          # the server
uv run lint-imports                            # the import-linter contracts (CI runs this too)
uv run ruff check                              # lint, config in pyproject.toml (CI runs this too)
scripts/dev-local.sh up                        # live dev stack on :18790 with its own sqlite DB
(cd cli && go vet ./... && go test ./...)      # the binary CLI (Go)
TREG_GO_BUILD=1 uv run --with pytest-xdist pytest tests/cli_go -n auto   # its parity with the Python CLI
```

While working, run the test files your change touches, in seconds; run the whole suite once,
before opening the PR. CI runs the whole suite on Postgres on every push, so a whole local run
after each edit only repeats it, slower.

xdist is pulled via `--with`, not the lockfile, as in CI. Every test process gets its own
database (a sqlite file per pid; under `TREG_TEST_DB_URL`, a Postgres database per xdist worker),
so parallel runs and side-by-side runs never share one. CI runs the whole suite on Postgres, where
production runs, and only a few local-development files on SQLite: a test must pass on both, and
Postgres enforces what SQLite lets by (foreign keys, 32-bit integers, no dev sign-in code; seed
teams with `conftest.seed_teams`, read sign-in codes with `conftest.email_code`).

- **Dependencies change through `uv add` or `uv lock`, never by hand.** `pyproject.toml` pins
  `required-version` so an old uv refuses to run instead of rewriting `uv.lock`; CI uses `--locked`.
- **The binary CLI** in `cli/` (Go, its own module) is replacing the Python CLI, which is frozen:
  a new command goes to the Go CLI, and the two keep the same output, exit statuses and files,
  proved by `tests/cli_go`, except the differences `cli-binary.md` names ("Compatibility with the
  Python CLI") and the harness's `normalize` spells out. See `docs/context/interface/cli-binary.md`.
- **The package is split.** The base install is the light CLI; the FastAPI/DB stack is the
  `[server]` extra, the certificate authority is `[proxy]`. Never import a heavy dependency at the
  top of a CLI-path module; the "Lightweight CLI modules" import-linter contract lists them and
  fails the build.
- **The dashboard** lives in `frontend/` (Vue components, TypeScript entry/transport, Vite).
  Build with `bash scripts/build-dashboard.sh`; generated assets in `src/treg/web/dashboard/`
  ship with Python. Run `npm --prefix frontend test` and `npm --prefix frontend run test:e2e`.
  Existing Options API use cases live in `frontend/src/state/`; preserve their session and
  navigation behavior when narrowing component state. Never put dashboard logic back into HTML.
  Manage third-party browser libraries through pinned npm packages or version-pinned CDN URLs;
  do not commit copied library builds. Keep critical app runtimes available from the npm build.
- **Schema.** Alembic owns it (`src/treg/alembic/versions/`); every schema change is a revision.
  Startup only verifies the revision and refuses to boot when behind; migrations run only via
  `python -m treg upgrade`.
- **No new foreign keys.** Keep referential rules in domain and application code, where a reader
  sees them, not in database triggers that fire on every write. A foreign key adds a share lock on
  the parent row to every child insert, and a lookup of every referencing table to every parent
  delete; on an unindexed referencing column that lookup is a scan of the whole child table, per
  deleted row. Do not drop existing ones in passing, but a delete path over a table that is still
  referenced must have every referencing column indexed.
- **Count the rows a query scans before it runs on the primary.** Run `EXPLAIN` against the replica
  and read the plan, not the size of the result: a query returning a few thousand rows can scan
  a whole large table once per candidate row. Write `NOT EXISTS`, never `NOT IN (subquery)`, against
  a large table; past `work_mem` the latter cannot be hashed and rescans the subquery per row. A
  statement that runs long on the primary holds back vacuum for every table, the hottest included.

## Working agreement

- Keep the suite green. Conventional Commits (`feat(scope): ...`, `fix: ...`, `docs: ...`); one
  logical change per commit; the PR says what changed and why and names the fragments it updated.
- **Comments only for external constraints and public contracts**: behavior a vendor, platform
  or protocol forces on us, or a public API contract. History goes in the commit message, an
  invariant goes in a test, design goes in `docs/context` (`.agents/skills/code-quality`).
- **The SDKs follow the API.** A change to what they wrap (a `/call/` header or error, `/end-users`,
  `/catalog/*`, `/calls/*`) updates both `packages/sdk-ts` and `packages/sdk-python`, with tests and
  readmes, in the same PR, or the PR says why not. Published versions keep working. See
  `docs/context/architecture/sdks.md`.
- `/mcp/v2/` is deprecated and in maintenance-only compatibility mode during migration. New MCP
  features, copy, and schema changes go to `/mcp/` only and do not require `/mcp/v2/` parity.
  Changes to shared call, search, or auth code must preserve existing `/mcp/v2/` behavior until retirement.
- **Every tool row carries `added:`**, the UTC day it reached main (`scripts/catalog_added.py`
  writes today's where it is missing). Never change an existing one without the
  `added-date-change` label; CI compares every tool id with the base branch.
- **A catalog data PR is a few rows and a PR body.** Cache admission, comparison declarations,
  adapters and contracts are rows in `src/treg/catalog/`; each declaration carries a one-line
  reason and nothing more. The evidence (traffic, byte sizes, change observations, bodies read)
  goes in the PR body, never into a fragment or a comment. No dated per-provider sections in
  `docs/context/architecture/catalog.md`: a provider's quirk lives on its row, in the most
  specific note. A tool that takes or returns a person's data says
  `people_data` (on the row, or on its capability); the one exception, a team's own lead form
  submissions and own direct messages, says `people_data: false` (catalog-schema.md).
  Write and review every summary and note against
  `docs/context/architecture/catalog-schema.md` ("Summary and note"). No per-endpoint tests: the
  round-trip test over every shipped adapter and the validator already judge the rows, and a test
  that restates a list of declarations is deleted, not extended. Code a data change needs ships in
  the same PR as its first rows.

## When writing user-facing copy

One concept, one word. Settled deliberately - mixed vocabulary is how the old framing creeps back.

| Thing | Word |
|---|---|
| what an agent calls | **a tool** |
| the public half | **the catalog** |
| the team's half | **your own tools** (your keys and skills) |
| the server itself | **registry**, and only for that |
| connecting accounts of the people who use a team's product | **Managed Auth** |
| those people | **end users**, never the team's *customers* |

**Do not** call either half a *vault*, a *marketplace*, or *the registry*. Say what the agent can
now do, not what we store. Never use a count of endpoints or providers in this file; the catalog
changes weekly and every stale number is a lie.

**A new public page: offer it a share image.** When you add a public page, ask the person driving
the session whether it should get its own `og:image` from `scripts/og_images.py` (add the page to a
group in `GROUPS`, then run the script for that one page). Tell them that if they do not like the
current look, a new style is one more template in `LAYOUTS`. Without a card the page keeps the
site-wide `/media/og.png`. `docs/context/interface/seo.md` ("The social card") has the details.

**Do not document what is not built.** An agent that believes a feature exists fails in a way
nobody can debug. Provider choice is the easiest thing to overstate: treg compares providers, and
chooses only in the two disclosed cases of non-negotiable 4.

## Code Review Rules

- Look for security issues.
- This repository is public: flag anything the Public repository section says must not be
  committed.
- Skip speculative edge cases: report a bug only with a concrete path real usage can hit.
- Flag as P1 a degraded mode (a fallback, fail-open path, breaker or retry window) that can stay
  on after its cause is gone. Work it skips must not extend it; a new real failure may restart
  its timer. A test must show that once the dependency recovers it exits within its stated
  bound while traffic continues.
- When a change moves work from the key-value store or a queue onto the database on the call or
  money path, follow the real path: which rows it contends on, how many pool connections are held
  while it waits, and what bounds its concurrency. Ask for that evidence when the PR lacks it.
  Flag P1 when fallback traffic, from one team or several at once, can exhaust the shared pool and
  block other calls.
