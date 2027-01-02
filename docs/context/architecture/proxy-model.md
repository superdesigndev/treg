---
title: The proxy - faithful credential-injecting relay + tool resolution
status: shipped
sources:
  - src/treg/infra/upstream/relay.py
  - src/treg/infra/own_key_credit.py
  - tests/test_own_key_credit.py
  - tests/test_own_key_fallback.py
  - src/treg/alembic/versions/0143_org_own_key_fallback_disabled.py
  - src/treg/infra/upstream/pathsegment.py
  - src/treg/jsontext.py
  - src/treg/infra/upstream/ssrf.py
  - src/treg/api.py
  - src/treg/bootstrap_http.py
  - src/treg/application/call/authorize.py
  - src/treg/application/call/controls.py
  - tests/test_call_controls.py
  - src/treg/application/call/idempotency.py
  - src/treg/application/call/intake.py
  - src/treg/application/call/resolve.py
  - src/treg/application/call/reserve.py
  - src/treg/application/call/settle.py
  - src/treg/application/call/evidence.py
  - src/treg/application/call/service.py
  - src/treg/application/call/types.py
  - src/treg/application/call/suppression.py
  - src/treg/application/call/suppression_answer.py
  - src/treg/application/asynctasks.py
  - src/treg/application/call/keyslots.py
  - src/treg/domain/catalog/reported_charge.py
  - src/treg/jsonspans.py
  - tests/test_reported_charge.py
  - src/treg/alembic/versions/0069_platform_key_slot.py
  - tests/test_platform_accounts.py
  - src/treg/client_identity.py
  - src/treg/call_surface.py
  - src/treg/domain/governance/access.py
  - src/treg/domain/governance/usage.py
  - src/treg/routers/call.py
  - src/treg/routers/call_request.py
  - src/treg/application/call/run.py
  - src/treg/application/hub/limits.py
  - tests/test_ssrf_public_addresses.py
  - tests/test_ssrf_pinned_connection.py
  - tests/test_call_application_contract.py
  - tests/test_caller_response_redaction.py
  - tests/test_call_cancellation.py
  - tests/test_call_response_limits.py
  - tests/test_error_capture.py
  - tests/test_marketplace_call.py
  - tests/test_oauth_billed.py
  - tests/test_passthrough.py
  - tests/test_tag_billing.py
  - tests/test_tag_billing_adversarial.py
  - tests/test_call_architecture.py
  - tests/test_deny_rules.py
  - tests/test_asynctasks.py
  - tests/test_relay_content_length.py
related:
  - architecture/data-model.md
  - architecture/auth-secrets.md
  - architecture/ads-conversions.md
  - architecture/hub.md
  - architecture/org-flow-control.md
  - architecture/org-endpoint-quota.md
---

# Proxy and call execution

`application.call.service` orchestrates resolution, authorization, reservation, relay and
finalization. `application.call.resolve` selects the target and credential;
`infra.upstream.relay.relay` only injects credentials and forwards bytes; treg never models an
upstream API. AGENTS.md non-negotiable 4 states the contract and names each change treg may make;
this fragment holds each one's exact rules, bounds and switches, and maps them to code.

Which team-level control (pause, flow limits, suspension, SSO, tool access, deny rules,
member cap, capability pin, endpoint allowance, `call_admission`, end user, tags, the opt-outs)
applies to which way into a call (`/call/`, the MCP tools, `:free`, a routed child, the own-key
fallback, a hub step, an arena leg, a provider read) is one table, with a reason per cell:
`application/call/controls.py`. Each control runs where it always has and asks the table for the
call's entry; `tests/test_call_controls.py` makes a real call through every entry with every control
set and checks every cell.

Two operator admissions sit on this road and are specified elsewhere:
[published Org flow control](org-flow-control.md) runs in `application.call.run.run_call` after identity and
before money admission (root calls only; routing children take no extra slot or token), and the
[exact org/endpoint allowance](org-endpoint-quota.md) runs inside the call application after
canonical resolution and money admission, immediately before a cache hit is returned or a
direct/overflow request is sent.

Named catalog calls with authorization metadata select the provider and grant method before
comparing hosts, so two providers sharing one API host (Facebook and Instagram on
`graph.facebook.com`) resolve to different tools; the relay stays provider-agnostic.

A live-verified free `GET` catalog row can declare `platform_auth: anonymous`. A team tool or team
credential still wins, except that a public provider (`auth_kind="public"`) has no credential: a
same-named team secret is never used for it, and only a team tool does. Otherwise `_anonymous_offer` requires the deployment's provider allow-list
and creates an unmetered virtual tool with no bindings; `relay()` then injects nothing and strips or
rewrites no caller header. The catalog price is free only when the caller supplies no provider
credential header. No provider-specific anonymous path rules exist in the resolver or relay.

Archive participation (own-key recording, rollout, `tool_called` cache fields) is
[archive](archive.md)'s subject; own-tool calls never touch the archive.

## The faithful-relay contract

Everything not listed here is relayed verbatim: method, path, every query pair including
duplicates, caller headers, caller cookies, body bytes.

treg's own request headers never reach the call application as headers. Each entry reads them once
(`routers.call_request.split` for HTTP) into the typed `CallInput.client` (`ClientInfo`) and
`CallInput.options` (`CallOptions`), and the caller's network origin into `CallInput.origin`;
`CallInput` refuses `raw_headers` that still hold an `x-treg-*` name. A child call (routed
candidate, hub step, own-key fallback) takes its origin and client from its parent, and the options
its parent passes it, instead of re-reading headers.

Inside `relay()`:

1. **Hop-by-hop headers** (`_HOP_BY_HOP`, plus any header the caller's `Connection` header names,
   RFC 7230) are dropped and re-derived per hop. One value is carried, not re-derived: when the
   caller declared a `Content-Length` for a body, the same value is set upstream. Without it httpx
   frames a streamed body `Transfer-Encoding: chunked`, which Meta's Graph API edge does not read
   (the body arrives empty). A caller who streamed chunked stays chunked. A request body is carried
   only when the caller sent one, so a GET gets no chunked frame.
