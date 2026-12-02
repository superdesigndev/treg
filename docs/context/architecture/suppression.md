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
`TREG_SUPPRESSION_ENABLED`; it is off by default, and off means no change at all. PR A of the work
checks **what is asked**. It does not check what comes back (see "Not yet").

## What is stored

One `PeopleSuppression` row per identifier: an email, a phone or a LinkedIn slug. The row holds only
an HMAC digest of the normalized identifier, keyed by `TREG_SUPPRESSION_KEY`, never the identifier.
The key is used for nothing else and must never change: a changed key makes every stored digest
stop matching, which empties the list in practice. Only `application/suppression.py` writes the
table, through the staff routes `/admin/suppression*` (add, check, list, remove). The pure rules
(normalize, digest, find identifiers in a request) are in `domain/suppression`.

## In memory, and failing closed

Each worker holds the digests in memory and reloads them every `suppression_refresh_s` (60 s). The
list is checked with no database read on the call path. Fail closed: with the switch on, a people
tool refuses 503 `suppression_unavailable` when the list is not loaded, or when no reload has
succeeded for three intervals plus the read timeout.

## Which calls are checked

- A catalog row with `people_data: true` (the label, [catalog-schema](catalog-schema.md)), on every
  key, treg's or the team's own.
- An own tool or a full-URL call is matched to the vendor's catalog row by host and path; that
  row's label decides. Removal and data-subject-request rows are labelled `false`, so they are
  never blocked. A path that matches no row on a people vendor host is checked. An unknown host is
  not checked. Legacy base URLs of a vendor count as that vendor.
- A routed call is checked on each child row. Hub steps and the route-verify child are ordinary
  calls, so each is checked as itself. An idempotent replay of a catalog tool is checked again.
- Other tools are never refused. A listed identifier in their query or path only sets
  `optout_seen: true` on the `tool_called` event (tool id, never the identifier).

## What is read

The query, the path and the body (JSON walked, a form decoded, otherwise text). A body over
`suppression_request_max_bytes` (8 MiB) is refused 413 `suppression_body_too_large`, read with a
bounded read. A compressed body is refused 415 `suppression_body_compressed`. A listed person is
refused 451 `opted_out`. All four come before any hold, token refresh, archive serve or provider
call: nothing is charged and the provider is not called. A refused call still takes the member's
daily call slot.

## A refused request leaves no trace of the person

The callrecord path is the provider origin only, with no `params_hash`, no call event and no
`error_request`. A hub steps run stopped on these kinds keeps no inputs and does not count against
the maker's tool health, run log, reliability or sales numbers.

## Known limits

- Python `re` with bounded patterns and timing tests, not RE2.
- Phones are keyed by their last 10 digits, not by E.164.
- A numeric value of 7 to 15 digits is read as a phone. It refuses only if it equals a listed
  number.

## Not yet

- **The answer is not checked.** In a chain (a hub recipe, a routed find, or an agent calling one
  tool after another) a first answer that lists a person, such as the employees of a company, still
  reaches the caller; the next lookup of that person is refused. The answer check closes this.
- Archive answers, saved results and async results are not checked.
- An own-tool or full-URL replay is not checked again.
- An unknown host is not checked.
- A hub script gets the 451 as data and its run keeps its inputs. Any caller can learn that a person
  is opted out from a 451 anyway, and a maker sees every run's inputs by design.
