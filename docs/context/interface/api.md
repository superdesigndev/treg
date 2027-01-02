---
title: The API — the only brain (FastAPI)
status: shipped
sources:
  - src/treg/application/key_spend.py
  - src/treg/routers/media.py
  - src/treg/page_media.py
  - src/treg/web/media-videos.json
  - src/treg/web/sitetrack.js
  - src/treg/api.py
  - src/treg/application/call_history.py
  - src/treg/application/tool_requests.py
  - src/treg/bootstrap_handlers.py
  - src/treg/bootstrap_http.py
  - tests/test_csp_report_only.py
  - src/treg/call_surface.py
  - src/treg/caller_metadata.py
  - src/treg/client_identity.py
  - src/treg/application/auth.py
  - src/treg/application/provider_resources.py
  - src/treg/application/call/access.py
  - src/treg/application/call/authorize.py
  - src/treg/application/call/idempotency.py
  - src/treg/application/call/intake.py
  - src/treg/application/call/resolve.py
  - src/treg/application/call/reserve.py
  - src/treg/application/call/settle.py
  - src/treg/application/call/evidence.py
  - src/treg/application/call/service.py
  - src/treg/application/call/types.py
  - src/treg/infra/upstream/relay.py
  - src/treg/application/connect.py
  - src/treg/application/onboard/__init__.py
  - src/treg/application/referrals.py
  - src/treg/application/signup.py
  - src/treg/routers/__init__.py
  - src/treg/routers/activity.py
  - src/treg/routers/admin.py
  - src/treg/routers/auth.py
  - src/treg/routers/auth_helpers.py
  - src/treg/routers/billing.py
  - src/treg/routers/call.py
  - src/treg/application/call/run.py
  - src/treg/routers/sponsored_forward.py
  - src/treg/routers/catalog.py
  - src/treg/routers/connections.py
  - src/treg/routers/onboard.py
  - src/treg/routers/orgs.py
  - src/treg/routers/provider_resources.py
  - src/treg/routers/api_keys.py
  - src/treg/routers/resources.py
  - src/treg/routers/referrals.py
  - src/treg/routers/signup_cookies.py
  - src/treg/routers/view.py
  - src/treg/application/view_context.py
  - src/treg/routers/web.py
  - src/treg/domain/identity/access.py
  - src/treg/domain/identity/api_keys.py
  - src/treg/domain/governance/teams.py
  - src/treg/domain/governance/access.py
  - src/treg/domain/governance/budgets.py
  - src/treg/domain/governance/usage.py
  - src/treg/domain/identity/mcp_oauth.py
  - src/treg/domain/identity/session.py
  - src/treg/timeutil.py
  - src/treg/domain/catalog/store.py
  - src/treg/email.py
  - src/treg/ratestore.py
  - tests/test_cli_pairing.py
related:
  - interface/cli.md
  - architecture/proxy-model.md
  - architecture/auth-secrets.md
  - architecture/ads-conversions.md
---

# The API

The route table, request and response models live in the running server's OpenAPI (`/openapi.json`,
rendered at `/docs`; FastAPI's console is at `/docs/api`). This fragment keeps only the contracts
and guards the schema cannot show. CLI usage is in `USAGE.md`.

## Composition

`api.router` preserves public registration order while concern routers contribute ordered route
blocks; `bootstrap.create_app()` assembles them into FastAPI roles, and `api.app` stays the
backward-compatible `all` role. The lifespan runs read-only `verify_db()`, owns the shared
`httpx.AsyncClient` at `app.state.http`, starts the background workers, and drains audit on
shutdown. Content-driven companion backfills run only in `python -m treg upgrade`, never in an app
lifespan. `/docs` is a server-rendered reference built from `app.openapi()`; HEAD widening is
explained in [seo](seo.md).

## Auth

