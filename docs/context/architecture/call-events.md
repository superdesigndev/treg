---
title: Call events - one pseudonymous event per call, to an Iceberg table outside Postgres
status: shipped
sources:
  - src/treg/call_events.py
  - src/treg/infra/tls.py
  - src/treg/application/call_events.py
  - src/treg/domain/catalog/routing/segments.py
  - src/treg/domain/catalog/routing/contracts.py
  - src/treg/domain/catalog/routing/paths.py
  - src/treg/free_mail.py
  - src/treg/catalog/contracts.yaml
  - src/treg/application/call/call_errors.py
  - scripts/call_events_actionable_errors.sql
  - tests/test_call_events.py
  - tests/test_request_segments.py
  - tests/test_call_errors.py
---

# Call events

Benchmarks of catalog endpoints (how often a finder finds, whether what it found later verifies,
how two providers compare on the same question) are batch reads over months of calls, so they stay
out of the production database. Call events carry, per call, exactly what those reads need, to an
HTTP stream that writes an Apache Iceberg table (a Cloudflare Pipelines stream with an R2 Data
Catalog sink). Postgres is not touched: no table, no column, no query on the call path. Nothing in
treg reads the table back.

## Guarantees

- **Off unless configured.** `TREG_CALL_EVENTS_URL` and `TREG_CALL_EVENTS_HMAC_SECRET` must both
  be set; otherwise nothing is built or queued. `TREG_CALL_EVENTS_TOKEN` is sent as a bearer when
  the stream requires authentication.
- **Never in a call's way.** `emit` is synchronous, takes no lock, opens no session and never
  raises. It queues a small dict of columns already in hand plus a builder; the builder (which
  parses request and answer bodies and hashes identifiers) runs in the one flusher task per
  process. Same shape as `audit.py` and `analytics.py`: bounded queue (`_MAX_PENDING`), a bound on
  what waiting builders keep alive (`_MAX_RETAINED_BYTES`: bodies, query strings, and a routed
  parent's caller body and assembled answer by their known sizes; past it the event goes out
  without input/answer columns), batched POSTs, drop-and-count on overflow, failure or a raising
  builder (`call_events.counters`, logged at ERROR on the first drop and every thousandth).
  Losing an event costs a sample, never money, a response or a hold.
- **Retried, then dropped.** A transient POST failure (timeout, transport error, 429, 5xx) is
  retried with backoff (`_RETRY_DELAYS_S`); a refusal (other 4xx) is not. Once a batch exhausts its retries,
  later batches get one attempt each until one lands, so a stream outage never stalls the
  flusher on backoffs. Shutdown drains with one attempt per batch. Batch assembly yields to the
  event loop and keeps serialized events in the queue until the batch is ready, so shutdown can
  interrupt it without losing events or running builders twice. Only the TLS context is shared
  across flushes, since the HTTP client belongs to its event loop.
- **Duplicates are possible; deduplicate on `event_id`.** A timed-out attempt may still have been
  accepted by the stream, so its retry can land the same batch twice. Every event carries a unique
  `event_id`; readers count distinct ids.
- **Loss is measurable.** Each process periodically logs its cumulative counters, and once at
  shutdown; its loss rate is `dropped_* / queued` from its latest line.
- **Pseudonymous.** No raw email, name, domain, phone or URL is emitted. Identifiers are
  HMAC-SHA256 under the server-side secret, so a reader of the table cannot
  test a guessed address without the secret. A team that opted out of the archive
  (`Org.archive_opt_out_at`) gets no answer columns; its input keys remain, since they are needed
  to count its calls per question and carry nothing readable.
- **Exactly one terminal event per async task** (one `event_id`; a retried POST may store it twice). See below.

`archive_key_hash` and `archive_content_hash` are the archive's own identities (plain SHA-256,
not keyed), carried so a sample can be traced to its stored body.

## Where events are emitted

| Site | Kind | Notes |
|---|---|---|
| `service._audit` (every resolved catalog call: direct, routed child, check, poll) | `call` / `async_submit` | input from the vendor request read back through the adapter; answer from the buffered body |
| `service` marketplace refusal (unresolved catalog call) | `call` | generic columns only |
| `service._routed_event` (once per routed parent, after `run_routed` returns or raises) | `call` | input from the caller's fields; answer from the router's core output; `served_by`, `tried_count`, `check_verdict` from `CallContext.route_summary` |
| `asynctasks._finish_terminal`, and the worker's timed-out / retired-account releases | `async_terminal` | answer from the terminal poll body |

