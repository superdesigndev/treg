---
title: Route rules - a published provider order per segment of a routed capability
status: building
sources:
  - src/treg/domain/catalog/routing/rules.py
  - src/treg/application/call/route_rules.py
  - src/treg/application/call/route.py
  - src/treg/call_variant.py
  - src/treg/routers/sponsored_forward.py
  - src/treg/routers/call_request.py
  - src/treg/application/call_events.py
  - src/treg/domain/catalog/routing/segments.py
  - src/treg/domain/catalog/routing/segment_lookup.py
  - src/treg/application/call/segment_lookup.py
  - src/treg/application/call/service.py
  - src/treg/application/call/types.py
  - src/treg/infra/upstream/relay.py
  - src/treg/infra/kv.py
  - src/treg/config.py
  - src/treg/models.py
  - src/treg/alembic/versions/0096_route_rule_version.py
  - tests/test_route_rules.py
related:
  - architecture/catalog.md
  - architecture/call-events.md
  - architecture/org-flow-control.md
---

# Route rules - a published provider order per segment of a routed capability

A routed call's default provider order comes from its contract (`prefer`,
`prefer_by_domain_suffix` in [catalog.md](catalog.md)); an order for one kind of request is a route
rule, since contracts no longer carry `prefer_when`. Route rules add one more source an
operator changes without a deploy: a rule set published to the shared Redis store, read by every
worker. A rule says which providers a routed capability asks first for one segment of its calls.
Every other candidate still follows in the contract's order, and the waterfall falls through to
them as before, unless the rule sets `max_hops` (below). Like the contract's `prefer`, it never lifts a provider that cannot
express a filter the caller sent ([catalog.md](catalog.md), ranking).

## Where it applies

`build_plan` (`application/call/route.py`) looks up a rule only when the caller sent no
`X-Treg-Route-Prefer`; the header still replaces everything. The rule's `order` goes first, then
the contract's own default order without the providers already named. Credential tier still
sorts before any order: a team's own key is asked first whatever a rule says.

A rule orders; it does not keep a failing provider in the plan. Short-window child health
([catalog.md](catalog.md), "Child guards") still drops a treg-key child failing right now, and asks
a slow one after the healthy ones of its tier, whatever position a rule gave it.

The segment is what the call event records for the call, computed by the same function
(`call_events.segment`): `input_type` (the identity variant, `domain+full_name`), and the
`input_meta` keys `tld` and `domain_class`, plus any contract filter declared
`analytics: value`, plus the categories of the contract's segment set (`people.search`:
`title_class`, `title_function`, `title_seniority`, `title_lang`, `has_country`, `country_iso2`,
`limit_bucket` and the rest, [call-events.md](call-events.md) "Request segments"). A rule is evaluated on exactly the values analysis groups calls by, so a
measured segment and a routed segment cannot disagree. `tld` is the last label of the company
domain, so a French company on `.com` is not matched, as with `prefer_by_domain_suffix`.

A segment lookup table maps a key the request carries to segment fields. Today's key kind is
`company_domain`: the first 64 bits of a company domain's call-event key (HMAC under
`TREG_CALL_EVENTS_HMAC_SECRET`), mapped to `company_country` (ISO2), `company_industry` (a sector
word, `software_it`) and `company_size` (`1-10` to `5001+`), or `unknown` for a company the table
lacks. The table names its own fields and their values, so a new value needs no treg release;
treg records only the fields `segment_lookup.KINDS` lists for the kind and ignores the rest.
treg-internal builds the company table from stored `companies.enrich` answers. A lookup is a binary
search in memory, and no domain is stored.

