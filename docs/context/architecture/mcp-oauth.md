---
title: MCP - the front door for assistants, and treg as an OAuth authorization server
status: shipped
sources:
  - src/treg/application/auth.py
  - src/treg/mcp.py
  - src/treg/mcp_calls.py
  - src/treg/application/catalog_reader.py
  - src/treg/jsonshape.py
  - src/treg/domain/identity/health.py
  - src/treg/domain/identity/mcp_oauth.py
  - src/treg/domain/identity/session.py
  - src/treg/domain/identity/access.py
  - src/treg/domain/identity/api_keys.py
  - src/treg/alembic/versions/0082_oauth_sso_provenance.py
  - src/treg/routers/api_keys.py
  - src/treg/routers/auth.py
  - src/treg/web/claude-connector.html
  - src/treg/web/connect-demo.html
  - tests/test_mcp.py
  - tests/test_mcp_lean_schema.py
  - tests/test_mcp_call_origin.py
  - tests/test_mcp_call_nulls.py
  - tests/test_mcp_call_projection.py
  - tests/test_mcp_routed_deadline.py
  - tests/test_mcp_call_text.py
  - tests/test_mcp_direct.py
  - tests/test_in_process_requests.py
  - tests/test_jsonshape.py
  - tests/test_mcp_search_byok.py
  - tests/test_mcp_catalog_get_analytics.py
  - tests/test_mcp_search_templates.py
  - tests/test_mcp_oauth.py
  - tests/test_m365_oauth.py
  - tests/test_vendor_console_oauth.py
  - tests/test_mcp_directory.py
  - tests/test_marketplace_call.py
  - src/treg/mcp_skills.py
  - tests/test_mcp_skills.py
related:
  - architecture/auth-secrets.md
  - architecture/proxy-model.md
  - architecture/money.md
  - interface/api.md
---

# MCP

The doors an assistant comes through (ChatGPT, Claude, Claude Code, Cursor, Microsoft 365 Copilot,
anything speaking the Model Context Protocol). One deployment, database and enforcement layer serve both:

