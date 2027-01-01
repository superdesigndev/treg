# Routed tools: options and answers

A routed tool (`treg.<capability>`) asks the providers of one job in turn and returns the first
answer its contract accepts. The skill (`{BASE}/skill.md`) covers calling one; this page is the
reference for its `X-Treg-Route-*` options and the `_treg` fields of its answer.

## How a routed call works

- POST what you know about the subject, e.g. `{full_name, domain}`, `{first_name, last_name,
  domain}` or `{linkedin_url}`. The answer is `{output, raw, _treg: {served_by, tried,
  charged_micro}}`, with `X-Treg-Served-By` naming the provider.
- An error or a miss falls through to the next provider, cheapest first, within
  `X-Treg-Route-Max-Cost` (default $1 per call). A miss can be billed, which is why a routed tool
  quotes `usd_per_call: null` rather than $0: set the header for bulk runs.
  `X-Treg-Route-Waterfall: 0` stops at the first miss.
- A provider that fails or hangs on the way is skipped after a few seconds and does not spoil the
  others' answer: when they all missed, the call is a 200 miss with `_treg.incomplete: true` (and
  `X-Treg-Route-Incomplete: true`), billed only for the misses. Asking again later may find more.
- When no provider answered (each failed, some of them inside an HTTP 200), the call is a 502
  `route_failed`, not a miss, and charges nothing: retry later, and do not read it as "no results".
- To page a list, send the answer's `output.next_cursor` back as `cursor` with the same body; the
  next page comes from the same provider, and `null` means it has no more. `page`/`offset` are
  refused (unbilled 422), never ignored. When the provider that answered cannot page,
  `_treg.paging` names the ones that can: ask them with `X-Treg-Route-Prefer`.
- A filter the serving provider could not apply is named in `X-Treg-Ignored-Filters` and
  `_treg.ignored_filters`: filter the rows yourself, or send `X-Treg-Route-Strict-Filters: 1` to be
  refused with an unbilled 422 instead.
- Provider search filters and operators (a place, a domain list, `site:`, quoted phrases) are
  best-effort: check the rows against your filters. A parameter `treg catalog get` notes as "a
  hint, not a filter" steers the ranking only. On routed people search, a provider known to take a
  sent place or company only as a hint is named in `_treg.ignored_filters`, so
  `X-Treg-Route-Strict-Filters: 1` skips it.
- `X-Treg-Route-Strict-Filters: 1` also judges the rows on people search (`location`,
  `company_domain`), job search (`location`, `posted_within_days`) and web or Google search
  (`site:` in `q`): a row whose own field clearly breaks what you sent (another company or site, an
  older date; for a place, within the US another state or country, abroad another country) leaves
  `output`, and `_treg.strict_filtered` says `{removed, kept, by, unchecked}`. Another city is never
  judged. A row that names no place, company or date, only a larger place than you asked, or
  another city, is kept and counted `unchecked`; a row naming several places is removed only when
  every one is elsewhere. Abroad, a row is removed only when it names another country, or a US state, in full; a two-letter code never removes a row outside a US ask. A code
  you send that may be a US state or a country (`Toronto, CA`) counts both ways, and a bare
  `Washington` is the state. `raw` keeps
  every row, and the provider is billed as usual. When no row is left it asks at most 2 more providers, each billed as usual;
  `X-Treg-Route-Max-Cost` caps the total. `from` (YYYY-MM-DD) on company news removes older rows the
  same way, with no header.
- On Google search tools a row's link can be a `google.com/goto` link, which hides the site.
  `_treg.destinations` then lists `{index, host}`: `index` is the row's place in the answer's
  list (`output.results`, or `output.places` on maps; from 0) and `host` is the site its breadcrumb names, without `www.`. It is a host, not the page's
  URL. A `google.com/goto` row that is not listed names no clear site; when no row can be named the
  field is absent. For the real page links, call a provider's own search tool whose
  `treg catalog get` lists `resolve_goto_urls`, with that set to `true` (a much slower answer).
- When you sent a `domain` on an email find, `_treg.domain_match` (and `X-Treg-Domain-Match`) says
  whether the hit's mailbox domain matches it. A LinkedIn-only provider often returns a former
  employer; the hit is still billed — read the flag before treating the address as current. When
  you need an address at that domain, send `X-Treg-Route-Domain-Match: strict`: an off-domain hit
  no longer ends the call, the next providers are asked (each attempt billed at its own price), and
  the first off-domain answer comes back (`_treg.outcome: weak`) only when none is on-domain.
- A routed call ends on the first answer that found something (`not_found_when` in
  `treg catalog get` says what counts as nothing), even a thin one. When you need more, send
  `X-Treg-Route-Complete: 1`: it keeps going until an answer fills every `complete` field
  (`catalog_get` names them under that option); the fullest so far wins if none does.
- On `treg.people.enrich` you can name the fields yourself: `"required_fields": ["title", "linkedin_url"]`
  in the body. Name only what the answer is useless without. Providers that cannot return one are
  skipped, and an answer missing one asks at most 2 more, each answer billed at its own price. The
  answer with the most of them comes back; `_treg.missing_fields` lists what it lacks (`[]`: nothing).
  It does not combine with `X-Treg-Route-Upgrade`.
