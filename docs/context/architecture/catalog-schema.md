---
title: Catalog schema - the strict models every catalog reader shares, in today's spelling and v2
status: building
sources:
  - src/treg/domain/catalog/schema/__init__.py
  - src/treg/domain/catalog/schema/base.py
  - src/treg/domain/catalog/schema/paths.py
  - src/treg/domain/catalog/schema/common.py
  - src/treg/domain/catalog/schema/legacy.py
  - src/treg/domain/catalog/schema/v2.py
  - src/treg/domain/catalog/schema/files.py
  - src/treg/domain/catalog/schema/violations.py
  - src/treg/domain/catalog/schema/violations.yaml
  - src/treg/domain/catalog/schema/export.py
  - src/treg/domain/catalog/params.py
  - src/treg/domain/catalog/outcome.py
  - src/treg/domain/plugins/__init__.py
  - src/treg/domain/plugins/anyapi.py
  - src/treg/domain/plugins/apify.py
  - scripts/catalog_schema.py
  - scripts/catalog_shrink_only.py
  - scripts/catalog_v2.py
  - scripts/catalog_param_types.py
  - tests/test_catalog_schema.py
  - tests/test_catalog_params.py
  - tests/test_catalog_v2_codemod.py
  - tests/plugins/test_anyapi.py
  - tests/plugins/test_apify.py
related:
  - architecture/catalog.md
  - architecture/money.md
  - architecture/replay.md
---

# Catalog schema

One set of strict pydantic models defines what a catalog file may say. The loader
(`domain/catalog/store.py`) and the validator (`scripts/catalog_validate.py`) both read every
endpoint file through them, so the two can no longer disagree about a key, a type or a date.

## Strictness

- **Unknown keys are refused** at every modelled level: the file header, the endpoint row, `input`,
  `test_request`, each parameter spec, `cost` and its sub-keys, and every v2 key.
- **A file or row the models refuse fails the load**, never an empty provider; so does a duplicate
  endpoint id, and a `contracts.yaml` or `adapters.yaml` with an unknown key or an expression that
  does not parse. A missing catalog directory is still an empty catalog.
- **The models own keys, types and shapes.** Completeness rules that depend on the tier (a core row
  needs a capability and a cost, or a price in v2; a file cites its sources) stay validator rules
  with their messages.
- **One YAML reading.** Dates stay the strings they were written as, for the loader and the
  validator alike.

## Parameter types

Every declared parameter, a row's query, path, header and body specs and a contract's identity,
filter, output and row fields alike, uses one vocabulary (`catalog/params.py`):

- **`type`** is one of JSON Schema's `string`, `integer`, `number`, `boolean`, `array` and `object`,
  or a list of two or more of them for a parameter that takes either (`[boolean, object]`).
- **`items`** says what each member of an `array` is, as a spec of its own.
- **`format`** annotates a string: `url`, `email` or `date` (YYYY-MM-DD). It is never a type; a routed identity
  field of `format: url` is read as a URL (`invalid_identity`), and a row field of it is never cut;
  a routed filter of `format: date` that is not such a day is refused the same way.
- **`linkedin: true`** marks a string parameter that takes a LinkedIn profile, as a URL or a bare
  slug, so the people opt-out check reads a bare value there as a slug (`suppression.md`). A row
  whose platform is not `linkedin` needs it on such a parameter even under a generic name
  (`username`, `profile`), which the check reads as LinkedIn only on a LinkedIn tool. Agents
  never see it: `endpoint_view` drops it from every parameter spec (`store.public_input`).
- **Range keys match the type**: `min`/`max` bound a number or an integer, `minLength`/`maxLength` a
  string, `minItems`/`maxItems` an array.
- **`enum`** names whole values: on an array it lists whole arrays; an enum of each item goes in
  `items`.