A routed parent's `duration_ms` is the one reading its `callrecord` row gets, where it has a row (a
sponsored call emits the event and writes no parent row). It starts on entering the routed branch,
after authentication and the idempotency lookup, and covers that branch's suppression check, every
child, check and wait, and reading the body unless it was read before: a call with an
`Idempotency-Key` has its body read for the lookup, and that time is not counted. An answer's ends when the answer is assembled, before the children's holds
settle; a failure's ends after the holds are released, and the failure may be a refusal made before
any provider was asked. So compare latency only within one outcome. It is absent on a 202, whose
ticket says nothing about time to an answer. `upstream_ms` is never set on a parent. An idempotent
replay emits no event.

Own tools and hub runs emit nothing of their own (a hub step is an ordinary catalog call and
emits as one). Overflow children are not emitted. An own-key call whose answer streams
through unbuffered has no answer columns, as it has no `hit` in `callrecord`.

## Linking

`call_ref` is the call's `X-Treg-Call-Id`. A child's ref is its parent's plus a step
(`:rN` waterfall attempt N, `:v` the check (`:v2`, `:v3` later ones), `:n` the name lookup before a name check, `:u` the upgrade, `:pN` a routed poll, `:sN` a hub
step, `:sN.M` item M of a hub `for_each` step); events carry `parent_ref`, `step` and
`waterfall_position` parsed from it. An async task's submission
(`async_submit`) and its outcome (`async_terminal`) share the submission's `call_ref`; the terminal
event carries `hit`, `verdict`, `cost_charged_micro` (what the task settled at; the submission's
is null), `async_outcome` (`success`, `failure`, `billed_failure`,
`timed_out`, `account_retired`, `closed_hold`) and the answer columns. Its input lives on the
submission event. `_finish` moves a task out of `pending` once, under the task row's lock,
whichever of the caller's poll (`observe_owned_poll`) and the worker sees the answer first, and
only that transition emits, so a late reread emits nothing.

## Columns

One table for every capability; the generic columns are built in `application/call_events.py`.
A column with no value is omitted from the event rather than sent as null, so it reads as SQL
NULL (a JSON null in a `json` column would be stored as the string `'null'`).
`adapter_fingerprint` hashes the adapter definition so a change of mapping shows in the data.

Capability-specific data rides in string-keyed maps, so a new capability needs no table change.
The stream has no map type; they travel as JSON objects (`json` columns):

