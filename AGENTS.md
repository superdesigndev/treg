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

1. A team's own key always wins over treg's, is never metered, and is never routed or overflowed.
   One fallback, on by default: when a team's own key fails a root catalog call (the provider
   answers 401, 402, 403 or 429, or an error the capacity signature table reads as the account
   out of money or allowance, or the call is held out of credit), treg sends it once more as a
   separate child (`{call_ref}:fallback`) on treg's key, an ordinary metered call with its own
   hold, and relays that answer unaltered, marked `X-Treg-Served-Via: own-key-fallback`. Only a
   GET, HEAD or POST whose body treg holds, never an async or spooled row, a routed or hub child,
   a row only the team's own grant or no treg offer can serve, or a team that turned it off
   (`own_key_fallback` in its settings; `TREG_OWN_KEY_FALLBACK=false` turns it off for all). A
   child that is refused, crashes or fails unbilled leaves the own key's answer. The child is its
   own admitted call, so the protective call allowance counts it as one more.
   An operator's exact org/endpoint protective call allowance applies to every credential tier;
   it counts admitted logical calls, not money or provider credits.
   This temporary allowance permits calls when Redis state cannot be confirmed; it is not a durable cap.
   One more own-key refusal, off by default (`TREG_OWN_KEY_CREDIT_HOLD_S`): after a streak of
   out-of-credit answers from the provider on one team's own key for one endpoint, treg answers
   that key's next direct calls to that endpoint itself, before sending, with a typed 402 that
   quotes the provider's last answer, for a fixed short hold that held calls cannot renew.
   One refusal on every key, off by default (`TREG_SUPPRESSION_ENABLED`): a call to a `people_data`
   tool whose request names someone on the people opt-out list, or whose body cannot be checked, is
   refused before it is sent (451, 413, 415, or 503 while the list is not loaded), uncharged
   ([suppression](docs/context/architecture/suppression.md)).
2. A hold (the balance `reserve` sets aside for one call) is settled or released exactly once, on
   every path: timeout, cancellation and exceptions included. A call of a team the operator put on
   the allowance (`allowance.listed`: named in `money_allowance_org_ids`, or every team under
   `money_allowance_all_orgs`, never one in `money_allowance_excluded_org_ids`) may instead take
   its reservation from the team's allowance (one standing hold, mirrored in a shared counter);
   that take is charged or given back exactly once on the same paths, and a take that is never
   finished stays in the allowance hold, never spent and never charged, until the hold is closed.
   A routed child's take (only under `money_allowance_routed_org_ids` or
   `money_allowance_routed_all_orgs`) is finished by its routed parent, as its hold would be.
3. A request holds zero database connections while upstream, object-storage, KMS or payment-rail
   (chain or facilitator) I/O is in flight. Keep `reserve` and `settle` separate; read archive
   pointers, close the session, then fetch bytes; verify or settle a payment, then open the session;
   end the transaction before a credential is opened or sealed.