`require_member()` resolves a membership token, a team Default key, a legacy identity bearer plus
`X-Treg-Org`, or a session cookie plus `X-Treg-Org`, and returns a `Caller`. The call
routes keep its answer for a token a minute ([the caller cache](../architecture/multi-tenancy.md#the-caller-cache)). Its 401 responses
keep `detail` and add a top-level `hint` that scripts and older CLIs can print verbatim.
For an unknown token or a missing or expired session, `GET /auth/me` returns 401 with only
`{"detail": "no session"}`. For a membership-bound key that fails the team's SSO check it returns
403 `{"detail": "sign in through this team's SSO"}` without updating `last_used_at`. An owner can
still use a regular sign-in. Sessions and tokens without a membership keep their account view.

Two routes use their own checks. `GET /oauth/callback` checks `state` and
`/email/unsubscribe` checks its HMAC (see
[lifecycle email](../architecture/lifecycle-email.md)). `POST /invites/accept` requires the invitee's own
identity: the code names the invite and the signed-in email must match it. Identity and
session validation live in `domain.identity.session`, authorization in `domain.identity.access`;
org scoping and roles are in [multi-tenancy](../architecture/multi-tenancy.md).

- Each identity dependency commits its read-only transaction before the handler runs, so a use
  case can open its own session without waiting behind the request's pool slot. This relies on
  every session maker setting `expire_on_commit=False`.
- The landing sandbox and public demo tokens are removed, but their users and tokens
  (`@sandbox.treg.local`, `@public-demo.treg.local`) may remain in a deployment. They are refused
  centrally in `domain/identity/access.py` (`_refuse_sandbox_visitor`, 403) until those rows are
  deleted; never re-add per-route exceptions.
- A bearer takes precedence over the session cookie, including when refused. Additional and
  legacy team keys see only their own team in `GET /orgs` and `GET /home`. An agent can use
  `/home` and learn its own `org_id`/`org`/`role` from `GET /auth/me`. `GET /orgs` refuses it.
- `POST /tool-requests` uses `optional_credential` for attribution. A refused bearer leaves
  the request anonymous even when the browser also sends a valid session cookie.
- `require_person` accepts a browser session, a live Default key or an org-less legacy identity
  within its SSO scope. It protects CLI token issuance, account revocation, OAuth grant management,
  referrals, demo creation and reset, pictures and showcase maker actions.
- `require_onboarding` also accepts bootstrap for `GET /invites/mine` and `POST /onboard/skip`.
  `require_team_joiner` accepts bootstrap for `POST /orgs`, `POST /onboard/team` and both invite
  acceptance routes only while the user has no memberships.
- Sessions carry `aud=session` and an expiry. The session reader rejects `org`, `scp` and `kg`
  claims. Identity keys carry `aud=identity`. Bootstrap credentials add `scp=bootstrap` and a
  seven-day expiry and cannot reach team resources even with `X-Treg-Org`. Default keys carry
  `scp=team`, an authoritative org and a generation. MCP uses an org-less identity token
  with a 120-second expiry for its internal exchange.
  `token_version` revokes permanent keys (missing `tv` means zero). See
  [auth-secrets](../architecture/auth-secrets.md).
- `POST /auth/logout` ends that one session on the server, not just in the browser: each session
  carries a random `jti`, logout records it in `Ephemeral` (`session_revoked`) until the cookie's
  own expiry, and `user_from_session` refuses it, so a copied cookie dies with the sign-out. The
  user's other sessions and keys keep working; `POST /auth/revoke-tokens` is "sign out
  everywhere". Logout still answers `{"ok": true}` with no, a forged or an expired cookie; only a
  validly signed one is recorded. A session minted before `jti` existed cannot be revoked one at a
  time and lapses at its own `exp`.
- Every identity door (GitHub, Google, email OTP) reuses one first-proof
  provisioning command and creates no automatic org. Suspended users and addresses on
  `TREG_BLOCKED_EMAIL_DOMAINS` (subdomains included) are refused at every door with the same 403.
  `expose_dev_code` permits OTP disclosure only on guarded local SQLite. `TREG_FIXED_LOGIN_CODES`
  issues a configured code hash for an account with no inbox (a directory reviewer's demo
  account); limits are unchanged. Email verify locks the code's `Ephemeral` row with the same
  no-op update as CLI pairing before comparing, so parallel wrong guesses each spend one of
  `MAX_OTP_ATTEMPTS`. The invite code is join-only and needs the invitee signed
  in; the separate `email_token` in the emailed link only prefills the login (it authenticates no
  one) and never appears in a JSON response.
- `require_managed_cli`'s 426 update response carries `X-Treg-Error: 1` and `no-store`, and runs
  before any login or team mutation.

### CLI pairing

`GET /auth/cli-token` validates the presented credential first. For an org-less legacy identity,
`X-Treg-Org` selects only the destination. A disabled bearer returns 401 even with a valid cookie.
A disabled destination Default key returns `token: null` with `email`, `org`, `default_key_id` and
`default_key_state: "disabled"`. The dashboard gets 200 so it can offer Enable. Clients sending
`X-Treg-Key-Protocol: 1` get 409 with the same fields and a recovery link in top-level `detail`.
Responses use `Cache-Control: no-store` and `Vary: X-Treg-Key-Protocol`.

`POST /auth/github/device/start` and `POST /auth/github/device/poll` are `treg login --github`:
GitHub's device flow, with no treg page. Start (per-IP window) asks GitHub for a device code under
`github_device_client_id` (else `github_client_id`; that app needs Device Flow on), keeps it
encrypted in `Ephemeral` under a hashed opaque login id, and returns that id, the code the person
types and `https://github.com/login/device` (never GitHub's echo). Poll holds no session while
GitHub answers; `authorization_pending` and `slow_down` read as pending (the latter with GitHub's
new interval), a denial or expiry deletes the row, and an approval is consumed once with
`DELETE RETURNING` before the user is provisioned and handed a bootstrap token plus a session cookie, as after
`/auth/email/verify`: the cookie is what lets the CLI fetch an existing team's Default key, which a
bootstrap token cannot. An optional `source`
slug on start rides to the `signup_completed` event as `source`.

`POST /auth/cli/start` mints a login id and a four-character code shown only in the terminal,
never in a URL; the user types it on the `/login` page, which never reads a code from its link. `POST /auth/cli/approve` requires the session, the same-origin CSRF check, the
matching code and membership in the chosen team; `GET /auth/cli/poll` hands over the Default key
exactly once (only a seven-day bootstrap credential when no team was chosen).
After checking the code, membership and SSO, approval refuses a suspended team with 403 and
leaves the pairing pending. Both approval and `GET /auth/cli-token` check suspension before
provisioning a Default key. A disabled key at approval raises `default_key_disabled` internally.
The response is 409 with `Cache-Control: no-store`. The code, remaining attempts and expiry stay intact, and polling
still returns `pending`. The page links to Team > API Keys for that team and keeps
the code so the person can retry after enablement or pick another team. `/auth/cli/orgs` lists
suspended teams last. The picker disables them without caching key availability and offers
team creation only for an empty list.

State lives in the database `Ephemeral` table so every worker and instance shares it. Approve
locks the pairing row with a no-op update (works on PostgreSQL and SQLite), then commits the
encrypted result and any Default-key creation together; wrong attempts commit their decrement
without extending expiry and the final miss deletes the row. Poll consumes with `DELETE RETURNING`
and returns credentials only after commit; a pending or unknown poll never writes. Consumption is
at-most-once, not guaranteed delivery: a lost response means a new login. Store failures return a
generic non-cacheable 503 with no local fallback. All workers need the same database and secrets.

`POST /auth/setup-code` mints a one-time code for the setup text a person pastes to an agent, and
`POST /auth/setup-code/exchange` trades it for that team's Default key. Only a same-origin browser
session mints; the exchange needs no credential, so the code alone must resist guessing across every
live code (100 random bits), and limits per address only bound abuse. The code travels in the body and
must never appear in a URL, because link previews and prefetching send GET. The row stores the
code's hash and what it was minted for; the exchange takes it with `DELETE RETURNING` and rechecks
the user, team, membership, SSO proof and key generation in the same transaction, so any refusal
or failure rolls back and leaves the code usable. `signed_in_as` lets the CLI refuse a code for an
account other than the one it holds. As above, a lost response needs a new code.

## Managed API keys

A human membership has one signed, team-specific Default key. Only its assigned person can
rotate it, which increments the generation for that membership alone. An admin or owner can
disable the key and must sign in as a person to re-enable it. While disabled, the assignee sees
`can_rotate_disabled: true` and `can_rotate: false`. Rotation returns 200 with `secret: null`,
clears last use and leaves the key disabled. Direct revocation is unavailable for Default keys.
Additional and Agent keys are random, hash-stored secrets. A disabled Additional key refuses rotation
with 409. Rotating a disabled Agent key through either the key route or `POST /orgs/{id}/agents`
enables the replacement and records the enablement. Hash-backed rotation creates a new row and
keeps the hidden predecessor for audit. Revoking an Agent key removes its machine membership and
all its keys; revoking a human key never removes the human membership. Only creation and permitted
rotation return a secret, and every credential response is `Cache-Control: no-store`. Billing,
balance and daily-cap checks always use the resolved membership, not the key.

For a disabled key, `GET /auth/me` and `GET /home` return 401 `disabled key` with
`X-Treg-Error-Code: disabled_key` and a `hint` ending in `/app#orgs/keys`. The home view shows
that hint first. Signing in lets the person pick another team. The key stays disabled until
an admin or owner enables it.

`GET /orgs/{id}/api-keys/spend` and `GET /orgs/{id}/usage/spend` read only the daily spend rollup
([money](../architecture/money.md), "Spend per API key"); `ready` is false with no numbers until it
has caught up once, and `charges` counts settle entries, not calls. A member sees only their own
keys; the `unattributed` line is admin+.

Re-POSTing an agent's roster name to `POST /orgs/{id}/agents` rotates its token and preserves
omitted settings. After a team rename, use the name shown by `GET /orgs/{id}/agents`. An
ambiguous name or shared identity returns 409. Rotate by exact key ID in that case. If a new
agent's address is already taken, choose another name. `connected` checks are one indexed
existence query scoped to the live key, never a history scan; an old key's history cannot confirm
a new key. For the days `callrecord` no longer holds whole (before `whole_from`), activity of its agent
since the key was made, in `CallUsageDay`, answers instead: an agent has one live key at a time. Revoking an agent sweeps its deny rules and idempotent replay cache before deleting the
membership.

`GET /orgs/{id}/first-call` (any member, `no-store`) reports Getting started's progress. Once
`Org.first_call_at` is set, `connected` is true and `first_call` gives the team's earliest successful
call as `{tool, at}` (`tool` is null if the audit row was shed, or if `callrecord` begins later than
that call: the oldest call it still has could be a second one). A team with only
`Org.first_free_call_at` gets the same with `tool` null and `free: true`, since a free call leaves no
record to name its tool. Until either is set `first_call` is null.
The first match in this sequence of indexed `EXISTS` checks sets `connected` to true.

1. A team call or check-in with `user_email > ""`. This index range skips anonymous refresh-reuse audits.
   Calls older than `callrecord` goes back count through `CallUsageDay`, here and for the roster's `connected`.
2. An active Default or Additional key for this membership with a recorded `last_used_at`.
3. A live MCP OAuth grant for this user whose family currently points to this team.

## Teams and governance

- `POST /orgs` refuses when the caller already owns `teams.MAX_OWNED_TEAMS`.
- `DELETE /orgs/{id}` requires `?confirm=<slug>` (422 without). It sits one path segment above
  every other org route, so a client normalizing `..` turns `DELETE /orgs/{id}/<x>/..` into it
  before the request leaves; server-side validation cannot see that. Keep user-supplied values out
  of path segments for the same reason.
- `PATCH /orgs/{org_id}/members/{user_id}/access` preserves omitted fields. Send
  `{"tool_access": ["my-tool", "exa.web.search", "catalog:harvestapi"]}` to grant a team
  tool, an endpoint and a provider. An explicit list stays restricted. `catalog:all` covers
  the catalog, `[]` grants nothing and `null` clears the tool restriction.
  To allow the catalog except one provider and one tool, send
  `{"tool_access": ["catalog:all", "catalog:except:harvestapi", "catalog:except:exa.web.search"]}`.
  Exclusions override positive catalog entries, including inside routes. They leave separately
  granted team tools unchanged. An exclusion without `catalog:all`, a new unknown or retired
  entry, an excluded poll or result reader ID, or more than 500 entries returns 422.
  Member edits, invites and agents use the same format.
  See [multi-tenancy](../architecture/multi-tenancy.md) for credential and project checks.
- Deleting a project removes its id from every member's `project_access`, leaving `[]` (NULL would
  mean every project).
- An all-empty deny rule is refused (it would freeze the org); a full URL is reduced to its host.
- **Daily call cap**: `governance/usage.enforce_daily_cap` runs in `/call/`'s authorization gate and
  at the top of `grant_local_run`. It takes the slot with one conditional UPDATE
  (`take_daily_slot`): the WHERE is the check and the SET is the count, so the cap is exact under
  concurrency and refused events are not counted. On `/call/` that UPDATE runs alone on an
  autocommit connection (`infra.db.autocommit_connection`), after the ACL and deny session has
  closed: every call of a busy capped member waits on that one row, and inside a longer
  transaction the lock lasted until the process got back to the connection to send `COMMIT`.
  Unmetered members open no connection for it. Because the slot has committed by then, a spend-cap
  or overflow refusal before upstream execution gives the slot back (`return_daily_slot`).
  `-1` skips it; a database error fails open (a courtesy limit, not a money gate), but a refusal
  the UPDATE already decided stands even when the count for its message cannot be read. `used_today` (the members list and `/usage/me`) reads the
  usage rollup and the rows after its cursor; `set_member_cap` copies the journal count
  (`count_today`) onto the counter when a member goes from unlimited to capped. Never put the
  journal count in the gate or on a page: it scans the member's whole day.
- Dashboard reports (`/usage`, `/usage/by-tag`, `/agents/observed`) run on the gated report
  session and answer `429 {"report_busy": ...}` with `Retry-After: 2`, never `treg_saturated`
  ([deploy](../ops/deploy.md#dashboard-reports)).

## Own tools, secrets and runs

- Secret values are never returned (`_secret_view`, `_tool_view`, `_bundle_view`), except through
  the audited local-run grant. `delete_secret` and `delete_bundle` refuse a secret still referenced
  by an HTTP binding or a `cli.inject` entry outside what is deleted.
- **Owner-only binding**: binding or injecting a secret requires owning it
  (`domain.tools.bindings.require_secret_ownership`); only admin/owner may wire a teammate's secret, which stops a member
  laundering a key into a tool they control and extracting it. `update_tool` grandfathers secrets
  already on the tool, so only newly added bindings are checked. The skill importer runs the same
  checks.
- **No SSRF at registration**: `_require_public_base_url` rejects loopback, private, link-local and
  metadata hosts including numeric IP encodings; the proxy re-resolves at call time anyway
  ([proxy-model](../architecture/proxy-model.md)).
- `POST /tools/{name}/grant`: returning a secret the caller does not own requires `X-Treg-Run-Proof`
  matching `TREG_RUN_PROOF`, held only by the isolated runner; a refusal writes a `DENY` audit row.
  See [local-run](../architecture/local-run.md).
- `POST /run` returns 503 unconditionally (AGENTS.md); `_tool_view` reports `server_runnable: false`.

## Catalog pricing

`GET /catalog/pricing` is public and independent of the caller. The rate card groups active,
browsable endpoints by capability. An endpoint without one has a group of its own. A group's
`route_id` delegates to its `routed` members. Charge only the chosen provider. Rows reference
`providers` and `platforms` by slug. Team allowances and private prices do not enter the response.

`price.kind: fixed` gives `usd` per `unit`. Use `estimated` for budgeting only because the
provider reports the final charge. A `range`, `from` or `up_to`
provides the applicable `min_usd` or `max_usd` bounds. A `trial` quotes zero with a
`calls_per_team_day` allowance. An `own_key` row has no platform price. Revalidate with the ETag.

## Catalog endpoint access

`GET /catalog/endpoints/{id}` also accepts `<id>:free`. It returns the base catalog row and
uses the sponsored call template while available. During a temporary pause, `daily_free.unavailable_until`
gives the UTC reset and the explicit `<id>:free` lookup omits the call template. An exhausted offer keeps the plain template
and shows the balance. An unoffered `:free` request keeps the plain template and adds a hint
about the listed price. Unknown variants return 404.

`GET /catalog/daily-free` (a team credential) answers `{left, limit}`: the team's `:free` calls left
today over every pool, with `unavailable_until` during a pause and nulls when there is no such number.
It backs the dashboard's count and is never cached (`architecture/policy-extensions.md`).

`GET /catalog/endpoints/{id}/access` previews which service tier would serve a catalog endpoint
for the caller's team. It accepts an optional `authorization_method`. The shared access use case
checks team capability pins (`tier: "restricted"` when pinned to another provider), the selected
binding's grant readiness, whether treg meters that credential, and whether a metered own-key
fallback is offered (`fallback: true`). Tool access refusals return `tier: "restricted"`
and a `detail` message. A routed preview omits unauthorized candidates from its plan.
Team deny rules remain evaluated at call time.

`POST /catalog/endpoints/access` checks the default authorization for up to 50 IDs in
`{"endpoint_ids": [...]}` for an authenticated team member. It deduplicates IDs and returns
`{"results": {endpoint_id: {"tier": ..., "metered": ...}}}` plus `fallback: true` on unmetered
direct own-key rows that can fall back to a metered platform call, and `own_key` on routed rows
when a planned child can use the team's credential. Unknown, paused and ambiguous endpoints
receive `{"tier": "none", "metered": false}` while other IDs resolve normally. When any ID is one a
sponsored call may name (a routed one over a sponsored provider included) the answer adds `daily_free`
(per endpoint, `left`, `limit`, `sponsored_by` and optional `call_max_usd` and `unavailable_until`,
[policy-extensions](../architecture/policy-extensions.md) "In the catalog"). Team MCP
`catalog_search` uses this batch route to mark search rows.

## Connections and OAuth

`POST /oauth/start` runs BYO or registry mode. Registry mode refuses a pasted-secret provider (422
`pasted_secret_provider`, naming `POST /connections/token`) and stashes every per-provider auth
quirk on the `PendingOAuth` so the callback exchanges the code exactly as the consent URL was built.
`redirect_uri` is pinned to treg's own callback (consent-phishing guard). `connection_id` targets
one existing connection to reconnect or widen. Without an ID, a verified sign-in can still
reuse a team connection. Clients that send `X-Treg-Check-Connections: 1` must handle
`existing_connections` in place of a consent URL when the login needs a choice
([matching rules](../architecture/auth-secrets.md)). A conflicting callback returns 409 and
records the reason for the status poll. The callback auto-provisions the provider tool; its `examples` stamp only verified core endpoints, because an
example promises the call works. `TREG_OAUTH_REVIEW_PENDING` and Instagram's strategies are in
[instagram-oauth](../architecture/instagram-oauth.md); an unmet grant fails before relay with a
typed 428 naming the required method, scopes and the CLI/dashboard action.
`X-Treg-Authorization-Method` selects one of an endpoint's declared methods and is stripped before
the relay.

`POST /connections/token` verifies a pasted credential against the provider's probe before storing
it ([auth-secrets](../architecture/auth-secrets.md)). `DELETE /connections/{id}` removes the
auto-provisioned tool and drops the dead binding from user-built tools, leaving their other
bindings. `PATCH /connections/{id}` renames the account, which is the tool name agents call: the
secret, main and companion tools and `tool_access` lists move in one transaction, the old name
stops resolving (no alias), and a taken name or a live hub recipe `uses` naming the old tool is a
409 (a published version is never rewritten). `PATCH /secrets/{id}` refuses renaming a provider
connection for the same reason. Renaming a tool updates only team grants. A catalog ID that
matches the old name keeps granting the catalog endpoint.

`GET /orgs/{id}/provider-resources?source=platform` returns only rows the org owns; the
dashboard's Team resources tab uses it so BYOK account objects are never shown as treg-owned. With
`source=auto`, a caller allowed to use the team's Fish credential can list voices from Fish.
A restricted access decision returns 403. On success `X-Treg-Resource-Source` says `byok`
or `platform`. A resource that ends by itself leaves the list once it has;
`include_ended=true` adds the latest ones. The raw `/call/fishaudio.voices.list` remains a faithful BYOK relay.
`GET /orgs/{id}/provider-resources/status` is the dashboard's live read of the team's resources that
lapse, end by themselves or spend a prepaid balance (renewal or end date, balance left,
`warn`/`danger` alerts, or a per-row `error`). Today these are AgentLine numbers and ComputeSDK
sandboxes ([team accounts](../architecture/team-accounts.md),
"Team resources"). A resource no reader covers is absent from the answer.

## The call surface

`* /call/{rest}` captures a framework-neutral `CallInput` for `application.call.service.execute_call`
([proxy-model](../architecture/proxy-model.md)). `_execute_call` tries an own tool, a catalog
endpoint (by id, or by vendor path `<provider>/<path>`), then only when both miss a hub tool (`<team-slug>.<name>`, 429 `hub_busy` over the
per-team slot; [hub](../architecture/hub.md)).
`/call/<endpoint_id>:free` (or `%3Afree`) does not reach this route: the main service
forwards it before authentication ([policy-extensions](../architecture/policy-extensions.md),
"Forwarding"), unless the endpoint is already priced at $0. That one and the route variants `:pro` and `:flash` reach it as `/call/<endpoint_id>` with
`X-Treg-Route` set ([route-rules](../architecture/route-rules.md), "Route variants" and "Free only"). The internal sponsored outcome header never reaches HTTP or MCP callers.

A pool with no slot within 5 s, or a database that refuses a new connection (`DB_BUSY_ERRORS`),
answers `503 {"treg_saturated": true}` with `Retry-After: 2` (`_pool_saturated`), still captured as a `db_pool` fault and a `tool_called` event, and releases an
acquired idempotency label so a retry is not a false 409. A `platform_auth: anonymous` endpoint
relays through a virtual tool with no bindings when no team credential exists (a public provider has
none: a same-named team secret is ignored): no platform key, no
balance entry, caller headers preserved, so a caller-supplied provider key can still be charged by
the provider.

### Headers treg adds

| Header | Meaning |
|---|---|
| `X-Treg-Call-Id` | On every relayed response and every refusal treg raises before the relay, including the saturation 503 (`application.call.run`'s exit record, or `routers.call._stamp_call_exit` before the call starts); the audit row's join key. An unexpected fault is Starlette's bare 500 with no id, but the row and `tool_called` are still recorded. A sponsored call's id is `sf1_...`; the main service's own refusals of a call variant carry none. |
| `X-Treg-Cost-Micro` | The metered charge; on an async submission the reservation; explicit `0` for a reserved call that failed before a provider answer (the balance can lag it if the release fails, [money](../architecture/money.md)) and for owned free polls. Absent on own-key and own-tool calls. |
| `X-Treg-Reserved-Micro` | The deferred hold amount in micro-USD on a metered pending async submission (direct deferred `when: terminal` calls and routed `202` pending calls). Stripped from upstream responses when not pending. |
| `X-Treg-Error: 1` | treg's own refusal on `/call/` and `/table/`, so a caller can tell treg's 404 from the vendor's. Status and body untouched. |
| `X-Treg-Error-Code` | The refusal's kind in one word: a `CallFailure` kind, a token refusal (`revoked_key`), an `/end-users/*` error, or a CLI pairing or setup-code refusal. The body is unchanged. |
| `X-Treg-Async` | The effective async descriptor as compact JSON, attached before streaming; the router reads no provider bytes. |
| `X-Treg-Served-Via` | `overflow:<aggregator>` when served through an overflow relay ([proxy-model](../architecture/proxy-model.md), Overflow); `own-key-fallback` when treg's key served a catalog call the team's own key failed ([proxy-model](../architecture/proxy-model.md), Own-key fallback), with `X-Treg-Own-Key-Status` naming what the own key answered and `X-Treg-Fallback-Call-Id` the child's call id. MCP results carry `served_via`. |
| `X-Treg-Result-State: empty` | A metered direct response classified as no match, including a declared 4xx miss. The status, body, and charge still report the original result. |
| `X-Treg-Routed-Tool` | When routed discovery is enabled, names the route for a direct child endpoint on 2xx, 429, 5xx, a classified empty result, or a typed provider or upstream pool availability refusal. On a miss or failure, it suggests this tool for automatic fallback. Other successful responses suggest the route for next time. |
| `X-Treg-Upstream-Failed` | `<json_path>=<value>` on a metered 2xx failing the endpoint's `expect` rule. Body relayed like any answer, settlement unchanged, never archived or counted found; stored under `Idempotency-Key` only when it was charged. |
| `X-Treg-Review-Pending`, `X-Treg-Review-Pending-Text` | On a relayed 4xx whose body carries the provider's declared "app lacks this permission" code (`review_refusal`) while the connection holds scopes still in app review (`review_scopes` under `TREG_OAUTH_REVIEW_PENDING`): the scopes (only the endpoint's own `required_scopes` when declared), and one sentence saying the pending review may be the reason. Body untouched; MCP puts the sentence in `hint`, both CLIs on stderr. |
| `X-Treg-Smoothed` | `wait=`, `retry=1` or `share_wait=` when treg spaced or re-sent a platform call ([capacity](../ops/capacity.md)). Informational. |
| `X-Treg-Cache`, `X-Treg-Fetched-At`, `X-Treg-Age` | An archive hit ([archive](../architecture/archive.md)). |

### Typed refusals

| Status, `detail.error` | Contract |
|---|---|
| 503 `provider_capacity_unavailable` | treg's own account cannot serve now; refused before any hold, names `alternatives` and `resets_at`, never calls one for the caller. Also replaces, uncharged, a platform answer the capacity table reads as treg's account out (any status, a 2xx included) that overflow did not serve. Both carry `Retry-After`: the seconds until `resets_at` when known, else 60. A team's own key is unaffected. `platform_overflow: false` in team settings opts into this instead of an overflow relay. |
| 503 `provider_paused` | `TREG_PAUSED_PROVIDERS` lists the provider; refused before any hold, token refresh or upstream request, on catalog ids, connection tools and URL passthrough alike. A catalog id's refusal carries `replacement`, the routed tool of the same capability, when treg's key can serve one of that tool's unpaused providers (also in `X-Treg-Routed-Tool` and in `message`), and `alternatives`, other providers' tools for the capability, when there are any. Discovery leaves its endpoints out, connect routes refuse, existing connections are never changed (listed with `paused: true`), and `GET /meta` carries `paused_providers`. |
| 429 `org_traffic_paused`, `org_concurrency_limit`, `org_rate_limit` | Org flow-control refusals, from a published snapshot or the default limits (`config_version` 0) ([org-flow-control](../architecture/org-flow-control.md)); nothing sent, not charged, `Retry-After` and `retry_after_s` set. |
| 402 `own_key_out_of_credit` | Off by default (`TREG_OWN_KEY_CREDIT_HOLD_S`). The team's own key drew a streak of out-of-credit answers on this endpoint, so treg answered the call itself, before sending it: `X-Treg-Error: 1`, `Retry-After` (seconds left in the hold), `provider`, `endpoint_id`, `provider_last_answer` (status, time, the start of the answer the caller already received). Not sent, not charged, `refused_by=own_credit`; a new key or a success ends it ([proxy model](../architecture/proxy-model.md) "An own key out of credit"). |
| 429 `share_busy` | Waited too long for a fair-share place, or the team holds its ceiling of the account's places (its own message); not charged. |
| 503 `upstream_busy` | No upstream connection was free within the pool wait, or the provider is at its in-flight cap on `TREG_UPSTREAM_INFLIGHT_MODE=enforce` ([capacity](../ops/capacity.md)); nothing sent, not charged, `Retry-After` set. |
| 429 `provider_rate_limited` | On a bucket listed in `TREG_PROVIDER_RATE_ENFORCE`, the shared rate window is full ([capacity](../ops/capacity.md)); refused before it is sent, not charged, `detail` carries `provider`, `endpoint_id`, `retry_after_s`, with `Retry-After` the same. An enabled overflow route may serve it instead. A routed job skips the candidate without spending its error budget and answers this itself only when every candidate was skipped. |
| 429 `money_admission_timeout` | Money admission exhausted its reserve wait; no hold, no upstream request, `Retry-After` jittered between `money_admission_retry_after_s` and twice that. Not stored under `Idempotency-Key`, so the same key can retry. |
| 503 `money_statement_timeout` | A reserve statement ran past the money session's `statement_timeout` and its transaction rolled back; no hold, no upstream request, `Retry-After` jittered like `money_admission_timeout`. Logged as `money_statement_timeout operation=reserve`, apart from `db_pool` and money admission. Not stored under `Idempotency-Key`. |
| 503 `platform_cap_unavailable`, `member_spend_cap_unavailable`, `tag_budget_unavailable`, `trial_allowance_unavailable` | A spend limit that applies to the call could not be read (the database pool timed out, a statement was cancelled, any other error): fail-closed, so no hold and no upstream request, and `Retry-After` jittered like `money_admission_timeout`. treg's own capacity, not the caller's limit: recorded `refused_by=capacity`, never `cap`, and logged once per call as `limit_check_unavailable check=<name> org_id=<id> cause=<db_busy|statement_timeout|error>`. A holdless $0 call is admitted instead (`limit_check_unavailable_admitted`). Not stored under `Idempotency-Key`. |
| 499 `client_disconnected` | The caller closed its connection before treg read the request body; nothing held, nothing sent upstream. The answer reaches no one; it is logged as the caller-side `caller_disconnected` class, never as a 500. The same holds on the keyless payment road, before any payment is opened. A caller that hangs up while its body is already streaming to the provider is not this refusal. |
| 429 `member_spend_cap_reached` | The caller's own daily spend limit on treg's keys is reached ([money](../architecture/money.md)); refused before it is sent, not charged. `detail` carries `spent_today_micro`, `daily_spend_cap_micro`, `resets_at` (the next 00:00 UTC) and `retry_after_s`, with `Retry-After` the same. `member_spend_cap_unavailable` (503) when the limit cannot be checked. |
| 402 `insufficient_balance` | The team's balance cannot cover the reserve on treg's key; refused before any upstream request, nothing held, `Retry-After` set. `detail` carries `balance_micro` (the balance the dashboard and `GET /orgs/{id}/balance` show, the part in the team's allowance included), `estimated_cost_micro`, `topup_url`, `autotopup_enabled`, `autotopup_held` (only when auto top-up is on and no refill can follow: `above_threshold` or `waiting`), `retry_can_pass` (beside it: whether calls now running hold enough for this one to pass once they finish), `provider`, `endpoint_id` and `recovery`. `recovery` is `{"action": "topup", "command": "treg topup"}`, or, for a team with a saved card and auto top-up off, `{"action": "enable_autotopup", "needs": "team_admin", "topup_url", "how"}`: information for a person, with no command, because turning it on takes a team admin and consent given in the dashboard or at a terminal. A hub tool's price refusal (`hub_price_unaffordable`) uses the same error with `tool_id`, `price_micro`, the same `balance_micro` and the same `recovery`, and no `Retry-After` ([money](../architecture/money.md) "The balance-empty mark"). |
| 402 `free_credit_excludes_video` | The endpoint's platform is `purchased_credit_only` (no platform sets it today) and the team's purchased credit, less its open purchased-only holds, cannot cover the reserve; free credit (promotional, referral, bonus, earned) never pays for it, nor `campaign` credit unless its promo campaign allows video. Refused before any upstream request, nothing held; `detail` carries `purchased_balance_micro`, `balance_micro`, `estimated_cost_micro`, `topup_url`. A routed job stops on it. |
| 403 `funds_required`, `own_key_required` | An installed policy extension's `call_admission` point refused treg's money for this call ([policy extensions](../architecture/policy-extensions.md)); refused before any hold or provider request, never naming the rule. `funds_required` (a team that never bought credit) names `topup_url` and the own-key alternative, `own_key_required` only the own-key alternative. Not charged; `refused_by=policy`; MCP strips the top-up link. |
| 402 `route_max_cost` | `X-Treg-Route-Max-Cost: <usd>` would be exceeded by the reserve with margin; no charge. No default on a direct call (unlike routed calls); non-numeric is 400. Where the catalog declares `ceiling_param`, treg forwards the remaining ceiling net of margin unless the caller sent that parameter (AGENTS.md non-negotiable 4). |
| 502 `response_buffer_limit` | Response evidence passed the 8 MiB settlement buffer, or for `spooled_response` the per-body or per-process spool budget (the latter is temporary and worth retrying). Not charged; hold and idempotency claim released. A charged spooled success replays from its answer copy or returns 410. |
| 404/409 resolution | A named miss resembling a usable own tool returns `hint` and `did_you_mean`; a URL-passthrough tie is 409 naming the tools and the `/call/<name>/<path>` escape hatch; a vendor path matching several catalog rows is 409 `target_ambiguous` with `candidates`. |
| 400 `sponsored_not_offered`, `sponsored_unsupported`, `sponsored_over_cap`; 400/403/429 `sponsored_refused`; 503 `sponsored_unavailable` | A sponsored call only ([policy-extensions](../architecture/policy-extensions.md), Sponsor points): no sponsor or no forward URL, an endpoint that is not sponsored, an end-user or tagged call, a request dearer than its pool covers per call, the extension's own refusal (its status, message and `Retry-After` as written), no platform key to serve it, or a sponsored service that cannot be reached (`Retry-After: 5`). Every message but a short wait's names the paid call: the same id without the variant. |
| 503 `sponsored_interrupted`; 504 `sponsored_timeout` | A sponsored call that may have run, so neither message suggests paying for it instead; both carry `Retry-After: 5`. `sponsored_interrupted`: the forward reached the sponsored service, then timed out or broke. `sponsored_timeout`: the call ran past its deadline and was stopped; it is not counted. |
| 400 `unknown_call_variant` | A variant other than `free`, `pro` or `flash` after an endpoint id, or more than one; the message names the supported variants. Nothing is looked up. |
| 400 `unrecognized_call_path` | A path routed as `/call/` whose raw form does not start with a literal `/call/` (`/%63all/`, `/call%2F`) and holds a `:` or `%3A`, which could carry a variant the forward never reads. Nothing is looked up. Without one, such a path is the paid call it always was. |

The MCP call result mirrors these as fields (`result_state` and `call_template` on the team
`/mcp/` surface, `routed_tool`, `suggestion`, `upstream_failed`, `whose_error`, `hint`,
`retry_after`, and on the team `/mcp/` surface `route_variant` from `X-Treg-Route-Variant` on
a routed call: `pro`, the default, or `flash` for the rules without a variant).
An empty provider 4xx still carries `whose_error: provider`. Only treg's own
`insufficient_balance` is described as the team's balance.
Its `hint` stops every paid call only when nothing is left: with a positive `balance_micro` below what
the call needs, it gives both figures and says the paid calls the balance covers still run
(`_balance_hint`). With `autotopup_held` and `retry_can_pass` false it says not to retry and
`retry_after` is left out.

### `Idempotency-Key` on `/call/`

```
Idempotency-Key: <caller's label>        replay if this label was already answered
X-Treg-Idempotent-Replay: true           on a replayed response
X-Treg-Cost-Micro: 0                     a replay charges nothing
X-Treg-Original-Cost-Micro: <charge>     what the first call cost (or reserved)
```

422 when a key is reused for a different request, 409 while the first call is in flight. The
request is compared by method, path, query and body; a JSON body by its parsed value, so the same
object with its keys in another order or other whitespace is the same request
(`_canonical_json`, bodies up to `_CANONICAL_MAX_BYTES`). The 409 (`idempotency_in_progress`) carries `Retry-After` and names the first
call in `detail.call_id`; it also covers the moment a large answer is being stored. A stored answer that cannot be read right now is a
503 (`idempotency_response_unavailable`) with `Retry-After`. Over MCP it is the `idempotency_key` argument and a replay carries
`replayed: true`; `call_result` lists the team's recent calls and reads one's stored answer
(`GET /calls`, `GET /calls/{call_ref}`, `GET /calls/{id}/result`), and only one end user's with `X-Treg-End-User`. Storage rules: [money](../architecture/money.md).

### `X-Treg-Keep-Reported-Charge` on `/call/`

```
TREG_STRIP_REPORTED_CHARGE=true          deploy switch, off by default
X-Treg-Keep-Reported-Charge: true        this call keeps the provider's charge (1, yes, on also)
```

A row that declares `provider_cost` always loses the members it names, and its `cost_observed_micro` in
`/calls` is null; the switch and the header do not apply to it.

With the switch on, a metered 2xx answer, live or an archive hit, reaches the caller without the
member its row's settlement reads the provider's own charge from (`settle.reported.path`). Everything else is byte for byte as the provider
sent it; error bodies, non-JSON answers, rows with no such path or a header-reported charge, own-key
calls, streamed free fetches and spooled answers are relayed as before. The bill, the outcome and
`X-Treg-Upstream-Failed` are decided first, on the provider's bytes; the archive keeps those bytes.
An idempotent replay hands back what the first call received, whatever the retry sends. A routed
child is an ordinary call (it inherits the header), so `raw` carries its answer as received.
`GET /calls/{id}/result` returns a metered answer by the same rule, read from the request's own
header, and every stored answer with treg's own credentials for its provider masked. For a
direct metered async submission it can return the stored terminal JSON after settlement, or
a pending note while the task is still running. The answer
is whole; `offset` and `limit` read a page of it in characters (`total_chars`, `next_offset`), cut
after masking, and the MCP `call_result` always reads pages (`max_chars`, default
`MCP_RESULT_PAGE_CHARS`) and names the next one first in its reply. Mechanism:
[proxy-model](../architecture/proxy-model.md), "The provider's reported charge" and "Answers that
quote a credential".

### Caller tags, budgets and isolation

`X-Treg-Meta: customer=cust_8123, feature=email-finder` is set from the builder's backend, never
by a model. Up to 5 pairs, keys `[a-z0-9_]{1,32}`, values up to 128 chars, header up to 512 bytes;
values containing `@` are refused because tags land in an append-only ledger. Any violation is a
422 before relay, so it costs nothing and does not burn an `Idempotency-Key`.

`PUT /orgs/{id}/budgets/{dim}/{val}` is an upsert that leaves unsent fields alone. Tag refusals
carry nothing about the team (no balance, slug or top-up link), because a builder shows them to
its own users: `403 tag_blocked`, `429 tag_spend_cap_reached`, `429 tag_call_cap_reached`. Caps
are advisory; the balance is the hard limit. `usage/by-tag` reconciles:
`attributed_micro + unattributed_micro == total_micro`.

A token minted with `--pin customer=cust_A` beats the header (mismatch is 403), and call history,
archived results, call references, runs, async tasks and shared-provider async ownership require
every pinned tag; foreign and unattributed ids answer 404. Tag for counting, token for control. See
[multi-tenancy](../architecture/multi-tenancy.md).

### Call inspection

Where an operator keeps old calls outside this database, the reads of call history
cross over to it by the rules in [old calls](../architecture/old-calls.md).

`GET /calls` excludes `kind=async_poll` in SQL before pagination; it is analytics, not an
invoice. A page is up to 500 whole audit rows scattered over the table, so `/calls` takes the
dashboard report session ([deploy](../ops/deploy.md), "Dashboard reports"): the replica when one is
configured, and a full gate or a slow page answers `429 report_busy` with `Retry-After`. `/calls` never selects failure evidence, and `GET /calls/{call_ref}` defers those columns
with lazy loading forbidden: failure evidence is admin-only. Async status and final charge come from
`async_task_app.views_for`. `GET /calls/{id}/result` is described in
[archive](../architecture/archive.md); in the people opt-out's enforce mode it can show an answer
without some rows (`response.opted_out_rows`) or withhold it (`stored: false`, a `withheld:` note),
see [suppression](../architecture/suppression.md#enforce-mode).

A stored direct answer can return a temporary `download_url`, `content_type`, `size_bytes` and
`expires_at` with `response: null`. Anyone with the link can read it. Keep it private and fetch
it without a team token. Short JSON and text stay in `response.body_text`.

For a routed call, pass the parent ID even if its own `has_result` is false. The result keeps the
parent's identity and `children`. When `stored` is true, `response.body_text` holds the raw provider
answer and `served_call_ref`, `served_endpoint_id` and `served_provider` name its source. Any
`request` is the child's pre-injection request. A 202 keeps its pending receipt after settlement.

### Async tasks

`POST /tasks/{call_id}` (body: the async call's answer as received) and `GET /tasks/{call_id}`
follow the provider task an async call started, for the team and pin that made it: the first
reads the submission without a provider call, the second makes one ordinary poll on the call
road. Both answer one stable JSON shape (`state` pending, succeeded, failed or error, the
terminal response, result or structured `fetch` with `endpoint`, `name` and `value`, CLI
`fetch_command`, resume line). Pending and retryable answers carry `Retry-After` from the
poll or the descriptor's interval. Cap and quota refusals stop retries.
Unknown and other teams' ids are 404 `task_not_found` with
`X-Treg-Error: 1`. Mechanism and fields: [tasks](../architecture/tasks.md).

Team MCP `call` and `call_media` expose pending submissions as `async_task`. For a catalog poll,
pass the submission's `call_id` to `task_status` for one immediate check. Set `wait_seconds`
to 1-30 to let the server repeat free owned checks while the task is pending.
For stored answers, use `call_result` with the owning submission or routed child ID. See
[MCP](../architecture/mcp-oauth.md).

## `402 payment_required` - a keyless call that can pay (off by default)

With `TREG_AGENT_PAYMENTS_ENABLED`, a `/call/<catalog id>` request carrying no treg credential at
all, for a tool treg's own key serves, answers 402 `{"detail": {"error": "payment_required",
"reason", "endpoint_id", "amount_micro", "estimated_cost_micro", "minimum_payment_micro",
"protocols", "message"}}` with
`X-Treg-Error: 1`, `Cache-Control: no-store`, `WWW-Authenticate: Payment ...` (MPP; on the MPP
realm's host the zero-amount proof challenges come first) and `PAYMENT-REQUIRED` (x402; on the
public host it carries the `sign-in-with-x` extension). A wallet with credit answers the
zero-amount challenge, or the SIWX one in a `SIGN-IN-WITH-X` header, with a proof and pays nothing; a proof whose credit
does not cover the call answers 402 `reason: credit_insufficient` with the payment challenges only.
The request sent again with a payment credential is answered as a normal call, its body unchanged; every such answer carries `X-Treg-Payment: paid|credit`,
`X-Treg-Credit-Micro` (the credit left) and, when it paid, `X-Treg-Paid-Micro` and
`X-Treg-Payment-Reference`, plus `Cache-Control: private` when the answer set none; a 2xx also
carries `Payment-Receipt` or `PAYMENT-RESPONSE`. treg's own 402s (`insufficient_balance`,
`route_max_cost`) answer 503 there, except that credit spent by another call between the check and
the hold answers the `credit_insufficient` 402. A settlement treg cannot confirm answers 503
`payment_outcome_unknown` with no call. A keyless body over 1 MiB is 413; too many requests from one
address (with or without a payment), or too many payment checks across all clients, answer 429
`rate_limited` with `Retry-After`. A wallet whose payer team or its member is suspended answers 403
`payer_suspended` (`reason: org_suspended|account_suspended`) before any payment is taken. Every other keyless call
is a 401 `{"detail": {"error": "not_authenticated", "reason", "message"}}`. A free poll or result fetch
of an async tool is served to a wallet that already paid for a call on that network: its 402 has
`reason: proof_required` and offers the MPP zero-amount proof, x402 SIWX, or an x402 payment that
is checked and never settled. `GET /agentpay/credit` (404 while the feature is off) answers 402
`proof_required` with the proof challenges, then, with a valid proof, `{"network", "address",
"credit_micro", "recent": [{"at", "protocol", "amount_micro", "status", "reference"}]}`. While the feature is
on, `/catalog/search` rows and `/catalog/endpoints/<id>` carry `wallet` (`payable`, and `reason`
when it is not). See [agent payments](../architecture/agent-payments.md).

## Request transport

**`X-Treg-Body-Encoding`** (`base64`, `gzip`, `base64+gzip`): CDN WAFs 403 bodies that match
injection signatures, which skill recipes and proxied calls legitimately carry. The pure-ASGI
`_BodyDecodeMiddleware` restores the bytes and fixes `content-length` before routing, so both
Pydantic routes and the relay see plaintext; malformed is a clean 400. It runs before
authentication, so `gzip` may appear once and may expand to at most 32 MiB (413 past it). After
delivering the decoded body it delegates later `receive()` calls to the original channel and
forwards only a real `http.disconnect`. The CLI and local proxy use it automatically on a WAF 403.

**Legacy hosts** (`config.LEGACY_PUBLIC_HOSTS`: `treg.superdesign.dev`, `treg.io`, `www.treg.io`,
`www.treg.to`, never `treg.to`): `_LegacyHostRedirectMiddleware` 301s GET/HEAD public web pages
matching `_is_public_web_redirect_path` (`_REDIRECT_EXACT_PATHS`, including `/enrich-arena`,
`/enrich-arena/leaderboard`, and `/enrich-arena/people-search-bench`, plus public prefixes
`/catalog/`, `/tools/`, `/compare/`, `/use-cases/`, `/workflows/`, `/agents/`, `/blog/`, `/docs/`,
`/connectors/`, `/plugins/`) to `public_url` with full path and query string preserved, only for
anonymous visitors (`treg_session` is host-scoped). The auth entries in `_REDIRECT_ALWAYS`
redirect unconditionally with a 302, because each parks a host-scoped cookie the continuation must
read and one-shot OAuth parameters must not be cached. Everything else is served in place forever:
any `.md` path, catalog JSON/API paths (`/catalog/search`, `/catalog/find`, `/catalog/platforms`,
`/catalog/providers`, `/catalog/endpoints`, `/catalog/examples`, `/catalog/call`),
`/tools/by-name` (excluded from `/tools/` so authenticated `GET /tools/by-name/{name}` calls with
`X-Treg-Token` keep working on legacy hosts), `/docs/api`, `/docs/oauth2-redirect`,
`/rankings/data/`, `/rankings/badge/`, `/enrich-arena/{asset}` static assets, `/call/`, `/mcp*`,
`/llms.txt`, `/.well-known/*`, OAuth callbacks, webhooks, and `curl {BASE}/install.sh | sh`
without `-L` (HTTP clients strip `Authorization` on cross-host redirects). `PUBLIC_HOST_ALIASES`
stays scoped to `treg.superdesign.dev` and `treg.to` (excluding `treg.io`), so MCP transport
allow-lists and OAuth token audiences keep honoring pre-move grants without widening audiences to
`treg.io`. Never retire `treg.superdesign.dev`.

**Security headers**: `_SecurityHeadersMiddleware` uses `setdefault`, so the `/call` proxy's
stricter CSP wins. An HTML answer that carries no CSP of its own gets
`Content-Security-Policy-Report-Only` (`_CSP_SOURCES`): browsers report what the policy would block
and block nothing. Where `posthog_key` is set, reports go to PostHog's CSP endpoint on the browser
analytics host, sampled at `csp_report_sample_rate`. The policy lists no `'unsafe-inline'` or
`'unsafe-eval'` for scripts, so inline scripts, inline event handlers and `eval` are reported; they
have to move to files, nonces or hashes before the policy can be enforced. A new third-party script,
style, font, frame or connection origin goes into `_CSP_SOURCES` with the code that loads it. An oversized all-digit id is a 404, not a 500; malformed URLs are 422/400.
`auth_logout` rejects a cross-site `Origin`; `_same_origin` is the shared CSRF check for every
cookie-authenticated mutation.

**Client notice**: `_ClientNoticeMiddleware` adds `X-Treg-Client-Notice` to any answer, `/call/`
included, for a request whose `X-Treg-Client-Version` is behind the operator's CLI release
([cli](cli.md), "Version notice"). It reads only that request header and never touches the body.

## Views

A route that has a view (`routers.view.renders`) answers a request carrying `X-Treg-View: 1` with
`{"data": <its own body, byte for byte>, "text": <what the CLI prints>}`, its own status and
headers, plus `X-Treg-View: 1`. Without the header, for a HEAD, for a non-JSON answer or on a
route without a view, the answer is untouched. `bootstrap._include_routes` wraps each route's ASGI
app (`view.wrap`), which captures the whole answer first, so a refusal raised before the handler
runs (a rejected token) or by an exception handler is rendered too. Routes with views: `/home`,
`/catalog/platforms`, `/catalog/platforms/{slug}`, `/catalog/search`, `/catalog/endpoints/{id}`,
`POST /tool-requests`, `/orgs/{id}/balance`, `/feedback/{id}`.

- The text comes from `routers/views/`, which the Python CLI also prints from. Open catalog routes
  render for whoever the request names (`view.optional_caller`; an unresolvable token renders as
  anonymous): `own_key` from the caller's connections, `access` from the endpoint access use case,
  and a capability pin hides the providers it refuses in `catalog get`. Each is best-effort
  (`view.quietly`), as the extra requests the CLI made for them were.
- `/catalog/search` with `X-Treg-Catalog-Rows: brief` shortens the view's `data`: each row keeps
  the fields that choose and call a tool (`views/catalog.brief_search`), under their usual names.
  Without the header, or without a view, rows are whole, as older CLIs and the SDKs read them.
- An id not in the catalog is `detail.code: unknown_endpoint` in `data` and the same word in `text`;
  both name one search (`domain/catalog/unknown_id.py`).
- A sponsored endpoint's `daily_free` is printed into a search row's price, a closing `daily_free`
  line, and `catalog get`'s
  `daily_free`, `access` and `call` lines
  ([policy-extensions](../architecture/policy-extensions.md) "In the catalog").
- A search page with routed rows whose route variants differ prints a `routes_note` and a `routes`
  table (one short line for the bare id, one for `<id>:flash`) from the rows' `route_default` and
  `route_variants` notes; a free page prints neither
  ([route-rules](../architecture/route-rules.md) "Route variants").
- What the CLI asked for in a second request, a view asks the router for in process (`view.get`:
  same headers, no view). `catalog get <job>` 404s as an endpoint; with the header it answers 200,
  as the job's routed endpoint (that route's body is `data`) or as every provider of the job
  (`data` is that view's JSON). `limit` on `/catalog/endpoints/{id}` affects only the rendered text.
- `/home`'s text leaves out the client's own lines: `treg:` (version and path) and `registry:`.
  `/feedback/{id}`'s refusal text never repeats the refusal body.

## Public pages and agent files

- `/llms.txt`, `/skill.md`, `/quickstart.md`, `/tutorial.md`, `/vendor-listing` and
  `/install.sh` are templated with `{BASE}` from the serving host, so a self-hosted registry
  advertises itself. `/.well-known/skills/index.json` reads its `description` from the skill's
  frontmatter at request time, never a second copy ([skill](skill.md)).
- `/install.sh?channel=beta` and `/install.ps1` install the binary CLI; `/cli/latest` names its
  release per channel and platform, `/cli/latest/<os>-<arch>` redirects to that archive, and `/cli/events` relays its usage events
  ([cli-binary](cli-binary.md)).
- `/privacy` is the URL given to OAuth providers at app verification; never rename it.
- `/use-cases/{slug}`: an unknown slug is a 404, not the SPA, so a typo in a live ad is visible,
  and a signed-in visitor is not redirected to `/app`. The HTML is generated from
  `marketing/landing/*.md`; never hand-edit it. The published `/resources` is the only page linking them.
- `/media` (page assets) serves unversioned scripts, styles and text as `no-cache` and images and
  fonts with a one-day max-age; `/vendor/` serves npm-pinned runtimes as immutable. Page videos
  are not in Git: `web/media-videos.json` maps each `/media/` path to a content-addressed copy
  under `site/` in the public media bucket (`ugc/tutorial.<digest>.mp4`, cached immutable), and
  the path answers a 302 (`max-age=300`) to that copy's public URL (the pictures' base, or
  `/media-files/`). `scripts/publish_page_media.py` uploads a new or edited video and records it;
  a test fails when a page names a video the manifest lacks.
- `GET /meta` exposes only public configuration; empty third-party keys mean self-hosted pages
  load neither PostHog nor Intercom. It is also the hosting health check: with the opt-out request check on, it
  answers 503 (same body) until the worker's list is trusted ([suppression](../architecture/suppression.md)). `intercom_secret` never leaves the server: `GET /auth/me`
  carries its HMAC of the email as `intercom_user_hash` only for a person.
- `/sitetrack.js` sets the first-party `treg_utm` first-touch cookie read at team creation;
  `/click-id.js` is empty when conversion tracking is off, so unconfigured deployments set no
  advertising cookies ([ads-conversions](../architecture/ads-conversions.md)).
- Feedback, media hosting, pictures and the showcase are owned by their fragments:
  [feedback](../architecture/feedback.md), [media](../architecture/media.md),
  [showcase](../architecture/showcase.md).

## OAuth and MCP

treg issues OAuth tokens for [`/mcp/`](../architecture/mcp-oauth.md). The retired `/mcp/v2/`
path reaches the same transport without a redirect. Both forms of its protected-resource
metadata URL return the `/mcp/` document. Reconnect at `/mcp/` to replace a legacy grant.
Approval at `/oauth/authorize` is a POST, never a GET.
`POST /auth/revoke-tokens` invalidates the user's OAuth access tokens, retires refresh tokens
across all teams and resources and cancels pending authorization codes. The grants disappear from
`GET /oauth/grants`. Clients must authorize again. Other keys in use and prior team calls still
count toward `connected` on `GET /orgs/{id}/first-call`.

## Referrals

Both routes use `require_person`. A referral belongs to a person (`User.referral_code`).
The reward lands in the oldest org they own, independent of `X-Treg-Org`.

`GET /referrals` reports `cap.affiliate`, the configured `cap.standard_limit`, and an effective
`cap.limit` of `null` for an affiliate. Credit amounts, funding threshold and hold stay unchanged.

The existing `require_superadmin` gate protects `GET /admin/referrals/users?email=...` (exact email,
normalized with trim/lowercase), `GET /admin/referrals/users/{user_id}`, and
`PUT /admin/referrals/users/{user_id}/affiliate`. Reads have no payout or code-minting side effects and
return identity, current flag/version, cap usage and at most the latest twenty operation events.
The PUT requires a strict boolean `affiliate`, `expected_version`, nonblank bounded `reason` and
UUID `operation_id`; unknown fields, including caller-supplied actor, are rejected. Stale versions
or an operation id reused for another payload/principal return 409. A matching retry returns current
state and the original `event` with `replayed: true`, without applying again. A new no-op operation
is audited and advances the version. The event principal is `env-admin`, the shared credential,
which cannot prove which individual approved an operation; the reason is context, not
authenticated identity.

A team MCP 402 drops
`topup_url` and every line carrying a URL (`mcp._without_purchase_pointers`), the ChatGPT listing's
"no link out to buy a digital good" answer.

**`GET /referrals` returns the referred person's full email**, so it is scoped in the query itself
(`referrer_user_id == caller.id`), never filtered afterwards, and pinned by a test. `privacy.html`
discloses this.

**`/?ref=CODE`, `/?promo=CODE` and `/?dub_id=CLICK` are the query strings the landing route
serves.** `GET /` otherwise treats any query string as the SPA's. A `ref`, `promo` and/or `dub_id`, alone or with only `utm_*`
tags and the tracking-only parameters in `web._SHARE_LINK_PARAMS` (Dub's `via`, ad-click ids),
counts as parameterless. The code is parked in `treg_ref` (httponly, lax, 30 days), revalidated
on read because a cookie is attacker-supplied and reaches a query; an affiliate's Dub click id is
parked in `treg_dub` the same way, on any HTML page a partner's link opens, not only the landing,
and through `GET /visit` for a page another project serves
([affiliates](../architecture/affiliates.md)).
While a team made through the link could still earn the reward (`referrals.paying_referrer`), a
signed-out visitor sees a bar naming the reward and its minimum top-up, also on a plain `/` while the
cookie is parked, and the link's signed-in owner sees one that copies it. A promo offer takes the
bar's place, and a visit carrying a partner's click or code gets none, because that team is not
redeemed as a referral. A signed-out owner cannot be told from a friend.
A promo campaign code is parked in `treg_promo` the same way; while the campaign has a spot, a
signed-out visitor sees a bar offering its amount to new accounts (also on a plain `/` while the
cookie is parked), and every team-creation door drops the cookie once it has read it; a team the
campaign funded gets `campaign_credit_micro` in the `POST /orgs` and `POST /onboard/team` reply
([promo campaigns](../architecture/money.md#promo-campaigns)).
A terminal signup can name an affiliate partner instead: `POST /orgs` and `POST /onboard/team` take an
optional `ref` body field, a Dub partner's link key only (allowlisted; ignored when it is a treg
friend-referral code or Dub is off), and `/login?cli=…&ref=CODE` parks it in its own `treg_partner`
cookie, which those doors read when the body has none. Both doors clear `treg_dub` and
`treg_partner` in their answer, and a user a partner already brought stages no second lead. The
friend referral comes only from `treg_ref`.

Redemption happens at team creation, right after the signup credit grant and with the same
swallow-and-log posture: a referral must never be why someone cannot make a team. A failed grant
rolls the session back, expiring every tracked object, so team creation reads its response fields
before granting and redemption refreshes `user`/`org` first.

## Billing

`GET /billing/history`: top-up amounts come from credited ledger entries, SSO amounts and invoice
documents from Stripe; a Stripe document failure never removes ledger-backed rows.
The first page also has `credits`: the newest 20 grants an operator gave with a `customer_note`.
`POST /billing/topup` accepts `checkout_source`; it and the `treg_entry_surface` cookie are
normalized to a fixed allowlist and reach only Stripe metadata, analytics and ledger provenance,
never the amount or authorization.
