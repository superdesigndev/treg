---
title: Data model — the registry tables, async DB, audit writer
status: shipped
sources:
  - src/treg/alembic/versions/0042_pinned_read_scope.py
  - alembic.ini
  - src/treg/alembic/env.py
  - src/treg/alembic/versions/0001_baseline_current_schema.py
  - src/treg/alembic/versions/0002_archive_tables.py
  - src/treg/alembic/versions/0003_callrecord_cached.py
  - src/treg/alembic/versions/0004_archivekey_request_shape.py
  - src/treg/alembic/versions/0005_capacity_policy_snapshot.py
  - src/treg/alembic/versions/0006_overflow_route.py
  - src/treg/alembic/versions/0007_overflow_spend.py
  - src/treg/alembic/versions/0008_org_platform_overflow_disabled.py
  - src/treg/alembic/versions/0009_callrecord_hit.py
  - src/treg/alembic/versions/0017_async_task_record.py
  - src/treg/alembic/versions/0018_async_resource_ownership.py
  - src/treg/alembic/versions/0019_async_poll_failures.py
  - src/treg/alembic/versions/0020_callrecord_created_at_indexes.py
  - src/treg/alembic/versions/0021_ledgerentry_org_created_at_index.py
  - src/treg/alembic/versions/0022_org_spent_today_counter.py
  - src/treg/alembic/versions/0023_callrecord_org_user_created_at_index.py
  - src/treg/alembic/versions/0024_membership_calls_today_counter.py
  - src/treg/alembic/versions/0027_enrich_arena.py
  - src/treg/alembic/versions/0028_arena_insights.py
  - src/treg/alembic/versions/0029_arena_verification_snapshot.py

  - src/treg/alembic/versions/0011_callrecord_archive_link.py
  - src/treg/alembic/versions/0127_callrecord_served_call_ref.py
  - tests/test_callrecord_served_call_ref_migration.py
  - src/treg/alembic/versions/0015_idempotentcall_membership_cascade.py
  - src/treg/alembic/versions/0053_idempotentcall_membership_expires_index.py
  - src/treg/alembic/versions/0099_idempotentcall_archive_link.py
  - src/treg/alembic/versions/0100_idempotentcall_archive_live_index.py
  - src/treg/alembic/versions/0156_idempotentcall_route_variant.py
  - src/treg/alembic/versions/0175_idempotentcall_response_object.py
  - src/treg/alembic/versions/0122_archive_retention_cursor.py
  - src/treg/alembic/versions/0054_callrecord_org_id_id.py
  - src/treg/alembic/versions/0061_remove_redundant_unique_indexes.py
  - src/treg/alembic/versions/0091_remove_prefix_covered_indexes.py
  - src/treg/alembic/versions/0034_managed_api_keys.py
  - src/treg/alembic/versions/0035_default_key_generation.py
  - src/treg/alembic/versions/0036_activity_key_indexes.py
  - src/treg/alembic/versions/0038_endpoint_day_stats.py
  - src/treg/alembic/versions/0074_endpoint_stat_dirty.py
  - src/treg/infra/catalog_stat_dirty.py
  - src/treg/maintenance.py
  - src/treg/web/sitetrack.js
  - src/treg/models.py
  - src/treg/ids.py
  - src/treg/alembic/versions/0052_async_task_hit.py
  - src/treg/alembic/versions/0031_archive_result_admission.py
  - src/treg/alembic/versions/0032_archive_body_storage.py
  - src/treg/alembic/versions/0039_archive_own_key_and_repeat_pricing.py
  - src/treg/alembic/versions/0043_provider_resources.py
  - src/treg/domain/provider_resources.py
  - src/treg/routers/provider_resources.py
  - src/treg/alembic/versions/0033_signup_promo_eligibility.py
  - src/treg/alembic/versions/0071_signup_promo_claim.py
  - src/treg/alembic/versions/0041_searchlog.py
  - src/treg/alembic/versions/0055_find_v2_log.py
  - src/treg/alembic/versions/0056_searchlog_verdict.py
  - src/treg/alembic/versions/0065_call_verdict.py
  - src/treg/alembic/versions/0066_endpointdaystat_verdicts.py
  - src/treg/alembic/versions/0112_callrecord_outcome.py
  - src/treg/alembic/versions/0116_stamped_baseline_indexes.py
  - tests/test_stamped_baseline_indexes_migration.py
  - src/treg/alembic/versions/0117_callrecord_drop_unused_indexes.py
  - src/treg/alembic/versions/0070_api_key_spend_rollup.py
  - src/treg/alembic/versions/0141_tagspend_day_rollup.py
  - src/treg/alembic/versions/0072_callrecord_call_ref_index.py
  - src/treg/alembic/versions/0073_org_flow_control_version.py
  - src/treg/alembic/versions/0164_call_record_id_references_bigint.py
  - src/treg/alembic/versions/0165_call_record_partitioned_table.py
  - src/treg/alembic/versions/0167_call_record_removal.py
  - src/treg/alembic/versions/0168_provider_resource_facts.py
  - src/treg/alembic/versions/0169_call_record_swap.py
  - src/treg/alembic/versions/0171_org_first_free_call_at.py
  - src/treg/alembic/versions/0172_endpoint_refusals.py
  - src/treg/alembic/versions/0176_team_config_version.py
  - src/treg/alembic/versions/0177_call_object_pending.py
  - src/treg/alembic/versions/0178_review_offers_off.py
  - src/treg/alembic/versions/0179_callrecord_request_text.py
  - src/treg/alembic/versions/0180_call_object_cutoff.py
  - tests/test_callrecord_request_text.py
  - src/treg/infra/team_config_version.py
  - src/treg/application/call_record_partitions.py
  - src/treg/domain/governance/call_removals.py
  - tests/test_call_removals.py
  - tests/test_call_record_partitions.py
  - tests/test_call_record_drop.py
  - tests/test_call_record_swap.py
  - tests/test_org_flow_control_schema.py
  - src/treg/alembic/versions/0096_route_rule_version.py
  - src/treg/alembic/versions/0097_referral_affiliate.py
  - tests/test_referral_affiliate_schema.py
  - src/treg/alembic/versions/0075_ad_click_stash.py
  - src/treg/alembic/versions/0079_enterprise_sso.py
  - src/treg/alembic/versions/0082_oauth_sso_provenance.py
  - src/treg/alembic/versions/0083_enterprise_sso_safety.py
  - src/treg/alembic/versions/0084_enterprise_workos_cleanup.py
  - src/treg/alembic/versions/0085_enterprise_sso_blocks.py
  - src/treg/alembic/versions/0087_rankings_snapshot.py
  - src/treg/alembic/versions/0088_call_usage_rollup.py
  - src/treg/alembic/versions/0089_ledgerentry_settle_spend_index.py
  - src/treg/alembic/versions/0090_ledgerentry_topup_index.py
  - src/treg/alembic/versions/0095_ledgerentry_grant_index.py
  - src/treg/application/call_usage_rollup.py
  - src/treg/application/call_usage_rollup_clickhouse.py
  - src/treg/application/call_usage.py
  - tests/test_call_usage_rollup.py
  - tests/test_call_usage_rollup_clickhouse.py
  - src/treg/timeutil.py
  - src/treg/infra/db.py
  - src/treg/infra/money_timing.py
  - src/treg/infra/team_guard.py
  - src/treg/alembic/versions/0140_callrecord_drop_org_fk.py
  - src/treg/infra/money_admission.py
  - src/treg/infra/kv.py
  - src/treg/infra/money_admission_reporting.py
  - src/treg/infra/money_trace.py
  - src/treg/infra/money_trace_runner.py
  - src/treg/domain/referrals.py
  - src/treg/audit.py
  - src/treg/application/evidence_retention.py
  - src/treg/analytics.py
  - src/treg/infra/call_event_quota.py
  - src/treg/infra/provider_call_minutes.py
  - tests/test_call_event_quota.py
  - src/treg/mcp.py
  - tests/test_mcp_refusal_and_read_analytics.py
  - src/treg/application/call_history.py
  - tests/test_call_history.py
  - src/treg/application/discovery_events.py
  - src/treg/application/output_experiments.py
  - tests/test_output_experiments.py
  - src/treg/bootstrap_handlers.py
  - src/treg/ratestore.py
  - src/treg/application/auth.py
  - tests/test_postgres_reset.py
  - tests/test_alembic_expand_safety.py
  - tests/test_api_keys.py
  - tests/test_money_timing.py
  - tests/test_money_admission_reporting.py
  - tests/test_kv_lease_diagnostics.py
  - tests/test_money_trace.py
  - tests/test_money_trace_postgres.py
  - tests/test_money_trace_runner.py
  - src/treg/alembic/versions/0160_big_table_autovacuum.py
  - tests/test_big_table_autovacuum_migration.py
related:
  - architecture/archive.md
  - architecture/proxy-model.md
  - architecture/auth-secrets.md
  - architecture/ads-conversions.md
---

# Data model

`src/treg/models.py` is authoritative for tables, columns, indexes and defaults, and its class
docstrings explain each table. This fragment keeps only what a declaration cannot say: who may
write a table, ordering and locking rules, and the database constraints that shape the code.
[Multi-tenancy](multi-tenancy.md) defines org scoping, role gates and team deletion.

## Ownership and behavior the schema cannot show

Single writers (AGENTS.md lists the money, audit and showcase ones):

| Table(s) | Only writer |
|---|---|
| `EndpointDayStat`, `EndpointRefusalHour`, `EndpointStatCursor`, `RoutedCostDay` | `application/catalog_stats.py`; the cursor also `application/catalog_stats_clickhouse.py` (dirty markers: `infra/catalog_stat_dirty.py`) |
| `ApiKeySpendDay`, `ApiKeySpendCursor` | `application/key_spend_rollup.py` (`treg-worker spend rollup`) |
| `CallUsageDay`, `CallUsageCursor` | `application/call_usage_rollup.py`, and `application/call_usage_rollup_clickhouse.py` with the calls read from ClickHouse (`treg-worker usage rollup`) |
| `TagSpendDay`, `TagSpendRollupCursor` | `domain/money/tag_rollup.py`, run by `treg-worker tagspend rollup` ([money](money.md)) |
| `PeopleSuppression` | `application/suppression.py`, through the staff routes |
| `TrialUsage` | `domain/governance/trial_usage.py`, driven by the call runtime's trial places ([money](money.md), "Trial pools") |
| `CapacityPolicy`, `CapacitySnapshot` | `treg-worker capacity sweep`, never the call path ([capacity](../ops/capacity.md)) |
| `OverflowRoute` | `treg-worker overflow sync`; read-only to the call path |
| `OverflowSpend` | `application/call/overflow_budget.py`, the claim and the correction of an overflow attempt; not a balance |
| `ProviderResource` | `domain/provider_resources.py`, driven by the call runtime; BYOK objects are never written here |
| `TeamAccount`, `TeamAccountEvent` | `domain/team_accounts.py`, driven by `application/team_accounts.py`, `application/team_account_events.py` and `application/team_account_sweep.py`; rows outlive their team ([team accounts](team-accounts.md)) |
| `ArenaInsightState` | nobody: the last published Arena statistics, read by `application.arena_insights` |
| `ArenaVerificationSnapshot` | `application.arena_verification_insights.publish_snapshot` |
| `RankingsSnapshot` | `application.rankings.refresh`, replacing the row whole |
| `AdClickStash` | `application.signup.stash_ad_click` |
| `ArchiveKey`, `ArchiveSnapshot`, `ArchiveKeyOrg`, `ArchiveEndpointStat` | `archive.py`; deletes through `governance.teams` for erasure and row retention ([archive](archive.md)) |
| `ArchiveRetentionCursor` | `application/archive_retention.py` (`treg-worker archive retain`) |
| `ArchiveObjectPending` | `domain/governance/archive_objects.py`, for row retention (`treg-worker archive retain`) and every erasure of archive rows; the recorder locks the row of the hash it is about to name, and reopens it when a delete had started |
| `CallObjectPending` | `domain/governance/call_object_jobs.py`, called by the worker (`application/call_object_worker.py`) and `cascade_delete_org`; rows outlive their team ([archive](archive.md), "Call objects") |
| `CallObjectCutoff` | `domain/governance/call_object_cutoffs.py`, called by `cascade_delete_org`, `application/call_object_erasure.py` and the worker; rows outlive their team ([archive](archive.md), "Call objects") |
| `CallRecordRemoval` | `domain/governance/call_removals.py`, called by `cascade_delete_org` and `evidence_retention.erase_for_calls`; rows outlive their team ("Removals of call records") |
| `Media` | `application.media` ([media](media.md)) |
| `Feedback` | `domain.feedback` inserts, `application.feedback` commits ([feedback](feedback.md)) |
| `FeedbackHandling`, `FeedbackHandlingEvent` | the private admin service only |
| `Referral`, `ReferralAffiliateEvent` | `domain/referrals.py`; its money goes through `ledger.grant` |
| `User.review_offers_off_at` | `application/review_offers.py` ([feedback](feedback.md)) |
| `LifecycleEmail`, `User.lifecycle_email_off_at` | `application/lifecycle_email.py` ([lifecycle email](lifecycle-email.md)) |

