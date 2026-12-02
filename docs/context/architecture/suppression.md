---
title: People opt-out list - the request check
status: shipped
sources:
  - src/treg/domain/suppression/__init__.py
  - src/treg/application/suppression.py
  - src/treg/application/call/suppression.py
  - src/treg/routers/suppression.py
  - src/treg/alembic/versions/0145_peoplesuppression.py
  - src/treg/application/call/service.py
  - src/treg/application/call/route.py
  - src/treg/application/call/types.py
  - src/treg/application/hub/runner.py
  - src/treg/application/hub/health.py
  - src/treg/routers/call.py
  - tests/test_suppression_domain.py
  - tests/test_suppression_staff.py
  - tests/test_suppression_call.py
related:
  - architecture/proxy-model.md
  - architecture/catalog-schema.md
  - architecture/hub.md
---

# People opt-out list

A person who asked not to be looked up is refused on the people tools. The switch is
`TREG_SUPPRESSION_ENABLED`; it is off by default, and off means no change at all. The check reads
**what is asked**. It does not check what comes back (see "Not yet").

## What is stored

One `PeopleSuppression` row per identifier: an email, a phone or a LinkedIn slug. The row holds only
an HMAC digest of the normalized identifier (an email lowercase without its `+tag`, and on Gmail
without dots and with `googlemail.com` read as `gmail.com`; a phone's last ten digits; a LinkedIn
slug lowercase without a leading `@`), keyed by `TREG_SUPPRESSION_KEY`, never the identifier.
The key is used for nothing else and must never change: a changed key makes every stored digest
stop matching, which empties the list in practice. Only `application/suppression.py` writes the
table, through the staff routes `/admin/suppression*` (add, check, list, remove). The pure rules
(normalize, digest, find identifiers in a request) are in `domain/suppression`.

## In memory, and failing closed

Each worker holds the digests in memory and reloads them every `suppression_refresh_s` (60 s). The
list is checked with no database read on the call path. Fail closed: with the switch on, a people
tool refuses 503 `suppression_unavailable` when the list is not loaded, when no reload has
succeeded for three intervals plus the read timeout, or when `TREG_SUPPRESSION_KEY` is unset.

## Which calls are checked

- A catalog row with `people_data: true` (the label, [catalog-schema](catalog-schema.md)), on every
  key, treg's or the team's own.
- An own tool or a full-URL call is matched to the vendor's catalog row by host and path; that
  row's label decides. Removal and data-subject-request rows are labelled `false`, so they are
  never blocked. A path that matches no row on a people vendor host is checked. An unknown host is
  not checked. Legacy base URLs of a vendor count as that vendor.
- A routed call (`treg.<capability>`) is checked twice: its own request against the routed row's
  label before any child is tried, then each child on its own row. Hub steps and the route-verify
  child are ordinary calls, so each is checked as itself. An idempotent replay of a catalog tool is
  checked again.
- Other tools are never refused. A listed identifier in their query or path only sets
  `optout_seen: true` on the `tool_called` event (tool id, never the identifier).

## What is read

What is sent: the query values and the path, the caller's and those of the resolved upstream URL (a
tool's base URL may hold part of the row's path or a query of its own), and the body (JSON walked, a
form decoded, otherwise text). A query or form pair whose raw text holds a `+` is read twice, as a
space and as a literal `+` (`jane+work@acme.com`). Because a `+` before an address may be a space,
an email whose local part holds a `+` is also read from after each `+` (`find+jane.doe+work@acme.com`
is read as `jane.doe+work@acme.com` and `work@acme.com` too). A repeated JSON key keeps every value. Any value that is
itself JSON (a query parameter holding a search query, a JSON string inside a JSON body) is walked
the same way, its keys added to the field path, up to three levels deep; text that is not JSON has
its JSON escapes (`\u002e`, `\/`) undone first. A body is decoded by its byte order mark (UTF-8,
UTF-16 or UTF-32), else as UTF-8. Emails, phones and LinkedIn profile paths (`linkedin.com/in/`,
`linkedin.com/mwlite/in/`, or `/in/<slug>` starting a value or a word) are found in any value. A
bare value is read as a LinkedIn slug only on a checked row, and only under a LinkedIn identity
field; there `@handle`, a profile path without its leading `/` (`in/jane-doe`), a slug followed by
a query or fragment (`jane-doe?trk=x`), and a list split on `,`, `;`, `|` or whitespace are read too. The identity fields are: a name with `linkedin` in it, a
name in `SLUG_WORDS` (`identifier`, `publicIdentifier`, `profileIdentifier`, `profile`, `profileUrl`,
`profileUrlOrUrn`, `username`, `handle`, `urn`, `slug`; compared lowercase without `-` and `_`, on
every segment of a JSON key path, so `profileIdentifier.value` counts), a field the endpoint's
routing adapter fills from `linkedin_url` or `linkedin_handle`, or a path segment the row's path
template names that way (`/collect/{identifier}`). Off a checked row, only a `linkedin` name counts.
Only an exact digest match refuses. A whole-number JSON float is read as an integer. A request larger than
`INLINE_SCAN_MAX` (64 KiB) is scanned in a thread, and the call commits its session first so it
holds no database connection while the scan runs.