- `input_type` names the contract identity variant the question is expressed in, `input_id` is
  the HMAC of that variant's normalized values. It is computed from the contract identity after
  derivation (`canonical_identity`), never from the vendor request's shape. A direct call is read
  back through its adapter's `in` map, its `in_read` rules (a field the provider takes reshaped:
  HLR Lookup's digits without `+`, TrestleIQ's national US numbers) plus any request parameter
  named exactly like an identity field (a finder whose adapter sends `full_name` may be called with `first_name` +
  `last_name`). A caller's
  `first_name`+`last_name` derives `full_name`, so `{full_name, domain}` and
  `{first_name, last_name, domain}` asked of a direct finder, a routed child or the routed parent
  give one `input_id`.
  A request for a later page than the first is another question: its position joins the hash, so
  page 2 never reads as a retry of page 1, and a repeat of page 2 still does. A direct call's
  position is read through its adapter's `position` (`{page | page0 | offset | cursor:
  <expression over the request>}`, `page0` a page number counted from 0), else the path its
  `paging.cursor` names, else a top-level parameter named `cursor`, `page_token`, `pageToken`,
  `next_page_token`, `after`, `page`, `offset`, `start` or `skip` that the endpoint declares with
  a type it can be: a number for a page or an offset (crawl4ai's Facebook `page` is a page name), a
  string or a number for a cursor. A declared page with `default: 0`, or `min: 0` and no default
  of 1, counts from 0 (aiark, TheirStack). A provider that numbers results from one declares
  `position: {offset: "zero_based(body.first)"}` so result 11 matches offset 10.
  A routed parent's position is the caller's `cursor`,
  `page` or `offset`, kept in its route summary. A page number or an offset counts only as a
  whole number. No page, `page` 1, `page0` 0, `offset` 0 and an empty or `0` cursor are the
  first page and leave `input_id` as it was.
  On an admission-only contract, an identity field typed `array` (a count over several companies)
  is its values' set, each normalized, sorted and joined, so the same companies in another order
  hash the same and other companies do not.
- A list in a field the contract may `split` (people.search `title`) gives a call its `input_type`
  only when no other identity field is sent, and its `input_id` is over the set of values: `["CTO"]` is recorded,
  and matched by route rules, as `"CTO"` is. Any other routed list field stays unrecorded.
- `input_keys`: `{field: hmac}` for every identity field present after derivation.
- `input_meta`: non-sensitive segments: `domain_class` (`company`, `webmail`, `edu`, `gov`) and
  `tld` of the input domain (or the email's), `calling_code` of an international input phone
  (`44`, `1`), plus any filter declared `analytics: value`, plus the categories of the contract's
  segment set (`segments:` on the contract, below), plus `page_kind` and, for a page number or an
  offset, `page` on a later page (a cursor is opaque and not recorded). A routed
  parent also carries `route_order` and `route_retry_order` (what decided its order) and, with published rules on,
  `route_rules_version` and `route_rule`, plus `route_max_hops` and `route_stop` when the rule caps
  the walk, `route_required_fields` and `route_missing_fields` (names only) when the caller sent
  `required_fields`, and `route_variant` (with `route_variant_default` when the call named none and got the
  default, and `route_variant_fallback` when that variant's rules did not order it) on a paid
  routed call ([route-rules.md](route-rules.md)). A sponsored call carries
  `funding` (`sponsored`) and `key_slot` (the platform key slot that served it)
  ([policy-extensions.md](policy-extensions.md)).
  A routed parent whose cost ceiling left candidates unasked names them in `route_cost_skipped`, with
  the ceiling in `route_max_cost_micro`: a skipped child has no event of its own.
- `answer_keys`: `{field: hmac}` for output fields declared `analytics: key`.
- `answer_values`: `{field: value}` for output fields declared `analytics: value`, as strings
  (capped length), exactly as the adapter produced them, plus `<field>_calling_code` beside every
  keyed phone (`phone_calling_code`), so a number's country is known when its provider names none.
  A direct call's answer is read as the Arena reads it (`safe_output`), except that a recorded
  field the contract types `boolean`, `integer` or `number` keeps its value (`name_match`, `ported`).
  A contract with a segment set that judges answers adds its row counts here (`rows`,
  `rows_company_match`, below) with `segments_version`.
- `answer_flags`: derived from email-shaped keys: `is_role`, `free_mail`, and `domain_match`
  when the input named a domain (prefixed `<field>_` for a field other than `email`). The same
  `domain_match` comparison is disclosed to callers on a routed email-find hit as
  `_treg.domain_match` / `X-Treg-Domain-Match` (see [catalog.md](catalog.md)); this event flag
  stays the analytics form.

## Admission-only contracts

A capability gets `input_*` and a decided `hit` only when it has a contract and its endpoint a
verified adapter. A capability nobody routes still gets both from a contract declared
`routed: false`, which never mints a `treg.<capability>` row, with `route: false` adapters, which
never enter routing or the arena. The adapter's `miss` then decides `hit` on every direct call. It
also decides cache admission (an empty answer is not cached), and on a `per_success` endpoint
settle charges nothing for a miss. The identity names the question, so two providers asked it
hash the same:

| Family | Identity | Hit |
| --- | --- | --- |
| Searches (`linkedin.search.*`, `reddit.search.posts`, `meta-ads.library.search`) | the query (`q`), or a person's name | at least one result row |
| Lists about one subject (`companies.emails.list`, `people.decision_makers`, `reddit.post.comments`) | the domain, or the post (`post_id`, derived from its URL) | at least one row |
| One object (`x.post.detail`, `linkedin.job.detail`) | its id, derived from its URL (`x_post_id`, `linkedin_job_id`) | the object is returned |
| Answers (`web.answer`, `google.serp.ai_mode`) | the question or prompt (`q`) | answer text is returned |
| Counts (`people.search.count`) | company domain and title | a count above zero |

When a capability gains a routed endpoint, keep its existing identity first so direct and routed
calls for the same question continue to produce the same `input_id`.

Scoping filters (country, date window, sort, location) stay out of `input_id`; the ones declared
`analytics: value` go to `input_meta`, so analysis can split by them. A status poll
(`video-gen.task.status`) gets neither: repeating it is how it works, so an `input_id` would make
every poll a retry, and a running task is neither a hit nor a miss. Its outcome belongs to the
generation it polls.

## Request segments

A contract may name a segment set (`segments: people_search`), defined once in
`domain/catalog/routing/segments.py`. Its function reads the identity and filters after derivation
and returns categories, each a word from the set's fixed vocabulary; `segment` adds them to
`input_meta` with `segments_version`, the set's version, which moves whenever a rule or a
vocabulary changes. No title, query, name, place or domain is recorded, only the category it falls
in. A filter already recorded as a value (`country`) keeps its own spelling; the set only adds
keys. A direct or child call's request is read back through its adapter (`vendor_identity`). A
filter whose provider representation needs decoding can declare an `in_read` expression.
Besides the `in` map, every field an `in_expr` sends where it can be found is read back
(`field_paths`): each expression is run on placeholder values, and a field is read from the
place its placeholder lands whole, provided it lands there alone, no other field's placeholder
reaches that expression, and none fills the place when the field is not sent. Text placeholders
are several upper-case words, so a lossy transform (`split_first(full_name)`) never reads back as
the whole field; a number is tried at sizes on both sides of the usual page-size clamps. So
`list(country)`, `obj('include', list(upper(country)))`, `list(obj('domain', company_domain))`,
`at_most(limit, 10)` and `at_least(limit, 10)` read back, and `coalesce(location,
country_name(country))` or a `join` of several fields do not. A name sent as
`split_first(full_name)` plus `split_last(full_name)` reads back as those two words joined, which
is exactly what the provider was asked. An `in` entry whose place holds an object (`{v: title}`)
gives way to the field's path inside it. A routed child therefore lands in its parent's segment for whatever it
sent; a filter its provider takes nowhere reads as not sent, and a clamped limit as the value sent.
Its `country_raw_case` is the spelling it sent the provider; group routed calls by the parent's
(`parent_ref`) for the caller's question. Categories need the request to read back into a complete
variant (`canonical_identity`; a list of titles counts); otherwise filters are not attached either,
so it records none rather than "none sent". The same function serves the event and the route rule's match, so a measured segment and
a routed segment cannot disagree; the patterns are module constants, so an offline analysis can
import them instead of keeping its own copy.

`people_search` (version 3: 2 added `company_given`, 3 the `rows_<check>_known` counts and city and metro-area locations), each key always present unless noted:

| Key | Vocabulary | From |
| --- | --- | --- |
| `title_class` | `none`, `leader`, `function`, `multi`, `other` | `multi`: several titles in one string (`,` `/` `\|` `;` ` or `); `leader`: function `executive` (CEO, founder, owner, president, managing director, partner, Geschäftsführer, directeur général, amministratore delegato, director general) |
| `title_function` | `sales`, `marketing`, `product`, `data`, `engineering`, `it_security`, `hr_talent`, `finance`, `operations`, `customer`, `legal`, `design`, `education`, `healthcare`, `real_estate`, `executive`, `other`, `none` | first matching pattern in `TITLE_FUNCTIONS` |
| `title_seniority` | `c_level_founder`, `vp`, `head_director`, `manager_lead`, `individual`, `none` | first matching pattern in `TITLE_SENIORITIES`; `president` after `vice` is a VP |
| `title_lang`, `q_lang` | `en`, `non_en`, `none` | a non-ASCII letter or a listed non-English role word |
| `title_words` | `1-2`, `3-4`, `5+`, `none` | words in the title |
| `has_country` | `true`, `false` | |
| `country_iso2` | an upper-case ISO 3166 alpha-2 code; absent when the value names none | `us`, `US`, `United States`, `uk` -> `US`, `GB` |
| `country_raw_case` | `upper`, `lower`, `name`, `other`, `none` | how the caller spelled it (`US`, `us`, `Germany`, `Us`) |
| `has_location` | `true`, `false` | |
| `location_kind` | `city`, `region`, `country_name`, `unknown`, `none` | short place lists and region words (`Greater`, `area`, `county`) |
| `limit_bucket` | `<=5`, `6-10`, `11-25`, `>25`, `none` | the effective limit, the contract default when none is sent |
| `q_words` | `1-3`, `4-8`, `9+`, `none` | |
| `q_has_place` | `true`, `false`, `none` | a country, region or major city named in `q` |
| `name_given` | `true`, `false` | `full_name` present after derivation |
| `company_given` | `true`, `false` | `company_domain` present after derivation; tells `{q, title}` from `{q, title, company_domain}`, both recorded as `input_type: q` |
| `has_keywords` | `true`, `false` | |

A set may also count how an answer's rows fit the question; `people_search` writes these to
`answer_values` as decimal strings, beside `segments_version`. Nothing from a row leaves, only the
counts. A direct call is counted over every row its adapter mapped, in the contract's row shape,
not the Arena's shorter reading; a routed parent over the answer it returned, an empty one
included, so a routed miss records `rows: 0`. A check the question
gives nothing to judge by is absent, not zero; a request that cannot be read back still records
`rows`, `rows_with_profile_url` and `rows_dup`.

| Key | Counts | Present when |
| --- | --- | --- |
| `rows` | rows in `people` | the answer has a `people` list |
| `rows_with_profile_url` | rows with an `http(s)` profile URL on a dotted host | always with `rows` |
| `rows_dup` | rows repeating an earlier row's person (same LinkedIn handle or URL, else same name and company) | always with `rows` |
| `rows_company_match` | rows whose company domain is the asked `company_domain` (or a subdomain of it); a row with no domain, when its name minus a legal form (`Inc`, `GmbH`) is exactly the domain's first label (`MetaMask` is not meta.com) | `company_domain` was asked |
| `rows_company_known` | rows with a company domain or name to judge | with `rows_company_match` |
| `rows_title_match` | rows whose title has the asked title's `title_function` (a leader asked: an `executive` row) | the asked title has a function other than `other` |
| `rows_title_known` | rows with a title | with `rows_title_match` |
| `rows_country_match` | rows whose location names the asked country, read conservatively: every clue in it must point at one country, else it names none. A country name or US state in any part (`Paris, Texas`), with a last-part country code and any state code agreeing (`Lebanon, US`, `Washington, GB`, `Cuba, NY`, `Lebanon, PA` name none); otherwise a city, metro area or one-country region (`Greater Phoenix Area`), with every other part a known place, a state code (`Austin, TX`, `Bengaluru, KA`) or, last, a country code (`Paris, FR`) in that country. `London, ON`, `Mexico City, DF`, `Geneva, GE`, `Vancouver, US`, a code alone, a part we do not know (`Hyderabad, Sindh`) and a metro area across a border (`San Diego-Tijuana`) name none, and a place left after dropping a word is never read as a country (`Canada Bay` is in Australia). A code that is both a country and a US, Canadian, Australian, Indian or Brazilian state code (`CA`, `DE`, `SA`, `MH`, `RS`) names none unless a part spells the country out: once joined into text a provider's country code (`Durham, CA`) cannot be told from a state | the asked country is an ISO code or name |
| `rows_country_known` | rows whose location names any country by the same reading | with `rows_country_match` |

A row with nothing to judge (no company, no title, a location that is empty, `Remote` or a place
the reading does not know) is unknown, not a mismatch: read a check as `match / known`, and
`known / rows` as how much of the answer it could judge. Before version 3 only `match` was
recorded and city or metro-area locations read as no country.

Where an output field goes is declared on the contract (`contracts.yaml`), default `skip`:

```yaml
output:
  email: {type: string, required: true, analytics: key}
  verified: {type: boolean, analytics: value}