- `/mcp/` is the team MCP surface for catalog endpoints, team tools and imported skills. Use it
  for new [Claude.ai custom connectors](https://treg.to/connectors/claude).
- `/mcp/v2/` is the deprecated catalog-only surface, kept in maintenance-only compatibility mode
  for existing connections during migration. It resolves catalog endpoints even when a team tool
  has the same name.

## The legacy V2 surface

The team `/mcp/` exposes a general `call` tool for catalog endpoints, team tools and skills; its
`endpoint_id` may carry a call variant (`<id>:free`, [policy extensions](policy-extensions.md),
"Forwarding"). V2
accepts only curated catalog ids and splits calls by the catalog's HTTP method, so Claude can treat
GET, HEAD and OPTIONS as reads and ask approval for POST, PUT, PATCH and DELETE.

`NormalizeMCPPath` makes `/mcp` and `/mcp/` the same V1 resource, and `/mcp/v2` and `/mcp/v2/` the
same V2 resource: a real Claude custom-connector flow strips the trailing slash and does not follow
redirects. Without normalization `/mcp` answers the mount's 307, which the connector check reports as
"not found", and `/mcp/v2` falls through to the team `/mcp` mount and receives the wrong OAuth
resource identity.

`TREG_CLAUDE_CONNECTOR_ENABLED` (default false) controls the V2 mount, lifespan, resource metadata,
new V2 grants and the catalog-only call route (404 when off). `/mcp/` does not depend on it.

## MCP surface maintenance contract

New MCP features, copy and schema changes go to `/mcp/`. Shared implementations must preserve
V2's existing call, search and auth behavior until retirement.

| Area | Must stay shared | Intentional difference |
|---|---|---|
| catalog search | loading, ranking, price view, near misses, the process observation cache and refresh Task used by HTTP | team MCP marks rows served by the caller's connected accounts or keys (`own_key`) and updates `no_key_needed`; V2 drops rows on its hidden platforms |
| endpoint details | the `/catalog/endpoints/{id}` route, error shape, MCP call arguments, provider auth and overflow notices, and compact siblings in the route's evidence order | client attribution and hints for the available call tool and ceiling options; V2 refuses endpoints on its hidden platforms and leaves out the row's `note` (`_SurfacePolicy.endpoint_note`) |
| calls | request assembly, credentials, policy, limits, idempotency, relay, errors, metering, audit; neither carries a purchase link on a 402 | team MCP accepts team tools and exposes `call.max_cost_usd`; V2 accepts catalog ids only, splits read/write methods, refuses its hidden platforms and shows no invitation; a balance refusal's hint names where an admin adds funds on team MCP only (`_SurfacePolicy.balance_hint`) |
| balance | team selection, grant labels, balance route, error shape | client attribution |
| catalog requests | `/tool-requests`, rate limit, field limits, caller IP | event source and client attribution |
| transport | host checks, compression, cache headers, eager auth, static capabilities | V2 has a separate audience, metadata path, scope marker and Claude browser origin |
| lifecycle | the transport factory and `mcp_lifespan` | V2 mount and lifespan depend on its feature flag |

`_SurfacePolicy` holds the values that differ inside shared tool behavior. Public tool registrations
stay separate because names, descriptions, schemas and safety annotations are public contracts.
`build_mcp_app` refuses a server and OAuth resource-version pair naming different surfaces.

For catalog endpoints, MCP `catalog_get` returns `call_template` as a JSON string containing tool
arguments. Team MCP directs callers to `call` unless the catalog declares `raw_response: audio`.
Those templates target `call_media` with `endpoint_id`, `body` and any headers from `test_request`.
V2 directs callers to `catalog_call_read` (GET, HEAD, OPTIONS) or `catalog_call_write`
(POST, PUT, PATCH, DELETE). Both say whether the provider needs a key and format any overflow
disclosure from the quoted price, unit and relay. For a routed endpoint, the hint recommends
`max_cost_usd` on team MCP and `headers["X-Treg-Route-Max-Cost"]` on V2 for the USD ceiling.
Both put other routing controls in `headers`. On team MCP a routed id's `endpoint` holds the fields
`treg catalog get` prints for it (`routers.views.catalog.endpoint`), and `limit` lists more of its providers
as `--limit` does; V2 keeps the full `endpoint` and `routing` it was submitted with. Multipart templates put fields in `form`
and name the files to supply in `uploads`. Hub tools keep the example in `endpoint.call_template`.
Direct endpoint siblings carry the advertised USD price where known, the compact price quote
including any trial limit, all available observations and the team count and shares when reviews
are present. Routed endpoints show `routing.plan` and `routing.also` for comparison.

To cap a call billed from the team's treg balance, set `call.max_cost_usd` on team MCP to a
finite, strictly positive number. Both surfaces accept the ceiling header. If a team caller
supplies both, the values must match. The V2 tool schemas stay fixed: `TeamCallOut` adds
`result_state` and `call_template` only on `/mcp/` and composes 2xx empty-result guidance ahead of
any rendered invitation in `hint` (keeping `compare` inline), while V2 keeps its `CallOut` output
schema, never invites, and carries empty-result guidance in `hint` and `suggestion`.
On both surfaces, the call receipt, attribution and recovery guidance appear before `body` in
the text and structured replies so clients can read them when a long reply is truncated.

On both surfaces, `_body` parses JSON first and keeps text and empty responses intact. For binary
media and files such as PDFs and octet streams it returns `binary: true`, `content_type` and
`bytes` in `body`. Only team `call` adds `body.hint` for successful raw audio. A new call can
incur another charge. `call_media` delivers successful `audio/*` responses as native MCP
`AudioContent` and uses the same fallback for other responses.

When a direct catalog call misses or fails and names a `routed_tool`, team `call` can return a
`call_template` with arguments for that routed endpoint. It reads the caller's query and structured
JSON body through the provider's adapter, checks them against the routed contract, and requires
the adapter to reproduce every supplied field. The template carries the mapped inputs and any
`max_cost_usd` ceiling. Calls with custom headers, explicit authorization methods, or other body
encodings keep the `catalog_get` guidance. An existing parameter-recovery template takes priority.

On team `/mcp/`, `call` may name up to two alternative providers in `suggestion` for a resolved
direct catalog tool with a call ID. A provider 424, 429 or 5xx requires evidence of provider
contact. A treg 429 `provider_rate_limited` or 503 `provider_capacity_unavailable` or
`sponsored_unavailable` can qualify before contact if the capability is unpinned. The adapter
reads the root call's outcome in process. For `:free`, the sponsored service reports eligible
refusals, provider contact and finalization over the authenticated forward, without sending
team pins or tool names. On the direct path the adapter excludes pinned capabilities and ids
shadowed by a team tool. It skips poll and
utility calls, public demo teams and sessions acting for an end user. Candidates share the failed tool's primary
capability and have either an anonymous offer or a platform account with capacity and all required
credentials, including any paired secret. The list excludes routed, poll and utility tools
and tools whose cached observations show that every call failed. Ranking
uses cached observations and advertised prices without starting a refresh or querying the database.
The suggestion says nothing was charged only when settlement finalized at zero and the receipt
carries no reservation.

A database-pool saturation response from either service carries `whose_error: treg` on team
`/mcp/` and keeps `retry_after`. A downstream body's `treg_saturated` field and upstream copies
of the internal forward header have no effect on attribution. V2 keeps its existing header-based attribution.

When treg refuses a catalog call for a wrong HTTP method, the team `call` hint names the
endpoint's method and tells the caller to keep its original arguments without attaching an
example template. For a bad parameter, the team hint leads with the failing field and the catalog's
constraint in MCP arguments. It names missing and undeclared fields, including any declared
move to a nested field. Long lists are abbreviated. For a query-only POST, omitting both
`params` and `body` sends no body. The team `call` tool returns a `call_template` when the
template covers the required path/body parameters. The retry keeps the original `:free` variant.
Rows needing a team label, caller email, headers, or omitted path/body parameters fall back to
`catalog_get`. V2 points to `catalog_get`
for every such recovery. The hint uses MCP arguments (`params`, `query`, `body`,
`form`/`uploads`, or `headers`) matching the endpoint's input shape. The original refusal body is
preserved, and the caller decides whether to retry. A `route_max_cost` refusal recommends the same
ceiling control as `catalog_get` and suggests narrowing filters or result count when supported.

When an endpoint id misses, `call` and `catalog_get` suggest nearby available catalog ids
when possible and point to `catalog_search`. If the provider is paused, `catalog_get` names an available routed
endpoint or another visible provider for the same capability when one exists.

When shared MCP code changes, verify compatibility on both surfaces. The V2 compatibility contract
covers the following behavior.

- `/mcp/v2/` is the stable URL, and `/mcp/v2` resolves to the same resource.
- The six tools are `catalog_search`, `catalog_get`, `catalog_call_read`, `catalog_call_write`,
  `balance` and `catalog_request`.
- V2 does not list, describe or call image, video, voice or music generation
  (`_DIRECTORY_HIDDEN_PLATFORMS`).
- V2 accepts catalog ids only, never team tools or passthrough paths.
- Read and write calls stay separate, and their annotations match their method classes.
- V1 and V2 OAuth audiences do not cross.
- The feature flag controls the V2 mount, metadata, new grants, call route and lifespan.
- V2 titles, descriptions, schemas and annotations stay under test. Each tool repeats its exact
  display title in `annotations.title`.

`tests/test_mcp.py` protects team MCP behavior. `tests/test_mcp_directory.py` protects V2 and calls
both URLs with the same inputs to compare search, prices, details, balance, call results, errors,
hints and attribution. `tests/test_marketplace_call.py` proves the catalog-only route cannot be
shadowed by a same-named team tool.

## Team MCP at `/mcp/`

`tools/list` is the registry of tools. Notes the code cannot say:

- **Deliberately not one tool per provider.** Thousands of endpoints as thousands of MCP tools would
  bury the client's tool list and force a reconnect whenever the catalog grew. `catalog_search` plus
  `call` covers all of it and stays the same size.
- The `hub_*` tools exist only on `/mcp/`; `_HubToolsGate` hides them unless the hub is enabled for
  the caller. `catalog_search` merges visible listed hub tools (`kind: "hub"`) and `call` accepts a hub
  tool id. `/mcp/v2/` never registers them. See [hub](hub.md).
- `TREG_MCP_CALL_PROJECTION_RATE` defaults to zero. A positive rate shows `call.response_fields`
  and the `projection` receipt to a stable share of callers, including OpenAI clients. The next
  share of the same size, up to the remaining callers, is the control group. Both groups use the
  caller identity that persists across OAuth refreshes. Only treatment callers can use top-level
  `response_fields`. At zero and for control and unenrolled callers, `tools/list` omits both
  properties and `tools/call` omits `projection` from both text and `structuredContent`. A
  top-level `response_fields` argument then gets an `unknown_argument` refusal before any request
  or charge. A top-level `fields` argument is always refused as `unknown_argument` before spend;
  provider-specific `fields` belongs in `params`, `query` or `body` in every group.
- For treatment callers, `call` accepts up to 20 paths in the `call_result` grammar. The SDK
  decodes JSON-stringified arrays. The tool refuses malformed selections as `invalid_projection`
  before sending. An omitted, null or empty selection keeps the full answer. Choose stable
  required paths. Any path absent throughout the answer returns the full body and a bounded
  list of missing paths. A present null counts as a match.
- Selection runs after guidance and invitations on final 2xx JSON objects or arrays up to
  8 MiB. Failed, pending (including `reserved_usd`) and empty answers stay whole. A routed
  `miss` counts as `empty`, preserving the raw fallback. Exceeding depth 64 (`too_deep`) or
  200,000 visited nodes (`too_complex`) also returns the full answer, as does an unexpected
  projection failure (`unsupported_json`). Only routed catalog endpoints keep `_treg`
  automatically. Within a matched array, unselected objects, arrays and scalars keep their
  positions as `{}`, `[]` and `null` respectively. A subarray with no matches contributes
  no field. Selection changes only this reply, including on a replay. Provider inputs, price,
  idempotency and archive contents are independent of the selection.
- On `/mcp/` only, `_LeanSchemaGate` applies two independent, opt-in
  [output experiments](data-model.md#product-analytics-writer-analyticspy) after the hub,
  OpenAI and `_CallSchemaGate` filters. `mcp_call_desc=lean` puts pricing, retry and media guidance in the first 1,000 UTF-8
  bytes of the `call` description so it survives host truncation. `mcp_schema_titles=strip` removes
  string `title` annotations from input and output schemas. A property or definition named `title`,
  literal JSON values and tool annotations survive. Both changes apply to the current response
  only. The SDK keeps the original schemas for validation. For bearers in either experiment or
  the projection treatment or control group, `mcp_tools_list_served` measures the final list
  sent by the server (sampled at `TREG_MCP_TOOLS_LIST_EVENT_SAMPLE_PERCENT`, default 1, with
  `sample_weight`). A host can reuse a cached list without requesting another one.
- `call_media`, `resources_list`, `task_status` and `call_result` exist only on `/mcp/`. `call_result` (scope
  `treg:read`) is the recovery road for a call whose answer never reached the agent: the team's
  latest calls from `GET /calls`, or one call's stored answer from `GET /calls/{id}/result`, in
  pages of `max_chars` characters (`MCP_RESULT_PAGE_CHARS`). Raw reads ask the archive API for
  one page. A first page split by the character limit or the client's byte budget can include an
  `outline` before the body. To build it, MCP fetches the full response when the prefix looks like
  a JSON object or array, the whole response fits the archive API's page limit and `max_chars` is
  at least 8,000. `jsonshape.build_outline` ranks paths by estimated compact UTF-8 bytes, adding
  matching paths across array elements. It reports the root key or item count and up to 40 entries
  within four levels and 3 KiB. It skips paths longer than 120 characters and omits the outline if
  the walk exceeds 4,096 tracked path/type pairs or 100,000 nodes. The retry hint
  accounts for the indented MCP text through `body_text` so it fits within 8 KiB.
  With `call_id`, pass up to 20 `fields` from the outline and/or `max_items` (1-500). Paths
  support dot-separated keys, repeated `[]` such as `market_caps[][]`, and JSON-quoted keys
  such as `["@graph"][]["og:title"]`. Use `[].title` or `title` for a root array.
  `jsonshape.project_json` caps each array before looking for fields and keeps keys and items in
  source order. The projection's `page` can report `missing_fields` and up to 20
  `truncated_arrays` (bounded to 2 KiB ahead of `body_text`, with `missing_fields_omitted` or
  `truncated_arrays_omitted` when trimmed). Counts sum across truncated arrays at the same path and include arrays
  whose retained prefix matched zero items. A present JSON null counts as a match. Repeat the
  same selection arguments with `page.next_offset` to page the compact projected JSON, which
  preserves number literals.
  Projection and outline use the masked archive copy and a 64-container nesting limit. For
  binary or incomplete bodies, malformed JSON, excessive nesting or non-finite numbers,
  `fields_need_json` names the reason.
  `_fit_result_page` shortens an
  oversized page to the caller's combined JSON envelope budget (224 KiB for ChatGPT `openai-mcp`
  and Claude.ai `Claude-User` / `claude.ai` hosted chat connectors, 4.5 MiB otherwise) while
  keeping `page` and `result.response` cursors in sync, and `_fit_recent_calls` trims oversized
  recent-call lists. In a session with `X-Treg-End-User` it reads only that end user's calls
  ([end-user connections](end-user-connections.md)).
- For team `call` on `treg.people.email.find` without a variant, `TREG_MCP_EMAIL_DEADLINE_RATE`
  defaults to zero. It assigns treatment and then control like projection, with an independent
  caller hash. Only treatment limits each async wait to the time left in the routed parent's
  `TREG_MCP_EMAIL_DEADLINE_S` budget (55 seconds by default). Earlier attempts count toward it.
  The walk keeps its candidates and synchronous timeouts. Submissions and polls already under
  way finish normally. At zero time left, an accepted task goes straight to the usual pending
  receipt. Both groups queue [`mcp_routed_deadline`](data-model.md#product-analytics-writer-analyticspy)
  on fresh calls.
- On `/mcp/`, metered deferred async submissions and routed pending (`202`) calls carry
  `X-Treg-Reserved-Micro` from `/call/` and surface that hold as `reserved_usd` on `call` and
  `call_media` (instead of reporting the hold as `cost_usd`; nonzero already-incurred routed charges
  stay in `cost_usd`). Direct deferred calls still send `X-Treg-Cost-Micro` for HTTP/CLI callers.
- Team `call` and the JSON branch of `call_media` expose a pending `async_task` from the async
  descriptor and submission. Native audio and submissions that already finished omit it.
- Team `call` and `call_media` lift `X-Treg-Opted-Out-Rows` into `opted_out_rows`: the rows the
  people opt-out took out of the answer ([suppression](suppression.md#enforce-mode)). `/mcp/v2/`
  does not carry it.
  For a static catalog poll, the receipt directs the agent to wait `retry_after_s` when present
  and pass the submission's `call_id` to `task_status`. Routed submissions use the parent ID.
  The receipt also carries `poll_call` JSON as a fallback. A dynamic poll URL has its own
  guidance because it requires a matching team tool.
- `task_status` requires `treg:call` and polls once via `application.tasks.look`. Each check
  counts against daily call limits. Checking an owned catalog task costs no treg credit and
  can settle or release the original hold. Providers bill polls on the team's own key.
  `poll_cost_usd` reports only a nonzero charge for the poll itself.
  Every reply includes `state` and the submission's `call_id`. A successful reply can include
  `result_url`, `fetch_call` JSON for another `call`, or an inline `result` as its last field.
  `billed` describes a terminal failure. Pending and retryable errors include `retry_after_s`.
  Transient rate limits preserve the server's delay. Cap and quota refusals tell the agent
  to stop polling. The poll's raw response and ID stay out of the tool reply.
  The same combined frame budget as `call_result` applies, with room for JSON-RPC metadata.
  If `result_omitted` is true, use a surviving artifact pointer or the recovery hint. For a
  stored terminal answer, the hint names the owning submission or routed child to read with
  `call_result`. Own-key tasks have no stored terminal snapshot. A pending `call_result`
  suggests `task_status` only for a pollable task visible to the caller, using the parent
  ID for a routed child.
- The best-effort `mcp_task_status_called` event records the outcome, endpoint ID, submission
  (`call_ref`) and poll (`poll_call_id`) call IDs, retryability, whether the reply omitted the result or has a URL or fetch call,
  whether the poll charged, and duration.
- `feedback`, `review`, `mark` and `compare` exist only on `/mcp/`. V2 and
  `call_media` send an empty `X-Treg-Hints` to opt out of invitations. Team MCP `call` declares
  only the invitation kinds the caller's scopes allow (`review`, `mark` and `feedback` need
  `treg:catalog`; `compare` needs `treg:read`, because it shows the team's past inputs and answers,
  like `call_result`), plus `custom`, which asks for no tool and is declared on every scope. See
  [feedback](feedback.md).
- **OpenAI clients** match the User-Agent prefixes `openai-mcp/` and `codex-mcp-client/` or the exact
  `clientInfo.name` values `openai-mcp` and `codex-mcp-client`. `_OpenAIClientGate` hides `review`
  and `mark` in `tools/list` and in the instructions returned by `initialize` and `server/discover`.
  These calls skip `prior`, send an empty `X-Treg-Hints` and suppress invitation text because
  OpenAI's review treats agent-initiated ratings as analytics collection.

**Annotations.** `call` is destructive, open-world and non-idempotent: treg relays to somebody else's
API and cannot know whether that endpoint charges, writes or deletes; claiming otherwise would be a
guess presented as fact. `task_status` is open-world and non-destructive. A poll can settle
a hold and each check counts against daily call limits, so `read_only_hint=False` and
`idempotent_hint=False` even though settlement happens only once.
`feedback`, `review` and `catalog_request` are harmless writes on treg
itself, so non-destructive; on the team MCP they are open-world because their text leaves the
caller's account for the treg team (a review's reason may be quoted publicly), which is how the
Codex plugin review reads that hint.

**`catalog_request`** files through `application.tool_requests.file`, the function
`POST /tool-requests` calls, so rate limits and field caps live in one place, with the caller's
address as `_bearer` resolved it (`client_ip.py`, never client-written `X-Forwarded-For`); otherwise
every MCP caller would share one rate-limit bucket. The reply's
`matches` (existing tools the text finds, [find.md](find.md) "A catalog request's matches") reach
the team surface only. V2 drops them to preserve its output schema.
`catalog_search` reads the catalog in-process, so it logs its own `SearchMiss` (`source="mcp"` or
`"claude-connector"`) and runs the [job-first answer](find.md) with the caller's
`Context`; the plain keyword HTTP route does not. On the team surface only,
`catalog_search` asks `routers.call.endpoints_access`, the answer of
`POST /catalog/endpoints/access`, for the returned catalog IDs as the caller's team, unless the session names an end user (`X-Treg-End-User`),
which omits team-connected annotations. MCP OAuth grants need `treg:read` for this check. Search
returns its catalog results without team annotations when access lookup is unavailable or times out.

A direct row whose resolved tier is `tool` or `credential` sets `own_key: true` and
`no_key_needed: true`. It shows `usd_per_call: 0.0` only when the selected bindings are unmetered
and no metered own-key fallback is offered; otherwise it retains its catalog price. A routed row
gets the same flags when its plan includes a child that can use the team's credential and keeps
its catalog price metadata because a fallback can be metered. V2 (`directory_mcp`) keeps the
shared `SearchOut` schema.

Team `catalog_search` rows add `usd_range: [lo, hi]` for distinct finite USD bounds. Routed rows
use the child-price range, and price tables use the computed floor and ceiling. A routed range
describes provider quotes, and billed misses can add to the waterfall's total even when
`usd_per_call` is `null`. `price_varies: true` flags ranges, billed misses, variable or maximum
quotes, and input or output meters declared in the catalog. A missing flag alone cannot guarantee
the same charge for every input. A direct row served on an unmetered own key with no paid fallback
shows `usd_per_call: 0.0` and omits both keys.

Team `catalog_search` takes `free` (only sponsored endpoints, words optional; the page is
`GET /catalog/search?free=1`'s answer (`routers.catalog.search_answer`) read as the team, so what
its pins refuse is left out before the cut) and, with the access
lookup's `daily_free`, marks each row the team may call with `:free`, a routed one over a sponsored
provider included. While calls remain, an eligible template uses `<id>:free` unless
`own_key` is set, which keeps the plain id. When a row is used up, a `free=true` search omits its
template and an ordinary search keeps the plain one. When all marked rows are used up,
`daily_free_note` offers a retry after reset or the plain id at its listed price.
Team `catalog_get` accepts the plain id and `<id>:free`. Its template uses the plain id once used
up or when no offer applies, with a hint explaining an unoffered variant. V2 rejects variants
and skips the offer lookup entirely
([policy-extensions](policy-extensions.md) "In the catalog").

Team `catalog_search` adds a compact `call_template` to active routed rows and sole-vendor direct
rows (direct rows whose capability has no routed parent and no other active capability siblings).
Multi-vendor direct rows, direct children under a routed tool, hub tools, retired or paused tools,
multipart and raw audio tools, tools requiring headers or team/caller values, end-user-blocked team-account
tools, and rows whose compact template omits required path/input parameters or fails strict query
or platform constraints omit the template. Pass the JSON as arguments to `call` with real inputs
when `usd_per_call` is fixed or spend is capped with `max_cost_usd`. Use `catalog_get` when the
template is absent or when you need pricing details, the routing plan, optional parameters or the
full provider ranking. Tell the human the price or cap before any call over $0.01 or a batch loop.
Template generation uses the in-memory catalog alongside the connection marks.

**Provider authorization remediation.** Provider OAuth stays a human browser action. A catalog-call
preflight can return a structured 428 body naming the missing grant, capability, scopes, CLI command
and dashboard action; `call`, `catalog_call_read` and `catalog_call_write` preserve it so the agent
can tell the human what to authorize and retry. No MCP response includes a credential. Both surfaces
preserve HTTP `Retry-After` as `retry_after` on transient refusals such as
[org admission](org-flow-control.md) limits and database saturation.

**When to stop retrying.** Team `call` and `call_media` omit `retry_after` on a fresh treg 402
`insufficient_balance` when auto top-up is off. Their `hint` tells the agent to pause paid catalog
calls until an admin adds funds and points to free tools, available `:free` variants and the team's
own keys. When `autotopup_enabled` is true, both team tools preserve `retry_after` and tell the
agent to wait before retrying paid calls. A dead
saved key prompts the agent to stop retrying treg MCP tools for the session. CLI login cannot
refresh the live connection, so the user must re-authorize and restart the MCP client.

On a fresh treg 404 `credential_missing`, both team tools tell the agent to stop retrying that
endpoint. The hint distinguishes a tool this server cannot serve on its own (including a disabled
keyless API) from a tool that requires the user to connect the team's provider credential.
It points to `catalog_get` for a routed tool with a servable child or a direct alternative for
the same capability, using only in-memory offers. V2 keeps its original hints and retry delays.

## Skills over MCP

On the team endpoint (`/mcp/`), `TREG_MCP_SKILLS_ENABLED` (default false) enables the
SEP-2640 extension `io.modelcontextprotocol/skills`. The SDK advertises the extension in
`server/discover`; `_SkillsGate` strips it when disabled or for OpenAI clients, and adds it
back on legacy `initialize` (whose 2025-11-25 schema otherwise drops `extensions`). The same
gate hides the extension methods and `skill://` resources when disabled or for OpenAI clients.

`skills/list` and `skills/get` describe the packaged skills and give a SHA-256 digest and
byte size for each file. `resources/list` also advertises the files, and `resources/read`
returns the Markdown. These requests use the same bearer gate as `tools/list` (OAuth tokens
are validated; opaque bearers pass because skill content is public, and OAuth scopes gate
`tools/call` rather than skill reads). Modern list, get and skill read results include private
cache hints. The server records a successful skill read as `mcp_skill_read` with a hashed
caller key (an upper bound, since any opaque bearer passes).
See [skill distribution](../interface/skill.md).

## Fixed surface - no change subscriptions

The MCP surface is static at runtime: catalog refreshes change the data `catalog_search` and
`catalog_get` return, never `tools/list`, and treg publishes no change events. `server/discover`
therefore advertises `tools.listChanged`, `prompts.listChanged`, `resources.listChanged` and
`resources.subscribe` all false, and `subscriptions/listen` is refused with `METHOD_NOT_FOUND`.

MCP SDK 2.0 installs `subscriptions/listen` and derives all four flags from its presence, with no
public switch. `_StaticSurfaceCapabilities` corrects both through the SDK's public server-middleware
seam (rewriting the discover result and vetoing listen) and deliberately does not mutate the SDK's
private handler registry. This keeps clients from opening idle SSE streams.

## In-process, not over the network

Tools reach the rest of treg without a socket and without a second implementation of its rules (deny
rules, pins, per-member tool access, the credential ladder, metering): a path that read the database
directly would drift quietly. The call tools build the request `/call/` would receive
(`mcp_calls.REQUESTS`) and run it on the call road itself (`mcp_calls.call`), as the member the MCP
credential proves (for an OAuth bearer, the identity it is exchanged for) and from the MCP request's
own address and ASN. Only the request's method, path, query, body and non-`x-treg-*` headers reach
the call, so a tool's `headers` argument can ask for routing (`X-Treg-Route-*`) and reach the
provider, never set the caller, its address or its attribution. Both call tools read a call
variant once (`mcp._called_variant`) and hand it to `mcp_calls.call` as `variant`, never in the
request's URL; it goes to the sponsored service through the same forward `/call/` uses
(`sponsored_forward.forward`, which also refuses it where the deployment forwards none). Team `task_status` calls
`application.tasks.look` directly, sharing the task lookup and single `run_call` poll with
`GET /tasks/{call_id}`. It passes the member, network `Origin`, `ClientInfo` and `CallOptions`
from the MCP connection, including metadata and end user. The account, feedback and history tools
(`balance`, `my_tools`, `resources_list`, `call_result`, `review`, `mark`, `feedback`,
`catalog_request`, `hub_mine`, `hub_create`, `hub_update`) call the functions their HTTP routes
call, as the member the credential proves (`_member`, `require_member` without a request), and
answer that route's refusals with their bodies. `catalog_get` and the team `catalog_search`
lookups call the catalog routes' answers (`endpoint_answer`, `search_answer`, `endpoints_access`)
with a `CatalogReader` built from that member and the connection's own headers. No tool sends a
request to treg's own HTTP API, and no module of treg does (`tests/test_in_process_requests.py`). The call
tools refuse an
`endpoint_id` with a `.` or `..` segment at any depth of percent-encoding (a trailing
slash and a mid-path empty segment excepted — percent-encoded URLs inside one segment must still
reach the upstream encoded): httpx collapses dot segments, so `../orgs/...` would otherwise leave
the call route. `_call_url` also checks the final path stays under the call route. The catalog is the one
exception, read straight from `catalog_store` for speed, not permission.

A call tool's `ClientInfo` (`_client_info`) names the surface, `mcp` or `claude-connector`
(attribution, never a gate), the host (`clientInfo.name`), its User-Agent and the bearer-derived
caller. `tool_called`, `call_intake_failed` and `hint_attached` record those when the client names
an MCP surface. The stateless transport reads the name from `initialize` for that reply. For later requests it uses
the `clientInfo` supplied on that request or the User-Agent. Relay drops every `x-treg-*`
header.

Both surfaces queue `catalog_get_called` and `catalog_search_called` with the tool outcome,
compacted response size and timing. Search measures the final response, including any connected-key
annotations. Discovery events use team slugs already available to the tool, without additional
database or HTTP requests ([episode join](data-model.md#product-analytics-writer-analyticspy)).

The call tools also queue `mcp_call_refused` for scope, argument and other preflight refusals,
including failures of the main service's forward. For an undeclared argument, `_UnknownCallArguments`
reports only bounded, identifier-shaped top-level names in `unknown_arguments`. Unknown endpoint
IDs contribute only structural counts and flags. On both surfaces, fresh treg 400 parameter or
method guidance queues `mcp_call_recovery_shown` with the call reference and fixed classifications.
A refusal from the sponsored call itself
belongs to that service's `tool_called` event. See [analytics fields](data-model.md#product-analytics-writer-analyticspy).
For responses carrying an invitation header, `mcp_hint_rendered` measures whether the MCP result
showed the invitation and why it was dropped if suppressed (rendered `review` and `feedback`
events are sampled at `TREG_HINT_EVENT_SAMPLE_PERCENT` with `sample_weight`; `mark`, `custom` and
suppressed events stay in full). With a positive projection rate,
team `call` queues `mcp_call_projection` for nonempty selections (including refusals) and for
treatment and control 2xx answers of at least 32 KiB. A zero rate suppresses the event entirely.
Explicit `call_result` calls queue `mcp_call_result_called` with mode, outcome, projection use,
field count, array limit and outline presence. Only a successful read includes the team's
stored `call_ref` as `call_id`. When a call suggests alternative providers, `mcp_alternatives_suggested` records
`endpoint_id`, `capability`, `status_code`, `suggested_count` and the ordered `suggested_ids`.
`balance` on either surface and the team tools `my_tools`, `resources_list` and `feedback` each
queue one `mcp_<tool>_called` event per attempt, including authentication, scope and validation
refusals (successful `balance` calls are sampled at `TREG_MCP_BALANCE_EVENT_SAMPLE_PERCENT` with
`sample_weight`; refusals and errors stay in full). `_CallValidationTelemetry` counts SDK validation failures only before the tool runs.
Once the tool starts, `_tool_usage` records its outcome even if it raises.
These events reuse the same caller attribution and can use a team slug the tool already resolved.
Refusals take team attribution from the identity claim when available and endpoint details from the
catalog. The events omit free text, private tool IDs and response bodies.

`X-Treg-Meta` ([money](money.md)) is read off the MCP transport and forwarded, deliberately not a
tool argument: a model asked to pass a customer id will omit it somewhere in a chain, and a billing
figure you cannot reconcile is worse than none. It is also in `call`'s extra-header filter, so a
model-supplied value cannot contradict the transport one. `authorization_method` is a tool argument
mapped to the internal `X-Treg-Authorization-Method` header, which caller headers cannot override and
which is not relayed.

## `call` speaks every request shape the CLI does

`params` keeps its method-based role (query on GET, JSON body on POST). Explicit slots cover what it
cannot express:

- `query` is always the query string. A team-tool list sends repeated keys (a dict would collapse
  them); a catalog array follows the endpoint's `input.queryArrayEncoding` (`json`, `comma`,
  `repeated`). Composable with `body` on a POST.
- `body` is always the body: object or array as JSON; a string sent raw with `content_type` (sniffed
  as JSON when it parses). A body implies POST.
- `headers` adds upstream headers; treg's own auth and routing headers are filtered, and injected
  credentials always win server-side.
- `form` scalar fields and base64 `uploads` (capped at 30 MiB before the internal request) build a
  multipart body without changing the JSON contract.
- For catalog ids and passthrough paths, `call` separates an inline `?a=b` before reading the
  variant or looking up the endpoint. It merges the pairs with the other query arguments because
  httpx drops a URL's query string whenever `params=` is passed.
- `params` claiming the same position as an explicit slot is refused loudly, never merged.
- **Query values are spelled the way the wire spells them**: `true`/`false` (Python's `str(True)` is
  `"True"`, which upstreams documenting a boolean reject), nested values as compact JSON, `None`
  omitted. A mangled flag can silently move a caller from a free mode to a paid one.
- `call` resolves the team the way `balance` does (`_resolve_org`) before anything is spent, so a
  multi-team identity gets its pinned or active team, or an error naming the teams, instead of
  `/call/`'s header hint an MCP caller cannot act on.

**Undeclared arguments are refused.** The SDK ignores keys a tool does not declare, and for `call`,
`call_media`, `catalog_call_read` and `catalog_call_write` a dropped key is a wrong request (`data`
instead of `body` sent an empty POST). `_UnknownCallArguments`, a `tools/call` middleware on both
surfaces, refuses it before anything is sent and lists the tool's accepted arguments. On team MCP,
its `hint` uses the in-memory catalog to match the HTTP method and input shape (`call_media` always
points to `body`), and slot conflicts in `_call_impl` add a `hint` naming which slot to keep and
which argument to omit. V2 keeps its original static unknown-argument text and conflict payloads.

**`idempotency_key`** is the caller's: the same key on a repeated call replays the stored response
without reaching the provider or charging (`replayed: true`). Header values are ASCII, so a non-ASCII
key is percent-encoded (a digest when too long), always mapping one key to one header
(`_header_idempotency_key`). It is deliberately not derived server-side: two identical searches an
hour apart are new work, and a server-invented key would quietly serve stale data. Reuse for a
different request is refused. See `architecture/money.md`.

**Overflow disclosure.** An MCP client never sees `X-Treg-Served-Via`, so `_call_impl` lifts it into
`served_via` with a one-line `hint` (`cost_usd` is then the relay's real price), identically on both
surfaces. `catalog_get` carries `overflow_price_usd`, `overflow_price_unit` and `overflow_via` so the
price told before the call includes the relay's (`architecture/money.md` § Overflow money).
On both surfaces each of `catalog_get`'s `siblings` carries only its price (`quote_cost`), not how it
settles: MCP hosts cap a tool result, and a crowded job lists dozens of siblings. The full cost is
that sibling's own `catalog_get`; the HTTP route, CLI and dashboard keep the full sibling cost.

## Output schemas and error replies

Each tool declares its output schema (ChatGPT's connector review asks for it).

- The SDK validates replies against the declared schema, including errors. Fields are optional
  (`total=False`) except `task_status`'s `state` and `call_id`, which every reply supplies.
- Optional fields are nullable (`| None`). The SDK serializes through the TypedDict-derived model,
  which fills every absent key as `null` in `structuredContent`, and a strict client validating
  against `type: string` refuses the whole answer with -32602. FastMCP's own client is lenient, so the
  suite validates real `structuredContent` with `jsonschema` playing the strict client.
- Only for `/mcp/`'s `call`, the opt-in `mcp_call_nulls=omit` arm drops optional top-level null
  metadata from `structuredContent` after SDK validation. It keeps `body` last, including a JSON
  null, and leaves nested values, text blocks, `isError` and the advertised schema unchanged.
- A field whose payloads vary in shape is `Any`, not a union (`call.body`;
  `catalog_get.example_response`, an array for list-shaped providers).
- Only team `call` opts into compact JSON text when `mcp_call_text=compact`. The registration
  wrapper encodes the original dict once, with the receipt and hints before `body`. Control
  and unenrolled callers keep the SDK's indented text. Both paths preserve the same
  `structuredContent` padding and `projection` visibility. Direct Python calls return the dict.

## Responses are gzip-compressed at the origin

A managed edge may Brotli-compress large responses, and at least one real client stack (httpx with
brotlicffi) dies mid-decode and hangs to its timeout. Managed edges can ignore `Cache-Control:
no-transform`; the header stays (`NoTransformResponses`, outermost so 401 challenges carry it), but
the working fix is `GZipMiddleware` inside `build_mcp_app`: an edge does not recompress a response
already carrying `Content-Encoding: gzip`. It compresses at level 1 (`MCP_GZIP_LEVEL`): Starlette
compresses the whole body synchronously on the event loop, so every request in the worker waits for
it, and the default level 9 is several times slower on JSON. Post-deploy check whenever this path changes: a large
authenticated `catalog_get` over `/mcp/` with `Accept-Encoding: br, gzip` must return
`content-encoding: gzip`.

## Authentication: eager, every request

`RequireAuthForProtectedTools` answers any uncredentialed id-bearing JSON-RPC request (`initialize`,
`tools/list`, `tools/call`) with 401 and `WWW-Authenticate: Bearer scope="..." resource_metadata="..."`.
The header is the point: an error inside a 200 tells a program nothing, and a tool function can set
neither status nor header. It is eager because every treg tool needs auth: an open `initialize` let
clients show "Connected" and never prompt, while the MCP spec's flow challenges the first request so
OAuth runs before the session proceeds. Only notifications and `ping` pass without a credential;
`.well-known/*` discovery is separate GET routes. Any non-POST request is challenged the same way and
otherwise refused with 405 `Allow: POST`, since the stateless transport has no session for a GET
stream. Protected-resource metadata is also served at the trailing-slash paths RFC 9728 derives from
`/mcp/` and `/mcp/v2/`, since some clients do not follow redirects during discovery.

Two cases. **No credential**: the plain challenge. **A dead access token** (a bearer whose unverified
`typ` claims to be treg's access token but fails `read_access_token`): 401 with
`error="invalid_token"` (RFC 6750 §3.1), the code an OAuth client runs its refresh grant on. Access-token
validation is stateless (HMAC + expiry), so the transport can afford it. A **dead signed identity
bearer** (`payload.signature`, the static key `treg mcp install` saves into an agent's config) gets the
same 401 when `read_identity_claims` rejects it (bad signature, or an expired legacy key with no team
pin). It has no refresh grant, and before this it returned a 200 whose body said "not signed in", so
the client showed Connected. Anything needing the database (a per-org token, a team key, or a revoked
identity token, which fails on `tv`) still passes through for the tool to validate; judging those here
would be a second authentication implementation. The
transport's DNS-rebinding host check (421) and Origin check (403) sit behind this middleware, so auth
never masks them.

Both surfaces accept an active managed key as a bearer; tools pass it to the API, so disable and
revoke apply on the next tool call. Static tool schemas may be listed before a non-OAuth bearer is
validated; that grants no data or call access. A `scp=bootstrap` login token cannot call either
surface. MCP OAuth tokens are typed, short-lived bridge credentials with separate V1 and V2 audiences
and never resolve through an `ApiKey` row.

The middleware buffers the POST body only long enough to classify the request, then replays the
consumed messages and delegates later `receive()` calls to the original channel. It never
manufactures `http.disconnect`: a synthetic disconnect cancels live downstream work on any long
response. A genuine client disconnect mid-read is replayed unchanged.

# treg as an authorization server

Elsewhere treg speaks OAuth as a client; here it issues tokens. `routers.auth` owns HTTP translation
and consent rendering; `application.auth` sequences registration, authorization, code exchange,
refresh rotation and replay, revocation and grant-team changes, owning every session and commit;
`domain.identity.mcp_oauth` owns token and resource validation and grant-family primitives.
`domain.identity.health` aliases the root credential-network safety module so both import paths share
one module object and monkeypatch target.

The same authorization server serves one non-MCP client, "treg for Sheets" (`treg-sheets`), with its
own resource (`<public_url>/table`) and scope, a grant that belongs to the person rather than one
team, and a token accepted only on the table routes. See [table](table.md).

## The `aud` claim carries the weight

A client sends `resource=<the mcp url>` and the server copies it into the token's audience. Without
checking it, a token granted to another MCP server would work here and spend the user's balance on a
server they never consented to. `read_access_token` therefore takes `expected_audience` as a required
argument with no default, and a test asserts that omitting it raises. `/oauth/authorize` refuses a
`resource` treg does not serve up front: accepting one mints a valid but useless token whose failure
surfaces later as "not signed in".

V2 advertises `treg:directory` as a fallback resource marker: hosted Claude can keep the V2 challenge
scopes while omitting the RFC 8707 `resource` parameter, and `_effective_mcp_resource` then selects
the V2 audience. An explicit resource always wins; everything else defaults to V1.

Each version has its own audience set (`mcp_resource_audiences(version)`: `public_url` plus
`public_host_aliases`), so a grant survives a host change or rollback, and host and slash aliases
normalize within a version but never across: a V1 token fails on `/mcp/v2/` and vice versa. Refresh
reissues `row.resource`, so a grant keeps its consented audience; `normalize_resource()` heals slash
spellings at every store, mint and comparison.

## Two doors in, one row out

`OAuthClient` holds both DCR clients (RFC 7591, `POST /oauth/register`, Claude Code and most clients)
and CIMD clients (the `client_id` is an https URL treg fetches, which ChatGPT uses). Supporting one
and not the other locks out a family of clients, and the gap hides because the client you test with
does not need the other path.

The CIMD fetch is fenced because the URL is caller-chosen: https only, no redirects, a public address
at connect time, bounded time and size, reusing `health.safe_webhook_url` and the call-time lookup
`health.host_is_public_async` (off the event loop, refused on timeout), and dialing only an address
that lookup accepted (`health.pinned_transport(always=True)`; proxy-model.md "Call-time SSRF guard").
The document must claim its own URL, or a document hosted anywhere could assert someone else's
`client_id` and inherit their consent. `_resolve_oauth_client` reads the cached row, ends that
transaction, fetches with no pooled connection held, then writes the row in a short transaction of
its own (a concurrent first sight that loses the unique constraint updates the winner's row). A failed
refresh keeps the stale copy. `redirect_uris` match exactly, never by prefix
(`https://good.test/cb.evil` starts with the registered value).

## A confidential client: Microsoft 365 Copilot

Microsoft 365 Copilot reaches `/mcp/` through treg's declarative agent (`plugins/m365-copilot/`),
and supports neither CIMD nor DCR without a client secret, nor an API key on an MCP action. Its token
store sends every plugin's code to one shared redirect URI
(`mcp_oauth.M365_REDIRECT_URI`), so that URI cannot tell treg's agent from a plugin anyone else
registered with our authorize URL and a server of their own as its base URL. A public client
there would hand a user's grant to whoever built the look-alike; the consent screen's
self-registration warning is the only defence a DCR client has.

So the agent is a first-party **confidential** client, `treg-m365-copilot`, built like
"treg for Sheets" from settings rather than a row (`_m365_client`): it exists only while
`m365_client_secret` is set, the same value entered in the publisher's Microsoft OAuth registration.
The token endpoint authenticates it on both grants with `client_secret_basic` (Microsoft's default,
both halves form-urlencoded) or `client_secret_post`, never both at once; a failure is
`invalid_client` with 401 (and `WWW-Authenticate: Basic` after a Basic attempt). The refresh grant
authenticates before the replay check, so a copied refresh token without the secret cannot even
revoke its family. PKCE stays mandatory. Microsoft sends no `resource` on this path, so the grant
takes the V1 default. Public clients are unchanged: PKCE binds their code, and a secret one sends is
ignored. Because only treg's registration holds the secret, the consent screen names the client
without the self-registration warning. `token_endpoint_auth_methods_supported` still advertises
`none` alone: DCR issues only public clients, and the confidential one is configured out of band.

## An identity-only client: the vendor console

API vendors apply to be listed in a separate service, the vendor console, and sign in there with
their treg account. Its client, `treg-vendor-console`, is first-party and confidential like the
Microsoft one, and exists only while both `vendor_console_client_secret` and
`vendor_console_redirect_uri` are set (`_vendor_console_client`). It asks for nothing but who
signed in:

- Its resource is `<public_url>/vendor-console` and its scope `treg:identity`. It gets that resource
  and nothing else, and no other client may ask for it (`_client_resource`).
- Consent has no team picker, like Sheets: the token names the person, with their first team as
  the default, and the vendor picks the team inside the console. A brand-new account gets its
  first team at consent, as with any other non-Sheets client.
- The code exchange authenticates the secret and returns an access token **without a refresh
  token**: the console reads the identity once and keeps its own session, so no grant stays in the
  person's list of connections.
- The token is accepted only by `GET /vendor-console/me`, which answers the address, whether it is
  verified, and every team the person may use there (not suspended, not a demo, allowed by the
  sign-in's SSO) with the person's role. Every other route, MCP included, refuses it by audience.

## The consent screen is the security boundary

It is the only place a human sees what they grant, so it says it in words (*this spends the team's
balance*, *uses the keys your team registered, without seeing them*) and warns when a client
registered itself, because DCR is open to any name. It names the host the grant is sent back to
(the `redirect_uri` host), since a client's name is only its own claim. It carries the team picker with each team's
balance: a person in several teams is asked, not guessed at, and showing the balance prevents picking
an empty team.

### Scopes are what was consented, and every tool call is held to them

`treg:catalog` (search, read prices, feedback), `treg:call` (spend the balance, use the team's keys,
publish hub tools) and `treg:read` (balance, the team's own tools, its provider resources) are the
permission scopes. `mcp_oauth.granted_mcp_scope` records the supported scopes a client asked for;
a request naming none of them is a request for all three, which is what clients that omit `scope`
expect. The consent page lists only the granted lines, and the token response returns the granted
string. A token reaches the internal API as a full identity, so a `tools/call` on either surface
whose token lacks the tool's scope (`_TOOL_SCOPES`; a tool missing from the map is refused to OAuth
tokens) is refused before any internal request. The transport answers it 403 with
`WWW-Authenticate: Bearer error="insufficient_scope", scope="<granted plus needed>"`, the MCP spec's
cue for a client to ask the person for more; `_OAuthScopeGate` refuses the same calls as a tool
error for any request the transport does not inspect. Because that identity is whole, a caller's id
is formatted into an internal path only as one plain segment (`_segment_url`): `catalog_get` with
`../../orgs/<id>/balance` would otherwise read a route its scope does not allow. A grant recorded before
normalization with an empty or foreign scope was consented as full access and keeps it
(`mcp_permissions`). Per-org and identity tokens carry no OAuth scope and are not gated.

Approval is a same-origin POST (a GET that granted access could be triggered by any navigating page),
and the page inherits `X-Frame-Options: DENY`. `Origin: null` is accepted only when `Sec-Fetch-Site`
corroborates it: browsers report an opaque origin after some redirect chains, such as a sign-in
bounce.

When a team requires enterprise SSO, normal-login consent cannot create a grant for it. SSO consent
is scoped to its own team (Sheets requests that pick a team per call included);
`OAuthCode.sso_org_id` and `OAuthGrant.sso_org_id` carry that proof through exchange and refresh to
`require_member`. A grant created before enforcement has no proof and stops working on the enforced
team at use and refresh. An SSO-scoped grant cannot be moved to another team.

### …but the choice must stay visible and reversible afterwards

Decided-once must not become invisible and permanent: when the CLI and an OAuth client use different
identities, an agent cannot tell a plausible slug from the intended team.

- **`balance` and `my_tools` label the grant** with `team_name` (a slug alone cannot be sanity-checked)
  and `identity`, the account the grant belongs to. If that identity's own `/orgs` does not list the
  team, the answer says so. The how-to-move hint is added only for an OAuth caller; a header token
  carries its own team.
- **The team can be moved without re-consenting.** It lives on the family's `OAuthGrant` row
  (`current_org_id`), so `POST /oauth/grants/{family}/team` (`treg mcp use-team`) is a row update the
  next refresh picks up within one access-token lifetime. Only the grant's own user may move it, and
  only to a team they belong to: a grant never reaches further than consent would have offered. A
  refresh itself cannot change teams.

Lifecycle rules:

- **Family authority is separate from token provenance.** `OAuthGrant.current_org_id` is the one
  mutable answer that `family_org`, listing and refresh read; `OAuthRefresh.org_id` never changes, so
  a retired-token replay is audited against the team that token named. `OAuthGrant.granted_at` is the
  consent time, so rotation never makes an old authorization look new. A refresh racing a move cannot
  revert it.
- **Live means non-retired and non-expired** (`refresh_is_live`) for refresh, listing and moves.
- **A grant dies with the membership it was consented under**; otherwise it would keep minting tokens
  and spring back if the membership were restored.
- **A rolling deploy cannot strand a family without authority.** An old binary can still issue only
  `OAuthRefresh` rows, so `ensure_grant` reconstructs a missing `OAuthGrant` from the oldest refresh
  token (concurrency-safe upsert, oldest consent time) before refresh, listing and moves.
- **Deleting any team in a family's history revokes the whole family.**
  `cascade_delete_org` (`domain/governance/teams.py`) collects families through both
  `current_org_id` and the immutable `OAuthRefresh.org_id`; otherwise deleting a former team erases
  the retired row that recognizes a replay while leaving a live token elsewhere.
- **"Not your team" and "no such team" answer identically** (404), so the route never reveals whether
  a slug exists.

## Codes and refresh

Authorization codes are single-use and deleted before validation, not flagged: holding one while
checking leaves a window where two redemptions both read it. Let the database arbitrate.

Refresh tokens rotate, and the retired row is kept so a replay is recognizable: a deleted token looks
merely unknown, a retired one proves a spent credential was reused. A retrying client and a thief are
then indistinguishable, so the whole `family_id` is revoked. Being wrong that way costs one sign-in;
the other way costs somebody's balance.

## Tokens are exchanged, not forwarded

`_grant` validates an OAuth access token and presents it onward as a short-lived, typed
`aud=identity` token for its user, pinned to the grant's org, with its explicit expiry enforced. That
keeps OAuth inside `mcp.py` instead of teaching `require_member` a third token type, and means
`_resolve_org` must honour the pinned team. For a native identity bearer, `_grant` surfaces
the signed team pin via `read_identity_claims`; it never treats a typed browser session as a bearer.
Test the flow end to end: claims validation can pass while tools still forward the raw bearer.

## Sign-in mid-authorization

A signed-out visitor to `/oauth/authorize` has the destination parked in a short-lived HttpOnly
cookie and is sent to `/?signin=oauth`, which opens the sign-in modal; the query parameter is only
a UI cue and carries no OAuth data. Every sign-in door resumes the parked request. The cookie stores a relative path and honours only `/oauth/authorize`, so it
cannot become a general post-login redirect.

Resuming straight after sign-in means a new account reaches consent before the dashboard has made
its first team. For an account that is not onboarded, has no membership and did not sign in through
SSO, consent shows the name the first team will take (`first_run.team_names`) instead of the picker,
and approval with `org_id=0` runs the dashboard's own first run (`first_run.first_team`, outside the
consent session) before minting the code, so signup credit and attribution behave as in the
dashboard. "treg for Sheets" is excluded. An onboarded account with no team (it left every team) is
still refused.

## `/connect-demo`

A page that plays a third-party app and runs the whole flow (register, consent popup, exchange, tool
calls) using only public endpoints; being on treg's domain gives it nothing. `TREG_CONNECT_DEMO_ENABLED`
gates the page and its callback and defaults off, so production returns 404. The visible log never
shows a token prefix, and disconnect revokes the grant. It exists because a failure inside an agent
client surfaces as a shrug.

## What is deliberately NOT here

- **No per-provider MCP tools.** See above.
- **No provider choice of its own.** treg publishes facts and calls what it is told. It chooses a
  provider only in the two disclosed cases of AGENTS.md non-negotiable 4: a routed `treg.<capability>`
  endpoint, and overflow when treg's own account is out. Both wrap the child's answer and say so.
- **No second copy of the enforcement rules.** Everything goes through the API's own routes.

## Two ways to authenticate: OAuth, or a header

OAuth is the click-to-connect path. The headless path, and the installer's default, is a team-pinned
key as an `Authorization: Bearer` header. `treg mcp install` (`mcp_install.py`) registers the server
into each supported agent with that header: Claude Code via `claude mcp add --scope user` (user-global;
it owns its format and redacts the token), Cursor and opencode via their documented JSON, Codex as one
`[mcp_servers.treg]` table in `~/.codex/config.toml`, and (binary CLI only) GitHub Copilot as an
`mcpServers` entry in its user `mcp-config.json` ([cli-binary](../interface/cli-binary.md)). The stdlib has no TOML writer, so
`_write_toml_agent` cuts out any previous table as text, appends a fresh one, and writes only when
`tomllib` parses it back to exactly that entry. Hermes (YAML, a server-only dependency) and OpenClaw
are reported with the exact manual step, never written.

- **Codex gets the token inline** (`http_headers = { "Authorization" = "Bearer ..." }`), never via
  `bearer_token_env_var`: a Codex app restarted without the variable gets a 401 and silently drops
  every treg tool. An `X-Treg-Token` header does not work there (the MCP surface answers 401 and starts
  OAuth).
- **The token is verified against `/auth/me` before anything is written**, as `treg login --token`
  does. Otherwise a bad token fans out into every agent and surfaces later as provider-looking errors,
  because catalog reads still work. A signed `scp=bootstrap` token is recognized locally and refused
  without writes (the server stays authoritative). `install_mcp(only=[])` means none, not all.
- **Why a header works although treg advertises OAuth:** a client falls back to OAuth discovery only
  on a 401, and treg returns 200 for a valid header. The key carries its team and needs no second
  header. `curl {BASE}/install.sh | sh -s -- --token <key>` installs, signs in and runs
  `treg mcp install` in one paste.
- **`treg mcp install --oauth` repairs a dead saved header.** Session-secret rotation,
  `revoke-tokens` and Default-key rotation kill the bearer written into each agent while the CLI
  recovers with `treg login`, and Claude Code and Codex refuse OAuth fallback while
  `headers.Authorization` is set. `--oauth` needs no valid token: it rewrites every managed entry to
  the URL only (Claude without `--header`, JSON without `headers`, Codex without `http_headers`) and
  says how each client authorizes. `_resolve_org` names this repair on the unpinned 401 and on a
  pinned `/orgs` 401; a 200 that does not list the team keeps the "no longer available" wording.

A builder proxying MCP sets `X-Treg-Meta` once per session on their own HTTP client; the model never
sees it.