- Choose who answers with `X-Treg-Route-Prefer` or `X-Treg-Route-Exclude`: comma-separated
  provider names, the part of an id before its first dot. `X-Treg-Route-Confirm: true` on
  `treg.people.email.find` counts a hit only once a second provider returns the same address, each
  billed at its own price. `treg --json catalog get <id> | jq .routing.headers` lists a tool's options.
- An asynchronous provider is polled for up to 60 seconds. If it is still running you get HTTP 202
  with `_treg.outcome: pending`, its poll descriptor, `reserved_micro` and `charged_micro: null`. Do
  not retry or start another provider: the task may still finish and charge. When an earlier provider
  gave a billed answer that did not settle the question, `_treg.kept` holds it (`served_by`,
  `provider`, `outcome`, `output`, `raw`, plus `detail` and the `domain_match`, `name_match`,
  `confirmation` or `decision` a finished call carries). Read those before using it, and save it: the
  finished task returns only its own answer.
- `catalog_get` (`treg catalog get`) on a routed id shows its price, the first few providers and the
  options only that job has; `limit` (`--limit`) lists more providers.

## Pro and Flash

Some routed tools, such as those that find a person's email, phone or profile, have two routes, and
`catalog_get` says so. Every other id has one.

- `treg.<capability>` with no suffix runs Treg Router Pro, the default: providers that answer best
  first and, on the jobs `catalog_get` says so, each answer checked before it comes back. The check
  and any further find are billed at their own price.
- `treg.<capability>:flash` runs Treg Router Flash: the same lookup tuned for price, without that
  check. Use it for a rough list or a first look; keep Pro, however long the list, when
  someone will be emailed, called or judged on the answer. `:pro` names the default.
- Over raw HTTP, `X-Treg-Route: pro` or `flash` does the same as the suffix. Send one of the two: a
  suffix and a different header is a 400 `route_variant_conflict`, nothing charged.
- Pro covers some jobs, and on them some inputs; anything else runs Flash even when you ask for Pro.
  `X-Treg-Route-Variant` on the answer (`route_variant` in the MCP receipt) names the one that ran,
  and `catalog_get` names the inputs Pro covers.
- `X-Treg-Route-Prefer` replaces either one's provider order.

## Checking a found contact

- Pro runs its own check on the inputs it covers: an email find returns only an address the check calls
  `valid`, or one whose check could not run; a phone find looks past a number on record under another
  name. An email find needs no `X-Treg-Route-Verify` there: `true` keeps Pro's check, `strict` also
  lets `catch_all`, `risky` and `unknown` through, and `false` turns the check off. When its answer has no `valid` verdict in `_treg.verification`, call
  `treg.people.email.verify` on the address. On a phone find, `true` or `strict` checks that the line is
  live in place of the name.
- With `:flash`, send `X-Treg-Route-Verify: true` on `treg.people.email.find`,
  `treg.people.email.find.personal` or `treg.people.phone.find` to check each hit in the same call, as
  its own small charge. Read
  `_treg.verification.verdict` (it wins over the provider's own `output.verified`) and follow
  `_treg.advice`. Send `strict` instead of `true` to never get an address the check calls `invalid`
  (a phone: `dead`): the next provider is asked, each find and check billed at its own price, and the
  call is a miss when none passes. While a check is still running, `_treg.verification` is `pending`
  with its `call_id`, and its `cost_micro` is a hold settled later (`GET /calls/{call_id}`). For a phone, that check is a live-line lookup: it does not show whose number
  it is. Send `name` instead to look past a +1 number on record under another name, asking the next provider
  (send `full_name` too, or it is looked up at its own price; a match can still be a relative on the same plan). To check a number yourself, call `millionphones.people.contact.verify`
  (`social_url` = their LinkedIn profile, `phone_number`) or, for a US number,
  `trestleiq.people.contact.verify` (`phone` and `name`).
- For an ad audience (LinkedIn Matched Audiences, Meta Custom Audiences, Google Customer Match), send
  `X-Treg-Route-Ad-Hashes: true` on `treg.people.email.find`: `_treg.ad_hashes` holds the hit's
  email as each platform's upload hash, at no extra charge.

## When every provider is rate limited

A 429 `provider_rate_limited` from a routed tool means every provider it sent the request to
answered with its rate limit. `tried` lists those, plus any candidate skipped without asking (over
your cost ceiling, or treg's rate window); providers you excluded are not in the plan and not in
`tried`. Retry after `retry_after_s`, or let it ask more providers.

## The cost ceiling

- **A hard ceiling per call:** `X-Treg-Route-Max-Cost: <usd>` refuses a call whose reservation would
  exceed it (402 `route_max_cost`, nothing charged). Where the catalog says the provider accepts a
  ceiling parameter, treg also forwards the remaining ceiling upstream, so a provider that fails
  over to a dearer source cannot settle above it; a refusal from that parameter is a non-2xx and
  costs nothing. For every other provider the header stays a pre-reservation guard. The reservation is the price at the requested size rounded up to the provider's billing block (one billed per 25 results holds a whole block for 5 rows), so catalog price × limit can fall short; when a provider's hold does not fit, `_treg.tried` names the hold and the ceiling left. It applies to
  each request on its own and does not add up across calls. Direct calls have no default; on a
  routed call it also bounds the whole waterfall, $1 by default, and each child receives the
  unspent remainder.
