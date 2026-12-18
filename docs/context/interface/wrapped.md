---
title: Treg Wrapped - usage reports, savings and anonymous wall cards
status: built
sources:
  - src/treg/application/wrapped.py
  - src/treg/application/call_usage_rollup.py
  - src/treg/application/key_spend_rollup.py
  - src/treg/catalog/provider_plans.json
  - src/treg/routers/orgs.py
  - src/treg/routers/web.py
  - src/treg/bootstrap.py
  - src/treg/models.py
  - src/treg/domain/governance/teams.py
  - src/treg/alembic/versions/0160_wrapped_shares.py
  - src/treg/web/wrapped.html
  - tests/test_wrapped.py
  - tests/test_wrapped_delete_race_postgres.py
related:
  - architecture/data-model.md
  - architecture/money.md
  - architecture/multi-tenancy.md
  - architecture/showcase.md
  - interface/dashboard.md
---

# Treg Wrapped

## Who counts

Owners and admins can request team totals. Everyone else gets `scope=me`.
Within the team a call counts once if its `user_email` matches the login or its
`api_key_id` belongs to that login through `ApiKey.membership_id` and `Membership.user_id`.
Agent memberships have their own identity. A key's `created_by` can name the admin who
rotated it, so creating an agent never assigns its usage to that person. Detached keys
without a matching email count only for the team. Server runs have only email attribution.

## How all-time totals are assembled

`_fetch_wrapped_raw` uses one read snapshot so a worker advancing its cursor cannot move
a row between reads. Each rollup is used after its own `caught_up_at` is set.

- `CallUsageDay.calls` grouped by UTC day, kind and client supplies calls, local runs,
  client totals, streaks and daily rhythms. Add `CallRecord` before `CallUsageCursor.history_from`
  and, within that history, after `cursor_id`. For personal reports filter by email and
  add only different-email rows on owned keys. The day table has no key ID.
- Team spend includes every key and the unattributed bucket in `ApiKeySpendDay.spent_micro`.
  Add ledger settlements before `ApiKeySpendCursor.history_from` and strictly after
  `(watermark_at, watermark_id)`. The ledger stores charges as negatives. Grants and
  top-ups use their own ledger indexes. Settlement counts can exceed calls.
- A missing or unfinished cursor uses the matching live aggregate. One grouped audit
  query supplies hours, provider, endpoint, tier, hit, byte and routing metrics, per-call
  prices and personal spend. The usage worker stores tool names without provider or
  tier and the spend worker groups settlements, so neither can reproduce those metrics.
  First call and first week use separate probes. Server runs come from `RunRecord`.

The live queries are team-scoped and can still read a busy team's history. The report
cache and singleflight limit repeated work. A semaphore, PostgreSQL statement timeout,
overall deadline and grouped result limit bound misses. A limit returns a retryable error
without caching a partial report.

## Prices and shares

Wrapped maintainers own `provider_plans.json`. Check each source monthly and update
`verified_date` only after checking the price and billing terms. A price and its billing note are excluded
if the verification date is missing, in the future or more than 90 days old. The report
shows the oldest included verification and the number excluded for staleness.
Frozen links reflect the prices at report time.

`application/wrapped.py` checks session, membership, SSO and role before publishing
or revoking. `wrapped_shares` stores a sanitized snapshot for each bearer link. Reads
check expiry and revocation on the primary before using rendered image bytes. Revocation
clears the snapshot. Shares have an indexed `org_id` without a foreign key.
`cascade_delete_org` removes them in its final pass, after locking and deleting the team.
The [lock order](../architecture/data-model.md#call-path-tables-have-no-foreign-key-to-org)
matters even for a replacement that only hides an older wall card.

Wall consent is separate. Following the public leaderboard rule, the wall selects only
the archetype title and a Showcase activity band. No team, exact count, money or bearer
link is public there. Publishing serializes replacements per team, with separate personal
slots per creator. Earlier links remain valid until revoked, expired or deleted with the
team. The wall reads indexed rows directly and has no shared document or response cache.

Keep `wrapped.html` for the public and signed-in views for now. Move signed-in controls
and report state into Vue in `frontend/` as a follow-up, preserving the public URL,
server-rendered share metadata, chapter anchors and browser tests.