4. Plain `/call/` is a faithful relay: the injected credential (on treg's shared key, one of treg's
   accounts for the provider, chosen per call and fixed for anything an account created; on a
   connection to treg's own Meta app it also carries `appsecret_proof`, the HMAC of the injected
   token with the app secret, replacing any caller value; a credential half the provider reads
   from the URL path, such as an account id bound to the key, fills only its own `{name}` path
   segment), the transport headers listed in
   `src/treg/infra/upstream/relay.py`, and (on treg's shared key only) the per-org and, for pinned
   agents, per-pin re-scoping of the caller's `Idempotency-Key`, treg's own `User-Agent` in place
   of the caller's, and, where the provider file names a `client_header`, treg's opaque per-team code
   in that header (HMAC of `TREG_CLIENT_ID_SECRET` over provider and team, never a team id, name or
   email), and, where the provider file names a `partner_header` and the deployment holds a partner
   name for the account the call uses, that name in that header are the only rewrites of what the
   caller sent. One addition is allowed: when the
   catalog declares `ceiling_param` (`{in: query, name, unit: usd}` on the provider file or on that
   endpoint's `cost`), the call carries a caller ceiling, and the caller did not already send that
   query name, the call application appends `name=<remaining ceiling in USD>` to the outbound query
   before `relay()`. An explicit caller value is never rewritten. The appended pair is absent from
   the inbound query, so it does not enter `params_hash` or the archive key. A credential
   binding with `location: "json"` explicitly parses and reserializes the top-level JSON object; it
   is not byte-faithful and must never be used with an upstream that signs or hashes the raw body.
   Never add upstream-specific modeling.
   One more rewrite: every spelling of an injected credential the provider echoes back in an error
   body is masked (`***`) before the caller, an idempotent replay or the evidence row sees it, on
   every row, owned free polls included. The error body is read whole (gzip/deflate decoded) up to
   8 MiB; on a credentialed call one that cannot be scanned is replaced whole, never relayed as a
   prefix. Any other answer (a status below 400) is masked the same way only on a catalog row
   marked `echoes_credential` (a provider that writes the credential into successful answers:
   Meta's Graph rows, whose paging links carry `access_token`), before the caller, an idempotent
   replay, a task record or the archive sees it, and only where the application holds it whole: a
   metered answer or an owned free poll, both read whole already (a marked row's free answer on
   treg's key is read whole too, never streamed unread); an own-key 2xx, read whole up to
   `archive_max_body_bytes`, asked for identity when the archive records the row, otherwise with
   the request keeping only the caller's gzip and deflate and up to the larger of that and 2 MiB
   when it names a task; and an archive hit, also masked with treg's own credentials for its
   provider. Only spellings of 8 or more characters that are not all digits, never a whole-body
   replacement. Relayed exactly as without this rewrite: every answer of a row not so marked, and
   on a marked row an own-key 1xx or 3xx answer, one past that bound (it streams on, never cut), a
   spooled answer, one treg cannot decode whole (br, zstd, a multi-member gzip, or one past 8 MiB
   decoded) and one whose credentials cannot be rendered. So on a row not so marked, an answer
   that quotes a credential reaches the caller as received, is stored as received on a call on
   treg's key, and is served so on other teams' hits; marking the row is the remedy. Stored copies
   are masked with treg's own credentials for the provider off the call path: terminal task
   evidence is stored masked
   on a marked row and as received on any other, and `GET /calls/{id}/result`, Activity, the review
   judge and the staff archive read (`GET /admin/archive/body`) mask every row's stored copy when
   they read it. Error bodies aside, on a row not so marked the call path renders no spelling and
   searches no answer. A recording on a team's own credential is stored as received, since an
   answer holding a spelling of it is never recorded.
   One more, on a metered 2xx and only while the deploy switch `TREG_STRIP_REPORTED_CHARGE` is on
   (off by default): the member the row's settlement reads the provider's own charge from
   (`settle.reported.path`, or `cost.reported_charge.path` in today's spelling) is removed after
   settlement and outcome, every other byte as sent, live and archive hits alike, before the caller
   or an idempotent replay sees it. The archive keeps the answer whole; a call sending
   `X-Treg-Keep-Reported-Charge: true` keeps the member.
   One more, on every answer: the invitation headers `X-Treg-Hint`, `X-Treg-Hint-Text` and
   `X-Treg-Review` are treg's own, so an upstream's copies are removed before treg decides its
   invitation; clients show their text as treg's ([feedback](docs/context/architecture/feedback.md)).
   The same applies to `X-Treg-Result-State` and `X-Treg-Routed-Tool`. treg sets the former only
   for a classified empty metered result, and the latter only as guidance to a routed tool.
   One replacement, on treg's shared key only: an answer the capacity signature table reads as
   treg's account out of money or out of its period allowance (`balance` or `quota`, any status, a
   2xx included), that overflow did not serve and that settled at zero, reaches the caller,
   uncharged, as the typed 503 `provider_capacity_unavailable` with `Retry-After`; a masked copy of
   the provider's answer stays in the call's error evidence, and a routed call skips that provider.
   A team's own key is relayed unchanged.
   On an end user's connection, access tokens the platform issues in its answer (`issued_token` on
   the provider) are masked too, on every status; an answer that cannot be read whole within 8 MiB
   fails the call.
   A live-verified free catalog endpoint may declare an anonymous fallback; its empty binding list
   omits credential injection but does not strip or rewrite caller headers.
   Routed endpoints and overflow wrap the child's answer and say so; they never alter it. With
   `X-Treg-Route-Strict-Filters`, the wrap's `output` leaves out list rows whose own field clearly
   breaks a filter the caller sent (the contract's `row_filters`); an answer left with no row asks at
   most 2 more providers, each billed as usual (Max-Cost caps the total), and reports it in
   `_treg.strict_filtered`; `raw` keeps the child's body whole. A routed
   call reads each child's answer up to the same 8 MiB; a larger one is that child's unbilled error. With
   `X-Treg-Route-Verify`, an email or phone find makes one more linked child call (the check), with its own
   reservation and charge, and reports it in `_treg.verification`; the find's answer is not altered. With
   `X-Treg-Route-Verify: strict`, every hit is checked so before it counts: one the check rejects (the
   contract's `check.reject`) is billed as usual and not returned, and the next provider is asked, at most
   two more such hits; when none passes, the call is a miss. `X-Treg-Route-Verify: name` on a phone find
   does the same with the contract's `check_name` (is the person's name on record for the number); when the caller sent no
   name, one more linked child looks it up, with its own reservation and charge. With
   `X-Treg-Route-Confirm`, an email find keeps asking providers after a hit until another returns the
   same address, each attempt billed as usual, and reports it in `_treg.confirmation`; the answer
   returned is the first provider's, unaltered. With `X-Treg-Route-Decisive`, an email check keeps
   asking providers until one answers valid or invalid, each attempt billed as usual, and reports it
   in `_treg.decision`; the answer returned is the deciding provider's, unaltered. With
   `X-Treg-Route-Domain-Match: strict`, an email find that sent a domain keeps asking providers past a
   hit at another mail domain, each attempt billed as usual, at most two more such hits; the answer
   returned is the first on-domain hit, or else the first off-domain one, unaltered and flagged
   (`_treg.domain_match: false`). Responses needing settlement or ownership evidence are buffered by the application
   up to 8 MiB; exceeding that limit fails without charging, never returns a successful prefix.
   An endpoint declaring `spooled_response` (inline media) instead reads its metered 2xx to an
   unlinked temp file under a per-body cap and per-process budget, settles from only the paths its
   row reads (usage meters, `expect` success leaf), then relays the file byte for byte; it is never
   archived or replayed.
   Free answers needing no body evidence (an authorized final fetch, or a free `utility` reference
   list with no ownership rule) stream in full, save on a row marked `echoes_credential`.
   `/table/` runs the same call through the same road and returns it as rows and columns; it never
   changes what `/call/` returns (docs/context/architecture/table.md).
   A keyless agent-payments call (no treg credential of any kind) has its payment credential
   (`Authorization: Payment …`, `PAYMENT-SIGNATURE`, `X-PAYMENT`, `SIGN-IN-WITH-X`) consumed
   by treg and removed before the relay; nothing else it sent changes. A request carrying any treg
   credential is never read for a payment (docs/context/architecture/agent-payments.md).
   A 2xx async answer is read whole (bounded) to record the task it names, then relayed byte for
   byte save the credential masking above on a marked row; one too large streams untouched and is
   not recorded. `/tasks/{call_id}` polls that task through the same road and reads the answer
   with the descriptor; it never changes what `/call/` returns (docs/context/architecture/tasks.md).
   The people opt-out check reads a `people_data` call's query, path and body and either refuses
   the call before any relay or leaves every byte as sent; it never rewrites a request.
5. Balances change only through money's six entries: grant, topup, reserve, settle, release,
   revoke. `revoke` only takes back the unspent credit of one top-up Stripe refunded (and its
   bonus, in proportion), never another payment's block and never below the unheld balance.
   There is no adjustment entry; an ops correction is a grant.

**Changing any invariant in this file means editing this file in the same PR.** Routed endpoints
and overflow once shipped with every other doc updated while this file still said "no router";
agents then built against a constitution that was wrong.

## Where the truth lives

- **Design docs are fragments.** `docs/context/` holds one per subsystem, each naming its
  `src/treg/*` sources in frontmatter; `docs/context/README.md` is the generated index and the
  start. Read the fragment before changing an area (the `tools-registry-context` skill in
  `.agents/skills/` loads it).
- **Before pushing:** `bash .agents/skills/tools-registry-context/scripts/drift.sh` maps changed
  sources to fragments. Update them and commit the docs **in the same commit as the code**.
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
| `domain/` | rules explainable and testable alone: `identity`, `governance`, `connections`, `tools`, `catalog`, `capacity`, `money`, `asynctasks`, `feedback`, `hub` (a maker's tool made of tools: the manifest, the reference language, the graph), `showcase` (leaderboard applications, tiers, badges, consent), `images` (picture kinds, sizes and limits), `suppression` (the people opt-out list's identifiers, normalizing and digests), `plugins` (a provider's pure functions a catalog row names, resolved by import) | routers, application, concrete SDKs |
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
  blanking the two evidence columns past retention).
- **Referral affiliates.** `domain/referrals.py` alone writes `User.referral_affiliate`, its
  version and `ReferralAffiliateEvent`; the private admin calls the authenticated API. The flag
  exempts only future qualification from the per-referrer cap, never abuse gates or historical
  capped records. See `docs/context/architecture/money.md`.
- **Feedback handling.** This repo owns `FeedbackHandling` and `FeedbackHandlingEvent` models and
  migrations; the private admin service is their only runtime writer. Original reports remain
  owned by the feedback domain. See `docs/context/architecture/feedback.md`.
- **Showcase leaderboard and pictures.** `application/showcase.py` is the only writer of
  `ShowcaseApp`, `ShowcaseAppEvent`, `ShowcaseAppKey`, `ShowcaseWeek`, `ShowcaseCursor` and `ShowcaseVote` (team
  deletion removes them with the team, as it does every team's rows); the private admin acts
  through its staff API (`/admin/showcase/*`), never the tables. `application/images.py` is the
  only writer of `user.avatar_key` and `org.avatar_key`. The public leaderboard never returns a
  team, an exact count or money. See `docs/context/architecture/showcase.md`.
- **Lifecycle email.** `application/lifecycle_email.py` is the only writer of `LifecycleEmail` and
  `user.lifecycle_email_off_at`; every lifecycle email skips a person who turned it off. See
  `docs/context/architecture/lifecycle-email.md`.
- **The call runtime is self-contained.** `src/treg/application/call/` depends on no management
  code (routes, login, OAuth consent, Stripe top-up), reads only membership, deny rules,
  credentials, catalog prices, balances and the people opt-out list (plus, when a policy extension asks `call_admission`,
  the team's first owner and whether it ever bought credit), and writes only what
  `tests/test_call_architecture.py`
  allowlists (the ledger entries, the allowance counter, its refills and queued call charges,
  idempotency claims, OAuth refresh, audit and telemetry, first-call
  markers, tag budgets, capacity marks, overflow spend, the member's and the end user's daily-cap slots, the per-team
  archive-question marks, durable provider-resource ownership, the job ids given to an end user,
  the task an async answer names,
  Redis org/endpoint quota admission counters, the shared provider rate window's members, a
  throttled team's shared in-flight places (money.md "Team backpressure"), the short-lived per-team
  balance-empty mark a confirmed balance refusal leaves in the shared store, and the
  short-lived own-key out-of-credit mark a streak of out-of-credit answers on a team's own key
  leaves there). Extend the
  test's allowlist in the same PR as any new write, and expect the reviewer to ask why.
- **The tool hub** (`application/hub/`, behind `TREG_HUB_ENABLED`) runs a maker's recipe as ordinary
  calls: every step goes through `execute_call` under its own hold, a catalog step as the caller and
  an own-tool step as the maker; the seller's price is one more hold, settled to the maker as an
  `earned` block in one transaction (`money.settle_to_in_transaction`, the only cross-team money
  movement). A steps recipe has one fixed price (`price_usd`); a script declares `max_price_usd` and
  prices itself with `ctx.charge(usd, note)` lines, so the cap is held and the sum of the lines is
  settled, the rest refunded (hub.md "ctx.charge: a script's price"). A script runs in a separate process
  with no network; `ctx.call` is its only road out and `uses` in the manifest names every host it
  may reach. A hub tool is out of catalog search until its maker asks and treg approves (`HubListing`); once
  approved it stays under review for good, unlisted or not, and its share
  page shows a run log of outcomes only unless the maker turns `public_log` off
  (hub.md "The surfaces"). See `docs/context/architecture/hub.md`.
- **Signup credit.** Once per new verified user and once per inbox (Gmail dots and `+tag` aliases
  share one), enforced by a user-level atomic claim plus a `SignupPromoClaim` row committed with
  the grant. Team deletion never restores eligibility; an invitation code is not email proof.
  An installed policy extension may defer it through the `signup_credit` decision point
  (`src/treg/policy.py`, docs/context/architecture/policy-extensions.md); extensions only restrict.
- **Call admission.** Before treg's own money pays for a call (its key or its pay-per-use OAuth
  app), an installed policy extension may refuse it through the `call_admission` decision point: a
  403 before any hold and before the provider is reached, `funds_required` for a team that never
  bought credit and `own_key_required` for one that did, naming the remedy and never the rule. A
  slow or failing extension allows the call, and a call on the team's own credential is never asked.
- **Agent payments** (behind `TREG_AGENT_PAYMENTS_ENABLED`). A keyless caller's payment confirmed
  on chain is an ordinary `topup` on its wallet's payer team, one per (network, address)
  (`governance.teams.make_payer_team`: a machine user, a member with no token); the call then runs
  the normal road as that team. What a call does not use stays as that team's credit, which a
  later call draws with a signed proof that moves no money (MPP's zero-amount charge, x402's
  sign-in-with-x). `application/agent_payments.py` is the only
  writer of `AgentPayment`; the protocol SDKs live only in `infra/agent_payments/`. A payment whose
  settlement went unanswered is resolved by `treg-worker agentpay reconcile` from the chain: the
  same `topup`, under the same reference, only for a transfer that landed. See
  `docs/context/architecture/agent-payments.md`.
- **Money.** Everything is **integer micro-USD** - never floats, never cents. The Stripe SDK lives
  only in `infra/stripe.py`, orchestration in `application/billing.py`, and `reconcile.py` is
  read-only. See `docs/context/architecture/money.md`.
- **The archive serves every tier, keyed by whose question it is.** Own-credential answers are
  recorded (bounded read, never a prefix) under an org-scoped key, or a connection-scoped key on
  an `own_account` endpoint, and reach other teams only where the endpoint itself declares
  `cache.sharing: public`; a provider's storage licence never decides that. A hit on an own key
  is free; a metered hit settles through the same hold, at `archive_hit_repeat_price_percent`
  once the team has paid for that question. A team that has opted out (`Org.archive_opt_out_at`)
  is neither served from nor recorded into the archive on any tier; erasing what it stored is a
  separate act (team deletion, `treg-worker admin erase-archive`), never a side effect of the
  switch. A call on an end user's connection (`X-Treg-End-User`) stays out of it too. See
  `docs/context/architecture/archive.md`.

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
- **A change to the CLI or its installers is tried the way users meet it before it merges.** The
  installer tests fake curl, uv and the binary, so they never run the binary under a Python CLI
  that is waiting on it. With `TREG_CLI_BINARY_MIGRATE_PERCENT=100 scripts/dev-local.sh up`, in a
  sandbox `HOME`, `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR`: `uv tool install` a published Python CLI
  (an old `0.2x` and the newest `0.x`), point its config at the dev stack, sign it in, add an
  optional skill and run `treg update`. It exits 0 with no traceback, leaves the binary signed in
  with no `treg login` prompt, and the next command removes the Python package. Then run
  `/install.sh` again over the binary, and once signed out.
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

- Keep the suite green. Conventional Commits (`feat(scope): ...`,
  `fix: ...`, `docs: ...`); one logical change per commit; the PR says what changed and why and
  names the fragments it updated.
- **Comments only for external constraints and public contracts**: behavior a vendor, platform
  or protocol forces on us, or a public API contract. History goes in the commit message, an
  invariant goes in a test, design goes in `docs/context` (`.agents/skills/code-quality`).
- **The SDKs follow the API.** A change to what they wrap (a `/call/` header or error, `/end-users`,
  `/catalog/*`, `/calls/*`) updates both `packages/sdk-ts` and `packages/sdk-python`, with tests and
  readmes, in the same PR, or the PR says why not. Published versions keep working. See
  `docs/context/architecture/sdks.md`.
- `/mcp/` and `/mcp/v2/` differ on purpose. A change to either or to shared MCP code is reviewed
  against both; do not unify them in passing. `/mcp/v2/`'s tools and hidden platforms match the
  Claude directory submission: change them only with a resubmission. New features go to `/mcp/`.
- **Every tool row carries `added:`**, the UTC day it reached main (`scripts/catalog_added.py`
  writes today's where it is missing). Never change an existing one without the
  `added-date-change` label; CI compares every tool id with the base branch.
- **A catalog data PR is a few rows and a PR body.** Cache admission, comparison declarations,
  adapters and contracts are rows in `src/treg/catalog/`; each declaration carries a one-line
  reason and nothing more. The evidence (traffic, byte sizes, change observations, bodies read)
  goes in the PR body, never into a fragment or a comment. A fragment moves only when a mechanism
  changes; `drift.sh` naming one is a prompt to check it, not an obligation to write. No dated
  per-provider sections in `docs/context/architecture/catalog.md`: a provider's quirk lives on
  its row, in the most specific note. A tool that takes or returns a person's data says
  `people_data` (on the row, or on its capability). Write and review every summary and note against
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
