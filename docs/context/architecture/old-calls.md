---
title: Old calls - call records before a fixed line are read from an operator's ClickHouse
status: built, off until an address is configured
sources:
  - src/treg/application/old_calls.py
  - src/treg/application/old_calls_check.py
  - src/treg/infra/clickhouse.py
  - src/treg/application/call_record_partitions.py
  - src/treg/config.py
  - src/treg/application/call_history.py
  - src/treg/routers/activity.py
  - src/treg/api.py
  - src/treg/application/feedback.py
  - src/treg/application/call_data_erasure.py
  - tests/test_old_calls.py
related:
  - architecture/data-model.md
  - interface/api.md
---

# Old calls

`callrecord` can be given a short life in this database while a team keeps seeing its whole history:
the rows before a line are read from a ClickHouse table that an operator's own job keeps filled.
This repository only reads that table. Without `TREG_OLD_CALLS_URL` there is no line, and every
reader runs the queries it always ran.

## The line

UTC midnight, `TREG_OLD_CALLS_AFTER_DAYS` days ago. A call made at or after it comes only from this
database, an earlier one only from ClickHouse, even while this database still has it: with one owner
per moment nothing is shown twice or lost, and what is read does not change on the day the rows are
dropped. A request computes the line once and passes it on; computed twice across midnight, a day
would belong to neither source. The settings are refused when `TREG_CALLRECORD_RETENTION_DAYS` is on
and keeps fewer days than the line needs.

## The table

`callrecord` in the login's default database, with the columns of the model that
`old_calls.COLUMNS` lists, under the same names. `org_id` 0 and `call_ref` '' stand
for NULL, `tags` is JSON text, `created_at` a `DateTime64(6, 'UTC')`. A call may be stored in several
copies in a `ReplacingMergeTree`; every read uses `FINAL`. An index that begins with
`(org_id, created_at)` serves the lists, and one on `id` and on `call_ref` the single calls.

The login needs `SELECT` on those columns and nothing else, with `readonly = 2`: treg sends its limits
and the settings an exact answer depends on (`clickhouse._SETTINGS`) with each query, which
`readonly = 1` refuses. A server that does not know one of them refuses the query, so nothing is read.

```sql
CREATE USER treg_reader IDENTIFIED BY '...' DEFAULT DATABASE default SETTINGS readonly = 2;
GRANT SELECT(id, org_id, user_email, tool_name, method, path, status_code, created_at, kind, client,
  endpoint_id, provider, credential_tier, cost_estimated_micro, cost_observed_micro,
  cost_charged_micro, duration_ms, response_bytes, params_hash, refused_by, call_ref, budget_dim,
  budget_val, tags, cached, archive_key_hash, archive_content_hash, api_key_id, api_key_name,
  api_key_prefix, served_call_ref, served_content_hash, route_cost_hit, end_user_id)
  ON default.callrecord TO treg_reader;
```

**`request_text`** ([data model](data-model.md), "The request on a call's row") is read only with
`TREG_OLD_CALLS_REQUEST_TEXT=true`, off by default, and only where a read of single calls asks for it
(`request_text=True`), and in the search of `find-call-data`: the lists never read it. Turn it on once the table has the column as `Nullable(String)`, the job copies
it and the login may read it (`GRANT SELECT(request_text)`); until then every such read would fail as
unavailable. NULL and '' differ here and must stay different, so '' does not stand for NULL in this
column. It must be on before `TREG_CALL_STORE_ENDPOINTS` names an endpoint, and stay on after: startup refuses
the first, and nothing can check the second. With it on, `old-calls-check` compares it too, in the calls it looks up one by one.

`TREG_CATALOG_STATS_SOURCE` other than `postgres` also needs `hit`, `outcome`, `verdict` and `routed_fallback`
in the table and the grant. It and `TREG_USAGE_ROLLUP_SOURCE=clickhouse` need a `max_execution_time`
that may be raised to 10 seconds.
Copy `routed_fallback` as `Nullable(Bool)`. Leave it null for older calls so their `call_ref` determines fallback status.

## Rules of a read

- **`application/old_calls.py` is the only reader of a team's calls.** (`application/catalog_stats_clickhouse.py`
  and `application/call_usage_rollup_clickhouse.py` count all teams' calls for two jobs and return none.) Each of its reads takes a `Scope`: the team, when
  it was made, the pins and the end user, none with a default. One function builds every statement and
  puts those filters first, with the meaning of `pinned_tag_predicates` and
  `end_users.call_predicates`. A row of another team in an answer is an error, not a row.
- **A team begins when it was made.** Every read has `Org.created_at` as its lower bound, so a team
  that got a deleted team's id cannot read what that one left, and a team made after the line never
  waits for ClickHouse. Calls never move between teams. The sample
  calls of a demo team are dated just before it, so they are gone from its lists once they are old.
- **Whole or not at all.** An unreachable, slow, busy or failing ClickHouse, and an answer cut off
  half way, raise `OldCallsUnavailable`. The API answers it with 503 and `Retry-After`; nothing turns it
  into a shorter list or a 404.
- **Bounded.** `infra/clickhouse.py` gives a query, its wait included, a few seconds, runs a few at a
  time per process, and limits the rows. One team may hold only some of those places.
  A read over that waits for its turn, first come first served, for a fixed share of its time limit;
  the query gets what is left. Past that share, or when too many of the team's reads wait already, it
  fails as unavailable. So a client's parallel reads are answered, while one team neither takes every
  place nor fills the process with waiting requests. The reads close their own sessions first and
  their callers must hold no database connection and no report slot (`infra.db.get_report_session`),
  so a slow ClickHouse, or the wait for a turn, delays only the requests that need old calls.