The validator holds every declaration to it (`params.declaration_errors`): a type word or list,
`items` on an array, range keys of the type, a format on a string, enum entries its type can hold.
The models still parse `minimum`/`maximum` and the contracts parser the earlier contract words
(`str`, `int`, `url`, ...) so a base catalog written before the vocabulary loads in CI's dump
comparison; the validator refuses both. A contract identity variant names each key with a type word
or a spec (`{linkedin_url: {type: string, format: url}}`).

**The check.** `params.check(spec, value)` is the one reading of a sent value: its type, enum and
range, and each item of an array, answering the rule broken and why (`params.refusal` the why
alone). It does not read an object's `properties`: a row's body is checked
field by field at the top level (a field declared by a dotted name, `pagination.limit`, reads the
nested value), so a field nested inside a declared object is declared but not checked. A null or
empty value is not sent and meets an optional spec. A query, path or form value is a string read by
the declared type (ASCII digits for an integer, a decimal for a number, `true`/`false`, JSON for an
object or array; a repeated parameter is an array); a JSON body value keeps its JSON type, except
that an integer may be ASCII digits, as the count rule reads it. A query array that is not JSON (a
comma list) is relayed unread. The refusal names the declared rule, never the value. Where the
request path calls it, and whether a broken rule is refused or only logged (`TREG_PARAM_CHECK`):
[proxy model](proxy-model.md#catalog-request-checks) and [catalog](catalog.md) routing.

**The rewrite into it**: `scripts/catalog_param_types.py` (dry run by default, `--apply`), kept for
re-runs and called by the extended-file ingest so generated rows come out in the vocabulary. It maps
each word, writes a union as a type list, takes the type an `anyOf` declares, gives an untyped spec
object when its example, default, test request or note shows a structure and string otherwise, gives
a bare array its `items` from what the catalog shows of its values (the row's example, default, enum
and test request, the same parameter on the provider's other rows, a JSON sample or an object shape
such as `{name, operator, value}` in its note) and string otherwise, widens a type its own test
request would break, renames range keys and `format: uri`, moves an array's item enum into `items`,
and writes enum entries YAML reads as another type in the declared one (`off` in a string enum). It
prints every inferred type for a person to correct.

## Two spellings, one resolved row

A row is in the **v2 spelling** when it declares `price`, `provenance`, `reserve`, `settle`, `bill`,
`error` or `ceiling_param`, or, carrying no `cost`, writes an outcome key in the v2 shape. Every
other row is in **today's spelling**. Mixing `cost` with a v2 key is refused.

- A row in today's spelling resolves exactly as before: the loaded catalog is byte-identical.
- A row in v2 resolves to its v2 keys as plain JSON values (`price`, `provenance`, `reserve`,
  `settle`, `bill`, `expect`, `error`, `miss`, `not_found`, `ceiling_param`): every key present,
  `None` where absent, `bill` with its defaults filled in, money as the quoted decimal strings it
  was written as, predicates as written, and `tier` from the filename. `schema.is_v2(endpoint)`
  tells them apart. A row's own `ceiling_param` is held to the rules of a `cost.ceiling_param`
  in today's spelling and read before the file header's, which applies to v2 rows as to today's.
- A v2 row also serves `cost` in today's shape, derived from its price, provenance, reserve and
  settle: a `type` label (free; per_success for a call-priced row whose settle is a plugin, which
  bills what each answer returned; per_result when a reserve, count or plugin decides the bill;
  per_call when a miss is charged; else per_success), a price table as today's equality maps
  (omitted when a condition is not one equality; its floor `table_min` is served either way),
  `reserve.rows` (its `platform_max` included) with its parameter back in
  `queryParams`/`pathParams`, `reserve.entities` as `{entities: {}}`, `price.rates` at the most one
  call is held at (`reserve.max`) unless a `display.value` not marked `maximum` names the price it
  quotes, `price.base` as `call_fee`
  (the per-call fee routing's ranking adds), `settle.count` and a
  `settle.reported` path (`reported_charge`) with answer-relative paths, and `settle: usage` with its
  meters; `round` is not shown. Every view, eligibility check and price display that reads `cost`
  reads a v2 row unchanged. Async submission billing also reads `reported_charge`, so the validator
  rejects `settle.reported.header` on async rows. Only a body path reaches that view
  ([money](money.md#rows-in-the-v2-spelling)). When `price.unit: call` pairs a reserve plugin
  with a reported charge, the plugin estimates the hold and `bill.miss` determines whether the
  catalog shows `per_call` or `per_success`.
- A v2 row whose provider still charges for some answers treg counts as a miss declares
  `bills_miss: true` on the row (only `true` is accepted), and its served `cost` carries
  `bills_miss: true`, which routing reads as it reads `cost.bills_miss` on a row in today's spelling.
  A row that does not declare it is served without the key, so the loaded catalog of every other
  row stays as it was. Routing also reads numeric `bill.miss` as the miss-charge ranking estimate
  and the fallback for an unreadable report (not a guaranteed minimum when a `settle.reported`
  figure settles lower), and honors a v2 free `bill.miss` over `price.base` when no report applies.

The byte-identical claim is checked by the catalog dump in [replay](replay.md).

Both spellings accept the optional provider fact `raw_response: audio` on a row whose successful
response is an audio stream. The loader omits the key when absent. [Team MCP](mcp-oauth.md)
uses it to choose the call tool.

v2 paths are one syntax (`response.tasks.0.status_code`, `body.limit`, `query.q`, `*`, `[k=v]`)
and one predicate (`{path, op, value}`, a list for all, `{any: [...]}`), parsed and evaluated by
`schema/paths.py`. A path's location must be one its reader allows: request paths in price tables
and holds, answer paths in outcome rules and settles, both only in `bill.free_when`. A path with
`*` or a filter selects many values and a single-value reader takes the first; a missing path makes
every op false except `absent`; answer equality is exact, request equality compares after input
defaults and type coercion. A usage meter is one value: no `*` and no root filter.

## The outcome classification

`domain/catalog/outcome.py` judges one answer to a v2 row from its one declaration: a non-2xx is a
miss when a `miss` rule lists its status and its `when` or `plugin` holds, else an error; a 2xx is
an error when `expect` does not hold or `error` holds, a miss when it is a 204 or a status-less
`miss` rule holds, or the `ok_when` (or `ok_plugin`) beside a rule's `status` holds (a provider that answers one miss
with a 404 and another with an empty 2xx), else a hit. Billing reads it in the settlement order; `results.judged_outcome`
records it on each call with `not_found` ahead of it, and reliability counts that word before the
status ([catalog](catalog.md)); `results.classify` (the hit verdict, cache admission) reads it for a
row that declares a `miss` rule, for a 2xx or a 4xx status, beside a verified adapter, in today's
result reasons; routing's `child_outcome` reads it too, keeping its
own checks (declared miss, `not_found`, non-JSON body, empty required output) on top: a 2xx it
judges an error is a miss with reason `provider_error`, a 204 a miss with `adapter_miss`. A v2 row's
adapter only maps fields: `Adapter.is_miss` reads the row's rule, so every reader of an adapter's
miss reads the one declaration. Such an adapter verifies beside any `miss` rule; beside a status
rule alone, a 2xx that found nothing is a routing miss by the empty required output and a hit to
stats, unless the row's `error` rule holds on it, and an example the row judges an error verifies
the adapter as a miss does.

## Rewriting rows: `scripts/catalog_v2.py`

The codemod rewrites rows in today's spelling by the section 4.4 table and writes today's
behavior, not a wished one: a per_result or per_call row bills misses and errors, a result-aware
row gets today's error envelope as an `error` rule, an adapter's `miss` moves to the row. Two
adapter spellings are read as today's evaluator reads them: `x == []` is `x` present and empty (a
null list stays a hit), and `coalesce(a, b, []) == []`, whose coalesce skips null, `''` and `[]`,
is one absent-or-empty rule per path. On a per_success row the `error` rule is the envelope beside
no result: free when the adapter's `miss` reads a bare envelope as a miss, else `bill.error: charged`.
A per_success row with an `expect` keeps its error envelope
out of the `error` rule: today its failed `expect` is free while an envelope is charged unless it
misses, which one `bill.error` cannot say, so billing and routing read the envelope by the miss rule
and stats and archive admission stop calling it an error. Dry-run (the default) prints each rewrite, warns where it reads
an answer shape differently, and lists the rows it cannot rewrite with the reason (a provider
decided in Python, a single-provider cost key, a guessed hold, a fallback beside a different
`value`, a replaced key that defines a YAML anchor another row aliases); every rewritten row it
prints parses whole. A provider whose header declares `defaults:` is rewritten against them: a key
equal to its default is left out, one the row lacks is written as `null`, a row without an `expect`
takes its header's (a batch keeps the header's `expect` beside the defaults until the codemod has
run) and with none opts out with `null`, `async: false` becomes
`async: null` beside an `async` default and goes without one when neither the header nor the defaults
declare `async` (beside a header `async` block alone the row is refused), and a `bill` default, the batch's
translation of the Python branch it deletes, is inherited whole, as a `settle` default is by every
row without a settle form of its own. A row priced by its `observed_cost` is rewritten at the price
the catalog serves for it today (`_effective_cost`: the figure as a per-call USD price, `provenance:
{source: observed, confidence: verified}` checked on its `verified` day, and no note: how a price was
measured is evidence, not a caveat); an `observed_cost` beside
a `cost` is dropped, since nothing reads it. A fallback equal to its row's
`value` is dropped, since v2 keeps a fallback only beside a table, and its note joins
`price.note`. An unpriced row opts out of the price and provenance defaults (`price: null` when
there are none), inherits the settle and bill rules, which price nothing without a price, and its
outcome keys move to v2 as a priced row's do. The codemod loads the catalog with a provider's `defaults:` withheld while one
of its rows is still in today's spelling, and with them once its rows are v2. An inert
`miss.status` on a 2xx is dropped and its `means` joins the row's `note`. `--apply` edits the files
in place and keeps every comment outside the replaced keys. The fixture replay is the proof that a
rewrite changes nothing.

The validator checks a v2 row's cost beyond its model: `price.currency`, `settle.reported.unit`
and `settle.usage.unit` resolve to a rate in `fx.yaml` (a price may name a credit or meter rate
declared `usd: null`, which keeps the row off treg's key; a settle may not), a free price inherits
no `settle.reported` (it opts out with `settle: null`, as today's spelling refuses
`reported_charge` beside `type: free`), usage `terms` are in USD, and the request
paths of `reserve.rows.param`, `reserve.entities.from`, `reserve.money.param` (a number or
string field) and `price.table` (`when` and `times`) name declared input fields. Every table's
`fallback.value` covers each row at its maximum, including rows whose predicates the cost view
cannot show. A multiplier needs a positive `max` or `maxItems`, and `times_min` must lie within
that field's range. Equality-only tables also keep the enum, range and shadowing checks. They
may compare an optional field without a default because an absent field fails the comparison.
A `provenance.checked` older than 90 days warns, as `cost.checked` does.

**The worst case a hold covers.** A row whose provider-reported figure settles the call may declare
the most one call can cost: `cost.worst_case` (a number in the cost's currency, beside `settle:
usage` or `reported_charge`) or `settle.worst_case` (money in the price's currency, beside
`settle.usage` or `settle.reported`; the model refuses it elsewhere, since a count or plugin settle is
already capped). The hold is the higher of the estimate and the worst case
([money](money.md)); a missing figure still settles at the estimate. The validator refuses a worst
case below the hold it raises (the fallback beside a usage settle or a table, else the value) and
warns on a usage-settled row without one. A v2 row serves it as `cost.worst_case`, and the codemod
moves `cost.worst_case` to `settle.worst_case`.

## Provider defaults and the one merge rule

An endpoint file header may carry `defaults:`, any endpoint-level key its provider's rows inherit,
in at most one of the provider's two files. Per top-level key: a row's value wins whole, a row's
`null` opts it out, an unmentioned key takes the default. `defaults` never holds `host`, `auth`,
`credential`, `base_url`, `hosts` or `null`, and never repeats a header key of today's spelling
(`cache`, `expect`, `async`, `ceiling_param`, `response_retention`) in either of the provider's
files.

`people_data: true | false` says a tool handles a real person's data. The label goes where people
write their email, phone or LinkedIn on purpose (profiles, bios, contact and business fields,
enrichment, finders, LinkedIn tools, direct messages, listings, job ads, event pages, tools that
read any caller-given URL, contact lists), not where one would only appear by accident (lists or
details of posts, videos, comments, reviews, notes, hashtags, content search results, ids, stats,
QR codes, analytics), even when each item repeats the author's bio. One exception, written
`people_data: false` on the row: a tool that returns only the team's own first-party contacts on
its own account, namely the submissions to its own lead forms and its own direct messages. Those
people contacted the team; treg shares nothing about them, so the opt-out checks do not run there.
Every other direct-message or contact tool is labelled.
It is not a cost key, so
both spellings and `defaults:` take it the same way. A row's own value wins over its capability's,
which sits in `capability_people_data:` of `capabilities.yaml` (a provider file proposes one in
`proposed_people_data:`; two provider files proposing opposite values for one capability fail
the load). Every loaded row carries `people_data` (false when nobody decided) and
`people_data_set` (whether anyone did). A routed `treg.*` row is `true` when its capability says
so or when any child it can route to (`routed_children`) resolves `true`; a child's `true` also
sets its `people_data_set`, and a capability's `false` never overrides it. Neither key is served
by any public view.

The validator reads each row's decision from the loaded catalog (`people_data_set` and the
resolved `platform`, which falls back to the capability's prefix). It fails a row (retired ones
too) that nobody decided when it takes a top-level input whose name, lowercased with `-` and `_`
removed, contains `email`, `phone`, `mobile`, `linkedin`, `firstname`, `lastname`, `fullname` or
`profileurl` (nested names are not read), or when its platform is `people` or `linkedin`. It also
fails a proposed `people.*` capability with no
`proposed_people_data`, and a routed `treg.*` capability with no `capability_people_data` entry
whenever any child that can serve it takes such an input, is on either platform or resolves
`people_data_set`.

Two more checks keep a new people tool from slipping past the opt-out check. A row that does not
resolve `people_data: true` fails when its example answer shows a person: a LinkedIn profile URL in
any value, an object with a person's name (`full_name`, `person_name`, or `first_name` and
`last_name`) beside a key naming an email, a phone, a mobile or LinkedIn, or a list of such named
objects under a people key (`people`, `contacts`, `employees`, `founders`, ...). Reviewed rows that
show a person but are not labelled sit in `ANSWER_PEOPLE_EXCEPTIONS`, each with its reason; an entry
that no longer matches fails too. A parameter whose note says it takes a person's LinkedIn slug,
public identifier, username or handle fails on a row that is not a LinkedIn tool unless the opt-out
check reads it as one: `linkedin` in its name, `linkedin: true` on it or a member, or a routing
adapter that fills it from a LinkedIn identity. A note that names a company, a post or another
object and no person is not read so. `tests/test_suppression_catalog_coverage.py` then puts one
made-up listed person in each identity input of every labelled row, and in its example answer, and
fails when the request check or the answer prefilter misses them
([suppression](suppression.md)).

The rows that read an async people tool's job read the same person: the `async.poll.endpoint` and
`async.result.fetch` rows of a row that resolves `people_data: true` must resolve it too, and a
`people_data` row may not declare `spooled_response`, whose answer goes to disk and cannot be
checked (`people_job_errors`).

`result_links: {paths: [...], read_with: <id>}` is a provider fact on a `people_data` row (`RowBase`,
both spellings) whose answer holds a job's direct download links to its result on the provider's
own server, which a caller opens without treg. `paths` are dotted JSON paths (a list on the way is
read item by item); `read_with`, optional, names the row that reads the same result through treg.
In the opt-out's enforce mode each link becomes a note naming `read_with`, unless the job is known
to come from a row that is not `people_data` ([suppression](suppression.md)). The validator
requires each path to hold text in the row's example answer (`check_result_links`), and the row to
be `people_data` with `read_with` a `people_data` row of the same provider (`result_link_errors`).

A catalog that does not load fails the validator with these checks skipped.

## A row whose answers say what the provider charges treg

`provider_cost: {path: response.x}` (`RowBase`, both spellings, usually in `defaults:`) names the
member, in USD. It is never a price by itself: treg records it on the call as `cost_observed_micro` and bills
by the row's own rules (a row may also settle from the same member through `settle.reported`), and `reconcile` flags the row only when it exceeds the price. A metered 2xx answer reaches the caller without it, whatever
`TREG_STRIP_REPORTED_CHARGE` and `X-Treg-Keep-Reported-Charge` say, and the team's call history
serves `cost_observed_micro` as null ([proxy-model](proxy-model.md)). `hide: [response.y]` names
other members to remove with it, such as one describing treg's account. A row whose answers state no
charge names only `hide` (a quote that shows treg's balance), and its free answer is then read whole
to remove them. A free `kind: utility` list that also names a `path` still streams unread. A team's
own key is relayed unchanged.

## A row whose answers quote the credential

`echoes_credential: true` is a provider fact on the endpoint row (`RowBase`, both spellings): the
provider writes the credential treg injected into a successful answer, as Meta's Graph API writes
the request's `access_token` into `paging.next` and `paging.previous`. Set it in the provider's
`defaults:` when every row of the provider does so (each Graph file: `facebook`, `instagram`,
`meta-ads`, `meta-ad-library`), or on one endpoint; under a default a row's `false` or `null` opts
out. The loader serves a plain boolean on every row it reads from a provider file (`True` only for
a literal `true`, else `False`); a routed `treg.*` row carries none. On the call path only a
marked row's answers are held whole and searched for the credential, and its free answer on
treg's key is never streamed unread; every other row's answer is relayed as it comes
([proxy-model](proxy-model.md#answers-that-quote-a-credential)).
Mark a row only on evidence that its provider quotes the credential in a 2xx, since holding an
answer delays its first byte to its last.

## Summary and note

A row has two prose fields, and each caveat has one home.

- **`summary`** says what the tool does, in positive terms. It is searched and shown in lists.
- **`note`** holds caveats about the whole tool or its answer that have no more specific home. Only
  the endpoint's own detail shows it; it is not searched.
- **A caveat goes to its most specific home first:** a parameter's `input.*.note`, then the charge's
  `cost.note` (`price.note` on a v2 row), then the row's `note`. Maintainer context is a YAML
  comment; evidence (dates, sample sizes, how a price was measured) is the pull request body.
- **A filter the provider takes only as a hint** carries `applied: soft` beside its note, which
  says what comes back instead. `treg catalog get` opens that parameter's note with "a hint, not a
  filter". Routing counts a key mapped into it as not applied only when the endpoint's contract has
  that filter; otherwise the mark changes only the `catalog get` text, and the validator warns
  ([catalog](catalog.md)).
- **A body field a provider moved** under a nested object on a `body_allowlist` row lists the old
  top-level key in its property's `formerly` (`country: {..., formerly: [countries]}`), only when
  the old key meant the same thing; the 400 for a body still sending the old key then says where it
  goes. The validator holds each old key to one property.

The writing rules no check can judge:

- **Most callers need it.** A sentence earns its place when most callers of the tool's main use meet
  it and it changes how they call or read the answer. A failure only some callers hit belongs in
  the error they get at that moment, and nothing is written when that error already explains it.
  Correcting a false statement always qualifies.
- **Write what the probes show.** No hedging: a sentence that needs "may" or "often" stays out until
  probes confirm it, and a confirmed behaviour that holds only in some cases names the case ("when
  X, Y").
- **Summary.** Verb + object + key outputs; lead with the essentials: CLI search shows only the
  start of a summary. Positive only: a limit or trap goes to a note. No parameter or output-column
  lists.
- **Note.** Each sentence a fact and its consequence for the caller. Nothing that fits a more
  specific home. No price derivation.
- **Both.** State the present fact; never argue with an earlier version. Do not contradict another
  field. Say each thing once.

A note in that shape: "Answers for a private account are empty: check `is_private` before paging."

The validator warns when a summary runs over about 50 tokens or a note over about 75, and when the
summary, the note or a parameter or charge note contains a word from the reflection list
(`scripts/catalog_text_reflect.txt`); each warning names the word and why, and the author decides.
With `--base`, existing rows keep their spelling unless the pull request carries the
`catalog-migration` label. Even with that label, new rows must use v2 unless their provider
already has a legacy row in either tier on the base branch; prefer v2 for new rows at legacy
providers as well. Run
`uv run python scripts/catalog_validate.py --base origin/main` locally to check the rows you touched.

## The shrink-only violation list

`schema/violations.yaml` lists the violations the catalog still carries: keys only one provider
uses, rows whose parameter specs use JSON Schema words nothing reads (`description`, `examples`,
`anyOf`, `additionalProperties`), data the models or the
validator refuse (each with its reason), and v2 legacy holds. The validator fails on a use the
list does not name and on an entry nothing uses any more; `scripts/catalog_shrink_only.py` fails a
pull request that adds an entry the base branch lacks. Fix the data; never grow the list.

## Plugins and editors

- A v2 row names a plugin as `<module>.<function>`; `domain/plugins` resolves it by import from the
  row's own provider module (the slug with `-` as `_`) and calls it with read-only views of the
  request and the answer; it may do no I/O ([import-boundaries](import-boundaries.md)). One that
  raises is missing evidence for its hook, and only the exception's type is logged. An adapter
  `miss` that needs an if-then-else, which the codemod refuses, becomes an outcome plugin
  (`miss: {plugin: <module>.<function>}`) when its row moves to v2. Any outcome plugin (`expect`,
  `error`, `miss`, `not_found`) may be called without the request, since stats and routing judge an
  answer alone.
- `settle.usage.submission: {path, value}` is what an async row's submission bills by itself, in the
  price's currency, when `path` holds a value: alone when no job starts, else on top of the
  finished job's meter (Apollo's phone lookup, whose submission may already return an email).
- `settle.reported.ok_only: true` reads the reported charge on a 2xx alone. Absent, a 4xx that is the
  caller's fault bills the charge it reports; with it, every 4xx is free (Crawl4AI's failed pages).
- `bill.cancelled: charged` keeps the hold of a call its caller cancels after the request left: a
  purchase the provider may have completed, whose retry comes back free. Absent, a cancelled call
  gives the hold back.
- An async row's `expect` and `miss` are read on the submission and again on the finished job, so
  each accepts both documents (`any`).
- `platform_check: {plugin: <module>.<function>}` is a request check treg's key runs before any
  hold (`resolve._enforce_platform_check`): the plugin reads the query and the body (a strict JSON
  object, or a strict JSON array on a row whose `input.body` declares the whole body an array, and
  None when the request has no body) and returns None to serve the call, or `{message, parameter?, expected?}`, refused with 400
  `catalog_parameter_invalid`. Unlike the other hooks it fails closed: a check that raises refuses
  the call. A team's own key never runs it. It holds a request shape the row's words cannot say
  (Apify's run options, Sumble's account-independent selections, Openmart's 25-record cap,
  Apollo's webhook options), so the
  core names no provider.
- In the editor JSON Schema (`scripts/catalog_schema.py`) every field carries `x-kind` (provider
  fact, account term, deployment switch, catalog curation).