```

The parser refuses any other word, and a filter can never be a `key`. The public catalog contract
does not show the annotation.

Values are stored as the provider wrote them and not parsed here: country, region and size buckets
are derived at analysis time, so a better parser can re-read old events.

**Privacy.** Identifiers (email, name, domain, phone, URL, LinkedIn handle) leave only as HMAC
keys. `answer_values` is not identifier-free: a person's `location` can name a city, and next to
that person's keys it is personal data. It is kept on purpose for analysis. Never annotated as a
value: names, company names, descriptions, `about` text, follower counts, lists.

Normalization before hashing: emails lower-cased; domains without scheme, path or `www.`;
LinkedIn URLs and handles reduced to the lower-cased handle; other text case-folded with spaces
collapsed. So a find's `answer_keys['email']` equals a later verify's `input_keys['email']`.

## Failed calls

Every failed call (status 400 or above) also writes one `call_error` line on the `treg.call_errors`
logger: `call_error` followed by JSON. `call_errors.emit` runs where an attempt's outcome is final,
so each attempt logs once; the router's fallback covers a root nothing audited and `execute_call`
a child. It is a log line, not a column.

For HTTP calls refused by the main service during sponsored forwarding, `_refuse` records the
failure kind and any recognized catalog id. Both `org_id` and `call_ref` are null at this point.

| Field | Value |
| --- | --- |
| `org_id`, `call_ref`, `step` | the team, the `X-Treg-Call-Id`, and `r2`/`v`/`n`/`u`/`p1`/`s1` on a child, `s1.0` on a hub `for_each` item (null on a root) |
| `road` | `catalog`, `routed` (the routed parent), `own_tool`, `hub`, `unresolved` |
| `endpoint_id`, `provider`, `tier` | a catalog id (null when the name is not one), and the credential tier |
| `status`, `refused_by` | the status of this attempt, and treg's refusal mechanism as the event's `refused_by` |
| `by` | `upstream` when the provider answered or failed to (timeout, dropped connection), else `treg` |
| `error_class` | `caller_input`, `caller_balance_or_cap`, `caller_policy`, `caller_auth`, `caller_provider_account`, `not_found`, `rate_limit`, `timeout`, `upstream_error`, `treg_capacity`, `treg_policy`, `our_provider_account`, `treg_error`, `caller_disconnected` (the caller closed the request before treg read its body; status 499), `payment_required` (an agent-payments 402 that asks a keyless caller to pay or prove its wallet, `refused_by: payment`), `other` |
| `caller_side` | `true` for `caller_auth`, `caller_balance_or_cap`, `caller_policy`, `caller_provider_account`, `caller_disconnected` and `payment_required` |
| `kind` | the failure kind treg raised, or its internal `log_kind` when it has one |
| `signal` | the provider's documented error read from its answer, per `domain/capacity/signatures.py` |
| `parameter`, `rule` | for treg's own refusal of a request: the field (`queryParams.limit`, `body.urls.0`, or `undeclared`) and the rule it broke (`required`, `type`, `enum`, `range`, `repeat`, `undeclared`, `json`, `fixed`, `platform`, `authorization_method`, `unsupported`, and the parameter check's `length`, `array_length` and `items:<rule>` when it refuses) |

`call_errors.classify` reads the class from the failure kind (`types.FAILURE_KINDS`), else
`refused_by`, else the provider's documented error, else the status; `tests/test_call_errors.py`
is its table. A provider account error belongs to whoever holds the account: an upstream 401/403 is
`caller_provider_account` on the `credential` and `tool` tiers, and a credit error (a 402 or an
out-of-credit answer) is the caller's only when the caller pays the provider, so treg's own key and
its pay-per-use OAuth app are `our_provider_account`. On treg's key an upstream 401 is
`our_provider_account` but a 403 is `upstream_error`, unless it is a documented out-of-credit
answer: scrapers and APIs answer 403 for the page or record they were asked for, not for treg's
account.

No request or answer value, header, credential or message text is logged. The answer is read only
for its documented error code. A parameter is named only when every part looks like a field name
or a short index, so an email or a long number used as a field name logs as `undeclared`; a name
shaped like a word is logged even when the caller made it up.

A default error view leaves `caller_side` out. A routed call or hub run logs its parent and each
failed child, so a count of calls keeps only root lines (`step` empty); a direct attempt that
overflow served is still a root line. In Loki, with the deployment's own stream selector:

```logql
sum by (error_class, side) (count_over_time({<stream>} |~ "^call_error "
  | pattern "call_error <payload>" | line_format "{{.payload}}"
  | json side="by", error_class="error_class", step="step", caller_side="caller_side" | __error__=""
  | step="" | caller_side="false" [1h]))
```

`by` is a LogQL keyword, so the query reads that field as `side`. The full count drops
`| caller_side="false"`; a count of attempts drops `| step=""`.

`scripts/call_events_actionable_errors.sql` is the same view over the events. An event has only
`status_code`, `refused_by` and `credential_tier`, so the query's class is coarser where a failure
kind or a documented error code decides; its header lists where. Own tools write no event, so their
errors are only in the log line.