Rollups and analytics tables are optional read models: they never determine a money transaction.

- **`Org.first_call_at`** is set once by a guarded UPDATE in the call path, never derived from
  `CallRecord`, because audit sheds rows exactly when traffic is highest. The `ad_*` and `utm_*`
  columns are set once at signup and never overwritten ([ads-conversions](ads-conversions.md)).
- **`Org.first_free_call_at`** is the first served `<id>:free` call, set once beside the call by
  `application/call/first_free_call.py` ([policy-extensions](policy-extensions.md), "The first free
  call"). "Has this team ever called" is either column. NULL also for a team whose free calls all came
  before the column: they left nothing to fill it from.
- **`ApiKey.last_used_at`** is throttled, best-effort display metadata, never written in the
  authentication transaction. Revoked and rotated rows stay for audit; Activity rows keep their key
  snapshot after rotation, revoke or membership removal.
- **`Invite.email_token_hash`** keys the emailed link, which only prefills the login; neither it
  nor the admin-visible code is an auth factor.
- **`Secret`**: expiry (`expires_at`, `last_refresh_at`, `last_error`) is a separate axis from
  `health_status`; a non-refreshable token stays healthy until it silently dies.
  `authorization_method` selects a grant's method; never infer it from the token's shape.
  `refreshable` is recorded with every oauth write so lists never open the credential
  ([auth-secrets](auth-secrets.md), Encryption).
- **`PendingOAuth`** carries every per-provider quirk through the redirect so the callback
  exchanges the code exactly as the consent URL was built.
- **`ProviderResource`** deletes tombstone the row, preserving retry authorization and audit.
  `expires_at` and `details` are set only on a kind that ends by itself
  ([team-accounts](team-accounts.md), "A resource that ends by itself").
  `key_slot` on it, `AsyncTaskRecord` and `AsyncResourceRecord` names the treg-owned account the
  object lives on; NULL means the primary ([proxy-model](proxy-model.md), "Several treg-owned
  accounts").
- **`AsyncTaskRecord`**: `attempts` doubles as a claim version, so an old worker cannot overwrite a
  newer claim; caller polling can finalize independently and the terminal-state guard prevents a
  double charge. The audit writer locks the task row before inserting the submission `CallRecord`,
  so a poll finishing first still gives that row its `hit`/`verdict`; when the audit row wins, the
  finalizer queues a background correction. Both key on the original `call_ref`.
- **`CallTask`** names the provider task of every root async answer, on any tier, by the call id the
  caller holds (a routed pending answer by its parent's). It is no money record; `/tasks/` reads
  it by primary key ([tasks](tasks.md)).
- **`EndpointRefusalHour`** counts a provider's 429s per team and hour, for
  `EndpointDayStat.limited` ([catalog](catalog.md), "Rules for the published numbers"). Rows go once
  the fold is a day past theirs, by its watermark and not the clock. Neither of a day's two counts goes
  down when its rows are pruned or a team is deleted.
- **`EndpointStatDirty`**: marker writes never commit on their own; audit marks the day in the
  same transaction as its terminal update, and the worker acknowledges only an unchanged revision.
  `scan` holds the position and counts of an unfinished recount and `failures` its failed tries in a
  row; both go with the marker, so deleting one loses the correction and never leaves a half count.
- **`Ephemeral`** is the DB home for state that must survive restarts and stay correct across
  instances (OTPs, rate windows, CLI pairing, setup codes); see [api](../interface/api.md), "CLI pairing".
  `rate_check` reads and rewrites a key's hit list without a lock unless called with `atomic=True`
  (agent payments), which locks the row through an upsert until the commit.
  `_prune_handshakes` deletes at most 100 expired pairing and setup-code rows per CLI start, so physical removal
  can lag while reads still enforce expiry.
- **`AdConversion`**: unique `(org_id, action)` is the sole idempotency mechanism, not a
  check-then-insert; rows are written synchronously in the firing transaction, unlike audit.
- **`AffiliateLead`**: one per team (unique `org_id`), staged in the team-creation transaction; it is
  both the Dub lead outbox and the record that the team is affiliate-attributed
  ([affiliates](affiliates.md)). A check constraint keeps exactly one source: `click_id` (a link
  click) or `partner_code` (a typed code, with the `country` Dub requires for it). Only a
  `verified_at` row attributes; `stripe_synced_at` records that an existing Stripe customer was
  brought in line. No foreign key to `org`: team deletion removes it in code.
- **`AffiliateBonus`**: one per paid top-up of a partner-brought team (unique `payment_intent`),
  staged with the credit and decided by the affiliate worker: `outcome` records what the partner
  offer paid and why, `block_id` the granted `bonus` block ([affiliates](affiliates.md) "Partner
  offer"). No foreign key to `org`: team deletion removes it in code.
- **`AffiliateCardClaim`**: a card (Stripe's opaque `fingerprint`) that already earned a fixed
  partner offer, unique. No `org_id`: it outlives team deletion, so a deleted team never frees its
  card to earn the offer again.
- **`AffiliateClaim`**: the person a partner brought, by `promo_inbox`, staged with the lead. No
  `org_id` and no foreign key: like `SignupPromoClaim` it outlives the team and the user, so a deleted
  team never makes its creator attributable again. Not unique, so a racing second team leaves a second
  row rather than failing the signup.
- **`DenyRule`**: an empty field means any, so a rule with only `method="DELETE"` blocks every
  delete, a request that asks its upstream to run it as DELETE included ([proxy-model](proxy-model.md),
  "Authorization and deny rules"). `delete_project` sweeps rules naming the project.
- **`TeamConfigVersion`** moves in every commit that changes a team's tools, credential metadata, pins or
  deny rules; `infra/team_config_version.py` is its only writer, through listeners on every
  `Session` ([multi-tenancy](multi-tenancy.md#the-team-snapshot)). Team deletion keeps the row (a
  team id and a number), and it has no foreign key.
- **`Tool.bindings`** is a list and a request applies all of them (google-ads is an OAuth bearer
  plus a `developer-token` header); injection is in [auth-secrets](auth-secrets.md).
- **Enterprise SSO**: team deletion removes the team-scoped rows before the `Org`, and an active
  subscription blocks team deletion until canceled. Human keys carry the issuing credential's
  verified `sso_org_id` ([multi-tenancy](multi-tenancy.md#enterprise-sso)). The cleanup-completed
  marker keeps cancellation retries idempotent and blocks a new checkout while billable WorkOS
  resources may remain.
  `EnterpriseSSOBlock` survives connection cleanup, leaves with the team or the erased user, and
  holds no email or WorkOS identifiers.
- **Signup credit**: `User.signup_promo_available` keeps a database default of false for old
  writers; new users insert true. `SignupPromoClaim.user_id` has no FK and is staged with the
  user-level claim ([money](money.md#signup-credit-eligibility)).
- **Signup source**: `User.signup_source` is the tool that started the signup when it named itself
  (`treg login --github --source <slug>`), written only when that login creates the user; a later
  login never changes it, since sponsor pools can be limited by it
  ([policy extensions](policy-extensions.md#sponsor-points)).
- **Arena** tables have no audit foreign key because audit retention is independent; none stores
  raw requests, responses, contacts or credentials. `RankingsSnapshot` holds no team, key or money,
  so team deletion has nothing to remove.

- **`AgentPayer` / `AgentPayment`**: the payer team of one agent-payments wallet address on one
  network (primary key `(network, address)`), and each payment it presented (`proof_id` UNIQUE,
  status `credit|settling|settled|failed|expired`; an MPP zero-amount proof leaves no row). `asset`,
  `pay_to` and `expires_at` let the reconciler find the transfer on chain; `stripe_payment_intent` is
  set once a payment settled to Stripe is recorded there. `governance.teams.make_payer_team` stages
  `AgentPayer`; `application.agent_payments` is the only writer of `AgentPayment`. Team deletion
  removes both ([agent payments](agent-payments.md)).

## Org flow control configuration storage

`OrgFlowControlVersion` is keyed by `(org_id, version)`; the schema enforces positive versions and
valid publication metadata. Allocating increasing versions, validating the JSON and keeping
snapshots immutable are the management writer's job; the schema does not prevent arbitrary SQL
updates. `org_id` has no foreign key, keeping the table independent of locks on the balance table,
so `cascade_delete_org` removes this history explicitly, and the writer must validate Org existence
and coordinate saves with Org deletion. A schema downgrade deletes the saved history.

## Route rule storage

`RouteRuleVersion` is keyed by `version` alone: one global rule set. The schema enforces positive
versions, a reviewer on every reviewed row, a publisher on every published row, and refuses any
publication state on a version that is not approved. Allocating versions, validating the rule JSON
and keeping snapshots immutable are the private admin's job; the call path never reads the table
([route-rules.md](route-rules.md)). A schema downgrade deletes the saved history.

## Call-path tables have no foreign key to `org`

The tables in `ORG_ROWS_WITHOUT_FOREIGN_KEY` (`domain/governance/teams.py`) keep `org_id` (indexed)
but no foreign key, one revision per table from 0130. A foreign key makes every insert take
`FOR KEY SHARE` on the team's `org` row, the row every balance write updates. Locks of different
transactions on one row are recorded as a MultiXact, a new one each time another transaction
joins, so a busy team's concurrent inserts and balance writes keep writing MultiXacts that grow
with the number of lockers. On PostgreSQL 16 the MultiXact SLRUs are a few fixed pages behind one
lock each, shared by the whole server: once they thrash, inserts of every team wait on
`MultiXactOffsetSLRU`.

Team deletion deletes these tables in its walk and once more after the team row: that DELETE waits
for every transaction that updated the row and lets none update it after, so a row a call
committed while the walk ran is taken too (`tests/test_org_delete_race_postgres.py`). A table joins
the list only when no write to it can commit after the team row is gone: each of its writers
updates the team row first, holds the team's guard shared (`infra/team_guard.py`: the allowance
fold, once per fold, since a fold of unpaid or late-queued charges may touch no balance, block or
hold of the team's), claims a row the deletion also deletes, or writes through a foreign key that
still stands. The guard is a transaction-scoped advisory lock keyed by the team's id; the deletion
holds it exclusive just before it deletes the team row, so it waits for every writer already
holding it and keeps later ones out. It writes nothing to the team row, so no MultiXact. `CallRecord` (0140) is the
exception: the audit queue writes it from memory after the call, in batches of many teams' rows,
holding nothing of the team's. Its writer holds the audit guard (`AUDIT_GUARD`, a second key)
shared of every team in the batch, new rows and corrections alike, without waiting
(`pg_try_advisory_xact_lock_shared`), and leaves out the rows of a team whose guard it cannot get
(a deletion holds or waits for it) or that is gone, so no row with the caller's email, tags and
error evidence lands after the team. The deletion takes this guard exclusive before its walk, not
before the team row: a batch holding it may update one of the team's existing rows, and the walk
must not have locked that row yet. The two synchronous writers (`/agents/checkin`,
a local run's grant) hold the audit guard shared, waiting, and answer 404 once the team is gone
(`team_guard.share_if_there`). Its foreign key had made each batch
share-lock every team it named until it committed; once MultiXact contention slowed each check,
a batch held the busiest teams' rows share-locked for minutes, feeding the contention.

`TrialUsage` never had a foreign key and is on the list on the same terms: its take and its return
hold the team's guard shared, and a take for a team already gone takes nothing
(`team_guard.share_if_there`). Because those writers take the guard before they lock their row, it
is deleted only in the last pass, under the guard (`ORG_ROWS_AFTER_GUARD_ONLY`), never in the walk:
locking its rows first and the guard second would be the opposite order, and the two could deadlock.
`EndpointRefusalHour` is there too: its writer takes the team rows before its own.

The same trade holds off `org`: the allowance charge writer once took `FOR KEY SHARE` on the
team's allowance hold row, which every fold and refill updates, and wrote a MultiXact there per
charge write. It holds a third key, the hold guard (`HOLD_GUARD`), shared instead, and whatever
may delete the hold takes it exclusive first ([money](money.md), "Allowance: one hold for many
calls").

Each drop takes ACCESS EXCLUSIVE on the child table and on `org`, bounded by the revision's own
`SET LOCAL lock_timeout`; a timeout leaves the earlier drops applied (rolling back from there:
[deploy](../ops/deploy.md), "Rolling back past a revision"). 0140 checks `pg_constraint` first (in the emitted SQL when
offline) and takes no lock when the constraint is already gone, so it can be dropped by hand ahead
of the deploy ([deploy](../ops/deploy.md), "Dropping a constraint ahead of the deploy"); it waits
the migration session's `lock_timeout`, with no override of its own.

## `CallRecord` and `LedgerEntry`: indexes are throughput

`CallRecord` (audit) and `LedgerEntry` (append-only, never pruned) are the largest tables.
`LedgerEntry` only grows. `CallRecord` grows until an operator turns its retention on (next
section). Every time-window question needs an index whose leading columns match the filter and
end in `created_at`; otherwise the planner picks an index on the other column and filters the date
in memory, reading a team's or an endpoint's whole history. All pools share one Postgres, so one
such scan queues every other query and the API pool empties into `503 treg_saturated`
([deploy](../ops/deploy.md), Database pools).

- Hot-path gates never aggregate these tables. The fail-closed daily spend cap reads
  `Org.spent_today_micro` / `spent_today_day`, kept by `domain/money` inside the balance UPDATE
  (`spent_today_from_ledger` survives for reconciliation); the per-member call cap reads
  `Membership.calls_today`. A team's busiest rows sit on every page of the day, so even an
  `(org_id, created_at)` index scan is too slow on the money path.
- Partial indexes (`kind = 'settle'`, `kind = 'topup'`, `kind = 'grant'`, `kind = 'local_run'`)
  are matched only when the query states the predicate as a constant, never a parameter. The
  spend rollup's per-team recount (`key_spend_rollup`) and the billing reads state it with
  `literal_column`.
- `SELECT DISTINCT` over a team's rows in a large index reads every one of them: Postgres before 18
  cannot skip through an index. The distinct values are walked instead, one probe per value
  (`money.tag_dims`, a recursive CTE asking for the next value after the last).
- A bound taken from a scalar subquery is unknown to the planner, which then estimates a team's
  whole history and can spend longer compiling the statement (JIT) than running it. Where the
  subquery must stay for snapshot consistency, the read turns JIT off for its transaction
  (`call_usage.rows`). A constant read earlier is no substitute: a rollup rebuild moves the cursor
  back.
- Statistics end before today, so a `created_at >= today` bound is estimated at one row and picks
  the `(org_id, created_at)` index even for a team with a full day behind it. The usage tail
  (`call_usage.rows`) bounds itself by its UTC day expression instead, leaving `(org_id, id)` to
  find the rows after the cursor.
- Watermark walks state the bound as `created_at >= w AND (created_at > w OR id > w_id)`, never as
  one OR: inside an OR Postgres bounds the scan only from above and walks from the oldest row.
- A database that predates Alembic was stamped at the baseline and lacked every baseline index on a
  column the old `init_db` added by `ALTER TABLE ... ADD COLUMN`. `0072` builds
  `ix_callrecord_call_ref`; `0116` builds the ones on `org`, `invite`, `denyrule`, `secret` and
  `tool`; `0117` drops the six single-column `callrecord` indexes no query used, so every database
  matches the stamped ones. Check `pg_indexes` before relying on one.
- A covering index on `callrecord` for reports was rejected: it would copy wide string columns and
  slow every audit insert. Reports read rollups instead.

**Rollups** (`EndpointDayStat`, `EndpointRefusalHour`, `RoutedCostDay`, `ApiKeySpendDay`, `CallUsageDay`) walk their source
by primary key or a `(created_at, id)` watermark and move counts and cursor in one transaction. The
cursor lock is a no-op UPDATE, because SQLite ignores `SELECT ... FOR UPDATE`. A new cursor deletes
old day rows in the transaction that creates it, so a rebuild never adds to a previous history;
`CallUsageDay` keeps the rows of days before the new history, which no count reads: they still say who was active then.
`EndpointDayStat` is the exception, merged into instead, so delete its rows with its cursor; counted in
ClickHouse, its days are replaced whole ([catalog](catalog.md), "Observations"). Call usage has no
recount: audit is lossy by design. A report reads folded rows and the rows after the cursor in one
statement, so both halves share a snapshot. With no cursor row (the worker never ran, as on a small
self-hosted registry) reports aggregate `callrecord` live; with a cursor still catching up they say
so (`ready: false`) instead of guessing. Team deletion clears a team's rollup rows.
`treg-worker usage keep-last-seen` adds the last activity of each member and team idle since before
`history_from`, as a day row from before it: no count reads that day, but "ever connected" and "last
active" can once `callrecord` lets the old rows go. Run it before those rows are gone from both
`callrecord` and `callrecord_legacy`. It reads the replica and refuses without one, unless told
`--on-primary`, and writes a team's rows under its audit guard, so a deletion takes them too.

**Columns that carry contracts:**

- `kind`: `call`, `local_run`, or `async_poll` (an authorized free status read, excluded from
  `/calls` before pagination).
- `refused_by`: a treg refusal's mechanism; null for an upstream answer (`payment` is an
  agent-payments 402 asking a keyless caller to pay or prove its wallet; `own_credit` a call on a
  team's own key held after a streak of out-of-credit answers). `endpoint_stats` excludes
  refused rows.
- `api_key_prefix` on a call-surface 401 (no team, no key resolved) names the refused credential's
  owner without keeping it (`managed_keys.refused_credential_label`): the 12-character
  `safe_prefix` of a `treg_` key, `uid:<id>` plus its pinned team for an identity token whose
  signature verifies, `unrecognized` for any other string, and null when no token was sent.
- `call_ref` is the `X-Treg-Call-Id` and the ledger's `call_id` on a metered call: one value joins
  audit, money and the builder's records.
- Id shape: `ids.new_id` mints the call id (`create_call_context`, and `_stamp_call_exit` for a
  request refused early; a sponsored call's id is `sf1_` and the same 32 hex characters,
  `ids.new_sponsored_call_id`, with no row under it) and money's `_id()` (`LedgerEntry.id`, `CreditBlock.id`): 32 lowercase hex
  characters, a random UUID (version 4) by default. With the deploy switch `time_ordered_ids`
  (`TREG_TIME_ORDERED_IDS`, off by default) a new id is an RFC 9562 version 7 UUID
  (`ids.uuid7_hex`): 48 bits of Unix milliseconds first, then random bits, so new rows land at the
  right edge of the id indexes, not on a random leaf page. Rows written before keep their ids and
  both kinds share the columns (unbounded text, no format check); the version digit keeps a new
  id from equalling an old one. A child ref keeps its parent's prefix (`<ref>:r1`). Nothing reads
  order from an id: it only breaks a tie after `created_at`, and ids inside one millisecond are
  not ordered. Turning the switch off returns new ids to version 4.
- `upstream_ms`: from sending the request until the answer is read (or headers arrive, when it
  streams on); excludes token refresh, archive lookup, retry sleeps and treg's work.
- `verdict`: one word from the contract's closed list, never content ([catalog](catalog.md)).
- `outcome`: what a v2 row's own declaration judged the answer (`hit`, `miss`, `error`,
  `not_found`), or `failed` on any row for the provider's own failure under a 4xx; null where the
  status rule decides. Reliability reads it first ([catalog](catalog.md)).
- `archive_key_hash` / `archive_content_hash`: the link for `GET /calls/{id}/result`
  ([archive](archive.md)).
- `route_cost_hit` (Alembic 0155): on a routed root only, its verdict when its charge is evidence of
  what the job costs. The routed cost fold uses it ([catalog](catalog.md)). A false verdict
  also lets call history identify a miss when the parent has no served child.
- `served_call_ref` (Alembic 0127): on a routed parent only, the `call_ref` of the child whose
  answer the caller received (`answered_by` in `route._run_routed`: the winning attempt, an async
  attempt's submission, an upgrade's own served child, under a merge the answer whose body is `raw`,
  not `served_by`). It names a child only when that child's body is the `raw` returned, including
  a provider's own miss body. NULL on a miss with no provider body, on a failure, when the
  router wrote `raw` itself (a declared-miss status, a failed async
  task, a non-JSON body), when `route._delivered_as_received` cannot verify that `raw` preserves
  the JSON value, or when the answer exceeds `route.SERVED_CHECK_MAX` (256 KiB). The check parses
  the provider's bytes once more and compares the result with the routed document, including
  value types. It rejects repeated keys, non-finite numbers and floats whose decimal value would
  change when written back. An unreadable or oversized body costs only the link.
  The link is also NULL on a pending 202 (the caller got the submission ticket, not the answer later filed
  under its ref), on an answer an overflow aggregator served (that row shares the child's ref with
  the direct attempt's, so a ref could not name one), on every non-routed row and on rows written
  before 0127, successful ones included: NULL means no usable link was recorded, never that no
  answer was served. Unindexed and never a foreign key. A reader starts from the parent by id and
  matches that exact ref in the scoped child list or via `ix_callrecord_call_ref`. It is not review credit
  (`route_summary["credited"]`, [feedback](feedback.md)). `served_content_hash` (same revision) is
  the sha256 of the bytes returned as `raw`, in `archive.content_hash`'s digest: a reader takes an
  archived answer for this call only when its content hash equals it ([archive](archive.md), "The
  call-archive link").

**Failure evidence.** `error_request` / `error_response` hold redacted, truncated failure evidence
on every tier; `/calls` never fetches them, `GET /admin/errors` reads them, and
`application/evidence_retention.py` (the `treg-worker admin purge-evidence` cron) blanks them past
retention, and marks them `<erased>` on an erasure request (archive.md, "Erasing specific call data"). Purging never runs on a request. Captured provider headers use an allowlist. Unmetered
uploads are buffered for evidence only with a declared `Content-Length` up to 64 KiB; a failed
streaming response keeps at most the first 8 KiB while all bytes reach the caller.

Redaction in `application.call.evidence` is security-sensitive and order matters:

1. Render every injected credential, including OAuth/secret-file JSON, sensitive leaf strings,
   binding-selected fields and Bearer forms. Preserve non-secret diagnosis fields.
2. Mask exact values and encoded forms: percent escapes in either case, form encoding,
   JSON escaping, and decoded Basic-auth credentials plus their username/password halves.
3. Apply pattern masking, then re-scan a percent-decoded, JSON-unescaped, lowercased copy.
   A rendering failure or surviving secret replaces the whole snippet.
4. Truncate only after masking, so a partial credential cannot escape exact matching.

## Autovacuum on the large tables

PostgreSQL's default thresholds are shares of a table (a fifth of its rows dead or inserted before
a vacuum, a tenth before an analyze), so on a large table a pass comes rarely, has the whole
backlog to read and runs for hours, dirtying pages and writing WAL as fast as the server-wide cost
settings allow. Revision 0160 (`0160_big_table_autovacuum.py`, `SETTINGS`) gives the large tables
storage parameters of their own, so each gets many small passes at a bounded speed:

| Tables | Parameters | Why |
|---|---|---|
| `ledgerentry`, `callrecord`, `archivesnapshot` | insert scale factor 0, a fixed insert threshold | rows are inserted and seldom changed: a pass starts after a fixed number of inserts, whatever the table's size |
| `archivekey` (and its TOAST table), `archivekeyorg` | dead-row scale factor 0.02, a fixed insert threshold | rows are updated on every later answer or billed call, so dead rows are what a pass must follow |
| all five | analyze scale factor 0.02; a per-table cost delay and cost limit | planner estimates follow the table; the cost settings cap how fast one pass dirties pages and writes WAL, and a table with its own is left out of the balancing between autovacuum workers |
| `ledgerentry`, `callrecord` | `autovacuum_freeze_min_age` 0 | each page is frozen at its first vacuum and its rows are not rewritten later, so a forced freeze pass (to prevent transaction id wraparound) finds little left to do |
| `idempotentcall` (and its TOAST table) | dead-row scale factor 0.02 | rows are written and deleted at the rate of calls |

`vacuum_index_cleanup` stays at its default: a pass still removes dead index entries, which would
otherwise grow on the updated tables. The settings make each pass smaller and spread its WAL over
time; they do not lower the total WAL the tables' writes cause. `tagspend` has its own, for a
different reason (0136, [money](money.md)).

`ALTER TABLE ... SET` of these parameters takes SHARE UPDATE EXCLUSIVE: reads and writes go on, a
running vacuum of the table is in its way. The revision's wait makes PostgreSQL cancel an ordinary
autovacuum, never a forced freeze pass, behind which the release preflight refuses
([deploy](../ops/deploy.md), "Refusing behind a long lock holder"). An operator may run the same
statements ahead of the deploy, one table at a time; `upgrade()` reads `pg_class.reloptions` first
(`_already_set`) and sends no statement, so takes no lock, for a table that already holds every
value. Downgrade resets what the revision added and keeps `idempotentcall`'s values, which were in
place before it.

## The request on a call's row

`callrecord.request_text` is for a call whose record is one object in storage ([archive](archive.md),
"Call objects"): the query and body it was made with, cut to a bound (`call_object_writer.request_text`).

- **It also says where the call is kept.** NULL: in the archive's tables, or nowhere. Not NULL, also
  `''`: in an object. So `''` and NULL must stay apart in every copy.
- **It is what a customer asked, so no list, feed, page or export shows it.** The model defers it:
  `select(CallRecord)` leaves it out and using it unread raises. A reader that needs it names it
  (`undefer`, `load_only`, or the column itself) and answers for who sees it.
- **An erasure sets it to NULL with the hashes** (`evidence_retention.erase_for_calls`), in every copy
  of `callrecord` that has the column. `callrecord_legacy` and a detached week can lack it.
- **A copy of `callrecord` outside this database must accept the column before a release adds it**
  ([deploy](../ops/deploy.md)).

## Removals of call records

A copy of `callrecord` kept outside this database cannot see what is deleted or erased here, so
`callrecordremoval` lists it:

- `cascade_delete_org` writes one row with the team's id and no `call_ref`: every call of that
  team is gone.
- `evidence_retention.erase_for_calls` writes one row per call whose archive pointers it was asked
  to clear; `trimmed` says that its stored request was cut too. A call that only lost error
  evidence has no row.

A row is written in the transaction of the removal, so it commits or rolls back with it, and it
has no foreign key to `org`, since it must outlive the team. It holds ids only, never an email,
path or other personal data.

For a reader of the table:

- Match on `(org_id, call_ref)`; a team row covers every call of the team, with all its fields.
- Keep applying every row, also to call records copied later: a queued audit row can commit after
  the erasure. A call can be listed more than once, and is trimmed if any of its rows says so.
- A listed call loses `request_text`, `archive_key_hash`, `archive_content_hash` and
  `served_content_hash`; a trimmed
  one also loses `params_hash` and all of `path` but its origin.
- A lower `id` can become visible after a higher one, and `created_at` is no commit order either: do
  not read by the highest `id` or time alone.
- SQLite can give a deleted team's id to a new team, so there this table alone cannot tell the two
  apart.
- Removals by a process of an older build are not listed: a copy needs one full comparison after
  every process runs this build.
- Weeks dropped by retention (`call_record_partitions.drop_expired`) and error evidence blanked by
  age (`evidence_retention.purge`) are not listed: a copy applies its own retention.

## `CallRecord`: weekly partitions and a 64-bit id

On PostgreSQL `callrecord` is partitioned by week (Monday to Monday, UTC) on `created_at`, and its id is `bigint`
(alembic `0164` to `0169`). Two limits of the plain table are the reason: a 32-bit id ends at
2,147,483,647, and changing its type in place rewrites the table under an ACCESS EXCLUSIVE lock;
and a plain table gives space back only through `DELETE`, which leaves the files as large as they
were. A week partition is dropped whole, so a short
retention keeps at most one week more than it names. SQLite keeps one plain table (its ids are 64-bit
already), as does a PostgreSQL database built from the models, and the code below is a no-op there.

**Shape.**

- The primary key is `(id, created_at)`, because a unique constraint on a partitioned table must
  include the partition column. Every id comes from one sequence, so `id` alone still names one
  row; that, not a constraint, is what the model's `primary_key` on `id` and `db.get(CallRecord, id)`
  rest on. Never insert an explicit id.
- The table has the same name, columns and index names as before, so readers did not change. Each
  index exists once per partition. A read bounded by `created_at` touches only its weeks. A read
  by `id`, `call_ref` or `(org_id, id)` probes that index in every partition and merges them,
  which stays cheap while each probe is bounded: keep the `LIMIT` or the id range such reads have.
  Each partition adds a probe and its table and index locks to such a read, coming weeks included,
  so `WEEKS_AHEAD` stays small and a long history is better kept elsewhere.
- There is no foreign key to `org`: it would lock the `org` row on every audit insert. Team
  deletion removes a team's rows itself (`ORG_SCOPED_MODELS`).
- `CREATE INDEX CONCURRENTLY` does not work on a partitioned table. A new index is built
  concurrently on each partition, then attached to an index created `ON ONLY callrecord`.
- Columns that store a call record id are `bigint`: the rollup cursors (`callusagecursor`,
  `endpointstatcursor`, `shadowcursor`, `webarenacallcursor`, `arenainsightstate` (both cursors),
  `webarenaseedprogress`, `showcasecursor`) and `shadowpair.call_id`.

**Partition upkeep** (`application/call_record_partitions.py`, the only writer of partitions). A
row whose week has no partition is refused, and the audit writer then drops it and logs an error,
so the coming weeks must exist first. `maintain()` creates the current week and the next
`WEEKS_AHEAD`; it runs at every release (`maintenance.RELEASE_TASKS`), in the
`treg-worker usage rollup` cron, and as `treg-worker admin callrecord-partitions`. A partition is
created as a plain table and attached, which takes SHARE UPDATE EXCLUSIVE on `callrecord`, so
inserts and reads do not wait; `CREATE TABLE ... PARTITION OF` would take ACCESS EXCLUSIVE. There
is no default partition for the same reason: every attach would lock and scan it, and
`DETACH ... CONCURRENTLY` refuses to run beside one. Autovacuum analyzes each partition but
never the partitioned parent, so `analyze_if_stale` (in `maintain()`) runs `ANALYZE` on the live
`callrecord` when its row estimate falls below 90 % of its partitions' (the staged table is
analyzed by the swap).

**Retention** is `TREG_CALLRECORD_RETENTION_DAYS`, 0 by default, which keeps every week. With `N`, `drop_expired`
drops the oldest partition whose rows are all older than `N` days, so the last `N` days are always whole.
One week per run, in steps that the next run continues: it notes the new `whole_from`, detaches the
week (`DETACH PARTITION ... CONCURRENTLY`, on a connection of its own to `TREG_DATABASE_URL`, since a
transaction pooler refuses the settings that bound it), and drops its indexes one by one and then the
table with those that an erasure needs, with a pause after each, because removing a large week's files at once holds up other writes. A
step that waits too long for a lock is left to the next run. A drop whose detach has begun is always finished, also
with `N` back at 0. A week stays, and the reason is logged as an error,
while a stored count still has to read it (`_uncounted`: the usage and catalog cursors, the days inside the
catalog window that wait for a repair, and the charges that the spend per key has not read); a count that was never begun holds nothing
up. It stays too unless every day of it that has calls, and the day after it, is exactly `equal` in the operator's
ClickHouse ([old calls](old-calls.md#before-the-rows-are-dropped-here)), asked again right before the detach; where
none is configured, `TREG_CALLRECORD_RETENTION_WITHOUT_COPY` must say that the calls may be lost, so that a worker
that merely lacks the `TREG_OLD_CALLS_*` of the servers drops nothing. A week whose detach has begun is finished without asking again. What goes with a week: its rows in
Activity and `/calls`, the link behind `GET /calls/{id}/result`, and its failure evidence. What
stays: the rollups (`CallUsageDay`, `EndpointDayStat`, `ApiKeySpendDay`) and the ledger. The
rollups read forward from a cursor.

**`callrecord` can begin later than the registry did**, once the swap or a drop has left older calls out.
`call_record_partitions.whole_from` says from which UTC day on it holds every call, or None when no
call was ever left out, as in a plain table. The swap notes the day in the table's comment, in its own
transaction, and a drop before the week goes out of sight. It is never guessed from the lowest row: a young database begins late too, and its days
are whole. What replaces or starts a stored count asks, because a wrong one would stay. It asks in the
transaction that writes, after it read the calls: asked before, the table could be replaced in between.

- A catalog day repair leaves the counts of a day before that alone, and so does the daily recount of
  the spend: what was counted then is right.
- A usage or spend history that is still being built begins there. The spend history and its recount
  begin a day later still, since a call can settle a day after it was made and a charge whose call
  record is gone is "not attributed" for good.
- The admin reports with a window (`reconcile` drift and repeats, `/admin/errors`) return the `since`
  they really cover, and `/admin/archive` its `hits_since`.

"Connected" and the last call before an account deletion fall back to `CallUsageDay`. Some readers
only see less for a while: a Web Arena cursor that starts over (30 days) and the weeks of
a newly approved Showcase app (4; not where its job reads old calls, [showcase](showcase.md)) are short until that many days have passed. A new reader of a long
window belongs on a rollup.

**The swap** from the plain table. The history is copied first and the tables trade names last,
so no reader ever sees a table with part of its history, and only the rename blocks anyone:

1. `0164` widens the columns that store a call record id.
2. `0165` creates the empty partitioned table `callrecord_partitioned` beside the live one, on
   the same id sequence (changed to `bigint`), so ids continue and every cursor stays valid.
3. `treg-worker admin callrecord-backfill --days N` copies the last `N` days into it, newest
   first, in bounded transactions beside live traffic, for as long as that takes, up to the highest
   id when it started; run again, it resumes, and first copies what was written since.
   An id is handed out before its row commits, so after reading that highest id a run waits, at
   most `WRITERS_WAIT_SECONDS`, until every transaction that began before then has ended
   (`tag_spend_rollup.open_writers`; a session that the run's role cannot see, or that has
   `track_activities` off, counts as open, so the role needs `pg_read_all_stats`). Past the limit it copies nothing and reports `waiting` and
   not `done`; a row committing below the copied ids would otherwise be missed for good. Each batch
   notes the id up to which every row is copied (`NOTE_COPIED_UPTO`, in a JSON comment on the table),
   and the next run starts there, never at the highest copied id: an upgrade that stopped may have
   copied past an open writer. The
   proof needs a sequence with `CACHE 1`, and a run refuses another. Each batch creates the week partitions its
   rows need and reads the column list again, so a column added meanwhile is copied from the next
   batch on. By default a batch is 5,000 rows followed by a 0.5 s pause (`--batch-rows`,
   `--pause-seconds`; `--max-replica-lag S` also waits while the read replica is more than `S`
   seconds behind, `pg_last_xact_replay_timestamp()`; without a replica behind the read pool it
   refuses and exits 2, since the primary's lag always reads 0; `--max-seconds S` stops the run
   before the next batch, a wait for the replica included), so the copy leaves the primary and its
   replicas room. The new table grows by about the size of the rows copied and the WAL by as much,
   and the legacy table keeps its space, so check disk headroom and watch replica
   lag while it runs. When it may start, and what a rollback needs first, is in
   [deploy](../ops/deploy.md) ("Swapping the call record table"). A run refuses when its role lacks
   what the swap will need (`_swap_lacks`): that shows days before the release. The first run notes when it started
   (`NOTE_BACKFILL_STARTED`). One run works at a time: it holds a
   session advisory lock (`BACKFILL_LOCK_KEY`), and a second run returns `busy` and does nothing.
   - Each run first deletes the copied rows of teams that no longer exist
     (`delete_rows_of_deleted_teams`: the distinct teams walked through the `(org_id, id)` index,
     each kept only `NOT EXISTS` in `org`, deleted in committed batches with the same pause and
     replica brake between them): what a deletion outside `cascade_delete_org` left.
   - Each run last takes the late `hit`/`verdict`/`cost_charged_micro` values: a row copied before
     its async task ended is stale. `AsyncTaskRecord.completed_at` says when a task ended, so a run
     looks up the calls of the tasks that ended since the first run began, or since the moment the
     last one noted (`NOTE_LATE_VALUES_UPTO`), less `LATE_VALUE_LAG` for the audit queue. The age of
     the call does not matter: a task can wait for a worker for days. A pass that a time budget stops goes
     on where it stopped (`NOTE_LATE_VALUES_PASS`). `done` means that every task which ended before the run
     began was looked at, so the last run before the swap needs a budget that is long enough, or none.
   - Run it once more just before the deploy. A small table skips this step: `0169` copies it
     whole.
4. `0169` trades the names. Its docstring has the steps, the locks and the refusals; each refusal
   leaves `callrecord` as it was, and a run after one goes on from what was copied. What must stay
   true when it is changed:
   - It copies up to an id only once every transaction that began before that id was read has ended
     (`_confirmed_top`), and notes that id for a run after it. Under its lock it copies every row
     above that id that is missing. The first copy into an empty table notes 0 before it starts.
   - All it does from its lock to its commit is one statement (`_swap_under_lock`), so the server's
     `statement_timeout` bounds how long others wait, whatever the client does. A second round trip
     under the lock would undo that. It is bounded by count too (`_MAX_TAIL_IDS`,
     `_MAX_UNCONFIRMED_IDS`, `_MAX_LATE_TASKS`), counted again with the lock held: over a count it lets
     go and catches up outside; out of time it refuses, and never asks for the lock again. Any other lock
     asked for with the table locked must be waited for before too (the id sequence is); if it is taken all
     the same, the attempt counts as time held. `maintenance.upgrade` runs a revision again after a lock
     timeout, so once the table was locked no lock timeout may leave the revision as one (`_swap`): the
     time held would be counted from zero. Waiting for
     the oldest open transaction again before each attempt would never end under steady traffic, so rows
     between the confirmed id and the top are found by an anti-join. Plans that read a whole table are
     off meanwhile.
   - A late `hit`, `verdict` or `cost_charged_micro` belongs to an async task that ended, as for the
     backfill. A new writer of a late value that leaves no such trace would lose it.
   - A lock request that gives up after `_LOCK_TRY` never makes PostgreSQL cancel an autovacuum, so
     a weaker lock that blocks no insert waits for that first (`_VACUUM_TRY`), on both tables and
     their partitions.
   - It notes on the table from which day on every call is there (`whole_from`): without the note a
     recount would take a day the copy began in for whole.
   - It refuses while a stored count still needs a call that stays behind (`_check_rollups`): a
     spend, usage or catalog history whose first build never began or is not complete, or a catalog day
     marked for repair.
   - It refuses while the staged table lacks an index of the live one, or an index of it is not valid.
   A statement prepared before the swap whose result includes `id` is refused from then on (its
   result changed type), and behind a transaction pooler that keeps one server statement per query
   text it stays refused until that server connection closes; so the background pool reads and
   writes no `id` (see "Audit writer").
5. The old table stays as `callrecord_legacy`, until every row in it has been compared; an empty one
   is dropped. No reader looks there and nothing copies from it any more: the backfill refuses once
   `callrecord` is partitioned, since a copy back would race retention, erasure and the late values.
   The legacy table has no foreign key (0140 dropped it) and no default on `id`.

**Columns and indexes move together.** The copy names the live table's columns and the swap
gives the staged table the live table's index names, so until the swap any migration that adds a
column or an index to `callrecord` must add it to `callrecord_partitioned` too, in the same
revision (on the partitioned table an index is created `ON ONLY` the parent, then built
concurrently per partition and attached). `test_the_staged_table_has_the_live_tables_columns` and
`test_the_staged_table_has_the_live_tables_indexes` fail until it does. They build their database with every revision (`upgrade head`), so a later revision
that changes `callrecord` alone fails them; they skip once `callrecord` is partitioned.

`0169` refuses to swap a large table while a call that somebody must still see is not copied, and
changes nothing (`_needed_since`). With [old calls](old-calls.md) that is every call from a whole day
before their line on, so two days at least (`_MIN_HISTORY_DAYS`). Without them it is every call that
retention keeps, so all of them when it is off: nothing else would show the others.

A rollback of `0169` is code only, to the build before it, which runs on the partitioned table
unchanged; its downgrade, for a small database, copies back every row and the three late values in statements that block every audit insert. The
operator's steps are in [deploy](../ops/deploy.md) ("Swapping the call record table").

A team deletion and a copy batch exclude each other through the transaction advisory lock
`CALL_RECORD_COPY_LOCK_KEY`, so no copy of a deleted team's row is committed after the deletion's last pass. The deletion takes it shared,
before that pass, already holding row locks; a batch takes the erasure lock (below) and then only
tries this one, exclusive (`lock_copy_batch`), and on failure rolls back, freeing both, and
retries the same rows. `0169` does the same around each catch-up batch (`_copy_batch`). A batch that waited instead could close a cycle with an erasure and a
deletion of several teams.

**A row rewritten long after it was written must be rewritten in the copy.** The backfill carries
only the three late values above. An erasure of call data
([archive](archive.md), "Erasing specific call data") rewrites rows of any age, so
`evidence_retention.erase_for_calls` runs the same statements on every table
`call_record_copies` (`governance/teams.py`) names, in the same transaction; otherwise the erased values would
come back when the copy becomes the table readers read. The copies are `callrecord_partitioned`
before the swap and `callrecord_legacy` after it, where the values would only stay on disk, and a week
that retention has begun to drop, which `callrecord` no longer shows (a team
deletion and the purge of old evidence reach them all too). It
and each copy batch (`_copy_ids`) take
the transaction advisory lock `ERASURE_LOCK_KEY` (`wait_for_copy_batches`): without it a batch
that read the live rows before an open erasure committed would copy what the erasure removes.
The batch takes the lock in its own statement before the `INSERT ... SELECT`, so that statement's
snapshot is taken after the erasure committed. `0169` takes the same lock around each catch-up
batch. Its swap transaction copies only while it holds ACCESS EXCLUSIVE on `callrecord`, which no
open erasure or team deletion can have touched, and takes the erasure lock with it, so an erasure
started then waits for the swap. A new writer that rewrites old `callrecord` rows needs the same treatment.

The purge of expired evidence (`evidence_retention.purge`) covers the copies too, with one cutoff
for the whole run and no lock held while it scans: it blanks the table a backfill copies from,
in committed batches, then takes and releases the erasure lock once, then blanks the copy. A
batch that read a row before it was blanked has committed by then, and a later one reads it
blanked.

**The readers of `callrecord.id` stay on direct connections until the swap is done.** A statement
that returns the id is prepared with its type; when the type changes, a direct connection fails
that statement once and prepares it again, but a transaction pooler keeps the server statement
and refuses every later run. The audit writer returns no id for that reason ("Audit writer"),
and `0169` refuses, changing nothing, while `TREG_API_DATABASE_URL` is set and the table holds
rows; it may be set again once the swap has run. A numeric call id in `GET /calls/{id}/result` is read as a row id up to
the 64-bit range (`call_history.result`).

Why a copy and not a view or two reads: a view over both tables must cast the legacy `integer` id
to `bigint`, and a cast column cannot use the legacy indexes, so every read by id would scan the
legacy table; reading both tables in code would change every reader and writer of the table. The
copy keeps one table and one read path.

Before the swap, team deletion also deletes the team's rows from `callrecord_partitioned`, in its
last pass, after the team guard. While `callrecord_legacy` exists: only an erasure of call data
writes it; and team deletion deletes the team's rows from it too (`cascade_delete_org`). The admin total sums
the partitions of `callrecord` and leaves it out: its recent rows are the same calls.

**Autovacuum.** Storage settings on a partitioned parent do not reach its partitions, so `ensure`
gives each week the settings alembic `0160` gave the plain table (`STORAGE`), and `0169` gives them to
a week made without. A busy week is large enough to need them: with the server's defaults its rows
would wait for one late, long vacuum, and its statistics would lag behind a tenth of the week.

## `IdempotentCall`

A caller-scoped replay cache keyed by `(membership_id, key)`. `delete_membership` removes it
explicitly and the FK cascades as a backstop, so token revocation never 500s on a cached answer.

- `request_fingerprint` hashes method, path, query and body, a JSON body as its canonical
  serialization (`_canonical_json`); a row stored with the raw-bytes fingerprint still matches
  the same bytes (`_raw_request_fingerprint`). A 409 on a live `pending` row names its `call_ref`.
- `surface` is `call` or `table`, the surface the label was taken on: a retry on the other one is
  the 422 mismatch, since `/table/` returns a reshaped answer. NULL on labels stored before 0128,
  which replay on either surface as before rather than becoming a new paid call; they expire
  within the window.
- `request_fingerprint` also hashes the route variant (`:pro`, `:flash`, `X-Treg-Route`) when one was
  asked; `route_variant` (Alembic 0156) keeps the first answer's `X-Treg-Route-Variant`, which a
  replay restates rather than recomputing from rules published since. NULL on rows before 0156.
- A `pending` row is a lease owned by one call's `call_ref`: the owner renews `created_at` every
  `IDEMPOTENCY_LEASE_RENEW_S`, and every store, release and renewal is fenced on `call_ref`.
- A lease older than `IDEMPOTENCY_STALE_PENDING_S` with no open hold or pending async task under
  its `call_ref` (and children) is closed by compare-and-swap with a stored terminal 410
  (`idempotency_response_lost` with the charge when the ledger shows one, else
  `idempotency_outcome_unknown`). The key never runs again: a lapsed lease does not prove its
  owner stopped. Rows without a `call_ref` answer 409 until they expire.
- A completed 2xx with NULL `response_body`, no archive pointer and no `response_object` looks up its
  [answer copy](media.md#private-answer-copies) by `call_ref`. A real empty body is stored as
  zero bytes. Missing copies return 410. A charged spool without a copy keeps a 410 receipt,
  as does an answer over `archive_max_body_bytes` with no copy.
- A 2xx answer of `TREG_IDEMPOTENCY_OBJECT_MIN_BYTES` or more (0, the default, turns it off) goes to
  the archive's bucket as `retry-answers/<random>/<sha256>`, and `response_object` (Alembic 0175)
  names it with `response_body` NULL: a few large answers are most of the bytes this table writes.
  The response does not wait for the upload (`idempotency._start_storing`, drained at shutdown),
  whose row write takes the background pool.
  Until the row is finished the claim stays `pending`, so a retry meanwhile gets the 409, and a
  process killed first leaves a stale claim, closed with the 410 above. A failed upload, or more
  than `_STORING_MAX_BYTES` waiting, keeps the answer in the row.
- A replay reads that object after its session closes and checks its hash: a missing or altered one
  answers 410 `idempotency_response_lost`; a store that does not answer, 503
  `idempotency_response_unavailable`, since a retry with the same key can still succeed. Each object
  belongs to one row, so a call erasure deletes it at once, and closes a claim whose upload is still
  running so that the upload's own object is deleted when it ends. A delete the store refuses leaves
  an object no row names to the lifecycle rule. **Expired rows and deleted teams leave
  theirs to the bucket's lifecycle rule: give it one that deletes `retry-answers/` after 2 days.** Turn it on only once every web and
  worker process has 0175: an older one answers such a retry with a 410, and its call erasure misses
  an answer still being uploaded.
- The per-call expired-label sweep deletes at most `IDEMPOTENCY_SWEEP_BATCH` rows with
  `FOR UPDATE SKIP LOCKED`, so a member's concurrent calls never queue on each other.
- `treg-worker idempotency prune` (hourly) deletes expired completed rows for every team, leaving a row
  someone else has locked (`FOR UPDATE SKIP LOCKED`) for the next run, then
  `trim_archived_answers` drops `response_body` from a live `done` 2xx row whose call's archive answer
  `archive.bytes_on_file` confirms and whose own sha256 matches; after hashing it holds those keys `FOR SHARE SKIP
  LOCKED` and re-checks the answer in its UPDATE, so row retention cannot remove it meanwhile. The UPDATE
  also re-checks that the row is still a 2xx, so an erasure committed meanwhile keeps its 410. A call kept
  as one object (`request_text` is not NULL) keeps its retry answer until it expires, even when the
  archive has the same bytes: they are another call's, whose erasure would not know of this one. The row keeps `archive_key_hash` /
  `archive_content_hash`; a replay reads the bytes with `archive.answer_bytes` (the newest version
  that kept them) after its session closes, hash-checked, and answers 410 `idempotency_response_lost` if they are gone, never a new run.
  The trim reads a page's bodies in groups of at most `_TRIM_READ_BYTES` (one answer alone when it is
  larger), sized before any body is read, so the worker's memory does not grow with the answers' size.
  On PostgreSQL only one run goes at a time (`infra.db.only_one_run`). The trim does not re-read the
  live day each run: it starts after `resume_after`, the last id up to which every row was decided,
  which the worker saves in `Ephemeral` after each committed page. A row stays undecided while it
  is a live pending claim (not expired, renewed within `IDEMPOTENCY_STALE_PENDING_S`), younger than
  `min_age_s`, its archive key was skipped by `FOR SHARE SKIP LOCKED`, or the time budget ran out
  before its update; a dead claim is passed over and kept. The walk stops at the first page whose
  rows were all claimed less than `min_age_s` ago (the claim time is `expires_at` less the window:
  a lease renewal rewrites `created_at`, never `expires_at`), and at the budget, checked before
  every group of bodies and every update. A replica that cancels one of the trim's reads (a recovery
  conflict) or closes its connection between two gets the page again after a pause (`_CONFLICT_WAITS_S`, no page
  session open): one long query
  can use up the replica's standby delay, and then every query is cancelled until replay catches up.
  Cancelled after the last pause, or with too little budget to wait, the walk ends before that page and
  the next run continues from the saved `resume_after`, which an undecided row can hold on an earlier
  page; a connection still lost after the last pause fails the run. The read is never moved to the
  primary. A row passed over before its archive link existed keeps its own copy until it
  expires.

## Caller tags (`X-Treg-Meta`)

`TagSpend` and `MemberSpend` (one row per metered call of a member whose daily spend limit applies)
are written only by `domain/money` inside the money transaction; `TagBudget` rows are
auto-created on first sighting (two concurrent first sightings share one row; the loser's insert
conflicts in a savepoint and reads the winner's) and bound tag cardinality. `RunRecord`, `AsyncTaskRecord`,
`AsyncResourceRecord` and `CallTask` carry nullable `tags` snapshots; no historical ownership is inferred, so NULL
snapshots are invisible to pinned readers. The reserve entry's `LedgerEntry.meta.tags` freezes
attribution, allowing scoped ledger-only reads after audit loss. Design: [money](money.md).

## OAuth (the MCP authorization server)

`OAuthCode` and `OAuthRefresh` are in `ORG_SCOPED_MODELS`; `OAuthGrant` is cleared explicitly by
`cascade_delete_org` because its FK is named `current_org_id`. The cascade revokes the union of
families that name the deleted team through current authority or any historical
`OAuthRefresh.org_id`: deleting only a retired provenance row would erase the replay evidence
while leaving live descendants usable. `OAuthRefresh.org_id` is immutable issue provenance; moving
a family updates only `OAuthGrant.current_org_id`. A used code is deleted, not flagged. See
[mcp-oauth](mcp-oauth.md).

## `Referral`

Two UNIQUE columns arbitrate, not application code: `referred_org_id` (an org is referred once)
and `qualifying_payment_intent` (one payment funds one qualification). Every terminal status is
kept, never deleted. `User.referral_code` is on the user, not the org, because anyone may create
unlimited orgs. `Referral.card_fingerprint` is Stripe's opaque per-card id, not card data, and
lives only here so `Org` keeps its no-card-data posture.

`User.referral_affiliate` defaults false in both model and database; its version starts at zero.
`ReferralAffiliateEvent` is durable operation history, committed with the flag, independent of
best-effort call audit. It stores the authenticated principal, reason, old/new flag, operation UUID
and version. User id plus user creation time identifies the account incarnation; no foreign key
allows history to survive deletion without being attributed to a later SQLite account reusing its id.

## Async DB (`src/treg/infra/db.py`)

Three async engines against one database (`session_maker` for the API, `admin_session_maker`,
`background_session_maker` for audit, archive writes and workers) form a bulkhead; sizes and
timeouts are in [deploy](../ops/deploy.md), Database pools. On SQLite all three alias one engine,
which keeps the file in WAL mode so an open read never holds up a commit.
The request session commits before the relay ([proxy-model](proxy-model.md)).

- **Timestamps are naive UTC.** Columns are `TIMESTAMP WITHOUT TIME ZONE` and asyncpg rejects
  tz-aware values, including query parameters compared with them. Use `timeutil.utcnow_naive` and
  `timeutil.as_naive`.
- `verify_db()` is the read-only lifespan and worker guard: it refuses a missing Fernet key on a
  real database, requires the stamp at head, refuses a known older revision, and warns but serves
  on an unknown newer one (all digits and above this build's head, `db._is_newer_revision`) so an
  additive release can roll back; any other unknown stamp is refused.
- `dispose_engine()` closes pooled connections before a maintenance event loop exits, so a later
  loop never inherits connections bound to a closed one.
- `reset_db()` is test-only: it deletes every row (one probe names the tables holding any, and only
  those are emptied), rewinds Postgres sequences and stamps head, rebuilding the schema only when
  its column-and-index fingerprint changed. The fingerprint is read only after some engine in the
  process ran DDL (a listener on every `Engine`, installed by the first reset, so a server never
  carries it), and only then are the pools disposed, so no connection keeps a statement prepared
  against an old table; otherwise pooled connections live on into the next test, as a server's do
  between requests. It works a few tables per transaction: Postgres's lock table is shared by every
  database on the server, and parallel test workers each locking every table at once exhaust it.
- `TREG_READ_DATABASE_URL` adds `read_session_maker`, read-only by default (PostgreSQL read-only
  transactions, SQLite `PRAGMA query_only`); these guard accidents, not deliberate SQL. Failures
  never fall back to the primary. Authorization always stays on the primary. Replication and lag
  are the operator's job ([deploy](../ops/deploy.md), Optional read replica).
- `own_connection_session()` is a session on a connection of its own to the primary, outside every
  pool, closed after use, with a connect timeout and a server statement timeout: for a reader that
  must still work while the pools are exhausted (the opt-out list reload, [suppression](suppression.md)).
  It costs one extra connection per process while it runs. SQLite: an API session.

### Statements that commit on their own

`autocommit_connection()` is an API-pool connection in `AUTOCOMMIT`: each statement is its own
transaction, committed by the server before it answers. Use it for one conditional UPDATE of a
row many concurrent requests update, where the row lock would otherwise last until this process
sends `COMMIT`; under load that wait, not the statement, is what the next request queues on. The
per-member daily call counter (`take_daily_slot` on `/call/`) is its user, and so is the team
snapshot's version read, for which it saves the `BEGIN` and `ROLLBACK`. The commit still waits
for the WAL flush. `background=True` takes the connection from the background pool; the archive's
first recording of a question uses it (`archive._store_first`), and that statement turns the WAL
wait off for itself.

`read_session()` is an ORM session on such a connection, for reads on the request path that need no
transaction around them: the archive lookup, the day's committed spend, the org row auto top-up
looks at after a reserve. It sends the reads alone, without BEGIN and ROLLBACK. In READ COMMITTED
each statement of a transaction already read at its own moment, so nothing they can see changes. A
read bounded by `SET LOCAL` (the tag-spend check) needs its transaction and keeps it.

### Commits that do not wait for the WAL

`commit_loss_tolerant(session)` commits with `SET LOCAL synchronous_commit = off`: PostgreSQL
returns before the commit record reaches disk, so the writer does not queue on the WAL flush.
The commit is still atomic and visible at once; a primary crash can take back only the last few
WAL-writer cycles of such commits, each whole. Any later synchronous commit flushes the WAL up to
its own record, so a durable transaction that read one of these rows keeps it. SQLite commits
plainly.

A single autocommit statement gets the same with `set_config('synchronous_commit', 'off', true)`.

It is for transactions whose every row may be lost: the audit batch (`CallRecord`,
`SearchLog`, `SearchMiss` and its `EndpointStatDirty` markers), the archive's cache recordings
(`ArchiveKey`, `ArchiveSnapshot`, the zeroed `ArchiveEndpointStat` row), its body prune, demand
touches and running-total flushes. Each
is already best-effort or recomputed, and a lost one costs a statistic or a cache entry a later
call makes again.

It is never for:

- money (ledger, holds, credit blocks, the balance, call charges, tag spend, budgets): a balance
  that went back after a caller was told it changed;
- `ArchiveKeyOrg`, written inside the settle transaction;
- `IdempotentCall`: a claim lost after the call started lets a retry under the same key run, and
  be charged, a second time;
- an archive recording that is not a caller's answer: a task's terminal answer
  (`origin="async_terminal"`) is the copy `GET /calls/{id}/result` serves after the poll; and a
  private recording (an org's or a connection's question) whose body
  is already in object storage, since team erasure finds that object only through its snapshot;
- the pruner, which pairs its rows with object deletes.

An audit batch that queues the delete of an erased call's object commits durably.
`tests/test_loss_tolerant_commit.py` names the callers and the tables they may write, and runs a
metered call to show reserve and settle stay synchronous.

## Alembic execution and the adoption floor

All production schema execution goes through `maintenance._upgrade_schema`. An empty or stamped
database runs `alembic upgrade head`; a non-empty unstamped database is refused without inspection
(it must pass through adoption release 0.14.x); an unknown newer revision is refused. Scripts ship
inside the wheel; Alembic runs through `asyncio.to_thread` because `env.py` owns its own
`asyncio.run`. On Postgres `env.py` sets `lock_timeout` from `TREG_MIGRATION_LOCK_TIMEOUT_S` (2 s) and
commits each revision separately, so `maintenance`'s bounded retry resumes at the revision that
timed out ([deploy](../ops/deploy.md), PostgreSQL lock queueing).

- The drift guard upgrades to head, autogenerates against `SQLModel.metadata` and requires an
  empty diff (SQLite in the suite, Postgres in CI).
- `test_alembic_expand_safety.py` permits a closed set of additive operations in `upgrade()`.
  Anything else must set module-level `contract = True` and name its rollback floor in the
  docstring.
- Build indexes on large tables in a separate revision, `CONCURRENTLY` on Postgres, never while
  holding column DDL locks; keep a valid existing index, rebuild INVALID debris from an
  interrupted build, and restore the normal timeouts afterwards (`0036`, `0072` follow this).

## Audit writer (`audit.py`)

The `record_*` functions schedule best-effort writes on `background_session_maker`; they
never delay or fail a proxied response. A loop-bound semaphore limits active writes and
`_MAX_PENDING` sheds excess rows. Write failures and shed rows log at ERROR. `drain` loops until the
queue is empty, including tasks added during shutdown. Call records go in through `_insert`, one Core INSERT with
`inline()` that returns nothing: an ORM insert would return the new `id`, and a prepared statement
whose result changes type (the swap to a 64-bit id) is refused on every later run behind a
transaction pooler, which keeps one server statement per query text. The other models go through
the session. `_known_fields` filters telemetry against
model fields so one new field cannot discard a row; schema and telemetry changes still land
together. Audit is lossy analytics and diagnostics: money must use the synchronous ledger. Each
batch commits without waiting for the WAL flush ("Commits that do not wait for the WAL").

## Product analytics writer (`analytics.py`)

The same lossy discipline, with PostHog's `/batch/` as the sink. `capture()` is synchronous and
never raises (call sites sit inside the Stripe webhook, where an exception would 500 and retry an
already-credited payment); it queues up to `_MAX_PENDING` and one flusher micro-batches. An empty
`posthog_key` turns the module off. Server events disable GeoIP and keep person-profile processing
on for lifecycle and grouped events, because PostHog drops group associations on personless events.
A personless event whose `distinct_id` already has a person is still billed as identified, so
personless server events go out as `treg-server-personless`; `treg-server` keeps the grouped
server events and `$exception`, which PostHog always person-processes.
When person-profile processing is on and `distinct_id` is a real user email (excluding internal
`*.treg.local` and non-email identifiers), `capture()` also attaches `$set.email` so PostHog
populates `person.properties.email` without requiring a browser `identify` call or extra database
lookups.
Every event carries `build` and `archive_config` (a digest of the archive settings that change what
a call does) so an analysis can be bounded to one version or configuration. A high-volume event
that is sampled sends its routine outcomes at a configured share and every other outcome in full;
each such event carries `sample_weight` (100 divided by the share it was kept at, 1 when sent in
full), so a count is the sum of `sample_weight`, never the number of events. It drains last in the
lifespan, after `audit.drain()` and `archive.drain()`, because those report their losses into it.
Server events never carry URLs, search data, bodies or amounts beyond their declared fields;
`funnel_surface` accepts only fixed names. `tool_called`'s `failure_kind` is likewise a fixed
failure name, never the refusal's detail
([proxy model](proxy-model.md#responses-and-diagnostic-evidence)).

**Call sampling.** `infra/call_event_quota.py` decides in the flusher, off the call path, which
`tool_called` events are sent; `callrecord` and [call events](call-events.md) stay the complete
records. A call is sent in full while its user in that team has made `TREG_TOOL_CALLED_FULL_LIMIT`
(default 100) calls or fewer that UTC day, or while its session (`mcp_caller`, else `session`) has
quota: its first 10 calls, and `TREG_TOOL_CALLED_FULL_LIMIT` more after each `catalog_search_called`,
for the 30 minutes an episode lasts. Every other call is sent at `TREG_TOOL_CALLED_SAMPLE_PERCENT`
(default 1; 100 turns sampling off), where the attempts of one routed call share a single draw, so
they are kept or dropped together. `gateway_failed` is always sent and spends no quota. The counts
are shared through `infra/kv.py`; while it cannot answer, every call is sampled. So sum
`sample_weight` for calls, failures and money (a routed call grouped from its attempts weighs their
minimum), count users, teams and sessions directly, and never read one busy user's events as their
whole history.

A sample cannot give a provider's calls per minute, which is what its rate limits are judged by. So
`infra/provider_call_minutes.py` counts, before sampling, every uncached call on the server's own key
(`tier` `platform`), and each process sends one `provider_call_minute` event per minute: `minute`
(UTC) and `rows`, each with `endpoint_id`, `status_code`, `refused_by`, `capacity_signal`,
`failure_kind` and `calls`. Sum `calls` over all events of a minute; a process may send a minute in
more than one part.

`catalog_get_called` and `catalog_search_called` are built by `application.discovery_events`, one
property set for MCP (`source` `mcp`) and the CLI's
`/catalog/search` and `/catalog/endpoints/{id}` (`source` `cli`: a request that sends
`X-Treg-Client-Version`). They are personless (`$process_person_profile: false`,
`$geoip_disable: true`, a bearer digest as distinct ID), so they name the team as a plain `team`
property, never `$groups`.
`catalog_get_called` records endpoint IDs only from the resolved catalog row, a publicly listed hub tool or
a [public skill](public-skills.md).
It distinguishes the requested `variant` from `call_template_variant` and reports `daily_free_offered`,
`daily_free_left` and `daily_free_used_up`. Unknown balances leave both balance fields null.
`requested_limit` records the caller's integer `limit` from 1 to 1000 on any outcome, otherwise null.
For successful routed answers, `routed_providers_truncated` says whether the page omitted providers
and offered a `limit` hint (false for full lists, null for other outcomes or non-routed tools).
`catalog_search_called` records outcomes, counts, response size and timing. Its `top_endpoint_id`
is present only when the first result is in the public catalog. It carries no query text.
`search_id` is random per answer, stored on the answer's `SearchLog` row too, and never shown to the
agent. `shown_endpoint_ids` and `shown_jobs` are the first 25 endpoint ids and capabilities on the
page, a hub tool's id only while the hub is not limited. The job-first answer's `judge_ms`,
`judge_error` and `baseline_empty` ride on the same event, set only where it ran. Where the judge
answered, the event also carries its scores: `judge_top_fit` (the highest fit over every unit it
read), `judge_kept` (how many units reached `search_judge_keep`), `judge_name_p` (the probability
that the query is only a name), and `judge_platform` (a catalog platform slug, or `none`) with
`judge_platform_conf`. Each is the value the verdict compared with its threshold, so fits and
`judge_name_p` are not rounded, unlike `SearchLog`'s. They are absent, not null, when no judge
answered (v2 did not run, the caller was rate limited, the judge timed out or failed), and
`judge_top_fit` is also absent when the recall gave the judge no unit.
The flags `free_only` and `daily_free_unsupported` describe the request. `daily_free_shown`,
`daily_free_used_up_shown`, `daily_free_routed_shown` and `daily_free_template_shown` count marked
rows, exhausted rows, marked routed rows and templates actually using `:free` on the returned page.
Token-hashed MCP events set `$process_person_profile: false` and `$geoip_disable: true`. An OAuth
token's digest changes on every refresh. These events use a plain `team` property when the slug
is available because PostHog drops group associations on personless events.

**Episode join.** A search, the gets after it and the call it led to join at analysis time: the same
caller within a time window, where the call's `endpoint_id` or its capability is in the search's
`shown_endpoint_ids` or `shown_jobs`. Search, get and `tool_called` name the caller with the same
properties; the distinct ID differs by family (bearer digest, or email on `tool_called`) and is not
part of the join.

- `mcp_caller`, on MCP events: a bearer digest, or a keyed OAuth user-and-team HMAC digest
  (`session.derived_key("mcp-caller")`) that stays stable across token refreshes. It also joins
  `hint_attached` and `mcp_hint_rendered`.
- `session`, on CLI events: `X-Treg-Session`, one agent task.
- `team`, the team slug where the request already holds it. Telemetry never reads the database or
  calls a service for it, on either surface. MCP takes the OAuth grant's or an identity token's team,
  or a slug the tool resolved for its own answer. The CLI takes a team-pinned token's team, the agent
  search's identity, or a caller the sponsored cache already kept (`routers.sponsored.already_known`).
  Otherwise `team` is null and the analysis takes it from another event with the same caller key:
  any MCP event with the same `mcp_caller` (a stable digest), or a `tool_called` with the same CLI
  `session`, which always names its team. A CLI episode that ends without a call and whose events
  named no team stays without one.

An episode's output experiment arms are its search's `exp_<factor>` properties. `tool_called` does
not carry them: arms are fixed per unit for as long as a factor's config is unchanged, so the
search's arms are the call's.

**Output experiments** (`application.output_experiments`) deal callers into arms of experiments on
catalog search and get answers and [team MCP replies](mcp-oauth.md#team-mcp-at-mcp).
A factor and its arms are named in code
(`FACTORS`, the control first; a view branches only on a factor named there); `output_experiments`
(JSON) gives each its integer weights summing to 100, its own salt and `enabled`. Anything else,
including an unknown factor or arm, two factors sharing a salt, or unparseable JSON, runs no factor
and logs why once. The arm is `sha256(salt, unit) % 100` over the weights; separate salts let
factors run at once and cross. The unit is read from the bearer alone, with no database or service
work: the user id a signed token names (an identity token, a team's Default key, an MCP OAuth access
token; one id space, so one person has one arm on the CLI and MCP and keeps it across OAuth
refreshes), else a digest of the bearer itself (a hash-backed key: an agent key or an additional
named key). A caller without a token is in no factor, and so is the Python CLI, which renders
its own text: on the CLI routes only a request for the rendered view (`X-Treg-View`, which the
binary CLI sends on every catalog page) is dealt. The router or MCP tool deals once per request
and passes the arms to the view and to `catalog_search_called` / `catalog_get_called`, which carry
one flat `exp_<factor>` property per applicable factor.

Team MCP always strips string `title` annotations from the schemas in `tools/list` and exposes
`call.response_fields` and its `projection` receipt. Factors prefixed with `mcp_` apply only to team MCP.
With `mcp_get_siblings=cap_10`, `catalog_get` reports the full count in `siblings_total` when the
sibling limit applies, and `catalog_get_called.siblings_count` counts the rows shown.
`siblings_eligible` says whether the cap would remove any rows, including in control.
With `mcp_media_lift=lift`, interactive clients can receive [download links](mcp-oauth.md#team-mcp-at-mcp)
in place of embedded media in a JSON answer.
With `mcp_routed_list_template=output_only`, [catalog templates](mcp-oauth.md#catalog-requests)
for routed lists ask `call` for `output` only.
Team discovery events and `_capture_mcp_event` carry the bearer's assignments when enabled,
including controls. CLI discovery events omit all MCP-only factors.
Team `call`, `catalog_search` and `catalog_get` always encode dictionary replies as compact JSON
text. Discovery events measure `response_bytes` as the compact UTF-8 size of the answer before
`structuredContent` padding and MCP framing.

With `mcp_free_handoff=handoff`, team MCP catalog notes and [free call stops](mcp-oauth.md#team-mcp-at-mcp)
ask for user approval before switching to a paid call. Both active arms queue one unsampled,
personless `mcp_free_handoff_evaluated` per eligible stop on `call` or `call_media`. It records
`arm`, `stop_kind` (`endpoint`, `team` or `free_call_max`), `tool`, catalog `endpoint_id`, `call_ref`,
`http_status` and whether the handoff hint was shown (`hint_shown`). Replays, concurrency limits
and limits without a recognized scope are excluded.

`mcp_answer_rendered` measures the complete serialized MCP response before gzip in `payload_bytes`.
`body_bytes` measures the original answer before lifting files or projecting fields. Both arms check
`lift_eligible` by client, copy policy, embedded file signature and size before the arm decides delivery.
Eligible answers, downloads, binary or generated media, upstream failures, intake saturation,
`call_media` errors and file-copy delivery errors stay in full. Other answers of at least 224 KiB use
`TREG_MCP_ANSWER_RENDERED_LARGE_SAMPLE_PERCENT` (default 10, floored at the routine rate); remaining
answers, including routine non-2xx `call` responses, use `TREG_MCP_ANSWER_RENDERED_SAMPLE_PERCENT`
(default 1, 100 keeps all), keyed by the base call reference. Sum `sample_weight` to estimate counts.

The price factors in `routers/views/prices.py` apply to the CLI and team MCP.
`routed_price_v2` replaces `routed_price`; enabling both invalidates the configuration. Control
keeps the list price. On search, `typical` shows the estimated cost per successful call and
`typical_p90` adds its p90. Both show the p90 on get. Legacy `routed_price=typical_p90` still
shows both. Estimates require a full observation window (`stats.routed_costs`). In v2 every arm
reads the same estimates, including control, so eligibility and page units do not depend on treatment.
`price_units=per_1k` decides once per answer: when the median of per-unit prices (a range's top,
a routed estimate's typical cost) is under $0.1, prices read per 1K of their one-word billing unit.
In every v2 arm, or either legacy price treatment, MCP catalog rows and the get endpoint carry
`price` beside unchanged `usd_per_call`, `usd_range` and `cost`. A routed id's MCP get includes
the CLI price and route prices even outside experiments.

V2 nonempty search events count routed ids with a usable estimate (`routed_price_eligible`)
and those actually quoted (`routed_price_shown`, zero in control). `price_per_1k` records the page
unit choice. Count these on MCP answers and successfully rendered CLI text only. On CLI,
`catalog_output` records the requested mode, `text`, `json` or `unknown` (older binaries). A
request for the view alone cannot establish exposure: even JSON clients request that envelope.

Events that identify a call use `call_ref`.

`mcp_routed_deadline` measures non-replayed team `call` replies for the default order of
`treg.people.email.find` in the two `mcp_email_deadline_rate` groups (off at zero).
It records `arm`, `endpoint_id`, `budget_s` (null in control), `elapsed_ms`, `status_code`,
non-skipped `attempts`, `served_by` (the serving endpoint or null), `route_outcome` and the
router's nullable `hit`. `async_polls` counts all polls including nested checks.
`final_async_polls` counts only the last async attempt on the root route.
`async_skipped_budget` counts async candidates skipped for lack of time.
`check_pending` and `check_reason` describe the returned verification (false and null
when absent). `budget_exhausted` means a shortened wait returned pending or the budget
prevented a new async attempt or check. The event omits call and task IDs, inputs and answers.

`mcp_call_refused` counts preflight and forward refusals by fixed `failure_kind` and recognized
`variant`. A malformed `call.response_fields` selection has `failure_kind="invalid_projection"`.
The event records endpoint, provider and capability only for a resolved catalog row, plus a
suggestion count for unknown endpoints. Only `unknown_endpoint` with a string ID adds
`unknown_segments` (dot-separated count, zero for an empty path, capped at ten),
`unknown_known_provider` (including `treg` and catalog names ignoring case and separators),
`unknown_has_routed_prefix` (`treg.`), `unknown_has_upper` and `unknown_has_slash` from the trimmed
path before any query or fragment. `unknown_has_query` checks for `?` anywhere in the ID.
No part of an unresolved ID is recorded.
For `unknown_argument`, `unknown_arguments` holds up to
ten undeclared top-level names in sorted input order, each capped at 64 printable ASCII characters.
It is null for other refusals or when no name survives filtering. Values and nested keys are omitted.

`mcp_call_recovery_shown` records fresh treg 400 and routed 422 guidance on `call`. It names the
`tool`, receipt's `call_ref` when available, catalog `endpoint_id`, `provider`, `capability` and
`error_code` (`catalog_parameter_invalid`, `method_mismatch` or a recognized routed `detail.error`).
`rule` is a fixed classification of the refusal, with `other` for unrecognized rules.
`slot_kind` is `url`, `body`, `headers`, `query_only` or `other`. `has_call_template` and `has_reason`
indicate whether recovery supplied a template and explained the refusal.
The event omits parameter names and values, error text, templates and bodies.

Sponsored calls report `funding=sponsored` on `tool_called`,
including parameter and admission refusals. `sponsored_charge_micro` is the charge computed for the
sponsor. A sponsor refusal can include an internal `sponsor_refusal_reason` label.

`mcp_balance_called`, `mcp_my_tools_called`, `mcp_resources_list_called` and `mcp_feedback_called`
record `tool`, a fixed `outcome` and `duration_ms` with the anonymous MCP caller and surface.
The two lists add the returned `count`, and resources add `result_source` (`platform` or `byok`).
Feedback adds only the validated `category`. Unavailable list and feedback fields are null.
Balance includes a fixed `failure_kind` only when team selection or membership lookup fails,
and `http_status` only for membership refusals; successful (`outcome="ok"`) balance calls are
sampled at `TREG_MCP_BALANCE_EVENT_SAMPLE_PERCENT` (default 1) with `sample_weight`, while
refusals and errors stay in full (`sample_weight = 1.0`). These events omit balances, list entries,
resource filters, feedback text and references, and raw error details.

`mcp_hint_rendered` records whether a hint header became an invitation
in the tool result, with a fixed drop reason when it did not. Rendered `review` and `feedback`
events are sampled at `TREG_HINT_EVENT_SAMPLE_PERCENT` (default 1) with `sample_weight`; `mark`,
`custom` and suppressed (`rendered=false`) events stay in full (`sample_weight = 1.0`).

`mcp_review_submitted` distinguishes `review` from `prior`. Only a new review counts as
`inserted`. A duplicate is `refused` with `already_reviewed`, and a timeout is an error with
unknown persistence. The event carries the rating, reason presence and row count without free text.

`mcp_call_result_called` records call history and result reads, including paging, download presence,
file count, indexes and media classes. Only a successful read records `stored`, `routed` and the
authorized result's reference as both `call_ref` and `call_id`, even for a lookup by row number.
When `stored` is false, `call_history.unavailable_reason` maps the note to a fixed category.
The note and the caller's lookup string stay private. Lists, misses and errors leave these fields
null. `failure_kind` classifies team, membership and history failures, cancellations and exceptions.
`http_status` records member refusals, history errors other than a missing call and the two typed
503 responses. Both fields are null for `not_found`.
`mcp_alternatives_suggested` records the failed
catalog `endpoint_id`, its `capability` and `status_code`, plus `suggested_count` and ordered
`suggested_ids`. Outcomes and reasons use fixed values. These events omit caller argument text,
private tool IDs, validation messages and response bodies.

**Faults.** `capture_fault` sends `$exception` with a fixed `treg-server` identity, the exception
class and at most 500 characters of the supplied message or, by default, the exception string.
It replaces URL query strings with `?[redacted]` before truncation and never sends frames, locals,
bodies or user identity. `FaultCaptureHandler` mirrors
ERROR+ records, ignores the `treg.analytics` tree, and is installed on root and directly on
`uvicorn.error` (which does not propagate to root). Repeats roll up per `(fault type, site)` window:
the first is reported at once and the count is released on the flusher's timer and in `drain()`,
never on the next occurrence. A window's payload is fixed at construction because PostHog
fingerprints on type plus value; `sum(fault_occurrences)` is the true total. Cost is bounded by key
cardinality, not a global rate, so one loud key cannot silence others.

**Losing data is ERROR, not WARNING.** `FaultCaptureHandler` starts at ERROR, so a loss logged
below it is invisible to alerting. Degradations that cost nothing (an archive lookup falling back
to a live call) stay at WARNING.

**Money diagnostics** (`infra.money_timing`, `money_admission_reporting`, `infra.kv` lease
diagnostics, `infra.money_trace` and its runner) are bounded, per-process, best-effort summaries.
Their contract for anyone changing them: they issue no SQL, add no awaits to money operations,
never change a transaction boundary or swallow an exception or cancellation, and carry no SQL text,
parameters, amounts, exception messages, keys or tokens. Org and call ids appear only in bounded
slow-operation logs, never as aggregate dimensions. A backend PID is reusable, so join trace records
by `app_txn_id` and time interval. A pool behind a connection pooler records no backend PID: the
id its client sees is the pooler's. PostHog is a lossy diagnostic sink, never evidence that a charge
committed; short-lived workers are verified from their local exit summary. The quota fail-open
summary is described in [org-endpoint quotas](org-endpoint-quota.md#store-contract).

## `CapabilityPin`

A gate, not a hint: a catalog call to a different provider of a pinned capability is refused in
`_resolve_marketplace_call` before anything is reserved, with `use_endpoint` in the 403. Both halves
are validated against the catalog when the pin is set. See the model docstring and
[catalog](catalog.md).