- **A full login is waited for.** All processes share one login, whose `max_concurrent_queries_for_user`
  ClickHouse enforces by refusing at once (exception code 202) a query that then never ran. Only that
  refusal is tried again, after short growing pauses, until the read's own time is over; then it fails as
  any other. The query keeps its place in the process meanwhile: given back, more queries would ask a
  ClickHouse that is full, and other teams would wait about as long. A job's query that had no place
  in all of its time is not begun again. `event=clickhouse_no_free_place queries=<n> refusals=<n>`, at
  most one a minute per process, counts those since the last line; seen often, the login's limit is too
  low.
- **Two log lines tell the two failures apart.** `ClickHouse query failed: <kind>` is ClickHouse (or its
  places in this process), one line per query, and is what an operator should alert on.
  `event=old_calls_team_limit reason=too_many_waiting|waited_too_long suppressed=<n>` is one team's own
  limit: at most one a minute per process and reason, `suppressed` counting those not written since the
  last. Neither names a team or a call.
- **An erasure applies at once.** ClickHouse learns of a removal some minutes late, so each read looks
  its calls up in `callrecordremoval` and blanks the same columns. That table has no index on the
  team: it holds only erased calls and deleted teams, and is read only when old calls were returned.
- **A reference carries no date.** The call's first ledger entry gives a window to look in first. An
  entry can be missing, and a queued charge is settled however late, so a miss there is looked for
  everywhere. Of several references only the missed ones are. Only a `reserve` at or after the line proves that a call is not old: it is written
  before the call is made. It verifies nothing. A sponsored reference is never looked for: such a call
  is kept nowhere.
- **An end user is its id here.** SQLite gives a deleted one's id to the next, whose calls then include
  the earlier one's, in this database as in ClickHouse.
- **A pin is a string.** Two stores would read a repeated JSON key, or a number as a tag's value,
  differently; intake refuses both.

## Before the rows are dropped here

`treg-worker admin old-calls-check` reads the newest old calls of random teams (`--teams`, `--limit`) or of
`--org`, from both sides in both list orders and a few one by one, and prints how many are missing,
unexpected, out of order or different by field name, and how many teams have calls from before they
were made, which no reader would find. Demo teams, whose sample calls are such calls, are left out of
that count. It never prints a value of a call. It exits 1
on any difference or failed read.

`TREG_CALLRECORD_RETENTION_DAYS` asks no person. A week is dropped only when the operator's own comparison
found every day of it that has calls equal: the newest row of the day, by `(seen_at, checked_at)`, in the
table `day_check` (`day Date, seen_at, checked_at, replica_rows, clickhouse_rows, result String`) beside
`callrecord` has the `result` exactly `equal`. So has the Monday after the week: a comparison wants calls from just
before its day, so without the week that Monday could never be compared again. Any other word, no row, or no answer keeps the week
(`call_record_partitions._uncompared`). The login of the job that runs `usage rollup` needs `SELECT` on it.

The background jobs that look back at calls read this database only, but for `catalog stats` where
`TREG_CATALOG_STATS_SOURCE` is `clickhouse`, `usage rollup` where `TREG_USAGE_ROLLUP_SOURCE` is, and the
history of a new source in `showcase activity`. They have to follow old calls to
ClickHouse before `TREG_CALLRECORD_RETENTION_DAYS` drops them.

Alembic `0169` leaves the calls it does not copy in `callrecord_legacy`, where no reader looks. It
refuses unless the copy begins a whole day before the line, since ids and times do not rise in the same
order and the calls between would be shown by neither side ([deploy](../ops/deploy.md), "Swapping the
call record table"). The same erasure gap opens then, not only with retention.

## Readers

- **`GET /activity`** asks for as many old rows as the page lacks. When they cannot be read it still
  answers: the rows from the line on, `old_records` with the sentence to show, and a `next` that
  starts at the line (or repeats the cursor already past it), so the history never looks finished.
  Server runs older than the line wait with the calls: shown first, the cursor would skip the calls
  between them.
- **`GET /calls`** is ordered by id, and a row is written some time after its `created_at`, so near the
  line an old call can have a higher id than a recent one. A write held up for more than an hour could
  leave an old call out of a page. A bad parameter is a 422 even while the reports are full. ClickHouse is asked unless the page is full
  of calls made an hour or more after the line, or `days` or the end user's window starts at or after
  it. It is asked after the report session ended.
- **`GET /calls/{id}/result`** and **`GET /calls/{call_ref}`** look here from the line on, then there.
  A reference that is nowhere is a 404 only when ClickHouse said so; while it cannot, it is a 503,
  also for a call whose row is not written yet and that has no `reserve` entry. The children of a
  routed call are read from both sides when its run can have begun before the line.
- **`GET /runs`** takes the local runs its page lacks from there; server runs (`RunRecord`) have no line.
- **`/reviews`, `/marks` and `/feedback`** can name an old call: its endpoint, a routed call's answering
  attempt and whether a named reference is the team's are read from there. The allowance is
  checked first, given back while ClickHouse answers and spent with the row that is saved, so no
  connection is held and a 503 spends nothing.
- **`find-call-data` and `erase-call-data`** ([archive](archive.md), "Erasing specific call data"): the
  first walks all of a team's old calls, the second finds the named calls, their parents and the
  children of both on either side. They are the readers that keep this database's
  rows from before the line: an erasure must reach every copy, and error evidence is only here.