A body over `suppression_request_max_bytes` (8 MiB by default) is refused 413
`suppression_body_too_large`, and the message names the configured limit. The check reads no more
than that. A call with an `Idempotency-Key` reads its body for the label's fingerprint before the
target is resolved: when the target is a catalog id, `<provider>/<path>` or a full URL, the check
knows the row then, and that read is the same bounded read, refused before the label is claimed. A
compressed body is refused 415 `suppression_body_compressed`. So is a body that has no byte order mark
and is not valid UTF-8, or holds a NUL byte (UTF-16 or UTF-32 sent without a mark): treg cannot
read its identifiers, so it is never sent. A listed person is refused 451 `opted_out`. On a catalog, own-tool or routed call all four come before any
hold, token refresh, archive serve or provider call: nothing is charged, the provider is not
called, and the member's daily call slot is given back. A hub run has already taken its price hold
when a step is refused; the stop releases it, so nothing is charged there either.

## A refused request leaves no trace of the person

treg's own records of a refused call: the callrecord path is the provider origin only, with no
`params_hash` and no `error_request`, and a catalog or own-tool refusal emits no call event. A
refused routed call still emits its one call event, with the identity and output left empty. A hub
steps run stopped on these kinds keeps no inputs and no step `error` in its trace, and does not
count against the maker's tool health, run log, reliability or sales numbers. A step marked
`allow_fail` does not stop the run: the run goes on, can end `ok`, and keeps its inputs like any
other run.

## Known limits

- Python `re` with bounded patterns and timing tests, not RE2.
- Phones are keyed by their last 10 digits, not by E.164. A number shorter than 10 digits written
  with and without its country code gets two keys (`+65 6123 4567` and `61234567`), so only the
  spelling that was listed matches. A number followed by extension digits (`415 555 0123 12`) is
  read as a longer number and missed.
- An email whose local part holds a `+` is also read from after each `+`, so `bob+jane@acme.com`
  is refused when `jane@acme.com` is listed.
- A numeric value of 7 to 15 digits is read as a phone. It refuses only if it equals a listed
  number.
- A team's own tool called by name (`<tool>/<path>`) with an `Idempotency-Key` has its whole body
  read for the label before the check knows its row, so an over-limit body is read in full and then
  refused 413. A same-named own tool shadowing a people catalog id gets that row's size rule on the
  label's read.

## Not yet

- **A lookup by name is never refused.** Only an email, a phone or a LinkedIn slug is matched. A
  find by name and company or domain (the main input of the email and phone finders) goes through
  for a listed person, and its answer is returned.
- **The answer is not checked.** In a chain (a hub recipe, a routed find, or an agent calling one
  tool after another) a first answer that lists a person, such as the employees of a company, still
  reaches the caller; a later lookup is refused only when it names that person's email, phone or
  LinkedIn slug. The answer check closes this.
- **Route-verify knows and still answers.** When a find's answer carries a listed email, the
  verification child is refused, but the find's answer is still returned 200 with
  `_treg.verification.reason: not_allowed`.
- Hashed identifiers (such as an email hash sent to an audience endpoint) are not matched.
- An email in an SQL or LIKE string is read without its quotes and leading `%`, but a pattern
  that changes the address itself (`jane.d%@acme.com`, `_ane.doe@acme.com`) is not matched.
- A LinkedIn member URN (`urn:li:...`) is not read as a slug; only the public profile handle is.
- Identifiers in request headers and in JSON keys (not values) are not read. What treg adds itself is
  not read either: the injected credential, the ceiling parameter and the provider's fixed headers.
- Archive answers, saved results and async results are not checked.
- An own-tool or full-URL replay is not checked again, and neither is a hub tool's replay.
- An unknown host is not checked.
- A hub script gets the 451 as data and its run keeps its inputs. Any caller can learn that a person
  is opted out from a 451 anyway, and a maker sees every run's inputs by design.