2. **treg's control and edge headers** are dropped: every `x-treg-*` header by prefix (so a future
   control header is covered without being listed), `_CONTROL` (ngrok, `x-forwarded-*`,
   `x-real-ip`, `forwarded`, `via`, Cloudflare's `cf-*` family, `true-client-ip`, `cdn-loop`) and
   whatever `TREG_CLIENT_IP_HEADER` and `TREG_CLIENT_ASN_HEADER` name, in any casing
   (`client_ip.edge_headers`). An MCP call tool's `headers` argument may carry them too; a
   Cloudflare-fronted provider answers any request still carrying them with 403 error 1000. `_drop_browser_cookies` drops `Cookie` whole when the request came from a
   browser (a `Sec-Fetch-Site`/`Sec-Fetch-Mode` header, or a `treg_` cookie in it): that jar is
   treg's own site's (the session, analytics and support-chat ids, which carry the user's email),
   never the upstream's. A Cookie an agent writes itself is relayed as sent.
3. **`Accept-Encoding`** defaults to `identity` when absent because the relay uses `aiter_raw`
   and httpx would otherwise request compression. The application sets `force_identity` for
   metered settlement, an owned free poll and an archivable own-key answer. When identity is not
   forced, every call carrying an injected credential (a catalog own-key call or a team's own
   tool; `_safe_secret_renderings` is not empty) and every call subject to the
   [people answer check](suppression.md) keeps only the caller's decodable encodings
   (`relay.readable_encodings_only` with `evidence.READABLE_ENCODINGS`), falling back to
   `identity` when none remain. The provider compresses its error with what the caller offered,
   and [an error the scan cannot read](#error-bodies-and-evidence) is replaced whole, so a caller
   offering br would otherwise lose the provider's error. Every other request, a keyless own
   tool's included, carries the caller's value as sent.
4. **Query pairs consumed into catalog path placeholders** (`drop_params`) are not also sent as
   query.
5. **The injected credential(s).** Each binding overwrites only its target header, query parameter
   or top-level JSON field, or fills only its own `{name}` path segment (a key-bound account id,
   [auth and secrets](auth-secrets.md)). A JSON binding is the only case that buffers and reserializes the body:
   formatting changes, non-ASCII is emitted as UTF-8, duplicate keys fail closed, and it must never
   be used where the upstream signs or hashes the raw body. On a connection to treg's own Meta app
   the credential also carries `appsecret_proof`, replacing any caller value
   ([auth-secrets](auth-secrets.md)).

Before `relay()`, on the platform tier only (`service`):

6. `relay.scope_shared_idempotency_key` replaces the caller's `Idempotency-Key` with a digest of
   (org, label, and the full enforced pin for a pinned agent). Every org shares one provider account
   on treg's key; a provider honoring the header would otherwise return org A's job to org B, and
   `resource_ownership.produces` would record it as B's. treg's own idempotency table already
   replays the caller's answer, so nothing is lost.
7. `relay.identify_as_treg` replaces the caller's `User-Agent` with `config.TREG_USER_AGENT`.
   Providers' Cloudflare rules answer library defaults (`Python-urllib`) with 403 error 1010, and
   the account seen there is treg's. The shared client, the async-task poller and the capacity
   collectors send the same header by default.
8. `relay.tag_shared_client` sets the header the provider file names in `client_header` to
   `relay.shared_client_code`: `t_` + the first 24 hex characters of
   HMAC-SHA256(`TREG_CLIENT_ID_SECRET`, provider + team id), replacing a caller value under that
   name. The provider can split usage per customer on treg's account without learning the team, and
   two providers' codes for one team differ. Unset secret or no declaration: nothing changes. A
   request treg makes itself about a team's resource there (a ComputeSDK status read, the delete of
   a create it could not record) is tagged the same way.
9. `relay.tag_partner` sets the header the provider file names in `partner_header` to the
   deployment's partner name for the account the call uses, replacing a caller value under that
   name: the provider's entry in `TREG_PLATFORM_PARTNERS` on the primary account, the account's own
   `platform_partner` in `TREG_PLATFORM_ACCOUNTS` on an extra one, and never the
   primary's name on another account. The provider attributes that account's traffic to the
   deployment. The name is configuration, not catalog data, so a deployment without it sends
   nothing. No name or no declaration: nothing changes.
10. A catalog `ceiling_param` (see non-negotiable 4) tells the provider the most the call may cost.
   - **Value.** The caller's remaining ceiling (`X-Treg-Route-Max-Cost`, net of margin), when one
     was sent. A row that says `value: hold` sends, on treg's key, what the call holds
     (`MarketplaceCall.held_micro`: the estimate, never below the declared worst case), lowered
     to the caller's ceiling when that is smaller. `unit: usd` writes dollars; `unit: credit`
     writes the provider's credits at the rate frozen for the call
     (`reported_charge_unit_micro`), rounded down, on treg's key only. With neither a caller
     ceiling nor a hold, nothing is sent.
   - **`in: query`.** The pair is appended to `UpstreamRequest.query_items`; `relay()` forwards it
     like any other pair. A caller who sent the parameter keeps their value.
   - **`in: body`.** The member is added at the end of the top-level JSON object
     (`service.ceiling_body`): every other byte stays as the caller sent it, and
     `Content-Length` is restated. Nothing is added when the caller's body already has the member
     (any value, `null` included), is not a JSON object, was not read whole before the reserve,
     or carries a `Content-Encoding`. Never declare it for an upstream that signs or hashes the
     raw body.
   - Either way only the upstream copy changes: the inbound request, and so `params_hash`, the
     archive key and the `Idempotency-Key` claim, never contain it.

A team's own key relays `Idempotency-Key`, `User-Agent` and the client header verbatim.

On the response, `relay()` drops hop-by-hop headers (keeping `Content-Length` on HEAD/204/304) and
any `Set-Cookie` for treg's own cookie names (fixation), and adds `X-Content-Type-Options: nosniff`
and `Content-Security-Policy: sandbox` so a browser navigating to `/call/...` never runs upstream
HTML under treg's origin. Every other upstream header, including repeated `Set-Cookie`, is relayed
as the upstream's bytes, non-ASCII values included (RFC 9110 §5.5 obs-text).

A request that names a listed person on a people endpoint is refused 451 before the relay, and
before any hold, token refresh or archive serve; the relay itself is unchanged
([suppression](suppression.md)).

The one change to an answer that is about its content, not its credentials: on a `people_data` row
and only while `TREG_SUPPRESSION_ANSWER_MODE` is `enforce` (off by default), a 2xx answer that names
someone on the people opt-out list is changed or withheld before the caller, an idempotent replay or
the archive sees it. Rows of a list of people that hold a listed value are removed, every other byte
as the provider sent it, and `X-Treg-Opted-Out-Rows` says how many; any other such answer is
withheld whole (451 `opted_out_answer`; 502 `suppression_answer_unreadable` when treg cannot read
it; 503 `suppression_answer_timeout` when the check runs past its limit) and the hold is released.
On the same row and mode, a job's direct result link the row declares (`result_links`) is replaced
by a note naming the tool that reads the result through treg, unless a known non-people row started
the job.
The relay is still faithful in the sense that matters: no total, count or paging key is rewritten
and the rule reads no vendor-specific path. On that row and mode, an own-key or own-tool answer is
read whole up to 8 MiB and does not stream. Which roads are checked, and which are not yet, is in
[suppression](suppression.md#enforce-mode).

### Mechanics a refactor must keep

- Request headers are rebuilt into an `httpx.Headers` multidict from the raw pairs, preserving
  duplicates; injection assigns only the named header.
- The query is merged onto the URL with `copy_add_param`, never passed as `params=`: httpx replaces
  a URL's existing query whenever `params` is given, even empty, stripping a catalog path's own
  query. `tests/test_relay_path_query.py` pins it.
- The path comes from `request.scope["raw_path"]`, not Starlette's decoded path param, so
  percent-encoding survives (npm's scoped publish `PUT /@scope%2fname` 404s if `%2f` is decoded).
- The body streams (`content=request.stream()`), never buffered, except for a JSON binding and for
  `X-Treg-Body-Encoding`: `_BodyDecodeMiddleware` (`bootstrap_http.py`) decodes a base64/gzip body
  before `relay()`, so the upstream still receives plaintext ([api](../interface/api.md)).
- The upstream call uses the shared long-lived `httpx.AsyncClient` (`app.state.http`); keepalive is
  the biggest latency win.
- `relay()` returns a framework-neutral `UpstreamResponse`. The router's body wrapper and
  background task share one idempotent close, so full reads, disconnects, stream errors and
  cancellation close the upstream exactly once.
- Every JSON re-encode goes through `treg/jsontext.py`: `json.loads` accepts an escaped lone UTF-16
  surrogate that a plain `ensure_ascii=False` dump then refuses after the upstream answered.
  `dumps`/`dumps_bytes` fall back to ASCII escapes only for such a value. MCP is the one lossy
  surface: its pydantic serializer cannot write the escape, so `mcp._body` replaces an unpaired
  surrogate with U+FFFD rather than lose a paid answer.

### Bindings

`relay()` loops `tool.bindings` and calls `injectors.inject(...)` per binding, so one request may
carry several credentials. A `format` with no `{secret}` renders literally, which lets a binding
stamp a provider protocol constant (a required API-version header); it still references a secret
for validation and lifecycle and overwrites a caller value. A binding with `platform_setting`
instead of `secret_id` injects one of treg's own credentials from settings (the Google Ads developer
token), never stored in the org's secret store so a tenant cannot read or extract it; a missing
setting is a `502` (`this server has no <setting> configured`). Tier 4 copies the provider's
constant `required_headers` bindings, so a version pin is identical on own-key and platform calls.

Binding validity is checked at registration (`_validate_bindings`, also run by `register_skill`):
known injector, same-org secret, a `format` that renders with only `{secret}`, non-empty names, and
no duplicate target within one location. A call-time injector `ValueError` or an
`httpx.RequestError` becomes an audited `502`.

The Google Ads conversion uploader (`adsconv.py`) spends treg's platform connection but never
reaches `relay()`; see [ads-conversions](ads-conversions.md).

### Error bodies and evidence

Before a 4xx/5xx body reaches the caller, an idempotent replay or the evidence row,
`evidence.redact_error_response` decodes it (gzip/deflate, bounded) and replaces every spelling
of every injected credential (`_secret_renderings`, every account's value of a platform setting)
with `***`. Masking uses exact matches because the admin-log patterns would rewrite ordinary
fields like `"key": "uniqueId"`. A
normalized re-check that still finds a credential, a credential that cannot be rendered, or a body
that cannot be decoded replaces the whole body with a `response_redacted` error. An unchanged body
keeps its bytes and encoding; a masked one is re-sent identity-encoded with a fresh
`Content-Length`. Answers of a row marked `echoes_credential` get the same exact masking where
they are held whole (next section); nothing else in a 2xx changes, save the one member below.

A failed unmetered response is read whole (`_read_whole_if_small`, up to 8 MiB) so masking sees
every byte; one too large is replaced on a credentialed call and streamed untouched
(`_peek_stream_head` keeps a head for evidence) only when nothing was injected. Caller request
bodies on unmetered paths are kept for evidence only when `Content-Length` is declared and within
`evidence._ERROR_CALLER_BODY_MAX`; larger or chunked uploads keep streaming. Redaction order,
access and retention: [data-model](data-model.md#audit-writer-auditpy).

### Answers that quote a credential

A provider can echo the injected credential in a successful answer too: Meta's Graph API writes
the request's `access_token` into `paging.next` and `paging.previous`. A catalog row says so with
`echoes_credential: true` ([catalog schema](catalog-schema.md#a-row-whose-answers-quote-the-credential));
Meta's Graph files (`facebook`, `instagram`, `meta-ads`, `meta-ad-library`) set it in their
provider `defaults:`. Only such a row's answers are held and searched: `_execute_call` reads the
flag once per call (`echoes`) and gives every other row an empty `evidence.AnswerMask`, so its
answer is relayed as before, nothing held, searched or re-encoded for it, its first byte never
waiting for the last. On a marked row the mask (`answer_mask`, built after the OAuth refresh)
covers every answer (any status below 400) the application holds whole, before the caller, an
idempotent replay, a task record or the archive sees it:

- a metered answer and an owned free poll: `service._mask_answer` at the hand-off, after
  settlement, capacity signals, classification and the audit row have read the provider's bytes
  (a free poll's error body takes `_redact_error_body` at the same point, on every row). The
  archive's copy of a metered answer is the same masked bytes: the mask remembers its last answer,
  so the body is searched once per call;
- an own-key catalog 2xx (tier `tool` or `credential`; `own_key_masked`). Where the archive reads
  it to record it, that is the archive's read, as before: up to `archive_max_body_bytes`, asked
  for identity. Where the archive does not (recording off, a licence or row kind it may not store,
  a team's opt-out), the answer is held whatever its type, up to the larger of
  `archive_max_body_bytes` and `_TASK_ANSWER_MAX` when it names a task: a Graph page is JSON its
  client reads whole anyway, so holding it costs only the time to the last byte. The request
  keeps the caller's gzip or deflate there (relay rule 3 above), and a clean held answer goes
  out as it came, compressed bytes and `Content-Encoding` alike. Recording is gated exactly as
  before and stores an own-key answer as received, which is safe because an answer
  quoting the team's own credential is never recorded (`_echoes_own_credential`);
- an archive hit, masked where it is materialized with the call's spellings and treg's own for
  the provider (`answer_mask(..., provider=)`): a hit can be a public answer treg's key fetched,
  served to an own-key caller, or a copy kept before the archive masked answers.

What the archive keeps from treg's key is masked with treg's own credentials for the provider,
every account's (`platform_answer_mask`): on a marked row the call path records the masked answer
and terminal task evidence is stored masked (`asynctasks._finish_terminal`, whose settlement
still reads the provider's bytes; any other row's is stored as received).
Every reader that shows stored bytes masks them on the way out as well, on every row, which
covers copies kept before this: `GET /calls/{id}/result` (`service.stored_answer_for_caller`,
then the reported-charge strip for a metered row), the activity feed's task view
(`asynctasks.views_for`), the review judge, whose answer goes to a model outside treg
(`review_answers.as_delivered`, before its own reported-charge strip), and the staff archive
panel (`admin_archive_body`). A caller that reads only a task's money (`route._async_cost` for a
routed async child, the arena) passes `views_for(..., answers=False)`, which loads and masks no
answer, so error bodies aside a row not marked costs the call path no rendering and no search.
A reader that pages or cuts a stored answer must do so after this masking, never before. An
idempotent replay stored before then is returned as stored until it expires.

The search is bytes only, with no decode of the body and no regex over it. Each spelling is found
through its probe (`_probe`): its longest run of the characters percent-encoding, JSON escaping
and `\/` leave alone (the last of equal runs, so the password of `login:password`), or the whole
spelling when no run reaches 8 characters. The spellings of one value share a probe, probes that
contain a shorter probe are not searched (`_first_spellings`), and when no probe occurs no
spelling can, so an answer without a credential costs one pass per probe and comes back as the
same object; an answer quoting one is rewritten with the spellings whose probe it contains,
longest first. There is no normalized re-check and no whole-body replacement: the answer is what
the caller came for. For the same reason a spelling shorter than 8 characters or made of digits
only (`_ANSWER_SPELLING_MIN`) is not used: the decoded half of a Basic credential can be a 4-digit
login, and a numeric credential inside a JSON number would break the document, while the whole
credential, `Basic <it>` and `login:password` are masked. A gzip/deflate answer is decoded
(bounded) only to be searched, and a masked one is re-sent identity-encoded; one it cannot decode
whole (a multi-member gzip, or one past 8 MiB decoded: both held first, as their headers allow),
or whose credentials cannot be rendered, is relayed as it came, with the rendering warning logged
in the second case.

Not masked: any answer, error bodies aside, of a row not marked `echoes_credential` or of an own
tool (no catalog row). So on a row not marked, an answer that quotes a credential reaches the
caller as received, is stored as received on a call on treg's key and is served so on other
teams' hits; marking the row is the remedy. On a marked row, because no one holds it whole: an
own-key 1xx or 3xx answer, an own-key answer larger than the hold (it streams on, untouched and
never cut, from the first byte past it) and a spooled answer; nor one the search cannot decode
whole (br, zstd, a multi-member gzip, or one past 8 MiB decoded) or one whose credentials cannot
be rendered. A marked row's free answer on treg's key never streams unread
(`MarketplaceCall.streamable_free_result` is false there): it is read whole and masked like a
metered one. Meta's Graph read rows are own-key catalog rows, so their pages are held and masked
on every archive setting.

**An end user's connection** has one rule more. A provider that declares `issued_token` (the shape of
the access tokens it issues) has each of them, and every `access_token` value, replaced with `***` in
every answer of any status (`service._without_issued_tokens`, before anything else reads the answer).
The answer is asked for as identity and read whole, up to 8 MiB; one that cannot be read fails the
call (`response_buffer_limit`, 502) and is never relayed.

A keyless agent-payments call is the one case where treg removes a non-`x-treg-` header the caller
sent: its payment credential or wallet proof (`Authorization: Payment …`, `PAYMENT-SIGNATURE`,
`X-PAYMENT`, `SIGN-IN-WITH-X`), through
`routers.call._paid_call` and `agent_payments.consumes`. A request with any treg credential relays
those headers unchanged.

### Direct call result guidance

The metered hand-off in `service._execute_call` sets `X-Treg-Result-State: empty` when the
catalog result's `hit` is false, or when a v2 row's own outcome declaration judges the answer a
miss and the result's `hit` is not true (a v2 row without a verified adapter leaves `hit`
undecided). This includes a declared HTTP miss and a 2xx error with an empty
result. Deferred tasks, spooled or unread streaming bodies, and overflow replies skip this
classification header. Both direct exits replace or remove upstream copies of the header.

`routers.call._relay_answer` removes upstream `X-Treg-Routed-Tool`. With routed discovery enabled,
`application.call.run.routed_alternative` names it for a direct catalog child on success, a miss,
429, or 5xx, and `run_call` on typed provider and upstream pool availability failures in
`_ROUTED_FALLBACK_FAILURE_KINDS`. A route whose children are all paused is never named
(`store.routed_live`), and on `provider_paused` the header is the body's `replacement`, or absent. Caller, team and billing refusals follow their own remedies.
The header suggests a separate call with that route's inputs.

`answer_headers` also removes every upstream copy of `X-Treg-Sponsored-Outcome`. Only the
[sponsored service](policy-extensions.md) sets it for the main service, which consumes it before relay.

### The provider's reported charge

`strip_reported_charge` (`TREG_STRIP_REPORTED_CHARGE`, off by default) removes the provider's own
charge from a metered 2xx answer before the caller sees it (AGENTS.md non-negotiable 4). The member
is the one the row's settlement reads: `reported_charge.path_of` takes the row's `settle.reported.path`; a
header-reported charge and a usage meter name no member. `reported_charge.without` is pure: it finds the selected objects as `paths.select`
walks them, cuts every occurrence of the member out of each and keeps every other byte (indentation,
separators, escapes, number spellings); an answer that is not one UTF-8 JSON document, a path
selecting nothing or one ending in an index or a filter returns the bytes unchanged.

The members a row's `provider_cost` names (`path` and `hide`) are removed regardless of the switch
or header. Shared-key errors can carry the same account balance as successes, so
`_without_private_error` removes them after settlement and before error evidence is captured.
A team's free read of its own task loses them too because it can repeat what the submission cost.
A row naming only `hide` describes treg's account in a free answer, so that answer is read whole and
never streams (`MarketplaceCall.hides_account`).

`service._without_reported_charge` applies it at one place: in the metered hand-off after
settlement, capacity signals, classification, the audit row, overflow and credential masking, before
the idempotent store and the task record (`POST /tasks/{call_id}` compares the answer the caller
holds). A served archive hit and an overflow answer pass the same point; the archive recorded the
provider's bytes earlier, so a repeat hit settles from the charge it carries. `X-Treg-Upstream-Failed`
reads the provider's bytes. `X-Treg-Keep-Reported-Charge` (truthy) keeps the member; `X-Treg-*`
headers are never relayed, and a routed child inherits it with the rest of its parent's headers.
Non-2xx, encoded, streamed free fetches and spooled answers are never rewritten. `GET
/calls/{id}/result` applies `answer_for_caller` to a metered row's archived bytes.
`tests/test_reported_charge.py` covers the function and both surfaces.

## Connection discipline: a call in flight holds no DB connection

Resolution, authorization and reservation own short sessions. `service._execute_call` commits the
request's secret-loading session before reservation and again before relay or the live demo's
network call: **zero checked-out request connections during upstream I/O**, including
rate-smoothing waits. Settlement, first-call recording and idempotency storage use their own
sessions; `expire_on_commit=False` keeps loaded objects usable. OAuth refresh separates DB work
from token-endpoint I/O. Holding the request transaction through relay deadlocks a saturated pool
(each request holds a slot while its settlement waits for another);
`tests/test_call_pool_discipline.py` checks occupancy at the network boundary. Pool sizing:
[deploy](../ops/deploy.md).

A keyless agent-payments call verifies and settles its payment with the chain or facilitator before
the call starts and with no session open; the database work around it is short sessions of its own
([agent payments](agent-payments.md)).

## Tool resolution (`application.call.resolve`)

`* /call/{rest:path}` -> `routers.call.call_tool()` -> `routers.call.run_call_surface()` (shared
with [`/table/`](table.md), which supplies a different `finish`) ->
`application.call.run.run_call()` -> `service.execute_call()` -> `resolve_call_target(...)` -> `ResolvedTarget(tool, upstream)`. Each
resolution use case owns and closes its read session.

Resolution is scoped to the caller's org (`Tool.org_id == org_id`), so orgs may reuse tool names and
hosts, and only same-org secrets load. Two shapes:

- **URL-passthrough:** `rest` is the real upstream URL. `_normalize_scheme()` restores the `https://`
  a path param collapses to `https:/`. The tool is matched by host (`Tool.host`), then the longest
  `base_url` prefix at a **path-segment boundary** (`.../v1` must not match `.../v10/...` and inject
  the wrong credential). Lengths compare rstripped, so a trailing-slash duplicate is a real `409`.
  On a tie, a registry-provider-backed tool (binding to a `Secret` with a `provider`) beats a
  hand-registered one; only a genuine ambiguity `409`s, naming every caller-usable colliding tool
  and pointing at `/call/<name>/<path>`. No match is `404`.
- **Named:** `rest = "<tool>/<path>"`, looked up by `Tool.name`; upstream = `base_url + path`. No path
  relays the base URL itself without a trailing slash (Stripe `404`s `/v1/charges/`).

Passthrough candidates are filtered by the caller's ACL (`tool_usable`) **before** the tiebreak, so
a tool the caller cannot see can neither cause a `409` nor win; this only narrows, and whatever
resolves still passes `require_tool_use`. When ACL alone removed every match the answer is `403`
naming only the host the caller supplied, never the hidden tool.

A named miss falls through, in order: an exact catalog endpoint, then a **vendor path**, then, only
for a top-level call (`child_of is None`), a hub tool (`<team-slug>.<name>`). An own tool or catalog
id always wins; a hub tool never shadows either.

A vendor path is the named shape with a catalog provider for the name: `<provider>/<path>`, where
`path` is relative to the provider's `base_url` (`/call/dataforseo/serp/google/organic/live/advanced`,
DataForSEO's base already ending in `/v3`). So a client switches by replacing the vendor's base URL
with `/call/<provider>`, and the same URL means the same upstream request whether a team's own tool
named `<provider>` takes it (that wins, as every named shape does) or the catalog does.
`vendor_path_endpoint` matches the provider's rows on method and path, a `{param}` taking one
non-empty segment; fewer placeholders win (`/users/me` before `/users/{id}`) and a remaining tie is
`409 target_ambiguous` with the candidate ids, never a guess. The row then runs exactly as
`/call/<id>`: the segments become the query parameters of those names, which `_marketplace_upstream`
consumes, so pricing, holds, capacity and the archive key are the id call's; a query parameter
repeating one is `400`. A path on a row's other method is `400`; no match is `404` naming the base
URL (with "drop the leading `/v3`" when the path repeats it) and relays nothing. Rows on another
host than the base URL, with `authorization_paths`, or with a fixed query in `path` are id-only.
Keyless agent payments take ids only. Hub runs take a per-team `hub_limits.slot()` and refuse with
`429 hub_busy` past `MAX_RUNS_PER_TEAM` rather than queue ([hub](hub.md)).

Named-miss diagnostics, all on the error path:

- `<catalog-id>/<path>` (the own-tool shape on a catalog id) answers `400` naming the endpoint's
  parameter slots and the `--query` form.
- A dotted name sharing its first segment with a caller-usable own tool gets `hint` and
  `did_you_mean` pointing at `/call/<tool>/<path>`; for a real catalog id this is attached only if
  the credential ladder also dead-ends. Provider-local catalog near-id matching takes precedence.
- A 410 tombstone without `superseded_by` names the routed job of its capability
  (`resolve.routed_replacement`) when treg's key can serve one of that job's unpaused children. It also, like a
  credential-ladder 404, includes `_capability_alternatives(ep)`: same-capability endpoints, cheapest first, marked callable on
  treg's key or own-credential-only. Synchronous, no DB reads; it suggests, never substitutes.

Internal calls such as catalog task polls and own-key fallback can set `CallInput.catalog_only`
to resolve the exact catalog id even when a team tool shares its name.

### Catalog targets

A live catalog row enters `_resolve_marketplace_call` and its credential ladder.
`_marketplace_upstream` places every placeholder value as exactly one path segment
(`infra/upstream/pathsegment.py`): a value containing a valid `%HH` escape is decoded first
(`unquote_to_bytes`, so non-UTF-8 bytes survive) and then encoded once, so an encoded Search Console
property id does not become `%253A` and an encoded `/`, `?` or `#` stays escaped. Raw `@` stays
literal: it is legal in a path segment and some email-path APIs reject `%40`. Slashes, query and
fragment delimiters and invalid `%` are escaped. A value that decodes to `.` or `..` is refused
with `catalog_parameter_invalid` (400) before any hold, since URL normalization would remove it as
a dot segment. A placeholder the provider's credential fills (`credential_path_params`) is left
for the relay, which fills it with `pathsegment.fill` ([auth and secrets](auth-secrets.md)). The
overflow road fills Orthogonal's `path` with the same `pathsegment.encode`. A catalog `host` on a provider that opted into
`catalog_targets` must resolve through `OAuthProvider.profile_for_catalog_host` to an exact
approved HTTPS base URL, which keeps its path prefix and supplies the binding; anything else is a
treg 502 before reserve, so catalog data cannot redirect an injected credential.

A `retired`/`broken` tombstone is refused with 410, its `status_note` and optional
`superseded_by`, before credentials are selected (audited `refused_by=retired`). An org's own tool
named like the old id already resolved above and is not shadowed.

### Catalog request checks

The parameter check holds every declared parameter a catalog call sends to its declaration, on
every tier and before anything is held or relayed: `_enforce_declared_query` reads each query and
path value, and `_enforce_catalog_body` each top-level body field (a dotted name reads the nested
value; a JSON array body is read task by task, a form body as strings, each value of a repeated JSON
field), both through `catalog.params.check` ([catalog schema](catalog-schema.md#parameter-types)). A
field nested in a declared object's `properties` is not checked, nor is any field of a multipart
body. An undeclared parameter is relayed as sent, and a body that does not parse is left for the
provider. The routed road reads the same function for the routed call's own fields
([routed endpoints](#routed-endpoints---the-resolve-stage-short-circuit)), and its plan runs each
child's adapter-built request through these checks (`_query_refusal`, `_body_refusal`).

`TREG_PARAM_CHECK` (`Settings.param_check`) sets what a broken declaration does:

- **`log`**, the default and the reading of any value but `refuse`: the call goes on exactly as
  without the check (relayed as sent, the routed plan unchanged) and the check writes an INFO line
  for the first broken parameter of a call (the one refuse mode would name) and for each child the
  routed plan would drop, on the `treg.param_check` logger, `catalog_parameter_would_refuse`
  followed by JSON:
  `endpoint_id`, `parameter` (`queryParams.limit`, `body.urls`, `body.0.limit` in a task array),
  `rule` (`type`, `repeat`, `enum`, `range`, `length`, `array_length`, `items:<rule>`), `tier`,
  `road` and `call_ref`, never the value or undeclared parameter names. `call_ref` matches
  `X-Treg-Call-Id` on the direct call for `road=catalog` and on the parent call for both
  `road=routed` and `road=routed_plan`. A `routed` line names the routed endpoint's own identity
  or filter field and has `tier=routed`. A `routed_plan` line keeps the candidate's `endpoint_id`
  and planned `tier`. Plan previews and the child's own request write no lines. For `catalog`,
  `tier` is the resolved tier, or `none` when another rule refused the call first.
  `catalog` and `routed` lines count the calls refuse mode would answer 400.
  `routed_plan` lines count children it would leave out of a plan.
- **`refuse`**: a 400 `catalog_parameter_invalid` naming the parameter and the declared rule, never
  the value, and nothing is charged; the routed plan drops the child as `needs <parameter>: <rule>`.

Rules that refused before the parameter check refuse in either mode. A query parameter marked
`fixed` (`_enforce_fixed_query`) is refused with any value but its one enum value, when sent twice
or as `name[]`, and beside any request body: another value would run another row's tool under this
row's price, outcome rules and people opt-out check. One left out is `required`'s to judge.
`strict_query` GET and query-only POST rows
(`_enforce_catalog_query`) reject bodies, undeclared or duplicate query parameters, missing required
inputs and values outside a declared enum; declared path placeholders pass and are consumed.
Their 400 detail carries the first failed parameter and rule in `constraint`, with the declared
choices, missing names or undeclared and accepted names where applicable.
`strict_body` and `body_allowlist` rows (`_enforce_strict_body`) require one JSON object body and
hold its arrays to their item enum and count; `body_allowlist` rows also reject undeclared top-level
fields and missing required ones, hold each declared scalar to its type, enum and numeric bounds, and
may require all or any named item fields of an array of objects. Scalar and array refusals name the
declared type, allowed values, bound or required item fields without echoing the submitted value.
A refusal of an undeclared or missing field names the keys, lists the fields the row takes with
their notes (`accepted`), and, for
a refused key a nested property names in its `formerly`, where to send it (`move`), so a caller still
on a provider's older flat body learns the nested shape from the 400. A missing object field's
required properties are named too (`requires`). A property of the same name
is not enough: an upstream may keep a name and change what it matches. All of these apply on every tier
and never to raw own-tool relays.

### Authorization and deny rules

After resolution `application.call.authorize` runs path, tool/project ACL, deny and member cap gates
in that order, each where the controls table has the call's entry run it, with no hold and no
upstream access, and closes its session before reserve. The deny rules, tools, pins and own-key lookups
come from the [team snapshot](multi-tenancy.md#the-team-snapshot) when it is on.

The path gate refuses with `400 invalid_target` an upstream path holding a `.` or `..` segment in
any spelling (`%2e%2e`, twice-encoded, behind `%2f` or `\`; `access.has_dot_segment`): the upstream
or httpx would resolve it to another path than the one ACL, deny rules, pins, price and the archive
key were decided on, and could climb out of a tool's base path with its credential. A catalog row's
own path may climb out of its provider's base path (`/../alpha/decisions`): the catalog tier finds
the team's own tool on that written URL (a tool registered at the provider's base path), then resolves
the segment (`pathsegment.without_dot_segments`) for the gate and the relay.

`_enforce_deny` matches the **resolved** upstream against the org's `DenyRule` rows, so both call
shapes are equally gated, and the relay never follows redirects, so a blocked host is not reachable
through a 3xx. A provider's old `base_url` stays in `legacy_base_urls`: the call is also checked as
if sent there, and catalog tier 1 still finds a team tool registered on it. Path matching is
anchored at a segment boundary and compares `access.canonical_path`: every percent-escape decoded
(twice-encoded included), `\` read as `/`, runs of `/` collapsed, so `/v1/%63harges`,
`/v1/charges%2f` and `//v1/charges` meet a `/v1/charges` rule. The request is still relayed as sent. Rules apply to every role including owner (a guardrail, not a
permission tier). A rule with `project_id` fires only on that project's tools; host/path/method,
member and project are ANDed, each NULL-means-any. `deny_match` is pure and mirrors
`localrun.check_deny` (argv instead of URL).

A method rule matches the method the request was sent with **and** every method the request asks
its upstream to run instead (`access.method_overrides`), so an override can add a refusal and never
remove one: a POST rule refuses a GET carrying one, and a GET rule still refuses that GET. The
signals are ones real upstreams honour, names and values case-insensitive, a comma list read as
several, each value as sent:

- query `method`: Meta's Graph API runs `GET ?method=post` or `?method=delete` as that method;
- query `_method`: Laravel, Symfony, Spring and Express apps (Rails reads `_method` only from a
  POST form body: see the limit below);
- headers `X-HTTP-Method-Override` (Google's APIs, most web frameworks), `X-Method-Override` (a
  common variant) and `X-HTTP-Method` (OData), each also spelled with `_` for `-`, since Rack and
  CGI servers fold both spellings into one key.

A query value that names no rule's method (an RPC API's `method=photos.search`) refuses nothing.
A value that does name one is refused even where the upstream means something else by it (a
parameter that happens to be called `method`, such as a shipping method `method=post`).
The refusal says which method the request asked for. Nothing relayed changes: the parameter and the
header reach the upstream as sent. A `_method` field in a request body is not read here, because
the body is read only after these gates (and only when small or metered); a team that denies a
method on an upstream reading `_method` from POST bodies (Rails, Laravel) also denies POST there.

### Call-time SSRF guard

Every call-time lookup goes through `ssrf.host_is_public_async`: the blocking resolver runs on a small
dedicated pool (`ssrf_lookup_threads`), so a slow or dead name server never stops the event loop, and at
most one lookup per host is in flight (later callers await the same answer). No verdict is kept after it
lands, so each new call resolves again. A caller that has waited `ssrf_lookup_timeout_s` is refused
(`ssrf_lookup_timeout` in the log) with `AddressLookupTimedOut`, kept apart from a confirmed non-public
answer: the relay's `502` says the lookup timed out, and the health run marks a credential whose token
endpoint lookup timed out `unknown`, never `invalid`, so no owner is told it died. A lookup still queued when its last caller stops
waiting is dropped, so it never delays later lookups; one already running cannot be interrupted, finishes on
its thread, and the next call after it starts a fresh one, so a refusal never outlasts the slow resolver.

Just before `send`, `relay()` re-resolves the upstream host (`host_is_public`, gated by
`proxy_ssrf_check`) and refuses with `502` if any address is non-public: a `base_url` public at
registration can later resolve to `169.254.169.254` or localhost. The other server-side roads to a
user-chosen address make the same check (`ssrf.url_host_is_public`, resolved off the event loop,
same switch) just before sending: the health probe (`health._probe`), the owner webhook
(`health._notify`), the OAuth token endpoint on refresh (`HTTPXOAuthRefreshPort.exchange`) and
code exchange (`HTTPXOAuthExchangePort.exchange_code`). The MCP OAuth client-id metadata fetch
(`mcp_oauth.fetch_client_id_metadata`) uses the same lookup but checks always, whatever
`proxy_ssrf_check` says: its URL comes from any client on the internet. The blocking `host_is_public` is for sync callers only; an
async path never calls it directly. Registration
(`ssrf.safe_webhook_url`) strips a trailing dot (`localhost.`; for a tool's `base_url` only while
`proxy_ssrf_check` is on, so a local registry can still name a loopback upstream) and normalizes numeric IP encodings
(`2130706433`, `0x7f000001`, `127.1`) through `inet_aton` before the literal-IP block. It also refuses a URL the HTTP client cannot
call though `urlsplit` reads it (`callable_url`: `http://0251.0.0.1`, bad punycode, a port above 65535). Targets must be globally routable
unicast. CGNAT `100.64.0.0/10` is internal service space (Tailscale, WireGuard overlays, Fly.io,
some Kubernetes pod CIDRs, Alibaba Cloud's metadata endpoint `100.100.100.200`). NAT64 prefixes
mapping non-global IPv4 do not make a target public; `64:ff9b::/96` stays blocked.

A tool stored with such a URL, or a call whose full URL is too long for httpx, answers `400`
(`invalid_url`) from `relay()`, before anything is sent. A routed call skips that provider and asks the
next: one that takes the input in its body may still serve it.

The check before sending gives a clean refusal; the connection is what makes it binding. The shared
client (`bootstrap.upstream_http_client`, used by calls, health probes, webhooks and OAuth token
requests) and the client-id metadata fetch use `ssrf.pinned_transport`: each new connection resolves
the name through the same lookup and dials only the addresses it accepted, so a name answering a public
address to the check and an internal one to the connection reaches nothing. Those addresses race as RFC
8305 has them (each attempt starts when the one before fails or after 250 ms; the first connection wins),
and the lookup and every attempt share the one connect timeout. TLS and `Host` still carry
the name. A refusal at that point is the call's `502 connect_failed`. Both clients set
`trust_env=False`, so a proxy named in the environment cannot route around the pinned connection.

## Responses and diagnostic evidence

Treg refusals carry `X-Treg-Error: 1`. Application failures map to
`caller | treg | upstream | org_connection` blame; provider failures remain response data. Header
contracts: [api](../interface/api.md).

`_audit` records each attempt and mirrors it through `_tool_called_props` / `analytics.capture`
(never params or bodies); a failed one also writes a classified `call_error` line
([call events](call-events.md#failed-calls)). `domain.catalog.results.classify` shares hit/miss
rules between telemetry and cache admission and inspects only already-buffered bodies
([archive result admission](archive.md#result-admission)). Overflow keeps both attempt rows under
one call reference but emits one product event (`defer_analytics`). When overflow serves an answer,
its status and body determine the event's hit and result fields. The capacity signal still
describes the direct attempt.

A failed attempt's `tool_called` also carries `failure_kind`: the `CallFailure` kind (its
`log_kind` where it has one), a fixed name from `FAILURE_KINDS`, never detail. `refused_by` keeps
its coarse mechanism, so a `cap` splits into `team_backpressure`, `money_admission_timeout`,
`money_statement_timeout`, `tag_spend_cap_reached`, `member_spend_cap_reached` and the rest. A
routed call's refused children each emit their own event with theirs; an answer overflow served
carries none. When the overflow child's own reservation is refused, that one event states the
refusal the caller got (status, `refused_by`, `failure_kind`), while the direct attempt's row keeps
what the vendor answered; an overflow that answers nothing keeps the vendor's status.

Exceptional exits are recorded once, guarded by the audit marker:

| Exit | Event |
|---|---|
| Pool timeout before caller identity | `call_intake_failed`, surface only, no team/target |
| Pool timeout after identity | `tool_called`, `outcome=gateway_failed`, `failure_kind=db_pool` |
| Unexpected exception while awaiting `execute_call` | `tool_called`, `failure_kind=unexpected_exception`; Starlette still returns the bare 500 |

For sponsored calls, `_Exit._record` emits `tool_called` for failures before the normal audit,
including refusals before catalog resolution. A parameter or sponsor refusal already recorded
by the service keeps that single event. None of these sponsored exits writes a call record.

Exceptions outside `execute_call` and body-stream failures after the handler returns are outside
this contract. Never relabel a stream failure as a new 500 after headers were sent.

## Resolution and relay guards

The guards against a caller-controlled upstream are the path-segment-boundary prefix match and ACL
filtering in [Tool resolution](#tool-resolution-applicationcallresolve), deny rules evaluated on
the resolved upstream, the response headers in the [contract](#the-faithful-relay-contract), and
the [call-time SSRF guard](#call-time-ssrf-guard) with its address-space list.
`injectors._token_from_json` rejects a non-string field rather than inject garbage, and
`health._probe` skips a dangling binding.

## Routed endpoints - the resolve stage short-circuit

A `kind: routed` row (`treg.<capability>`, [catalog](catalog.md) § Routing) never reaches the
credential ladder itself. `service._execute_call` hands it to `application/call/route.py`, which
first reads the identity (`invalid_identity`), the size of an identity list that declares `maxItems`
(`_require_list_sizes`) and filter ranges (`_require_ranges`), in either parameter-check mode, then holds each
identity and filter field the caller sent to its contract spec (the parameter check, in its mode:
a 400 `catalog_parameter_invalid` naming the field before any child is planned or held, or a
`catalog_parameter_would_refuse` line), then runs each child endpoint through this same use
case as a child `CallContext` (`call_ref` `{parent}:r{n}`), so ladder, reserve, relay, capacity, overflow, audit and cancellation apply per
child. Settlement does not: a child that would charge, an overflow child at the aggregator's
price included, appends a `DeferredSettle` to the parent's
`deferred_settles` and leaves its hold open (or, on the allowance, its take: [money](money.md)
§ Allowance, "Routed children"); a child that is not billable or settles at a
provider-reported zero releases at once so it never blocks the next child's reserve. The parent
closes every child hold exactly once with `settle.close_deferred(charge=...)`: settle each billable
child as its own settle would have, or release all because a failed routed call charges nothing.
Like a single call's settle, a close that fails on a deadlock, a statement timeout or a busy
pool (nothing written) runs once more in a fresh transaction after a short pause.
A crash before that leaves holds to the reaper, which releases in the caller's favor, and takes
in the team's allowance hold until it is closed.
`route.child_outcome` reads each child's answer and is shared with
[replay](replay.md). The parent assembles `{output, raw, _treg}` and owns the idempotency label.
A pending outcome (`202`, `X-Treg-Route-Outcome: pending`) sends no `X-Treg-Cost-Micro`.
Paging is by cursor only. An adapter declaring `paging: {cursor: <upstream path>}` gets a treg cursor in
`output.next_cursor` (`trg1.` + the serving endpoint, the provider's own `next_cursor` and a hash of
the body); sent back as `cursor`, it pins the call to that endpoint with no waterfall, merge or fill,
and puts the provider's token at that path. A cursor for another body is refused 422
`route_cursor_invalid`; a list from an adapter without `paging` names the candidates that have it on
`_treg.paging`. Page numbers are not supported: a provider whose order changes between calls repeats
and skips rows. Any other body paging key (`page`, `offset`, ...) the contract does not declare is
refused 422 `route_paging_unsupported`, never dropped, since a dropped one re-bills page one.
A candidate whose price table matches the adapted upstream request is priced from that
request (`quote_child`), the same figure its child hold reserves (for tables without `times`,
`reserve.money`, or `settle.worst_case`), so `X-Treg-Route-Max-Cost` judges the size and tier asked
for.

## Several treg-owned accounts behind one provider

`TREG_PLATFORM_ACCOUNTS` adds accounts behind a provider as JSON from provider to labelled
accounts: `{"contactout": {"b": {"platform_key_contactout": "..."}}}`. The deployment's own
`platform_key_<provider>` is the account labelled `primary`, and every reader outside the call path
(balance collectors, archive refresh, overflow verification) uses only it. An account names every
credential that differs per account. `keyslots.check_accounts` refuses to start the API or the
workers that call providers on an account the call path cannot use (primary key unset, no pasted
platform key, or a missing paired setting). Rows, buckets and telemetry (`tool_called.key_slot`)
name the label, never a credential, so reordering accounts or regenerating a key changes nothing.

`application/call/keyslots.py` picks the account:

1. A call acting on a task, result or managed resource uses the account that created it
   (`key_slot` on `AsyncTaskRecord`, `AsyncResourceRecord`, `ProviderResource`; NULL means
   `primary`). A label configured for the provider in this process but no longer listed is refused
   with 410 `platform_account_retired` before reserve, and the async worker releases that task's
   hold. A process holding none of the provider's further accounts answers 503
   `platform_account_unavailable`, which the worker backs off on, so a worker that lost its
   environment never releases a task it could poll once restored. Objects on different accounts:
   409 `platform_account_split`.
2. Otherwise an account not out of capacity whose smoothing bucket would wait least, ties rotating;
   an account the sweep read below its drain mark (`low`) is passed over while another is not.
   Only accounts serving the endpoint count (`serving`). For a provider that issues one key per
   product, each catalog row names its account (`platform_account`, an account label or
   `primary`), so a renamed row keeps its key and the private setting never names an endpoint. Such
   a provider never pools: a row is served by the account it names, a row naming none by the
   primary, and an account no row names serves nothing. A row never borrows another account's key,
   which the provider would refuse or bill as another product: with its account out it is refused,
   its probe goes to that account (`probe_slot`), and a row whose account is not configured is
   refused 503 `platform_account_unavailable` before any hold. `check_accounts` warns on either
   disagreement and starts anyway: the catalog is public and the accounts are private, so neither
   may block a deploy. CI fails a pull request that changes a provider's set of names
   (`scripts/catalog_platform_account.py`) unless it carries the `platform-account-change` label,
   so the private setting is changed on purpose, not discovered by refused calls.
   Rule 1 runs during resolution (`pinned`); rule 2 runs right before relay (`assign`) and takes
   the bucket's token with no await between, so a burst that resolved together still spreads.
   `Idempotency-Key` does not pin an account: few providers read the header, and a pin would hold
   a retry on an account that has run dry. treg's own idempotency table answers the retry.

A non-primary call carries `account: <provider>/<label>` on its platform binding; the relay injects
that account's values or fails `injection_failed`, never substituting another account. The primary
carries no `account` and uses the provider's own bucket, so a one-account provider is unchanged.

Capacity is per account: a signature strikes and locks only the account that answered
(`marks.lock_key(..., slot)`, `<key>#<label>` for non-primary), a 2xx clears only its own strikes,
and a probe goes to the locked account. A call is refused before reserve only when its pinned
account, or every account of an open call, is out. The sweep reads every account, so one read
empty gets no calls while another can serve, and the next sweep that reads it refilled returns it
to rotation ([capacity](../ops/capacity.md)).

## Team accounts: the caller's own sub-account on treg's key

A provider marked `team_accounts` serves each team on treg's key from a sub-account treg opens for
that team under its main account ([team accounts](team-accounts.md)). Its platform bindings carry
`team_account`, and the relay injects the key `credential_cipher.hold_team_key` holds for this call
and nothing else: with none held it refuses `injection_failed`, never the main key. A row naming
`platform_account: primary` is served by the main key. The call stays tier `platform` (hold,
settle, rewrites, capacity on the main account); its answers stay out of the archive.

## Platform capacity: refuse before reserve

Platform-tier request guards (`_enforce_platform_request`, catalog `platform_request`, and a row's
`platform_check` plugin, `_enforce_platform_check`) run after a
platform offer is selected and before reserve. They bound treg's exposure on its shared accounts:
explicit bounded record counts, exact pricing selectors (a singleton-enum body field that picks a
table price row must equal its value, or be absent when its declared default is that value, as the
table prices an absent field; duplicate JSON keys are rejected so validation and upstream
cannot disagree), the path values a row prices (a `pathParams` pin lists the models treg's key may
run), outright refusal of options whose charge or result arrives later at a
caller's webhook, outside settlement's reads, and refusal of a credential the caller could send
in a second place the provider reads (Apify's run rows take only their run options, through their
`platform_check`, and its run polls only their declared query options, `platform_query: declared`;
elsewhere a `headers.*` null pin). A Sixtyfour or Crawl4AI next page may be its
cursor alone, so the first page's required fields and pins do not bind it (`_next_page_only`). Own keys are
unaffected: the provider, not treg, bears that account's exposure. A routed child refused for a
header is skipped for that provider only ([catalog](catalog.md), routed endpoints).

Tier 4 spends treg's own vendor account, which can be empty. After `_platform_offer` says yes,
`_resolve_marketplace_call` consults the in-process capacity view (`domain.capacity.view`, loaded
from ratestore before the session opens). Two sources mark a call exhausted: the sweep's
`capacity:state:<provider>` and the call path's lock `capacity:lock:<key>`. Then it raises
`CallFailure("provider_capacity", 503, blame="treg")` **before any hold exists**, with `resets_at`
when known and `_capability_alternatives`; treg names options, never chooses (AGENTS.md). Audit
`refused_by="capacity"`, cost 0. A stale, empty or "ok" view never refuses. A free route
(`marks.spends_balance` false) counts only its endpoint's own quota lock: balance readings and
locks neither refuse it, admit it as a probe, nor take its 2xx as recovery (`metered=False`), since
a vendor answering free routes would otherwise erase every paid route's strike.

The breaker (`domain.capacity.marks`) opens slowly and closes fast. After a tier-4 answer >= 400,
`settle._note_capacity_signal` classifies it (`domain.capacity.signatures.classify`). A `balance` or
`quota` signature is a strike; a second strike inside the window, far enough after the first that a
concurrent burst counts once, with no 2xx between, locks the provider (balance) or only the
endpoint (quota; allowances are per operation). While locked, resolve admits one real call per
process per interval as a probe (`MarketplaceCall.probe_lock_id`); its 2xx clears exactly that lock.
A sweep `exhausted` reading admits the same probe, and its 2xx lifts the reading until the next
sweep (`marks.clear_sweep_state`, conditional on `observed_at`). Hold lengths are capped whatever
`retry-after` says; the sweep never writes this namespace. These writes run on their own short
session after settle closed the hold (`capacity_exhausted_mark` in
`tests/test_call_architecture.py`).

A burst or unknown 429 only logs (smoothing handles it). An `edge_block` (the vendor's CDN
answered: `cf-mitigated`, an HTML block page, 1xxx problem-JSON) strikes nothing, because one
caller's request shape must not take the provider away from every team. An `unrecorded` signal (a
4xx matching no row whose body still names credits/quota/balance) emits a `capacity` `unrecorded`
event ([capacity](../ops/capacity.md)): the tripwire for a vendor dialect missing from the table.
Tiers 1/2 never consult the view; an org's own key running dry is relayed unchanged, unless
the own-key fallback below sends the call on treg's key (and the hold, off by default, is the
section after it).

The call that meets the signature (a strike, a probe, a free route's own quota) is not relayed
either. `service._execute_call` replaces a tier-4 (treg's shared key) answer whose signal is
`balance` or `quota`, that overflow did not serve and that settled at zero, with the same typed 503
`provider_capacity_unavailable` (`_provider_capacity_unavailable`), so a 2xx carrying the vendor's
own error code or a 401 that reads as the caller's key never reaches the caller. Every
`provider_capacity` 503 built there, this one and the refusal before any hold alike, carries
`Retry-After` (the seconds until `resets_at` when known, else `CAPACITY_RETRY_AFTER_S`), since many
clients retry a 503 at once. The audit row, its error evidence and `tool_called` keep the vendor's status and body. A routed child's
`provider_capacity` refusal is `skipped` ("treg's account is used up"), never an error.

## Own key and a resource on treg's account

A resource a team made on treg's key (a cloned voice, a phone number, a monitor) is in treg's
account at the provider, or in the team account treg opened there. The team's own key opens another
account, where that id does not exist. So a catalog call that names one runs on treg's key, with the
ownership check, hold and price of any platform call, even when the team has its own key
(`resolve._made_on_tregs_account`).

- **When.** The row declares `managed_resource` with an operation other than `create`, one of the
  ids the request names is a `ProviderResource` of this team (a deleted one counts for a `delete`,
  so a retry reaches the same account), and treg's key can serve the row (`_platform_offer`). It is
  asked, with one indexed read, only where an own tool or key would otherwise serve the call.
- **Everything else stays on the own key**: a create, a call that names no resource, another team's
  id, an id of the team's own account, and a request whose id treg cannot read, which goes out as
  sent. A member the team's own tool refuses (403) is still refused.
- **It is not only a key connected later.** The own-key fallback below can itself make a resource on
  treg's account for a team that has a key.

## Own-key fallback

A team's own key wins every catalog call it can make, and a team that connected one still gets an
answer when that key fails. On by default (`own_key_fallback`, `TREG_OWN_KEY_FALLBACK`); a team
turns it off with `PATCH /orgs/{id}/settings {"own_key_fallback": false}`
(`Org.own_key_fallback_disabled`).

- **When.** A root catalog call on tier `credential` or `tool` that treg does not meter, whose
  provider answered 401, 402, 403 or 429, or any error the capacity signature table reads as the
  account out of money or allowance (`balance`, `quota`), or that the out-of-credit hold below
  refused before sending (`service._own_key_fallback_due`). Only GET, HEAD and POST, and only when
  treg holds the request body (none, or one buffered as `caller_body`), so the second send is the
  same request. Never a routed child (routing moves to the next provider itself), a hub step, an
  async row (its task is named under the root's id) or a `spooled_response` row. Before any child,
  `resolve.own_key_fallback_offered` asks the ladder's pure offers (no database) whether treg's key
  or a keyless route could serve the row at all; an OAuth row (only the team's grant serves it) or
  one treg cannot price never starts a child, so Activity gains no failed second row.
  Nor does a row of a provider with team accounts: treg's key there is the team's own sub-account,
  a different account from the one the team's key names ([team accounts](team-accounts.md)). Nor a row
  marked `own_key_fallback: false`: a create that treg's key sells on other terms than the team's
  own account does (a ComputeSDK sandbox, whose whole lifetime is paid when it starts).
  A call as an end user (`X-Treg-End-User`, end-user-connections.md) on an account provider is
  refused by the child's resolution before anything is sent, so it keeps the end user's own answer.
- **How.** `service._own_key_fallback` closes the root's session, then runs the same request
  through `execute_call` as a child, `{call_ref}:fallback`, with `CallInput.own_key_fallback` set:
  resolution starts below both own-key tiers (`skip_own_key`), so the child is the anonymous or
  platform call any team without a key would make, with its own admission, hold, settle, audit
  row, fair share and overflow, and the org/endpoint call allowance counts it as its own call. The
  caller's `Idempotency-Key` is not sent on; the root stores the child's answer under it, so a retry
  replays what the caller received (a free answer the child streamed keeps a body-free receipt, as
  on the direct path); a child 2xx failing `expect` whose settlement committed at zero is not
  stored, as on the direct path. A cancel after the child began settling keeps the root's claim pending, as a
  routed parent does, so a retry cannot pay twice.
- **What the caller sees.** The child's answer, unaltered, with `X-Treg-Served-Via:
  own-key-fallback` (followed by the child's own disclosure, e.g. `, overflow:<name>`, when overflow
  served it), `X-Treg-Own-Key-Status` (the own key's status, or 402 for a held call), the child's
  `X-Treg-Cost-Micro`, the root's `X-Treg-Call-Id` and the child's `X-Treg-Fallback-Call-Id` (whose
  row holds the charge and the answer for `/calls/{id}/result`). Activity has both rows.
- **When the own key's answer stands.** No child starts (above), or the child is refused before
  sending (balance, caps, capacity), raises, or answers an error it did not bill. The own key's answer, already
  masked and read whole, is relayed as before; a held call raises its own refusal as before.

## An own key out of credit (off by default)

A team whose own key is out of credit, and whose agent keeps calling, sends treg a steady stream of
calls the provider answers the same way every time. With `own_key_credit_hold_s`
(`TREG_OWN_KEY_CREDIT_HOLD_S`, seconds, 0 = off, 300 at most) set, treg answers such a stream
itself for a short hold instead of sending it (`infra/own_key_credit.py`).

- **What starts a hold.** After an own-key answer on tier `credential` or `tool` (not metered, not
  an owned free poll, not a routed child), `service._own_key_credit_answer` reads the answer the
  caller received (credential masked) with the capacity signature table; a `balance` signature
  (every provider 402, plus the table's own rows) on any status but 401 is out of credit. A process
  counts these per team, endpoint and injected secret ids; any other answer ends the count, and a
  gap longer than `max(60 s, 2 x hold)` starts it again. At `own_key_credit_streak`
  (`TREG_OWN_KEY_CREDIT_STREAK`, default 10) in a row, `own_key_credit.observe` writes one mark in
  the shared store for the hold's length: the streak, the provider's status and the first 300
  characters of the answer as the caller received it.
- **What it answers.** At the start of the relay step (after the database phase ended and after
  the archive lookup, so a free stored answer is still served; before fair share and before
  anything is sent), `own_key_credit.read` looks for the mark, but only in a process that itself saw
  that key answered out of credit lately: a team whose key works costs no store round trip. A
  mark answers `402` with `X-Treg-Error: 1`, `Retry-After` (seconds left in the hold) and
  `detail.error = own_key_out_of_credit`, naming the provider, the endpoint and
  `provider_last_answer` (status, time and the quoted text). The row has `refused_by=own_credit`,
  no `upstream_ms`, and the failure kind is the caller's provider account.
- **How it ends.** The mark has a fixed lifetime and nothing renews it: a held call reaches no
  provider, so it is never counted. After the hold the next call is sent; if the account is still
  empty, that one answer writes the mark again in a process that found the key held (a failed
  probe, whatever that process's own count); a success ends the count and disarms the key, and
  in a process that saw the streak it also clears the mark (elsewhere the mark ends at its
  lifetime, so after a top-up calls are held for at most one hold). The mark's write and clear
  run in the background, so no answer waits on the store. Connecting
  another key gives other secret ids, so its calls are never held. A store that is slow or down
  reads as no mark.
- **Why it keeps the relay faithful.** A held call is treg's own refusal, marked as treg's, before
  any provider request, like the other refusals on this road; no answer the provider gave is
  altered, and the answer quoted is the one the caller already received. The key is never routed,
  overflowed or metered, and a routed child is never held, so routing walks as it always did.
  With the own-key fallback on, a held call is sent on treg's key instead (previous section).

## Burst smoothing on treg's own keys

Many callers share one platform key, so tier 4 makes its own bursts. Two bounded mechanisms in
`service._execute_call` run after the DB phase and before relay, platform tier only, never a
refusal (the shared rate window in [capacity](../ops/capacity.md) is the refusing gate):

1. **Spacer** (`infra/upstream/limiter.py`): one call per `window_s / limit` per bucket, a token
   bucket of capacity one, because a burst of `limit` at t=0 is legal for a classic bucket and
   exactly what a sliding-window provider 429s. A call waits at most `DEFAULT_MAX_WAIT_MS`, then
   proceeds; the hold is placed, so the org pays latency, never money. The limit comes from
   `view.rate_limit` (`CapacityPolicy.rate_limit`); an endpoint with its own upstream allowance
   (`policy._ENDPOINT_RATE_LIMITS`, `view.rate_bucket`) is its own bucket, as is a family of
   endpoints that share one (`policy._ENDPOINT_RATE_FAMILIES`) and each non-primary account. In-process because its wait needs no round trip, so each replica adds its own
   allowance; the shared window holds the declared rate across replicas and refuses, with the typed
   `provider_rate_limited` 429, only on buckets listed in `TREG_PROVIDER_RATE_ENFORCE`.
2. **One `retry-after` re-send** on a tier-4 429 classified `burst` with `retry-after <=
   SMOOTHING_RETRY_MAX_S`, for a body-less GET/HEAD only: close, sleep, resend the identical
   request once on the same hold, settle on the second answer. The re-send asks the shared window
   after the sleep; on a full enforced bucket it is not sent and the first 429 stands. A quota 429, an unknown 429, a POST
   or a second 429 is relayed as is. No other retries (401/402/5xx).

Both show as `X-Treg-Smoothed: wait=<ms>` and/or `retry=1` on the metered response.

## Overflow - the child cycle (off by default)

**Overflow = the same vendor endpoint, another account of ours.** When a tier-4 call fails on
treg's key for a treg-side reason (a balance/quota signature, a burst 429 smoothing could not
absorb, or treg's own rate window refusing it before it was sent, forced trigger `burst`) and the worker has an enabled `OverflowRoute`, `application.call.overflow.maybe_overflow`
runs a child cycle after the primary's settle released its hold:

1. Pick a route from `domain.capacity.routes_view`, skipping an aggregator marked unhealthy or
   without a key; claim the estimate from the day's `OverflowSpend` budget on a short session, or give up
   soon if that shared row is busy ([capacity](../ops/capacity.md)).
2. **Child hold**, own id `{call_ref}:overflow`, through the ordinary `_platform_reserve`. Never the
   parent's id: release-by-id is a conditional claim, and `_finish_cancelled_call` releases both ids
   exactly once.
3. One aggregator run with **no DB open**: `infra.upstream.aggregators.<name>.build` wraps the
   caller's original query and buffered body; the key (`Settings.overflow_key_<name>`) is never
   logged.
4. `parse` yields vendor status, body and the real in-band cost; `_platform_settle(child,
   observed_override=cost, overflow_via=...)` charges exactly the aggregator's price. The
   budget claim is then corrected to the real spend (`application/call/overflow_budget.py`), never
   inside the settle: one row every team shares must not be waited for under a team's money lease
   ([capacity](../ops/capacity.md), "Daily budget").
5. The vendor's body is the answer, with `X-Treg-Served-Via: overflow:<name>`, the child's
   `X-Treg-Cost-Micro` and the parent's `X-Treg-Call-Id`; the child's audit row has
   `credential_tier="platform-overflow"`. MCP carries the same disclosure as `served_via` (an MCP
   client never sees headers). Money: [money](money.md) § Overflow money. In the people opt-out's
   enforce mode the vendor's body is first checked as a direct answer is, before the child settles:
   rows of listed people go (`X-Treg-Opted-Out-Rows`), or the answer is withheld and the child
   released ([suppression](suppression.md#enforce-mode)).

When the resolver already knows the account is out and a route is on, the ladder skips the direct
attempt (`MarketplaceCall.skip_direct`): no parent hold, straight to the child. Cancellation checks
the authenticated caller's org before releasing the child hold.

Routes are normally admitted by the aggregator-to-direct price ratio; routes in
`routes.request_priced` (a flat aggregator fee against a per-row direct price) are admitted by an
absolute fee ceiling instead, with no per-request check, and settle once at the aggregator's price
even for an empty page.

**An aggregator failure is data.** Its own 401/402/403 or a malformed envelope releases the child
and marks `overflow:<name>` unhealthy for everyone. A relayed vendor answer the signature table
reads as that vendor's own out-of-credit or quota dialect (`VENDOR_DRY`) marks only
`overflow:<name>:<provider>`, so one vendor's cap never takes the others offline. Both are
temporary marks, and the caller gets the typed `provider_capacity` 503; a second aggregator is never
tried on the same call. The aggregator's per-request refusal (`contract`: its stricter schema, or a
bare 400/422/404 with no vendor data) is request-scoped: release, charge nothing, mark nothing; the
vendor's own answer stands, and on the skip-direct ladder the caller gets the 503 naming the
refusal, never the aggregator's envelope dressed as the vendor's. `malformed` is only for what is
not an envelope at all (non-JSON, 5xx, transport error): reading a validation 400 as `malformed`
takes the aggregator offline for every org.

**Shadow mode** (`TREG_OVERFLOW_MODE=shadow`) calls the aggregator, logs status, shape and cost and
records the cost in `OverflowSpend` (treg pays, budget-bounded); the caller still gets the vendor's
error and pays nothing.

Never on tiers 1/2, a caller-caused 4xx, a 401, a timeout, PUT/PATCH/DELETE, a route the worker has
not enabled, or a team that opted out (`Org.platform_overflow_disabled`) - checked before any
aggregator is contacted, on both entry points.

## Asynchronous submissions on the call path

A catalog endpoint with an `async` descriptor resolves like any other (`resolve.py` freezes a
`settlement_basis` and the descriptor on the `MarketplaceCall`). A metered 2xx from it is
**deferred** (`application.asynctasks.defer_submission` writes the pending row, hold left open)
unless `_submission_rejected` finds no accepted submission (not JSON, `expect` failed, no task id),
which settles at once at the provider's reported charge else zero, or `terminal_on_submission`
finds a success word in the submission, which settles like a synchronous call. A persistence
failure releases the hold with an alert. The caller receives the provider's body either way; a
"still working" submission is not archived. `routers.call._relay_answer` adds
`X-Treg-Async` (`application.call.run.async_descriptor`), also on an idempotent replay, so a retried `--await` polls the running task.
Settlement: [money](money.md).

Tier 4 only: endpoints used as an async descriptor's poll or fetch utility accept only task/result
ids present in an `AsyncTaskRecord` for the caller's org and provider, with the frozen
endpoint/parameter rule. Legacy pairs use catalog `resource_ownership` and `AsyncResourceRecord`
(`requires` may name a body parameter, so a POST status utility can authorize an opaque id). Formal
submissions mirror their ids into that table too, so removing a live descriptor reference cannot
make its utility fail open. Consumers whose producer provenance is not modeled are `platform_blocked`
(own key only). Unknown and cross-org ids get the same 403 with no provider contact. Fetch-mode
result ids are learned from an authorized successful poll or the worker's terminal response. With a
pin, `_enforce_platform_async_ownership` adds `pinned_tag_predicates`; every pin must match the
submission snapshot and an unknown or foreign id is 404 before relay
([multi-tenancy](multi-tenancy.md#caller-tags-and-pinned-read-scopes)). Own keys keep the
faithful relay: those ids belong to the caller's own account.

Durable shared-account objects use the catalog `managed_resource` contract and `ProviderResource`.
Create relays with no DB connection, then commits ownership before the provider id is returned; a
persistence failure triggers best-effort provider deletion and a treg 502 without the id. Update
changes local state only after upstream success. Delete authorizes active or tombstoned ownership,
treats an owned upstream 404 as deleted, then tombstones, so retries are safe. A managed `use`
declaration may admit provider-public ids through a bounded GET predicate: cross-org and tombstoned
ids are denied without upstream I/O, and wholly unassigned ids are verified after the DB phase and
before reserve. Platform tier only.

An owned platform status poll with an explicit free price and zero estimate
(`MarketplaceCall.free_owned_poll`) takes no reservation or settlement of its own; its buffered
response feeds `observe_owned_poll`, which learns fetch ownership and finalizes the original task on
terminal 2xx evidence. Missing required usage leaves the hold pending; settlement errors keep the
provider response for cron recovery. Polls never use or populate the archive and release any
caller idempotency label so the next poll sees a changed status. They are audited as
`kind=async_poll` at zero cost and excluded from `/calls` before pagination; terminal evidence is
archived under the submission's call id.

## Complete downloads and bounded response evidence

`MarketplaceCall.streamable_free_result` marks platform fetch utilities with an explicit free price,
zero estimate, a required fetch ownership rule and no submission, owned poll or produced-resource
evidence, never on a row marked `echoes_credential` or one whose `provider_cost` names only `hide`. Their successful GETs bypass `_buffer_response` (ownership is still checked before relay)
and stream in full with headers (including Range) through the router's close-once lifecycle. Audit
size stays unknown and the claim is released. Eligible streams can write a temporary
[answer copy](media.md#private-answer-copies) as they pass. Only a complete stream publishes
a copy. A partial download, a disconnect or exhausted disk budget leaves no copy. In
the people opt-out's enforce mode a people row's is read whole and checked instead
([suppression](suppression.md#enforce-mode)).
A free `kind: utility` row with no ownership rule or managed resource (a provider's reference
list, such as DataForSEO's per-country location codes) qualifies the same way: it has nothing to
settle or learn, and a large country's list outgrows the buffer.

Other responses needing settlement or ownership evidence have a hard 8 MiB complete-body budget:
`_buffer_response` raises `GatewayFailed(response_buffer_limit)` on the first overflowing chunk,
before any success headers, and closes the upstream in `finally`. The hold and claim are released,
the caller gets a 502 at zero cost blamed on treg, and no prefix reaches settlement, archive or
replay. Own-key streams are outside this limit; an own-key async answer is read whole up to
`_TASK_ANSWER_MAX` to record its task, and a larger one streams untouched ([tasks](tasks.md)). `tests/test_call_response_limits.py` covers both
HTTP hops.

### Spooled evidence for inline media

Some providers return generated media inside JSON with the usage meters after it (Gemini
`generateContent`: base64 image and `thoughtSignature`, tens of MB at high resolution). Streaming
would mean settling after the response starts; a larger buffer would hold that per call in a web
process. Such an endpoint declares `spooled_response: true`, and `_read_evidence` hands its metered
2xx to `_spool_response`:

- The body streams into an unlinked `tempfile.TemporaryFile` under `spool_max_bytes` and the
  per-process `spool_budget_bytes`. A declared `Content-Length` is claimed whole before the first
  read, so concurrent answers are admitted or refused whole rather than all stalling half-read;
  otherwise the claim grows per chunk. Crossing either limit raises `response_buffer_limit` before
  headers (the budget refusal says it is temporary), closing the upstream in `finally`.
- The file is parsed once in a worker thread, at most `spool_parse_concurrency` at a time. Only the
  paths settlement reads survive (`_spool_evidence_paths`: each usage term's top-level object and
  the `expect` leaf at its original place) and become the `body` for usage settlement, result
  classification and capacity signatures. A non-object body yields empty evidence; a `usage` basis
  then settles at its reserve.
- Settlement runs before the response starts; the router relays the file in chunks with the
  provider's headers and a recomputed `content-length`. Relay and background upload read at
  independent offsets with `pread`. The last reader releases the file and its budget.
- The audit row records the full size. A charged keyed call replays its private copy, or
  answers 410 when unavailable. Settlement evidence alone cannot replay an answer.
  Non-2xx answers, own-key calls and routed children keep their existing paths.
  `tests/test_call_spool.py` covers the lifecycle.