With `TREG_SEGMENT_LOOKUP_ENABLED` (off by default; it refuses to start without the HMAC secret,
which must equal the builder's) each worker loads the tables the treg-internal admin publishes to
the kv Redis: per key kind, base64 of the table under `treg:segment-lookup:v1:<kind>:table:<sha256>`,
then the pointer `treg:segment-lookup:v1:<kind>:meta` naming that digest. A worker loads them before
serving and re-reads the pointers every `segment_lookup_refresh_s` on a connection of its own,
downloading only a new table; a failed read keeps the last table, and a read that finds no pointer
drops it (a withdrawal; the next publication may restart at version 1). Nothing on the call path
waits on Redis.

Once a company table is loaded, a company domain's segment also records its fields, so a rule can
send one country's or industry's calls to its own order; a worker without the table records none,
so its calls keep the default order. A routed parent's event records the lookup fields its router
decided on, not a later lookup.

When several rules match, the one matching the most keys wins, then the earliest listed.

## Stopping after `max_hops` providers

A rule may also say how many providers a call may ask: `max_hops`, a whole number from 1 to 50.
Once that many distinct providers have been asked for the call, the walk asks no new provider and
ends as it ends when the candidates run out: the best answer kept so far, else the normal miss
(`200`, `outcome: miss`) or, when every provider asked failed, `route_failed` (also when an asked
provider's account was out, which `tried` shows as skipped: never `route_max_cost`, which a
caller's ceiling alone causes). Nothing past the cap appears in `tried`. Without `max_hops` the
rule only reorders.

A hop is a provider the call actually asked (`route._asked`), whatever the outcome (hit, miss,
error, timeout, the provider's 429): the transport began writing its request (`dispatched`, the
relay's `ON_WRITE`), its archived answer was served, or an overflow aggregator relayed the
provider's own answer (served, or the provider's refusal or empty account; the aggregator's own
refusal is not a hop).
So:

- A candidate dropped from the plan (no credential, cannot serve the input variant, paused,
  failing health) is never a hop; neither is one refused before its request left (cost ceiling,
  treg's rate window, allowance, policy, the relay's address check), nor one whose request never
  got a connection (a pool timeout, a refused connect).
- A provider counts once per call: another of its endpoints, an async poll, a direct attempt and
  the overflow after it, or a retry of it is not a new hop, and still runs after the cap.
- A team's own key sorts first whatever the rule says, and its provider counts like any other.
  `X-Treg-Route-Quality` and `X-Treg-Route-Decisive` reorder within each credential band (own
  key, keyless free, treg's paid key), so they never put a paid row ahead of the team's key or a
  free one.
- `X-Treg-Route-Prefer` replaces the rule and with it the cap. Quality and Decisive reorder inside
  the cap. Checks run by `X-Treg-Route-Verify` and the other follow-up lookups are not walk
  candidates and do not count.
- The walk's other stops still apply: the first good answer, the weak-answer bound of
  `fill_limit_when` and min-results, and the cost ceiling. A provider's 4xx stays
  `route_caller_fault` when no free-on-failure candidate within the cap is left to retry.

## Route variants

A caller may name the published order it wants: the route variant `pro` or `flash`, written
after the endpoint id (`/call/treg.people.email.find:pro`, the MCP `call` tool's `endpoint_id` the
same way, `treg call treg.people.email.find:pro`) or sent as the header `X-Treg-Route: pro`.
`pro` is the default (`call_variant.DEFAULT_ROUTE`): a
paid call that names no variant runs it, as if it sent `X-Treg-Route: pro` (`route._default_route`).
`flash` names the rules without a variant (`call_variant.BASE_ROUTE`): `:flash` runs them, and so
does a free call (`:free`, `X-Treg-Route: free`), which names no variant and does not get the
default's, since its check could not run there. Nor does a routed call's own follow-up lookup
(`X-Treg-Route-Upgrade`, a check, a name lookup): the call it serves runs the checks, once per
value. A call that names no variant and sends
`X-Treg-Route-Prefer` runs its own order and gets no Pro check either, so it is billed for none
it did not ask for. `max` was `pro`'s old name: as a
suffix or header it is refused like any unknown variant. The `/call/` middleware and the MCP
tools turn the suffix into the header before the call goes on ([policy-extensions](policy-extensions.md),
"Forwarding"); a suffix and a different header together are the 400 `route_variant_conflict`, and
any other header value but `free` ("Free only", below) is a 400 on a routed call. treg computes no variant order itself: its orders are rules the operator
publishes with `variant` set, in the same set and version as the default rules.

- The plan looks for a rule among the asked variant's rules only, most specific first as above.
  When none matches the segment, the default rules order the call, as if no variant were asked.
- A variant rule's `order` and `max_hops` act as a default rule's do; `X-Treg-Route-Prefer` still
  replaces them.
- A variant rule's `verify` runs the contract's check as `X-Treg-Route-Verify` with that value
  would (`_variant_verify`), when the caller sent no `X-Treg-Route-Verify` of its own and the walk
  is on. A caller's header wins, except that `true` keeps a rule's `strict`: it asks for the same
  check and names no bar. The caller's `strict` is a bar of its own (only a `reject` word is a miss)
  and replaces the rule's, `name` is another check, and `false` runs none. The check bills as that header's check does. One difference: a rule's `strict` passes a
  hit only on a word in the contract's `check.accept` where it lists one (an email: `valid`), so a
  completed `catch_all`, `risky` or `unknown` is a miss there too and the walk goes on, within the
  header's bounds; no passing hit is a miss. A check that could not run or is still pending keeps
  the hit, as under the header. The same verdict rule applies to a replacement found by
  `X-Treg-Route-Upgrade`. A rejected replacement leaves the first answer in place.
- A phone name check treats a ten-digit US national number and its +1 spelling as the same
  number throughout the walk. A live line check still requires an explicit country code.
- The answer of every routed call carries `X-Treg-Route-Variant`: the variant whose rule ordered
  the call (asked, or the default's), else `flash`, the rules without a variant (a free call, no
  rule of the variant matched, or `X-Treg-Route-Prefer` replaced it). A routed call that fails after its plan was
  made (`route_failed`, `route_caller_fault`, a refusal of the plan) carries it too, as does the MCP
  receipt's `route_variant`; one refused before routing does not. The parent's event records `route_variant` (asked, or the default's, then
  with `route_variant_default: true`) and, when its rules did not order the call,
  `route_variant_fallback`: `default`, or `header` under `X-Treg-Route-Prefer`.

- Where the capability has a published rule of the default variant (`route_rules.default_text`),
  `GET /catalog/endpoints/<id>` adds `endpoint.route_default` (`variant`, `note`) and a hint that a
  call with no suffix runs Pro, the MCP `catalog_get` that hint, and `treg catalog get` a
  `call_note` line under `call` (not while `call` is the sponsored `:free` one, which runs no check).
- The catalog offers every route variant but `call_variant.DEFAULT_ROUTE` (today `:flash`) on a
  routed endpoint whose capability has a published rule of that variant or of the default
  (`route_rules.offered`; with neither, both run the rules without a variant):
  `GET /catalog/endpoints/<id>` adds `endpoint.route_variants.<variant>` with its `call_template`,
  a `note` and a hint, the MCP `catalog_get` the hint (naming the receipt's
  `route_variant`), and `treg catalog get` a verbatim `call_<variant>` line with
  `call_<variant>_note` (the server's `note`, so a CLI of another version names the right default).
- `llms.txt`, `skill.md` and `routing.md` say it too, for an agent that calls from a document alone:
  the id with no suffix runs Pro, and `:flash` picks the other. They are static, so they name kinds
  of tools and never what a rule covers, and split the two on whether someone acts on the answer:
  "bulk" reads as "a long list" and sends lists about to be emailed to Flash.
- Every note and hint is written from the capability's published `pro` rules
  (`route_rules.offer_text`), since what they add is what tells the variants apart. The Flash note
  says it is the same lookup tuned for price, without the check (or with cheaper providers first;
  where a published `flash` rule runs a check of its own, checked only on some inputs), and when to
  use it. The Pro `note` (`call_variant.route_note`) is one line: what the
  capability's users ask for (`_PRO_GETS`: "a verified work email (only addresses the check calls
  valid)", "the person's own number") for the input types its pro rules cover whole ("on the inputs
  its rules cover" when a rule is narrower), and when to use it. "Verified" only when every pro rule
  drops what the check rejects (`strict`, `name`); `verify: true` checks and still returns an
  invalid answer, so it reads as "most likely to be right". The hints add `route_details`: the check
  those rules run (from `verify` and `max_hops`, with what happens when it cannot run) or the
  provider order, that other inputs run Flash unchecked, and billing. An offered variant's hint
  also says what a call with no suffix runs. The `call_template` itself stays the default call.
  Off, unread or disabled rules offer and describe nothing.
- A search page says the same in one short line per route, so an agent picks the route before it
  opens the entry (`route_rules.search_notes`, `call_variant.search_line`, from the same pro
  rules). Each routed row of `GET /catalog/search` carries `route_default` and
  `route_variants.<variant>`, each with only that line as its `note`, no template or hint. The CLI
  page prints a `routes` table (`id`, `runs`: the bare id, then `<id>:flash`) after one
  `routes_note`, and each MCP `catalog_search` row carries `routes` (`{endpoint_id: line}`) with
  `routes_note` on the page. The Pro line names what it gets ("a verified work email" only where
  every pro rule drops what the check rejects), for the input types its pro rules cover whole ("on
  some inputs" when a rule is narrower), and when it is worth it (`_PRO_WHEN`: "before you send",
  "numbers you will call"). The Flash line says it is the same lookup tuned for price, without the
  check (or with cheaper providers first, or checked only on some inputs), "for bulk or
  exploring"; it never promises a call costs less, since the rules order providers, not prices.
  `routes_note` says the bare id runs Pro only when every row offering `:flash` has a Pro line; a
  row whose rules set only Flash runs the base rules bare. A free page (`free`, `--free`) names no
  route, since a `:free` call runs the rules without a variant.

## Free only

`X-Treg-Route: free` (what `:free` becomes on an endpoint priced at $0, [policy-extensions](policy-extensions.md),
"Forwarding") is a promise that the call charges nothing, not an order. It sets the cost ceiling to 0 over any
`X-Treg-Route-Max-Cost`, because a row priced at $0 can still be billed by an overflow aggregator: such a call is
the 402 `route_max_cost` instead. A routed call asks only its children priced at $0. The ceiling alone would not do:
a team's own key counts as $0 to treg and would spend the team's credit at a paid provider. When none of them can
serve the request, the refusal says to call without `:free`. Published rules order it as a default call.

## Publication contract

The private admin publishes; this reader consumes. Key `treg:route-rules:v1`, the complete
envelope:

```json
{
  "version": 3,
  "config": {
    "schema_version": 1,
    "enabled": true,
    "rules": [
      {"id": "find-fr", "capability": "people.email.find", "match": {"tld": "fr"},
       "order": ["provider-a", "provider-b"], "max_hops": 5,
       "reason": "optional, at most 500 characters"},
      {"id": "find-fr-pro", "capability": "people.email.find", "match": {"tld": "fr"},
       "order": ["provider-b", "provider-a"], "variant": "pro", "verify": "strict"}
    ]
  }
}
```

- `id`, `capability` and providers are lowercase names; ids are unique; `order` lists distinct
  providers; `match` maps segment keys to non-empty exact strings. No wildcards or negation.
  `max_hops` is optional, an integer from 1 to 50 (a boolean, float or string is refused).
- `variant` is optional: `pro` or `flash`. A rule with one is used only by calls that ask
  for that route variant ("Route variants", below); a rule without one is the default order.
  `max`, `pro`'s old name, is read as `pro`, so a set published before the rename keeps working.
  `verify` is optional: `true`, `strict` or `name`, the `X-Treg-Route-Verify` value the rule
  applies, only on a rule with a `variant` (a default call never runs a rule's check), and only
  where the contract has that check (`check`; `strict` also needs its `reject`;
  `name` needs `check_name`).
- At most 50 rules per capability and variant, 200 in all, 256 KB.
- `enabled: false` publishes "no rules" as a version, the kill switch.
- On read, every rule must be able to take effect: it names a routed contract; segment keys and
  values that contract's calls can record (`call_events.segment_checks`, built on the same
  `segment` the event uses: `input_type` a variant some call is recorded as, so one an earlier
  variant always shadows is refused; `domain_class` one of its four words; a segment-set key a word
  of its vocabulary (`title_class: ceo` is refused); `tld` a lower-cased last
  label, an internationalized one in its own script; no `tld` for a capability with no domain or
  email in its identity); and providers among its routed endpoint's children whose adapter accepts
  the widest call recorded as the matched variant, after the contract's derivations (a
  name-and-domain call may also carry a LinkedIn URL, so a LinkedIn finder can serve it; a
  name-and-domain finder cannot serve a `linkedin_url` rule). Unknown fields, duplicate keys and
  wrong types are rejected.

| Refresh result | Plan behavior |
| --- | --- |
| Healthy missing key | No rules. |
| Valid set at a higher version | Replaces the snapshot. |
| Redis unavailable, timeout or a read that raises | Keep the last valid snapshot; none means no rules. |
| Invalid JSON, schema or a rule the catalog does not serve | Keep the last valid snapshot. |
| Lower version, or different content at the same version | Keep the last valid snapshot. |

Unlike [org admission](org-flow-control.md), a failure keeps the last rules instead of bypassing
them: a rule orders candidates and, with `max_hops`, bounds how many are asked, so a stale one
costs ordering or coverage, never correctness.

## Reading

```sh
TREG_ROUTE_RULES_ENABLED=false   # default: the YAML order, no Redis read
TREG_ROUTE_RULES_REFRESH_S=30    # 1-300
# Enabling requires a Redis TREG_KV_URL, the same database the publisher writes.
```

With the flag off a plan computes no segment and reads nothing. One snapshot per worker. A plan
never waits for Redis: it uses the snapshot the worker holds, and
the first plan past the refresh interval starts one background read bounded at 200 ms, which
concurrent plans share. A cold worker plans in the YAML order until that first read lands. An
unchanged value (and catalog) is not parsed or checked again. Events: `route_rules_version_observed` when a worker adopts a
version, and `route_rules_config_unavailable` (rate-limited, with `suppressed_since_last_log`) when
it keeps the previous one. They never carry rule content.

## What each call records

Every routed parent that reached a plan carries these separate facts in its event's `input_meta`
(one refused before planning, a 422 for a header the contract does not support, carries none)
([call-events.md](call-events.md)); its children do not, analysis joins them by `parent_ref`:

- `route_order`: which order the first provider actually reached came from: `header`
  (`X-Treg-Route-Prefer`), `default` (the contract's own order would have called it then too),
  `rule`, or `quality` (`X-Treg-Route-Quality` moved it). Absent when no provider was reached,
  whatever the header or rule.
- `route_retry_order`: the same for the first later call the contract's own order would not have
  made next: `rule`, or `quality` (`X-Treg-Route-Quality`, or `X-Treg-Route-Decisive` ordering the
  providers left after an undecided answer). Absent when every later call is the one the contract's
  order would have made, with the rule on or off.

Both are judged attempt by attempt against the providers actually reached. A child has reached
its provider only when its request passed every local check and left, or when that provider's
archived answer was served (`CallContext.reached_provider`). The relay signals the send through
its `ON_SEND` context variable, called after its own address check and credential binding and
immediately before `client.send`; the service sets it around the relay call. A refusal anywhere
before that (cost ceiling, allowance, rate limit, the team's policy or tool access, money
admission, the relay's address check) does not count, whatever its error kind. Each order is read from its
first candidate not yet passed over, and every earlier attempt counts as passed over, reached or
not. So a rule whose pick was refused, skipped, excluded or already first is `default`.
- `route_rules_version`: the published set this worker held, whether or not a rule matched; `0`
  when a read found none published. Absent when the feature is off or the worker has not read yet,
  so "no rule under version 8" and "not read" stay distinct.
- `route_rule`: the id of the rule that matched, even when a header or quality ordering overrode it.
- `route_max_hops`: the matched rule's `max_hops`, when it applied to the call (not under
  `X-Treg-Route-Prefer`).
- `route_stop`: `max_hops` when the cap left a candidate unasked and the walk then ran out of
  candidates; absent when it ended on an answer or another bound, even after the cap skipped one.
  The caller sees the same as `stopped_at_max_hops` (the cap) in the answer's `_treg` on a hit or
  a miss, and in the `route_failed` error.

## Storage

`routeruleversion` holds every saved rule set: `version` (the primary key), the complete
`config`, `reason`, `created_by`, `review_status` (`draft`, `approved`, `rejected`) with its
reviewer, time and note, and `publish_status` (`unpublished`, `pending`, `published`, `failed`)
with its publisher and time. A check constraint refuses publishing a version that is not
approved. The private admin is the table's only writer; the call path never reads it. A revert
saves an earlier `config` as a new version.

Disabling is a publication of `enabled: false`, or `TREG_ROUTE_RULES_ENABLED=false` through a
normal deploy. Restore the published key from the table's latest published version before
re-enabling after Redis data loss; a worker cannot tell an older valid backup from the current set.
