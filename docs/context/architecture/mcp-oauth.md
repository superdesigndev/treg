---
title: MCP - the front door for assistants, and treg as an OAuth authorization server
status: shipped
sources:
  - src/treg/application/auth.py
  - src/treg/mcp.py
  - src/treg/mcp_calls.py
  - src/treg/mcp_files.py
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
  - tests/test_mcp_answer_downloads.py
  - tests/test_mcp_lean_schema.py
  - tests/test_mcp_tools_list_prepared.py
  - tests/test_mcp_call_origin.py
  - tests/test_mcp_call_projection.py
  - tests/test_mcp_routed_deadline.py
  - tests/test_mcp_call_text.py
  - tests/test_mcp_direct.py
  - tests/test_in_process_requests.py
  - tests/test_jsonshape.py
  - tests/test_mcp_search_byok.py
  - tests/test_mcp_catalog_get_analytics.py
  - tests/test_mcp_get_siblings.py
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

`/mcp/` serves catalog endpoints, team tools and imported skills to MCP clients, including
[Claude.ai custom connectors](https://treg.to/connectors/claude). `NormalizeMCPPath` rewrites
`/mcp`, `/mcp/`, `/mcp/v2` and `/mcp/v2/` to `/mcp/` before routing. Hosted clients may strip the
trailing slash and ignore redirects. All four paths share one transport, origin policy, tool list,
OAuth challenge and lifespan.

## Migrating the retired connector

Reconnect at `/mcp/`. The old URL is an alias with the same permissions and team tool resolution
as `/mcp/`. A team tool can take precedence over a catalog endpoint with the same name.
The catalog-only HTTP route `/catalog/call/` has been removed.

`catalog_call_read` and `catalog_call_write` are absent from `tools/list`. After authentication,
`_RetiredDirectoryTools` returns a tool error for either name before dispatch. Use `call` with
the same arguments. No request is automatically retried.

## Catalog requests

For catalog endpoints, MCP `catalog_get` returns `call_template` as a JSON string containing tool
arguments. Team MCP directs callers to `call` unless the catalog declares `raw_response: audio`.
Those templates target `call_media` with `endpoint_id`, `body` and any headers from `test_request`.
The hint explains provider credentials and any overflow charge. For a routed endpoint, set
`max_cost_usd` for a USD ceiling and put other routing controls in `headers`.
A routed id's `endpoint` shares the `treg catalog get` view (`routers.views.catalog.endpoint`).
MCP replaces the CLI call lines and their notes with `call_template` and route hints.
The `limit` argument lists more providers as `--limit` does.
Multipart templates put fields in `form` and name the files to supply in `uploads`.
Hub tools keep the example in `endpoint.call_template`.

With `mcp_routed_list_template=output_only`, team `catalog_search` and `catalog_get` add
`"response_fields":["output"]` to `call` templates for routed tools whose contract requires an
array in `output`. This includes `:free` templates. A projected reply keeps `_treg` alongside the
rows. Omit `response_fields` to include `raw`, or use `call_result` to read the served provider's
answer when stored. The default, `call_media` and error recovery templates stay unchanged.

Direct endpoint siblings carry the advertised USD price where known, the compact price quote
including any trial limit, all available observations and the team count and shares when reviews
are present. With `mcp_get_siblings=cap_10`, `catalog_get` keeps the first 10 ranked siblings
and any additional routed alternatives. Only lists longer than 10 include `siblings_total`,
the full count before the cap. Answers with a routing plan omit the sibling list and its total.
The control arm and the HTTP endpoint keep the full list.

To cap a call billed from the team's treg balance, set `call.max_cost_usd` on team MCP to a
finite, strictly positive number. If the caller also sends `headers["X-Treg-Route-Max-Cost"]`,
the values must match. `TeamCallOut` includes `result_state` and `call_template` when applicable.
Empty-result guidance precedes any invitation in `hint`. The call receipt, attribution and
recovery guidance appear before `body` in the text and structured replies so clients can read
them when a long reply is truncated.

`call` drains binary media, PDFs and octet streams, returning `binary: true`, `content_type`
and `bytes` in `body`. Invalid UTF-8 also gets a binary receipt. A free streamed result
above 64 MiB stops uncharged with CLI and HTTP guidance. POST-only `call_media` returns
a text and structured receipt for audio plus native `AudioContent` up to 3 MiB
(128 KiB on hosted chat). A [private answer copy](media.md#private-answer-copies)
can supply `downloads` before the body, including for a large JSON or text answer.
Each entry has `url`, `mime_type`, `bytes` and `expires_at`. Anyone with the URL can
read it until expiry. A 20-second wait for a copy can time out without cancelling it.
`call_result` includes a file result's link or, when available, the complete answer's
link on the first page of a paged result.

With `mcp_media_lift=lift`, Claude Code, Codex, Cursor, Claude.ai and ChatGPT can receive
up to ten files from an eligible JSON answer. Each successfully stored base64 value
becomes a marker referencing its entry in `downloads`, with the original JSON `path` on
that entry. Detection checks decoded signatures from 4 KiB up. Bare MP3 frame sync
also needs a sibling audio MIME type. Other clients and the default arm keep base64.
The original answer stays intact for storage and replay. Without a field selection,
`call` keeps the full text or JSON. Above 40,000 characters on Codex or 100,000 on hosted
chat it adds a hint for recovering a reply cut by the client.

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
of the internal forward header have no effect on attribution.

When treg refuses a catalog call for a wrong HTTP method, the team `call` hint names the
endpoint's method and tells the caller to keep its original arguments without attaching an
example template. For a bad parameter, the team hint leads with the failing field and the catalog's
constraint in MCP arguments. It names missing and undeclared fields, including any declared
move to a nested field. Long lists are abbreviated. For a query-only POST, omitting both
`params` and `body` sends no body. The team `call` tool returns a `call_template` when the
template covers the required path/body parameters. The retry keeps the original `:free` variant.
Rows needing a team label, caller email, headers, or omitted path/body parameters fall back to
`catalog_get`. The hint uses MCP arguments (`params`, `query`, `body`,
`form`/`uploads`, or `headers`) matching the endpoint's input shape. The original refusal body is
preserved, and the caller decides whether to retry. A `route_max_cost` refusal recommends the same
ceiling control as `catalog_get` and suggests narrowing filters or result count when supported.

For a fresh routed 422, team `call` uses the structured `detail.error` to explain which inputs,
paging keys or routing headers to change. Only identity and parameter corrections can include
an example template. An existing refusal hint takes precedence.

When an endpoint id misses, `call` and `catalog_get` suggest nearby available catalog ids
when possible and point to `catalog_search`. If the provider is paused, `catalog_get` names an available routed
endpoint or another visible provider for the same capability when one exists.

`tests/test_mcp.py` covers the team tools. `tests/test_mcp_directory.py` compares the wire
responses on all four paths and checks that retired calls never reach a provider.

## Team MCP at `/mcp/`

`tools/list` is the registry of tools. Notes the code cannot say:

- **Deliberately not one tool per provider.** Thousands of endpoints as thousands of MCP tools would
  bury the client's tool list and force a reconnect whenever the catalog grew. `catalog_search` plus
  `call` covers all of it and stays the same size.
- `_HubToolsGate` hides the `hub_*` tools unless the hub is enabled for
  the caller. `catalog_search` merges visible listed hub tools (`kind: "hub"`) and `call` accepts a hub
  tool id. See [hub](hub.md).
- `_PreparedToolsList` builds each variant of the result once per process and answers from it. A
  variant (`_ToolsListVariant`) is everything that can change the answer: protocol version, whether
  public skills are listed, an OpenAI client, `prior` shown, hub visible. Each is decided again on
  every request, so a changed setting, credential or team picks another variant; nothing is ever
  cleared, because the registered tools are fixed at import. Anything new that changes the list per
  caller or per setting must join `_ToolsListVariant`; `tests/test_mcp_tools_list_prepared.py` fails
  when a build reads a setting or a caller value outside it. The SDK still makes the envelope, the
  id and the HTTP answer. **An upgrade of the MCP SDK must re-read this middleware against
  `ServerRunner._on_request`:** it repeats two of the SDK's checks (the request's shape for its
  protocol version, and the `tools/list` parameters), and a kept answer skips everything else the
  SDK does further in. On a modern protocol version it also reads this list before a `tools/call`.
- Team `tools/list` always exposes `call.response_fields` and the `projection` receipt, including
  for OpenAI clients. A top-level `fields` argument gets an `unknown_argument` refusal before
  spend. A provider's own `fields` parameter belongs in `params`, `query` or `body`.
- `call` accepts up to 20 paths in `response_fields` using the `call_result` grammar. The SDK
  decodes JSON-stringified arrays. The tool refuses malformed selections as `invalid_projection`
  before sending. An omitted, null or empty selection keeps the full answer. Paths start at
  the JSON root. `call` ignores one leading `body.` unless the root object has a `body` key.
  If any path matches, including a present null, `call` returns the selected fields. If none
  match, it returns the full body. `projection.missing_fields` lists unmatched paths in request
  order, using the first spelling of each distinct path. When the receipt would exceed 2 KiB,
  `missing_fields_omitted` counts the paths left off the list.
- Selection runs after guidance and invitations on final 2xx JSON objects or arrays up to
  8 MiB. Failed, pending (including `reserved_usd`) and empty answers stay whole. A routed
  `miss` counts as `empty`, preserving the raw fallback. Exceeding depth 64 (`too_deep`) or
  200,000 visited nodes (`too_complex`) also returns the full answer, as does an unexpected
  projection failure (`unsupported_json`). Only routed catalog endpoints keep `_treg`
  automatically. Within a matched array, unselected objects, arrays and scalars keep their
  positions as `{}`, `[]` and `null` respectively. A subarray with no matches contributes
  no field. Selection changes only this reply, including on a replay. Provider inputs, price,
  idempotency and archive contents are independent of the selection.
- After the hub, OpenAI and `_CallSchemaGate` filters, `_LeanSchemaGate` strips string `title`
  annotations from every listed tool's input and output schemas. Properties and definitions
  named `title`, literal JSON values and tool annotations survive. The SDK keeps the original
  schemas for validation.
- `call_result` (scope
  `treg:read`) is the recovery road for a call whose answer never reached the agent: the team's
  latest calls from `GET /calls`, or one call's stored answer from `GET /calls/{id}/result`, in
  pages of `max_chars` characters (`MCP_RESULT_PAGE_CHARS`). A completed routed call's ID
  resolves the served child's verified raw answer, even when the parent has no archive pointer.
  Project `fields` from that answer's root. The result keeps the parent identity, source and
  `children` ([archive](archive.md#the-call-archive-link)). Raw reads ask for one page. A first
  page split by the character limit or the client's byte budget can include an `outline` before
  the body. To build it, MCP fetches the full response when the prefix looks like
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
- For team `call` on `treg.people.email.find` in the default order (no variant, `:pro` or
  `X-Treg-Route: pro`; not `:flash` or a free call), `TREG_MCP_EMAIL_DEADLINE_RATE`
  defaults to zero. A stable caller hash assigns that share to treatment and the next equal
  share, up to the remaining callers, to control. Only treatment limits each async wait to
  the time left in the routed parent's `TREG_MCP_EMAIL_DEADLINE_S` budget (55 seconds by
  default). Earlier attempts count toward it. With less than one minimum poll interval
  left, the walk skips further async candidates once a non-skipped attempt exists. It can
  still try synchronous candidates with their usual timeouts. A check that cannot start
  for lack of time leaves the hit intact with `checked: false` and `reason: budget_exhausted`.
  A pending check preserves the advice on an unverified hit. Submissions and polls already
  under way finish normally. An accepted task with no time left to poll goes straight to the
  pending receipt. Both groups queue [`mcp_routed_deadline`](data-model.md#product-analytics-writer-analyticspy)
  on fresh calls.
- On `/mcp/`, metered deferred async submissions and routed pending (`202`) calls carry
  `X-Treg-Reserved-Micro` from `/call/` and surface that hold as `reserved_usd` on `call` and
  `call_media` (instead of reporting the hold as `cost_usd`; nonzero already-incurred routed charges
  stay in `cost_usd`). Direct deferred calls still send `X-Treg-Cost-Micro` for HTTP/CLI callers.
- Team `call` and the JSON branch of `call_media` expose a pending `async_task` from the async
  descriptor and submission. Native audio and submissions that already finished omit it.
  A routed 202 also repeats the task guidance in the top-level `hint` when that field is
  free, so an empty output is understood as pending. This takes priority over review and
  feedback invitations.
- Team `call` and `call_media` lift `X-Treg-Opted-Out-Rows` into `opted_out_rows`: the rows the
  people opt-out took out of the answer ([suppression](suppression.md#enforce-mode)).
  For a static catalog poll, the receipt suggests `task_status` with the submission's `call_id`
  and `wait_seconds=25` when `retry_after_s` fits below that wait, or a client-side wait before a
  single check otherwise. Routed submissions use the parent ID.
  The receipt also carries `poll_call` JSON as a fallback. A dynamic poll URL has its own
  guidance because it requires a matching team tool.
- `task_status` requires `treg:call` and checks immediately via `application.tasks.look`.
  By default it checks once. With `wait_seconds` (clamped to 0-30), the server repeats
  only [free owned polls](tasks.md#team-mcp) while the task is pending. Each check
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
  `call_result`. Own-key tasks have no stored terminal snapshot. A pending submission's
  `call_result` suggests `task_status` for a visible, pollable task. A routed 202 keeps the
  parent ID for checking progress and never returns a later terminal answer under that ID.
- The best-effort `mcp_task_status_called` event records the outcome, endpoint ID, submission
  (`call_ref`) and last poll (`poll_call_id`) call IDs, retryability, whether the reply omitted
  the result or has a URL or fetch call, whether the poll charged, the requested wait after
  clamping (`wait_seconds`), check count (`polls`) and duration. It fires once per tool call.
- `call_media` sends an empty `X-Treg-Hints` to opt out of invitations. `call` accepts
  `review`, `mark` and `feedback` invitations with `treg:catalog`. The `custom` kind asks for no
  tool and is available on every scope. See [feedback](feedback.md).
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
every MCP caller would share one rate-limit bucket. The reply includes
[matching tools](find.md) in `matches`.
`catalog_search` reads the catalog in-process, logs its own `SearchMiss` with `source="mcp"`
and runs the [job-first answer](find.md) with the caller's `Context`.
`catalog_search` asks `routers.call.endpoints_access`, the answer of
`POST /catalog/endpoints/access`, for the returned catalog IDs as the caller's team, unless the session names an end user (`X-Treg-End-User`),
which omits team-connected annotations. MCP OAuth grants need `treg:read` for this check. Search
returns its catalog results without team annotations when access lookup is unavailable or times out.

A direct row whose resolved tier is `tool` or `credential` sets `own_key: true` and
`no_key_needed: true`. It shows `usd_per_call: 0.0` only when the selected bindings are unmetered
and no metered own-key fallback is offered; otherwise it retains its catalog price. A routed row
gets the same flags when its plan includes a child that can use the team's credential and keeps
its catalog price metadata because a fallback can be metered.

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
provider included. While available, an eligible template uses `<id>:free` unless
`own_key` is set, which keeps the plain id. When a row is paused or used up, a `free=true` search omits its
template and an ordinary search keeps the plain one. When all marked rows are used up,
`daily_free_note` offers a retry after reset or the plain id at its listed price.
Team `catalog_get` accepts the plain id and `<id>:free`. Its template uses the plain id once used
up or when no offer applies, with a hint explaining an unoffered variant. During a pause the plain
lookup keeps the paid template and an explicit `<id>:free` lookup shows the reset without a template.
([policy-extensions](policy-extensions.md) "In the catalog").

Team `catalog_search` adds a compact `call_template` to active routed rows and sole-vendor direct
rows (direct rows whose capability has no routed parent and no other active capability siblings).
Multi-vendor direct rows, direct children under a routed tool, hub tools, retired or paused tools,
multipart and raw audio tools, tools requiring headers or team/caller values, end-user-blocked team-account
tools, and rows whose compact template omits required path/input parameters or fails strict query
or platform constraints omit the template. Pass the JSON as arguments to `call` with real inputs
when `usd_per_call` is fixed or spend is capped with `max_cost_usd`. Use `catalog_get` when the
template is absent or when you need pricing details, the routing plan, optional parameters or the
full provider ranking. Before any call over $0.01 or a batch loop, tell the human the price or cap and wait for a yes.
Template generation uses the in-memory catalog alongside the connection marks.

**Provider authorization remediation.** Provider OAuth stays a human browser action. A catalog-call
preflight can return a structured 428 body naming the missing grant, capability, scopes, CLI command
and dashboard action; `call` preserves it so the agent
can tell the human what to authorize and retry. No MCP response includes a credential. MCP
preserves HTTP `Retry-After` as `retry_after` on transient refusals such as
[org admission](org-flow-control.md) limits and database saturation.
A 429 `sponsored_refused` normally relies on its own message. With `mcp_free_handoff=handoff`,
`call` and `call_media` ask for approval before a paid retry on fresh treg endpoint or team limits
and `sponsored_over_cap`. The same applies to sponsored 2xx responses with `X-Treg-Route-Stopped`
set to `free_call_max` or to `free_call_limit` with endpoint or team scope. A partial miss can leave
providers untried. The catalog notes follow the same approval rule, with no change to templates.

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
the same capability, using only in-memory offers.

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
provider, never set the caller, its address or its attribution. Both call tools parse the variant
with `call_variant.split` before building the URL. `_route_headers` turns route variants into
`X-Treg-Route`. A sponsored variant reaches `mcp_calls.call` as `variant` and uses the same
forward as `/call/` (`sponsored_forward.forward`). `task_status` calls
`application.tasks.look` directly, sharing each lookup and `run_call` poll with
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

A call tool's `ClientInfo` (`_client_info`) names the surface `mcp`
(attribution, never a gate), the host (`clientInfo.name`), its User-Agent and the bearer-derived
caller. `tool_called`, `call_intake_failed` and `hint_attached` record those when the client names
an MCP surface. The stateless transport reads the name from `initialize` for that reply. For later requests it uses
the `clientInfo` supplied on that request or the User-Agent. Relay drops every `x-treg-*`
header.

MCP queues `catalog_get_called` and `catalog_search_called` with the tool outcome,
compacted response size and timing. Search measures the final response, including any connected-key
annotations. Discovery events use team slugs already available to the tool, without additional
database or HTTP requests ([episode join](data-model.md#product-analytics-writer-analyticspy)).

The call tools also queue `mcp_call_refused` for scope, argument and other preflight refusals,
including failures of the main service's forward. For an undeclared argument, `_UnknownCallArguments`
reports only bounded, identifier-shaped top-level names in `unknown_arguments`. Unknown endpoint
IDs contribute only structural counts and flags. Fresh treg guidance for 400 parameter or
method errors and routed 422 errors queues `mcp_call_recovery_shown` with the call reference and fixed classifications.
A refusal from the sponsored call itself
belongs to that service's `tool_called` event. See [analytics fields](data-model.md#product-analytics-writer-analyticspy).
For responses carrying an invitation header, `mcp_hint_rendered` measures whether the MCP result
showed the invitation and why it was dropped if suppressed (rendered `review` and `feedback`
events are sampled at `TREG_HINT_EVENT_SAMPLE_PERCENT` with `sample_weight`; `mark`, `custom` and
suppressed events stay in full).
Explicit `call_result` calls queue `mcp_call_result_called` with mode, outcome, projection use,
field count, array limit, outline presence and download metadata. A successful read includes
the team's reference as `call_ref` and `call_id`, plus `stored`, `routed` and an `unavailable_reason`
when the answer is unavailable. A read can succeed with `stored=false`.
`_call_result_impl` classifies failures for `failure_kind` and `http_status` before its event
runs in `finally`. The outer `_db_tool` returns a typed 503 for unavailable old calls or a busy
database pool. It reports pool faults as `db_pool` and unexpected exceptions as `mcp_tool` before
re-raising the latter. Cancellation propagates without a fault.
When a call suggests alternative providers, `mcp_alternatives_suggested` records
`endpoint_id`, `capability`, `status_code`, `suggested_count` and the ordered `suggested_ids`.
`balance`, `my_tools`, `resources_list` and `feedback` each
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

**Undeclared arguments are refused.** The SDK ignores undeclared keys. For `call` and
`call_media`, dropping `data` in place of `body` could send an empty POST. `_UnknownCallArguments`
refuses the request before dispatch and names the accepted arguments. On MCP,
its `hint` uses the in-memory catalog to match the HTTP method and input shape (`call_media` always
points to `body`), and slot conflicts in `_call_impl` add a `hint` naming which slot to keep and
which argument to omit.

**`idempotency_key`** is the caller's: the same key on a repeated call replays the stored response
without reaching the provider or charging (`replayed: true`). Header values are ASCII, so a non-ASCII
key is percent-encoded (a digest when too long), always mapping one key to one header
(`_header_idempotency_key`). It is deliberately not derived server-side: two identical searches an
hour apart are new work, and a server-invented key would quietly serve stale data. Reuse for a
different request is refused. See `architecture/money.md`.

**Overflow disclosure.** An MCP client never sees `X-Treg-Served-Via`, so `_call_impl` lifts it into
`served_via` with a one-line `hint` (`cost_usd` is then the relay's real price). `catalog_get` carries `overflow_price_usd`, `overflow_price_unit` and `overflow_via` so the
price told before the call includes the relay's (`architecture/money.md` § Overflow money).
Each of `catalog_get`'s `siblings` carries only its price (`quote_cost`), not how it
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
- A field whose payloads vary in shape is `Any`, not a union (`call.body`;
  `catalog_get.example_response`, an array for list-shaped providers).
- Team `call`, `catalog_search` and `catalog_get` always encode the original dictionary as
  compact JSON in `content[0].text`. The registration wrapper pads absent top-level fields
  with `null` for `structuredContent` and validates it against the tool's declared type.
  `call` keeps the receipt and hints before `body`. Without a selection, `projection` is absent
  from the text and null in `structuredContent`. Direct Python calls still return the dictionary.
  Explicit `CallToolResult` errors pass through with their original content and error flag.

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

Three cases. **No credential**: the plain challenge. **A dead access token** (a bearer whose
unverified `typ` claims to be treg's access token but fails `read_access_token`): 401 with
`error="invalid_token"` (RFC 6750 §3.1), the code an OAuth client runs its refresh grant on.
**A dead identity token** (the static header `treg mcp install` writes, whose unverified `aud` or
legacy shape identifies it but `read_identity_claims` rejects it): same 401. Before this, dead
identity tokens passed through and returned errors inside a 200, so OAuth clients never knew to
refresh — the "MCP connector keeps stale token" bug (#1658). Both validations are stateless (HMAC +
expiry), so the transport can afford them. Anything needing the database (token version, suspended
user) passes through for the tool to validate: that failure cannot be refreshed away, and judging it
here would be a second authentication implementation. The transport's DNS-rebinding host check (421)
and Origin check (403) sit behind this middleware, so auth never masks them.

MCP accepts an active managed key as a bearer; tools pass it to the API, so disable and
revoke apply on the next tool call. Static tool schemas may be listed before a non-OAuth bearer is
validated; that grants no data or call access. A `scp=bootstrap` login token cannot call MCP.
MCP OAuth tokens are typed, short-lived bridge credentials and never resolve through an
`ApiKey` row.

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

`mcp_resource_audiences()` includes the canonical `/mcp/` URL and its `public_host_aliases`.
`normalize_resource()` handles trailing slashes. Refresh preserves the consented audience.

Both legacy discovery paths, `/.well-known/oauth-protected-resource/mcp/v2` and its
trailing-slash form, return the `/mcp/` resource and scopes. An access token issued for
`/mcp/v2/` gets `401 invalid_token` with `/.well-known/oauth-protected-resource` on every path.

A legacy target is the `/mcp/v2/` resource on the canonical host or a configured alias, with
or without the slash. When the client omits `resource`, `treg:directory` in `scope` also identifies
the retired connector. An explicit `/mcp/` resource takes precedence.

Authorization and code exchange reject a legacy target or a stored legacy code with `invalid_target`.
On refresh, the stored grant takes precedence. After client authentication, a legacy grant returns
`invalid_grant` even if the client repeats the retired resource or the token has already rotated.
This tells the client to reconnect and leaves the row and its family untouched. Otherwise a legacy
target returns `invalid_target`.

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
defaults to `/mcp/`. Public clients are unchanged: PKCE binds their code, and a secret one sends is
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
string. A token reaches the internal API as a full identity, so a `tools/call`
whose token lacks the tool's scope (`_V1_TOOL_SCOPES`) is refused before any internal request.
Unmapped names are also refused, except for the two retired names that only return migration
instructions. The transport answers scope failures with 403 and
`WWW-Authenticate: Bearer error="insufficient_scope", scope="<granted plus needed>"`, the MCP spec's
cue for a client to ask the person for more; `_OAuthScopeGate` refuses the same calls as a tool
error for any request the transport does not inspect. `catalog_get` accepts only a plain catalog ID
(`_plain_id`) before looking up the endpoint. A grant recorded before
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
  mutable answer that `family_org`, listing, refresh and `has_live_grant` read.
  `OAuthRefresh.org_id` never changes, so a retired-token replay is audited against the team that
  token named. `OAuthGrant.granted_at` is the consent time, so rotation never makes an old
  authorization look new. A refresh racing a move cannot revert it.
- **Live means non-retired and non-expired** (`refresh_is_live`). Listing and team moves also
  exclude retired connector resources (`grant_is_manageable`) before repairing missing family rows.
  Getting started's `has_live_grant` applies the same test in SQL to the user's refresh tokens
  for the current MCP audience or a configured alias, including older spellings without the
  trailing slash. Sheets and retired connector grants do not count.
- **A grant follows its current team.** Removing a membership deletes that user's pending codes for
  the team and retires the remaining refresh tokens of families assigned to it, including grants
  moved there since consent. Rejoining cannot restore them. A grant moved away survives.
  [Sheets](table.md) can move its default to another team the same sign-in may use.
- **A rolling deploy cannot strand a family without authority.** An old binary can still issue only
  `OAuthRefresh` rows, so `ensure_grant` reconstructs a missing `OAuthGrant` from the oldest refresh
  token (concurrency-safe upsert, oldest consent time) before refresh, listing, moves and removal.
- **Deleting any team in a family's history revokes the whole family.**
  `cascade_delete_org` (`domain/governance/teams.py`) collects families through both
  `current_org_id` and the immutable `OAuthRefresh.org_id`; otherwise deleting a former team erases
  the retired row that recognizes a replay while leaving a live token elsewhere.
- **"Not your team" and "no such team" answer identically** (404), so the route never reveals whether
  a slug exists.

## Codes and refresh

Consent, code exchange, refresh, grant moves, client and account revocation, and membership
removal take the same user lock through commit. Membership removal leaves `token_version` alone.
Approval checks the browser session and team access under that lock. Only the exchange
that deletes the code can issue tokens. The deletion commits with issuance on success and still
commits if validation refuses the exchange.

Account revocation increments `token_version`, deletes the user's pending codes and retires their
remaining refresh tokens across all teams and resources in one transaction. It preserves
`OAuthGrant` and prior retirement reasons. Refresh reads the token again under the lock. Reusing
a token retired by rotation ends the remaining family and records `oauth.refresh_reuse` against
the token's original team. An explicitly revoked token or an already closed family gets
`invalid_grant` without a reuse event.

## Tokens are exchanged, not forwarded

`_grant` validates an OAuth access token and presents it onward as a short-lived, typed
`aud=identity` token for its user, pinned to the grant's org, with its explicit expiry enforced. That
keeps OAuth inside `mcp.py` instead of teaching `require_member` a third token type, and means
`_resolve_org` must honour the pinned team. The grant's check and the member it resolves to are kept
a minute ([the caller cache](multi-tenancy.md#the-caller-cache)). For a native identity bearer, `_grant` surfaces
the signed team pin via `read_identity_claims`; it never treats a typed browser session as a bearer.
If member lookup fails, a pin must match exactly one visible team's current or previous slug.
Only an unpinned identity can fall back to the active team.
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

OAuth is the click-to-connect path. The headless path is a team-pinned key as an
`Authorization: Bearer` header.

The binary CLI's `treg mcp install`, which the installer runs, writes no key into another tool's
config. Claude Code's entry holds the URL and a `headersHelper`, the hidden `treg __mcp-headers`,
which Claude Code runs at each connection: it prints the header from the CLI's own login, so a new
login or another team needs no rewrite. It prints nothing when signed out, which makes Claude Code
offer OAuth, or for a server that is not the login's registry. The other agents get the URL only and
sign in once each over OAuth; the command prints how.

`--with-token`, and the frozen Python CLI's plain `treg mcp install` (`mcp_install.py`), register the
server into each supported agent with the header instead: Claude Code via `claude mcp add --scope user` (user-global;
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
- **A token the CLI holds is verified against `/auth/me` before anything is written**, as `treg login
  --token` does. Otherwise a bad token fans out into every agent and surfaces later as provider-looking errors,
  because catalog reads still work. A signed `scp=bootstrap` token is recognized locally and refused
  without writes (the server stays authoritative). `install_mcp(only=[])` means none, not all.
- **Why a header works although treg advertises OAuth:** a client falls back to OAuth discovery only
  on a 401, and treg returns 200 for a valid header. The key carries its team and needs no second
  header. `curl {BASE}/install.sh | sh -s -- --token <key>` installs, signs in and runs
  `treg mcp install` in one paste. On a machine with no browser, `treg mcp install --with-token` then
  connects the agents that would ask for a sign-in.
- **`treg mcp install --oauth` repairs a dead saved header.** Session-secret rotation,
  `revoke-tokens` and Default-key rotation kill the bearer written into each agent while the CLI
  recovers with `treg login`, and Claude Code and Codex refuse OAuth fallback while
  `headers.Authorization` is set. `--oauth` needs no valid token: it rewrites every managed entry to
  the URL only (Claude without `--header`, JSON without `headers`, Codex without `http_headers`) and
  says how each client authorizes. MCP recommends this repair for a revoked or invalid key.
  A disabled key needs a team admin to enable it in Team > API Keys. Signing in again leaves
  that key disabled.

A builder proxying MCP sets `X-Treg-Meta` once per session on their own HTTP client; the model never
sees it.
