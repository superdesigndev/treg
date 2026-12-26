---
title: Money - prepaid balance, the ledger, Stripe, and the reports that check it
status: shipped
sources:
  - src/treg/policy.py
  - src/treg/catalog/tavily.yaml
  - src/treg/catalog/tinyfish.yaml
  - tests/test_tinyfish.py
  - src/treg/domain/money/__init__.py
  - tests/test_free_credit_video.py
  - src/treg/domain/money/settlement.py
  - src/treg/domain/money/allowance.py
  - tests/test_money_allowance.py
  - src/treg/infra/kv.py
  - tests/test_kv_allowance.py
  - src/treg/application/call/allowance.py
  - src/treg/application/allowance_sweep.py
  - tests/test_call_allowance.py
  - tests/test_allowance_sized_refill_postgres.py
  - src/treg/domain/asynctasks/__init__.py
  - src/treg/models.py
  - src/treg/application/billing.py
  - src/treg/routers/billing.py
  - src/treg/infra/slack.py
  - tests/test_topup_reconcile.py
  - src/treg/application/autotopup_watch.py
  - tests/test_autotopup_watch.py
  - src/treg/application/autotopup_notice.py
  - tests/test_autotopup_notice.py
  - tests/test_member_spend_cap.py
  - src/treg/alembic/versions/0102_member_daily_spend_cap.py
  - frontend/src/state/billing.js
  - frontend/src/state/data.js
  - frontend/src/pages/TeamPage.vue
  - src/treg/application/enterprise_billing.py
  - src/treg/routers/enterprise_sso.py
  - src/treg/application/call/idempotency.py
  - src/treg/application/call/intake.py
  - src/treg/application/call/resolve.py
  - src/treg/application/call/service.py
  - src/treg/application/call/async_bridge.py
  - src/treg/application/call/route.py
  - src/treg/application/call/reserve.py
  - src/treg/application/call/trial.py
  - src/treg/infra/empty_balance.py
  - tests/test_empty_balance_mark.py
  - src/treg/application/allowance_backpressure.py
  - src/treg/infra/team_backpressure.py
  - tests/test_team_backpressure.py
  - src/treg/application/call/settle.py
  - src/treg/application/call/cost.py
  - tests/test_catalog_v2_runtime.py
  - src/treg/catalog/tomba.yaml
  - src/treg/application/asynctasks.py
  - src/treg/alembic/versions/0017_async_task_record.py
  - src/treg/alembic/versions/0018_async_resource_ownership.py
  - src/treg/alembic/versions/0019_async_poll_failures.py
  - src/treg/application/referrals.py
  - src/treg/domain/governance/budgets.py
  - src/treg/domain/governance/trial_usage.py
  - src/treg/infra/__init__.py
  - src/treg/infra/money_admission.py
  - src/treg/alembic/versions/0109_callcharge.py
  - src/treg/alembic/versions/0144_trialusage.py
  - src/treg/alembic/versions/0110_hold_allowance.py
  - src/treg/alembic/versions/0111_callcharge_overrun.py
  - src/treg/infra/money_session.py
  - src/treg/application/hub/runner.py
  - src/treg/infra/stripe.py
  - src/treg/reconcile.py
  - src/treg/application/key_spend_rollup.py
  - src/treg/alembic/versions/0070_api_key_spend_rollup.py
  - tests/test_key_spend_rollup.py
  - src/treg/domain/money/tag_rollup.py
  - src/treg/application/tag_spend_rollup.py
  - src/treg/alembic/versions/0141_tagspend_day_rollup.py
  - tests/test_tag_spend_rollup.py
  - tests/test_tag_spend_rollup_postgres.py
  - src/treg/domain/referrals.py
  - src/treg/api.py
  - src/treg/application/signup.py
  - src/treg/domain/identity/promotions.py
  - src/treg/alembic/versions/0033_signup_promo_eligibility.py
  - src/treg/alembic/versions/0071_signup_promo_claim.py
  - src/treg/routers/admin.py
  - src/treg/routers/billing.py
  - src/treg/routers/call.py
  - src/treg/application/call/run.py
  - src/treg/routers/orgs.py
  - src/treg/routers/referrals.py
  - tests/test_call_architecture.py
  - tests/test_money_lock_order.py
  - tests/test_money_admission.py
  - tests/test_money_admission_application.py
  - tests/test_money_admission_postgres.py
  - tests/test_archive_batch_postgres.py
  - scripts/bench_money_admission.py
  - tests/test_marketplace_call.py
  - tests/test_anyapi_cost_ceiling.py
  - tests/test_asynctasks.py
related:
  - architecture/catalog.md
  - architecture/proxy-model.md
  - architecture/data-model.md
  - architecture/ads-conversions.md
  - src/treg/application/promo_campaigns.py
  - tests/test_promo_campaigns.py
---

# Money

A catalogued endpoint can be served on **treg's own key**: treg pays the provider and bills the
team's prepaid balance. Two wallets of treg's spend run through this machinery, and only these two:
**tier-4 platform keys** (`TREG_PLATFORM_KEY_*`) and **oauth-billed apps**, providers whose upstream
bills the app owner per use, so even a call on the team's own connection spends treg's credits
(`MarketplaceCall.billed_oauth`; detection and rates in [auth-secrets](auth-secrets.md)). Both run
the same reserve, relay, settle path, share the fail-closed daily cap, and are told apart in ledger
meta by `tier: platform` vs `tier: oauth`. A team's own key on any other provider is never metered;
when it fails a catalog call, the own-key fallback ([proxy-model](proxy-model.md), "Own-key
fallback") sends the call once more as an ordinary tier-4 child, metered like any other.

An endpoint declared `platform_auth: anonymous` is also unmetered: after the own-key tiers miss,
`_anonymous_offer` relays its verified public route with no credential and creates no reserve,
settle or release entry. These calls still pass authorization and any per-member daily call cap
(default unlimited).

On an oauth-billed provider a **`free` catalog price is a bug, never a fact**: the upstream charges
whatever the route costs. The estimator falls through to the provider rate rather than reserve
nothing (a `0.0` price must not read as "no price recorded"), and a test asserts the published price
equals the reserved one.

Only `domain/money` writes money. `application/billing.py` owns billing policy, transactions and
webhook orchestration and calls `ledger.topup`; `infra/stripe.py` is the only Stripe SDK user
(signature verification, network); `reconcile.py` is read-only. Billing asks the Stripe adapter to
authorize or verify a payment, then asks the ledger to stage the credit and owns the commit.

## Units: integer micro-USD, everywhere

1 micro = 1e-6 USD. A catalog call can cost a fraction of a cent, so **cents cannot represent one
call** and floats drift when summed. The only float is the margin *rate*: `margin_ratio` reads it
as the decimal it is configured as (0.1 is one tenth) and returns `1 + rate` as an integer fraction,
so `with_margin` multiplies and rounds up in integers and no amount passes through a float. Stripe speaks integer cents (1 cent = 10,000 micro); every crossing goes
through `micro_to_cents` / `cents_to_micro` in `application/billing.py`. Every `*_micro` value has a
display-only `*_usd` twin: **never compute against the USD field.**

## The money tables and the invariant

`Org.balance_micro` (materialized), `CreditBlock` (one funding event and what is left of it), `Hold`
(an open reservation), `LedgerEntry` (append-only journal).

`CallCharge` (revision 0109) is a queue beside them: what one call cost, keyed by `call_id`, held
until the transaction that applies it to the blocks deletes it. `allowance.record_charges`
(`domain/money/allowance.py`) queues a batch in one statement, applies the margin (a call whose
real cost was never learned is charged what it set aside, as at `settle`), and skips a `call_id`
already queued. `allowance.fold_charges_in_transaction` applies up to a batch of one
team's queued rows: it deletes the rows it claims, writes each call's `settle` entry stamped with
the fold's instant (not the call's, so a reader that pages the ledger by time never has a row
appear behind its cursor), then locks the team's allowance hold and blocks and draws each charge
from the blocks in the usual order. That is the order with `money_allowance_fold_journal_first`
on; off (the default), the fold locks the hold before it claims, the order every earlier build
takes, since a fold of an earlier build waits for a claimed row while it holds the hold row and
would deadlock with a journal-first fold holding the one and waiting for the other. The switch
goes on once no process of an earlier build is left ([deploy](../ops/deploy.md)). The journal
comes first because writing it is most of a fold's time: the batch's entries go into `ledgerentry`, whose primary key and `call_id` index are
keyed by random ids, so the insert reads index pages a row at a time, and nothing waits for it,
since it locks nothing another money writer of the team takes. Each entry is written as if the
blocks cover all of its charge, at most what the INTEGER amount columns hold (a queued charge is
BIGINT); the few a shortfall leaves drawing another amount (and their tag rows) are corrected
under the locks, before the commit, so no reader ever sees the first figure. A batch written
before midnight UTC and applied after it is stamped again with the apply's instant, the one the
daily counter's update counts the day by. A claim passes over rows another transaction has
claimed (`FOR UPDATE SKIP LOCKED`), chosen in one statement and deleted by id in the next: a
locking subquery inside the delete can be run once per queued row by the plan (it is, once the
statistics were taken while the queue was empty), and each run then skips to rows the last did
not lock, so one delete took more than its batch. So folds of one team
take different rows and run side by side, each waiting for the others only for the short apply
under the hold's row lock; no claimer waits on a claimed row, so none can wait on one while
holding the hold row another claimer waits for. The fold holds the team's hold guard shared from
its first statement, so a team's deletion and a close that deletes the hold, which take it
exclusive before anything else of the team, wait for the fold to commit rather than lock a row
it goes on to need. It holds the team's fold guard shared too (after the hold guard), which a
caller that must apply the whole queue before it acts on the balance (a frozen counter's refill,
a close) takes exclusive before it locks the hold row (`_wait_for_folds`): rows a fold has
claimed are its own until it commits, and a drain that passed over them would size a refill or
return money against a balance they have yet to come out of. Such a drain then waits for queued
rows rather than skipping them. What the calls set aside comes out of the allowance hold; their overruns, and what the hold
cannot cover, come straight out of the balance, as an overrun does at `settle`. A charge names
the hold its call set money aside from (`callcharge.hold_created_at`, revision 0111), and only
that hold pays for it: a charge written late, after its hold was closed and another opened,
comes out of the balance whole, because the hold in its place stands behind the calls it
admitted. The balance gate of `reserve` and the daily figure count such a charge the same way
before it is applied (`_charge_parts`). A charge can also land after its team was deleted.
It is then nobody's (`allowance.team_exists`): the charge writer neither queues it nor
writes its paid-question mark, and a fold drops one already queued (`Folded.orphaned`, logged)
instead of writing a ledger entry for a team that is not there. The fold's hold guard, taken
first, already orders it before or after a deletion; its check also holds the team's guard shared
(`infra/team_guard.py`, after the blocks, the order a deletion takes them), and a fold that finds
no team there deletes the entries it wrote, so a deletion in progress either waits for the fold's
rows and deletes them or makes the fold find no team: `ledgerentry` and `tagspend` have no foreign key to stop such rows
([data-model](data-model.md)). The guard is an advisory lock, not a lock on the team row, so it
writes no MultiXact beside the team's balance writes. A team's deletion also
retires its counter in the shared store, which admits calls by the team's number alone. If
the deletion then does not commit, the hold is still there and the store will take nothing
more for it. A refill that sees a counter of a later epoch than the hold adds nothing to it
and returns nothing from it, and leaves its deadline where it was: calls admitted before the
retiring still stand on that money. The team's calls take the exact path until the idle sweep
closes the hold, and the refill after that opens a new one. A
queue row's primary key stops
a second recording only until the row is folded. Only a rewrite of charges whose first write went
unconfirmed can record a call twice, and it takes back, in its own transaction, any row it has
just queued whose call already has a `settle` entry (`drop_settled_charges`): the entry was
committed before that insert could succeed, and the new row is the rewrite's own until it
commits (its insert waits for a fold of the first row that is still in progress). So a settled
call is never left queued: a fold applies every row it claims, and the readers of the queue
(`committed_today`, `_queued_unbacked`) count every row, with no lookup in the ledger. That
lookup was one index probe per queued row on random call ids, the larger share of a fold's
time. A row left queued by a build whose rewrite did not do this is removed by the upgrade
(revision 0114); deploy.md states what an upgrade from such a build needs. The daily counter moves as it does at `settle`: consumed goes in, and
the covered part comes out only when the hold was opened today.

The allowance runs on PostgreSQL only (`enabled_for` is false elsewhere). It leans on row locks
to order a refill, a fold, a charge write and a team's deletion, and on a team's number never
being given to another team; SQLite offers neither.

A team's allowance is one `Hold` row (`allowance:<org id>`, `allowance` true; revision 0110), so the
invariant below counts it like any other hold. `allowance.refill_allowance_in_transaction` folds
what its caller asks for (`fold_limit`, or the whole queue with `fold_all`), then moves an amount from the balance into that row with `reserve`'s conditional UPDATE and
a `reserve` entry, opening the row when there is none (an insert that ignores a conflict decides
between two openers). With `grow_to_micro` it may move more, within the limits the Allowance
section gives (`balance_percent`, `ceiling_micro`, measured against the hold); that takes
`current_team`, the caller's locked read of the team's cap and balance. A balance that cannot cover the amount adds nothing and raises nothing: the
fold stands and the caller reads `added_micro == 0`. The row keeps its `created_at` for life, and
the refill returns it as the `epoch` an outside counter must carry. A hold opened on an earlier
UTC day is not in today's counter, so its top-ups stay out too and its folds add what they
consume. `allowance.close_allowance_in_transaction` folds everything queued and returns money with
a `release` entry: all of it, deleting the row, or at most a given amount, keeping the row so
calls already admitted finish against what is left. Every allowance operation locks the allowance
hold first, then blocks, then the org row, and locks the blocks once: a close claims its whole
backlog in batches and only then applies it, because locking the blocks again per batch could meet
one funded in between, out of primary-key order, and deadlock with a settle that holds it. For the
same reason a transaction folds once. `settle`, `release` and the stale-hold sweep skip a hold
marked `allowance`. Each refill writes in `heartbeat_at` the instant until which calls may be
admitted against the hold (now plus `money_allowance_fresh_s`, never earlier than the one
already there). `allowance.close_stale_allowance_in_transaction` closes in full only a hold whose
instant passed before a given one, checked under the hold's lock so a refill that lands first
keeps it;
`allowance.stale_allowance_orgs` lists the candidates.

The hold is the authority; the shared store (`infra/kv.py`) only mirrors what of it is still
unspent, as one hash per team: `avail`, the hold's `epoch`, the instant `until` which takes are
admitted, two counts, `frozen` and `thawed`, `run`, the run of the store's server that
built the hash, and `filled` and `filled_at`, what the counter held right after the last add
and when, by the store's clock. The operations are atomic scripts:

- `allowance_take` subtracts an amount and returns the epoch, when the counter holds that much, is
  not frozen (`frozen == thawed`) and the store's clock is not past `until`.
  Given a lead time and a low mark, it negates the epoch for one caller at a time once the
  counter is that close to `until` or that low: the take stands, and the caller refills.
  `asked` holds when it last did and `asked_for` the `until` it asked about; an add of more
  than nothing clears `asked`.
- `allowance_give_back` returns part of a take, only to a counter of the same epoch.
- `allowance_add` adds what a refill just committed to the hold. It sets `until` from the instant
  the refill wrote on the hold, never from when the add lands, and never moves it back: a refill
  published late admits calls for less time or none. It thaws the counter only up to the freeze
  count its caller read before its transaction, so a freeze that landed since stays in force,
  and only when that count lies between the hash's own two counts. The counts of a new hash
  start at a random number, not at zero: the store can lose a hash and build it again under
  the same epoch, and a count read from the lost one is then not a count of the new one, so it
  neither thaws a freeze of the new hash nor leaves it frozen for good. No clock is involved
  in that. Each add, of any amount, also writes `filled` and `filled_at`.
- `allowance_state_and_pace` is `allowance_state` read in the same atomic step as what the
  counter is down by since the last add (`filled` less `avail`: takes net of give-backs) and
  how many ms ago that add was, by the store's clock; both 0 when either note or the `epoch`
  is missing. A refill sized to the team's spend reads it in place of `allowance_state`, so it
  asks the store nothing a refill to the chunk does not; nothing on a call's way reads it.
  `allowance_drop` and `allowance_take_up_to` remove money nobody spent, so they delete the
  note; the hash a restart strips loses it with `avail`.
- `allowance_freeze` raises the freeze count: what the counter holds is kept, but no call is
  admitted until an add whose caller read the count after this. A freeze that finds no hash
  leaves one holding only the count: a refill may have committed and not yet published, and
  the counter its add builds then starts frozen.
- `allowance_state` reads `avail`, the two counts and the store's run, for a refill.
- `allowance_drop` empties the counter of a given epoch, returns what it held and freezes it,
  keeping the epoch: that figure can be released from the hold of that epoch, which stays
  while calls already admitted keep theirs. The release names the epoch too
  (`close_allowance_in_transaction(epoch=)`) and is checked under the hold's lock, so a drain
  that stalls between the two steps returns nothing from a hold opened since.
- `allowance_take_up_to` takes an amount or all the counter holds when that is less.
- `allowance_retire` ends the counter of a hold being deleted, returning what it held and leaving
  the next epoch, with the old freezes, behind for a given time.

The counter is only as good as the store's memory of it. A store that loses a hash is
handled: the counts above, and a refill that rebuilds from the hold. A store that goes BACK to
an earlier state of the same hash would undo the takes and freezes of the lost interval and
offer that money a second time, and it does so by starting again: a restart can come back
without the last writes it acknowledged, a restore from a snapshot starts a server on it, a
promoted replica is another server. Each start is a new run (`run_id`), so a hash names the
run that built it (`run`), and every operation first strips, in its own atomic step, a hash
that names another run or none of what it offers (`avail`, `epoch`, `until`), leaving its
two counts under the present run. A counter from before a restart is therefore a lost one:
takes find nothing, a refill reads no counter, adds a whole chunk to the hold and builds the
counter from that alone, and what the old counter had not spent stays in the hold until a
close. The counts stay because a hash that names no run may be a freeze a process of an
earlier build wrote a moment ago, in this run, after a refill had read the team's debts:
an add that cleared it would publish over that debt. Keeping a freeze that is no longer
needed costs one refill that folds the queue before it thaws.
A refill that starts after the restart does not need the freezes it undid: its
transaction reads what queued overruns owe (`_queued_unbacked`), and a freeze sent after it
lands on the new hash. A refill that read the counter BEFORE the restart does need them: a
freeze sent after its transaction read the debts may be among the writes the restart
dropped, and its add would then build an unfrozen counter. So `allowance_state` reports the run with the counter, the add names
it, and an add that arrives in another run is refused as `"stale"`: the money stays in the
hold, and the next refill reads the debts again. A store that cannot report its run answers
no operation, and calls take the hold path.

A refill that leaves the counter with nothing to offer leaves the hold's deadline where it
was: it added nothing, and the counter is gone or shows nothing. The deadline is until when
calls may be admitted, and such a refill admits none; calls admitted earlier are covered by
the stamp they were admitted under, and a deadline moved on by every failed attempt would
keep the sweep from returning what is in the hold for as long as calls arrive. That is the
team whose credit was all in its hold when the counter went, and it stays so after a refill
that needed nothing (the one ahead of the deadline) has published an empty counter for the
hold: until the sweep closes the hold its calls see only the balance.

What this does not see is a server that goes back to older data without starting again: a
reload in place, or one that kept running, took older data from another primary and became
primary again, where the hashes it built before still name it. Nor does a process of a
build from before this check anything. There the old reasoning stands, and nothing bounds it: calls in flight
under the same epoch still give back to the stale hash, refills still add to it and move
`until` on, a refill takes back only what the counter holds above the whole hold, and a
charge the team's credit blocks cannot cover is taken only as far as they go
(`block_shortfall_micro`), which leaves the platform paying the provider for the rest. That
state ends only when the hold is closed and its counter retired; [deploy](../ops/deploy.md)
has the conditions for listing a team again.

A counter speaks only for the hold it was built for. A refill reads the counter's epoch with
what it shows, and what it shows counts toward the refill only when the hold it then finds has
that epoch; a hold it opens, or one the counter was never built for, gets a whole chunk, and
publishing it replaces the old counter. So a counter the sweep could not retire (it closed
the hold and the write did not reach the store) neither keeps a team off the allowance nor
shrinks the next hold by a figure nothing stands behind.

Epochs only grow (a later hold has a later `created_at`), and that is the fence: an add replaces
a counter of an older epoch, and is refused as `"stale"` when the stored epoch is newer, so a
refill whose add arrives after its hold was closed and another opened cannot put the closed hold's
money back on offer. The fence lasts as long as the hash. Each operation returns `None` when the
store cannot answer, and the in-process store always does: a per-process figure cannot be the one
every process spends from. Add to the counter only after the refill's commit. In that order a
failure between the two leaves money in the hold that no counter offers, which a close returns;
the other order would offer money the hold does not have. The same is true of a counter that
expired or was lost: its unspent part stays in the hold until a close.

    balance_micro == sum(block.remaining_micro) - sum(open hold.amount_micro)

The balance is a column because `reserve` must be one conditional UPDATE. Every operation writes its
`LedgerEntry` **in the same transaction, synchronously, in-request**. Never route a ledger write
through `audit.py`: it drops rows past its queue bound and swallows exceptions.

**Column width.** A Postgres `integer` holds at most $2,147.48 in micro-USD. Running totals and caps
(`Org.balance_micro`, `daily_cap_micro`, the auto-top-up amounts, `CreditBlock.amount_micro` and
`remaining_micro`, `Hold.amount_micro`, `TagBudget`'s caps, `spent_today_micro`) are `BIGINT`
(revision 0093); `autotopup_monthly_cap_micro` is `BIGINT` (revision 0103). Per-row journal amounts
(`LedgerEntry`, `CallRecord`, `TagSpend`) stay `integer`: one row holds one call's or one top-up's
amount, which `billing.TOPUP_MAX_USD` keeps far below the limit, and changing a type there rewrites a
very large table under an exclusive lock. A new column that sums or caps money is `BIGINT` from its
first revision.

`AsyncTaskRecord` is the durable owner of an existing hold after a metered asynchronous submission;
it creates no other money movement. A `/tasks/` poll is an ordinary call and settles as one
([tasks](tasks.md)).


## Allowance: one hold for many calls

Off by default: `money_allowance_org_ids` lists the teams, or `money_allowance_all_orgs` puts
every team on; `money_allowance_excluded_org_ids` keeps a team off either way
(`allowance.listed`). The shared key-value store must be configured. For a listed team, an eligible call (`reserve._allowance_skip` returns None) reserves with one
atomic take from the team's allowance counter and touches no balance row, so its calls no longer
queue on the team's money lease twice each.

Eligible: a direct call (not a child of a route, a hub run or overflow; a routed child under the
next paragraph), synchronous, on treg's
platform key, untagged (a tagged call under the paragraph after next), a member with no daily spend limit, a provider outside the trial
pools, an endpoint any credit may pay for, and a price above zero. Every other call keeps its own
hold, because something reads that hold: the tag rows a budget counts and the member rows written with it, the async task
or routed parent that closes it later, the purchased-credit gate. A call with an `Idempotency-Key`
is eligible too: its claim's stale check, which asks whether money moved, reads the call's
in-flight mark and queued charge where it would read a hold ("Idempotency and retries").

**Routed children.** Off by default: `money_allowance_routed_org_ids` lists the teams, or
`money_allowance_routed_all_orgs` turns it on for every team on the allowance. The routed call at the root
decides once (`route._allow_children`) and hands the answer to every routed descendant on its
`CallContext`; a hub step's routed call never does. A child whose reference is the root's plus
routed segments only (`rN`, a check `v` or `vN`, an upgrade `u`) is then judged by the direct-call rules
less the deferred settle (`reserve._allowance_skip`), so a tagged parent's children, an async
child, a poll, an overflow rung keep their holds. An eligible child takes like a direct call; at
its settle (`_platform_settle`) a child that bills nothing gives its take back at once, and a
billable one hands its epoch to the parent's `deferred_settles` in a `DeferredSettle`, in the same
step that clears it from the child, so the take always has exactly one owner. The parent finishes
every take in `close_deferred` (`_finish_takes`) before closing the holds: queued charge when the
routed call answers, give back when it fails or the child was unbilled, so a failed routed call
still charges nothing. A take older than `hold_ttl_s()` at the close is given back, as the reaper
releases a hold that old. The close runs in a task a second cancellation cannot stop halfway
(`route._close`). A keyed root is marked in flight before its first child; a store that will not
mark it keeps every child on its own hold. The charge writer keeps that one mark for all the
root's charges, a nested routed check's or upgrade's included (`hold_mark`, `mark_id`,
`CallContext.allowance_mark`), and clears it once the last is written and the root has released
it. A root cancelled after a child's charge was queued keeps its claim pending
(`CallContext.allowance_charged`). A process that dies before the close leaves the takes in the
allowance hold, unspent and uncharged, until the hold is closed.

**Tagged calls.** Off by default: `money_allowance_tagged_org_ids` lists the teams, or
`money_allowance_tagged_all_orgs` turns it on for every team on the allowance
(`allowance.tagged_listed`). A call tagged by `X-Treg-Meta` or a pinned token is then judged like an
untagged one when no tag budget counts its calls: the pre-flight pass
(`reserve._enforce_tag_budgets`, run by `intake.prepare_call_intake` before the idempotency
replay) resolves each declared dimension's budget as it always does and reports whether any
resolved row caps spend (`daily_cap_micro`, `monthly_cap_micro`) and whether any counts calls
(`calls_per_day` of 0 or more). A registry row (`auto`) and a row with no limit do neither; a tag on
an undeclared key never has a budget. The answers ride on the call's `CallMeta.tag_limited` and
`CallMeta.tag_counted`, both True until that pass says otherwise, so a call that never ran it keeps
its hold, and every pass writes its own answers, so a routed child's pass replaces what its
parent's found. A call whose tag counts calls keeps its own hold (`tag_budget`), so the count is
read against the tag rows every admitted call has written; with the switch off every tagged call
does (`tagged`). A spend-capped call takes: the spend pass runs first in a short session of its
own, outside money admission (`reserve._check_tag_spend`), against the same figure a hold would
reserve. That pass holds a pool connection, so at most `_TAG_SPEND_SLOTS` run at once per process,
each statement capped at `_TAG_SPEND_STATEMENT_TIMEOUT_MS`; a call finding no free slot, or whose
read cannot finish, never waits: it keeps its own hold (`tag_spend_busy`), whose reserve runs the
same pass inside money admission. A spend-capped routed child keeps its hold (`tag_budget`) even when
its root lets children take: a child's take is charged only when its parent closes, so a later
sibling's spend pass would not count it, while a hold is counted at once. A take in flight is not yet in any tag figure, so calls of one tag running together may
pass its spend cap by up to their sum, which team backpressure bounds; the caps stay advisory, as
`_enforce_tag_budgets` says. When the audit row is gone, a pinned reader finds a call by the tags
on its `reserve` entry or, for an allowance call, on its queued charge or its `settle` entry. An
unbilled allowance call has neither, so once its audit row is shed a pinned reader does not find
it (404) and feedback cannot verify it: never another pin's call, only this one's unbilled one. A tagged call that took carries its tags on its charge
(`MarketplaceCall.allowance_tags` into `CallCharge.meta["tags"]`), and the fold writes its
`TagSpend` rows with its `settle` entry, settled at what the blocks gave, stamped with the fold's
instant, the entry's meta naming the tags as a reserve entry's does. Per-tag spend, call counts
and invoices therefore read the same as on the exact path once the charge is folded; a call never
billed writes none, as a release deletes them. Until the fold the cap reads count the queued
charge itself (`tag_spent_since`, `tag_calls_since` match `CallCharge.meta["tags"]`), so a budget
set after such calls sees them at once. They read every queued charge whenever it queued, since its
rows will carry the fold's later instant, and read it in the same statement as the tag rows, so a
fold committing in between cannot hide it from both.

Every listed team's call that keeps its own hold is counted by why, on its own logger
(`treg.allowance_skips`). The reason is what `_allowance_skip` named (`tagged`, `tag_budget`, `async`,
`member_spend_cap`, ...; a routed child its root lets take is counted under these too), with any other child call named by its own suffix (`child_call:routed` for a
routed child `:rN`, `child_call:overflow`, `child_call:hub_step` for `:sN`, `child_call:other` for
polls and verifications), `tag_spend_busy`, `in_flight_unmarked`, or `take_refused` when an eligible call's take
returned it to the exact path. A take that ran the team's refill itself, and whose refill money
admission turned away, is counted as `refill_admission_busy` instead: the team's money queue was
too busy for the refill, not its balance too short, and the exact path it falls back to waits in
that same queue. Only the call's own refill decides it (a per-task flag, no store read): a take
refused while another process or a background refresh met that queue is still `take_refused`, so
the two buckets do not split "queue busy" from "balance short". Every refill money admission turns
away, wherever it ran, logs `allowance_refill_admission_busy org_id=.. need=.. counter_before=..`;
that line is the exact count.

Each process writes one line per reason a minute for every team together:
`allowance_skips {"reason":..,"calls":..,"held_micro":..,"orgs":..,"window_s":..,"top":[[org_id,calls,held_micro],..]}`,
where `calls` counts every call sent to the exact path, `held_micro` only what the holds that path
then committed reserved (with margin), `orgs` how many teams sent them and `top` the five that
held the most (a team that held nothing is never in it). A child of a routed call (every segment
after the root `rN`, `v` or `u`; never a poll, an overflow rung or a hub step) is also judged as
if it were a direct call (`reserve._as_direct`: the same rules less the deferred settle every
routed child has), and its line adds `"as_direct":{"<reason>":[calls,held_micro],..}`, with
`eligible` for a child nothing else would keep off the allowance: how much of the routed
children's money the allowance could carry if a child's take were finished by its parent. A call is counted once, when its reserve is decided: with its hold when the
session's commit event fired, even if a cancellation then reached `commit()` before it returned,
or with nothing held when it is refused or cancelled first. Its call and its money land in the same minute, and a call that got
the counter back and was tried again counts once, under its first reason. The line is written by the first skip of that reason after the
minute is up, so a reason that stops leaves its last minute unwritten until it recurs. A minute
that would name more than `_SKIP_TEAMS_MAX` teams is written early and a new one starts, so the
per-team counts a process holds stay bounded. The limit reuses the allowance's prune threshold
(`_TEAM_STATE_PRUNE_AT`) as a hard cap; the allowance's own maps only prune idle entries there. A line
per team and reason for every team would grow with the number of teams; the aggregate's totals
and its `top` answer how much each reason costs and who drives it at a fixed volume.

A team named in `money_allowance_org_ids` also gets lines of its own,
`allowance_skipped {"org_id":..,"reason":..,"calls":..}`: the first skip of a team and reason at
once, then one line a minute per process with the count since the last, so a team under watch
says which rule kept each call out. With `money_allowance_all_orgs` on, naming a team there only
adds these lines. `calls` counts calls sent to the exact path: a call that path then refuses
(short balance, a cap) is counted too, so it is not the number of holds written.

A process keeps a little state per team it has refilled for: its money lock, a refill count and,
after a refused refill, a short cooldown. Once any of those maps reaches `_TEAM_STATE_PRUNE_AT`
teams, the idle entries go (an expired cooldown; a lock nobody holds or waits for; the count of a
team with neither and no take in progress, since a caller compares the count before and after its
take), so with every team on they follow the busy teams, not every team the process
has met. The next prune waits until the maps hold twice what the last one kept, so busy teams
past the bound do not make every new team scan them.

`application/call/allowance.py` is the whole runtime:

- **take.** `store.allowance_take`. On a miss, one process takes a short lease and refills; every
  call retries the take for a bounded time, the one that ran the refill too, since the others
  may take what it added first. Anything else (the store cannot answer, the wait ran out, the
  refill failed) returns the call to the exact path, which is always correct.
- **A busy team is refilled before a call has to wait.** A take that leaves the counter within
  half its lifetime of the deadline, or under a quarter of a chunk, answers its epoch negated:
  the call has its money, and that one caller (the store asks one at a time, and again only
  after a pause, which is for a counter that stays low or a refill that failed: a deadline it
  has not asked about yet asks at once, since a refill opens a window that may be shorter than
  the pause, and so does the take that brings the counter from at or above the low mark to
  below it, or any low take after an add that brought money) starts a refill beside itself. Nobody waits on
  that refill, so it waits for the team's lease far longer than a call does. It asks for no
  amount of its own: it brings the counter back to a chunk, and a balance that cannot pay for
  that leaves the counter with what it has, where an in-line refill that cannot serve its call
  drains the allowance. The call that asked was served, so its price is no measure of the next
  one, and setting it aside again would take that much out of every other call's reach. The
  store asks one caller once, so the process must not lose an ask: one that arrives while the
  team's refill is still running (it may already have published its add) is kept, and the same
  task refills again when it is done; what follows a refill, the auto top-up read, runs on its
  own and holds nothing back.
- **A refill reads the daily cap again.** The cap a refill is handed is the one its call saw,
  and a refill can wait some time for its turn. `refill_allowance_in_transaction` therefore
  also reads the team's cap in its own transaction, where it reads the day's spend, and keeps
  to the stricter of the two. The read locks the team's row, with the lock an update of it
  takes and no stronger (`FOR NO KEY UPDATE`): the fold before it may already have updated the
  row, and a top-up holds a key-share lock on it from its credit block's foreign key while it
  waits to update the balance, so asking for the full row lock would have each wait for the
  other. A cap change still open in
  another transaction would otherwise be missed, because the refill's balance update waits for
  that change and then checks only the balance. The row is the last lock in money's order
  (hold, blocks, team), and the day's spend read after it is under the same lock. Without it every call of a busy team met a
  lapsed counter at once each time the lifetime ran out, the ones that did not get the lease
  left for the exact path, and the refill then queued behind them on the money admission lease:
  the exact path serves one call at a time, so the team stayed there.
- **refill.** Under the money admission lease, like a reserve but with a `priority` turn (§ Money
  admission): calls wait on a refill, so the team's own exact-path traffic must not shut it out
  until its deadline lapses. A frozen counter's refill, which folds the whole queue under the
  lease, waits in line. Then: reap stale holds, then
  `refill_allowance_in_transaction` brings the counter up to `money_allowance_chunk_micro`
  (or further, for a team that spends faster: the next bullet);
  after the commit, `store.allowance_add`. A refill does not fold: calls wait on it, and the
  queue is the background loop's. Only a frozen counter's refill folds, and then the whole
  queue, so the balance it reads is the true one. What a refill may add is judged as an exact
  reserve judges it, against the balance less what the queue will take from it
  (`_queued_unbacked`), read after the debit: a charge queued for more than its call set aside
  is owed from the moment it is queued, and its freeze can reach the counter after the next
  refill. A refill that finds the balance short of that undoes its debit exactly (the day's
  counter is taken back from the day it was counted on, not by the clock), adds nothing, and
  the counter is drained.
  A team with a daily cap
  gets no refill that could take the day past it. The number a cap is checked against is
  `allowance.committed_today`, one statement over the rows themselves: today's counter, plus all
  of an allowance hold opened on an earlier day (it is not in today's counter, only what a fold
  consumes from it is, yet all of it can be spent today), plus the overruns of queued charges,
  plus what queued charges set aside beyond what the hold has left. The refill reads it after its fold, under the hold's lock, and adds the amount asked
  for. The exact path's cap check reads the same number for every team, listed or not: a hold
  and its queued charges outlive the switch. When the counter
  still cannot cover
  the call (balance or cap), or the worst case already exceeds the cap, the counter is emptied and that amount released back to the balance,
  the call takes the exact path, and the team is not tried again for a few seconds. A team with
  less than a chunk left is therefore served by the exact path.
- **A busy team's refill is sized to its spend.** With a fixed chunk, a team whose calls set
  aside a large amount, or that calls often, empties the counter within a second or two and
  is back on its money lease with a refill each time. Off by default:
  `money_allowance_refill_window_s` at 0 keeps the chunk, and nothing else changes. Above 0,
  the refill reads the counter with `store.allowance_state_and_pace` (the same one round trip,
  under the same store timeout, as the state alone), and `allowance.paced_target` scales what
  the counter went down by to the window. The reading runs from the last add, and one shorter
  than half the window counts as half the window: a refill at most doubles what the counter
  went down by, so a burst raises the target by twice its size at the most, and only spend
  kept up over half a window or more reaches the window (a team starting from the chunk
  doubles its counter a few times, a few seconds apart, before refills settle at about one per
  half lifetime). The target is never below the floor (the chunk, or what the waiting call
  needs) and never above `money_allowance_refill_max_micro`. The reading is always recent:
  while calls come the counter is refilled at least every half lifetime, and a team that
  stopped calling is read over a time that includes the pause, which brings it back to the
  floor. A window longer than `money_allowance_fresh_s` buys nothing more, and one at least
  that long lets the deadline, half a lifetime ahead, ask for the next refill rather than the
  low mark (still a quarter of a chunk).

  Only the growth beyond what the floor adds is limited, so a refill never adds less than it
  would with the chunk. The limits are on the allowance hold after the refill, read under its
  lock: it carries what the counter shows, what calls in flight took, and what a counter lost
  with the store left behind. The growth stops where the hold would carry more than
  `money_allowance_refill_max_micro`, more than `money_allowance_refill_balance_percent` of the
  balance (read from the team's row in the same locked statement that reads its daily cap: no
  extra statement), or more than that same share of what the daily cap has left, so calls on
  the exact path, whose cap check counts all of the hold as spent, keep the rest of the day.
  When the queue's claims leave the balance short of the growth (`free` below zero after the
  debit), the undo gives back the growth alone if that leaves the rest covered. The
  conditional debit and the `free` check are unchanged, so a refill still never sets aside
  money the team does not have.

  Money set aside this way is out of the balance's sight, and so is a chunk: for a team with
  about a chunk of credit, a signup grant among them, the first refill moves all of it into the
  hold. Whatever the refills are sized to, a call on the exact path that the
  balance alone cannot pay for (`reserve_in_transaction` refuses it) therefore asks for the
  team's counter back (`onto_balance`), at as little cost to a refusal as it can. A balance that
  already covers the call (another request gave the counter back after the refusal read it)
  answers at once, and a team whose money is not there at all (`allowance.credit_bound`) costs
  one statement and no store read. Otherwise it takes the team's money lease, waiting no longer
  than a call waits for a refill, reads the balance and the counter under it, and leaves the
  counter alone unless it holds at least the shortfall. Then `_give_back`
  takes the team's money admission first, for no longer than a call waits for a refill and
  refusing rather than falling back, and only then empties the counter and returns what it
  held, in that same transaction: a timeout or a cancel before then leaves the counter as it
  was. After the drop, a release that fails (no connection in time, a cancel, a statement that
  errs) has committed nothing, so the money goes back on the counter it came from, which the
  drop froze, and no call spends it before a refill has read the balance again; a commit that
  fails proves nothing about whether it landed, so then the money stays in the hold for the
  idle sweep. The call then tries once more; the counter is frozen by the drop, so the next call on
  the allowance refills it from the balance, the queue folded first (the refill's own drain,
  `_drain`, keeps its order). Auto top-up adds the hold back before it compares
  (`allowance.unspent`), so the share of the team's money a refill moved into the hold does not
  fire it. A counter lost with
  the store leaves its money in the hold while the team keeps calling, out of every call's
  reach (the growth limits count it, so refills stay at the chunk while it is past them), and
  the idle sweep returns it once the team stops: with the default settings about five to six
  minutes after its last refill (that refill's deadline, `money_allowance_fresh_s` on, plus
  `hold_ttl_s()` and the clocks' margin, at the next pass of the sweep). A team that stops
  calling leaves what its counter held there for the same time.

  The same give-back serves two more refusals. The platform daily cap
  (`_enforce_platform_daily_cap`) counts all of an allowance hold opened today as committed, and
  checks a call at what its hold will take, margin applied, the figure the day's committed spend
  counts it at; so a call it refuses asks for the counter back by what the day is over, and runs
  every check again when that frees it or when the day's committed figure, read again, already
  leaves room (another request gave the counter back first). A reserve the balance refuses, the
  hub's price hold (`hub.runner._reserve_price`) included, asks `onto_balance`, which gives the
  counter back, or finds it already given back, and runs again when the balance then covers the
  call. A keyless wallet's call takes no allowance (`reserve.keyless_payer`), so its team's
  balance is all its credit (agent-payments.md).
- **finish.** `_platform_settle` and the cancel cleanup end a take exactly once (`mk.allowance_epoch`
  is cleared first). A billable call queues its charge, then gives back what it did not use; a
  call that is not billable gives everything back and writes nothing. Charges of calls finishing
  within `money_allowance_linger_ms` share one insert, with the archive's paid-question marks,
  and each call waits for its batch to commit before it answers. The charge is queued before
  anything is awaited, so a cancel cannot lose it. A write that raises twice proves nothing
  about whether it committed, so such rows are never treated as "not charged": the call is
  told the charge, its money stays out of the counter, and the writer keeps writing them in
  the background until they land (recording a call twice charges it once). A batch is answered
  a team at a time: only the teams whose write or freeze failed are written again and reported
  unconfirmed, and a team whose rows are committed has its calls confirmed at once, without
  waiting for another team's retry. With the confirmation the writer says whether a charge of
  the team in that batch took from the balance; a call told so answers with what the ledger
  took for it even when the counter is no longer frozen, since a refill can fold the queue and
  lift the freeze before the call is told. The rewrite marks
  the paid question of each row that was new to it and whose call has no `settle` entry yet (a
  row is also new when the first attempt's row was applied and deleted since, and that attempt
  marked it). While any charge is unconfirmed the process admits no new call to the allowance.
  A call takes a place before its take is awaited and hands it to the writer, which keeps it
  until the row is known written; a call is admitted only while places remain, so no admitted
  call's charge is ever cut from a queue. The take is recorded on the call before anything else
  is awaited, so a cancel finds it and returns it with its place. If the process dies first, the charge is lost and its money stays in
  the hold until the hold is closed.
- **A call that cost more than it set aside.** The charge row keeps that part apart
  (`callcharge.overrun_micro`, revision 0111). A fold takes from the hold only what calls set
  aside; an overrun comes out of the balance, as at `settle`, so the hold keeps what other calls
  in flight set aside and a later give-back is still backed. The balance may not have it, so the
  counter is frozen, and only a refill that has applied that charge and read the balance
  afterwards may let calls spend again. Three things make that hold. The charge writer, not the
  call, freezes the counter, after the charge is committed and before the call is told: a refill
  may thaw only the freezes it read before its transaction, and only a transaction that starts
  after the commit can have read this one, so it has the charge in front of it; a call cancelled
  while it waited changes nothing, and a charge written late freezes when it lands. The
  writer freezes the same way for a charge its own hold no longer backs, whatever it cost: that
  charge too comes out of the balance. It learns which in the transaction that writes the
  rows, holding the team's hold guard shared as its first statement and then reading the hold
  row plainly (`allowance.holds_behind`; `HOLD_GUARD` in `infra/team_guard.py`,
  an advisory lock keyed by the team's id). Everything that may delete the hold takes that guard exclusive
  before it locks the hold row or claims a queued charge: a full close
  (`close_allowance_in_transaction` with no amount), the idle sweep's close, and a team's
  deletion (`teams.lock_allowance_holds`). So a close waits for the write and applies the
  charge to its own hold, or is done and the charge is known to owe the balance. A close that
  returns only an amount keeps the hold and takes no guard. The writer holds nothing before
  the guard and waits on nothing a deleter has locked while it holds it, so neither can wait
  for the other in a cycle. The guard replaces a key-share lock on the hold row: beside the
  updates every fold and refill makes to that row, it made PostgreSQL write a MultiXact per
  charge write, and on PostgreSQL 16 the MultiXact SLRUs are shared by the whole server
  ([data-model](data-model.md), "Call-path tables have no foreign key to `org`"). The row lock
  went in a release of its own, after every closer took the guard: a writer that reads plainly
  does not wait for a close that holds only the row lock. A fold and a refill only update the
  row and take the lock an update takes (NO KEY UPDATE). A refill takes no guard; a fold holds
  it shared, as a writer does, so neither waits for charge writers nor is waited for by them,
  and only a deleter of the hold waits for a fold. Under a steady stream of
  charge writes a fold that had to wait for writers would wait for a gap between them, holding
  its connection. What the write reads is the hold's creation instant, which no update changes.
  On SQLite, which has no row or advisory locks and begins a transaction only at its first
  write, the rows are inserted first and the holds read under the write lock that took. The
  write runs in a money session, so a writer that stalls holding the guard is ended like any
  stalled money transaction. The writer writes one team per transaction, so it never holds two
  teams' guards and no order between them exists for a deletion of several teams to
  contradict; and it freezes a team's counter as soon as that team's rows are committed,
  not when the whole batch is. A team whose write or freeze fails does not stop the others in
  the batch from being written. A freeze
  that does not reach the store leaves that team's rows unconfirmed, to be gone through again. A
  refill of a frozen counter folds the whole queue, not one batch. And a refill that then finds
  the balance below zero adds nothing and drains the counter back to the balance, so the exact
  path's balance gate decides: the stop the next reserve is after an overrun there. Each refill
  also compares the counter with the hold it just committed and takes back anything above it.
- **A settlement outside the allowance that took more than its hold** (a tagged call, a routed
  child on its own hold, an async task) freezes the counter the same way, after its commit: it may have used
  the team's last credit, and calls admitted from the counter would not meet the balance gate
  its own next reserve does. Whether to freeze is read in the settlement's own transaction,
  after its ledger write: the team has an allowance hold (`allowance.has_allowance`). The hold
  row decides, not the process's list of teams, which two processes can read differently
  while a setting rolls out; and a refill that has not committed yet waits for the same
  balance row, so it reads the balance after the overrun. The freeze is owed from the line
  after the commit: asking for it is not a coroutine, it hands the freeze to a task of its own
  before the request awaits anything, so a cancelled request has still handed it over. The
  task sends until the store has taken it, and the process admits no call from that team's
  counter meanwhile. There is a task per team, so a team the store keeps refusing does not
  hold up another's freeze; and a freeze asked while the task waits to try again is tried at
  once, so the settlement that asked waits for one attempt, never for the pause. One freeze taken stands for every settlement that asked before it was
  sent and for none that asked while it was on its way; those get another. A process that
  dies first loses the freezes it owed.
- **The exact path and a queued charge.** A charge that is committed and not yet folded has
  not moved the balance. `reserve`'s gate subtracts what the queue will take from the balance
  (overruns, and what was set aside beyond the hold), so a call on the exact path cannot set
  that money aside again while the fold is pending.
- **What a call is told it was charged.** Normally the charge: its money was set aside, so the
  ledger will take exactly that. While the counter is frozen that may not be true, because the
  team's credit may not cover every queued charge. A call that ends then (the one that overran,
  and any other that reads the counter frozen once its charge is written) folds the team's queue
  at once and answers with what its `settle` entry took, which is less than the charge when the
  blocks ran out (`block_shortfall_micro`). When another process holds the team's lease it is
  folding too, and the call waits a bounded time for its entry; past that, or when the entry
  cannot be read, it answers with the charge and logs it. Once its charge is queued a call is
  never answered as free because something later failed.
- **Auto top-up** is asked after a refill, the only moment the balance moved. A refill a call
  started beside itself commits after the call has its take, so the reserve hands it the ask
  and it is made, in a task of its own, once that refill has committed and given up the lease.

- **One place per share folds the queue.** `application/allowance_sweep.py` runs a loop wherever
  background work runs. The teams are split into `money_allowance_fold_shards` shares by their
  numbers (`org_id % count`), and one process at a time runs the pass over a share: the pass
  holds that share's lease in the store (`_pass_lease`, the count in the key, so processes run
  with different counts never share one), renewed while a long pass runs. A process takes one
  share at most, trying them from a random one, and a process that finds every share taken
  pauses. With one share the lease keeps the name it had before shares, so a deploy that runs
  older processes beside new ones still has one pass at a time. One process folding every team
  in turn falls behind once teams queue charges faster than one process applies them, and the
  oldest charge then waits longer with every pass. Shares fold side by side, and the read of the queue and the
  connections folding uses stay bounded by the number of shares, not of processes. After an idle pass the holder keeps the lease through the pause instead of releasing
  it, so the pause is shared: processes waking at different moments do not each take a turn.
  Every pass lists the teams with queued charges, a read over a queue that is written and
  deleted all day; run by every process every second it cost the database more than the folding
  did. When the store cannot answer, every process runs its pass, as before the lease; a renewal
  the store could not answer is asked again sooner, within what is left of the lease, and a pass
  whose lease is known to be gone stops at the next team. Since one process folds for a whole
  share, a fold or idle close skips a team whose lock a request in the same process holds, and
  waits at most `LOCK_WAIT_MS` (`infra/money_session.py`) for a team's row locks (`lock_timeout`) before giving that team
  up for the pass. A worker cancelled at shutdown still gives the lease back. Each pass lists the teams of its share with queued charges, listed or
  not, the team whose oldest charge has waited longest first (a walk of the queue's team numbers
  on `ix_callcharge_org_id_created_at`, one probe per queued team and one more per team of the
  share, so a share reads none of the rows other shares' teams have queued; revision 0126. The
  walk grows with the number of teams that have a queue, in every share: with very many of them,
  more shares shorten each share's list, not its walk). A pass works on at most
  `_TEAMS_PER_PASS` of them, not counting a team it committed nothing of (another process or a
  session of its own holds it, or its rows stayed locked), so teams stuck at the front never use
  up a pass (the next pass comes back for the rest). A starved team folded in its turn
  (below) is set aside uncounted, since counting it would let starved teams that stay busy take
  every place, so a pass folds at most `_STARVED_TEAMS_MAX` teams more; it reads the list `_TEAMS_LISTED` at a
  time and reads on while it has places left, so a full list of such teams does not end it, and folds them a team at a time, a batch per
  transaction (`fold_queued_once`), on the background pool; a pass that folded something is followed by the next at once. An idle share pauses for
  every process (its holder keeps the lease through the pause), and the process goes on to the
  other shares; it pauses only once every share is taken or pausing. Request processes only queue charges: neither a refill nor the charge writer folds.
  So the connections folding uses are, per process running a pass over a share, the pass's one
  and its lane's `money_allowance_fold_lane_workers` (below), the same number per share, one per
  process when the store cannot answer, whatever the traffic and however many teams are busy, and none
  of them comes from the pool requests use. A team
  another process is working on (its lease is taken) is skipped, not waited for; so is a team
  whose other money sessions hold the admission lease (the fold asks `admit` to refuse after a
  short wait instead of falling back), and the next pass comes back to it. Every team a fold
  or an idle close gives up is counted by reason (`busy_lock`: a money session of the team is
  open in this process, checked first since that session holds the lease too; `lease_held`:
  another process has it; `admission_timeout`, `lock_timeout`, `failed`), and each process logs one
  `allowance_fold_skips` line per kind of work and reason a minute (logger
  `treg.allowance_fold_skips`, one physical line of JSON like `allowance_skips`): the skips, the teams, the
  longest any of their oldest charges had waited, and the teams waiting longest (`_note_skip`).
  A team's wait is how old its oldest charge was when the pass read the teams with queued
  charges, not when it was skipped: a team whose queue an earlier batch of the same pass
  emptied is still listed with that age. Reading the queue again for each skip would cost a
  query per skip for a diagnostic line.
  A team skipped on every pass is visible there, not only in the queue's age. The loop writes
  due lines on every turn, so a process that lost its share still writes what it counted.
  Skipping a busy team cannot go on for good: a team whose oldest charge has waited `_STARVED_AFTER_S` gets a
  turn of up to `_STARVED_TURN_S` instead. The fold claims the team's lease for the turn
  (`allowance.fold_claim_key`, a token-owned key that expires shortly after the turn), and every
  other taker of the lease, the refill, the drain, the give-back and the request-path fold, asks
  for it `unless` that claim is held (`allowance.acquire_money_lease`; the fold passes the
  claim as `owner` and takes each batch's lease under a token of its own, so a late release
  of one batch's lease cannot delete the next's), so the fold gets the lease after its current holder rather than losing it each time to whichever refill polls
  first. Within the turn it waits for this process's money lock and asks `admit` for priority
  (below) over the team's other money sessions, then folds its batches. No wait outlasts the
  turn (admission is asked for what is left of it, with no floor, a connection is taken
  within it or the batch is not begun, `_connect_within`, and each statement's wait for the
  team's row locks is capped at what is left of it, below `LOCK_WAIT_MS`, so rows another
  session holds cannot spend the shares of the starved teams after it), and no batch or transaction starts
  once the turn is over, so the turn bounds the fold's work on the team, not only its waits. It logs one
  `allowance_fold_starved` line per turn. The claim is given back when the turn ends, on every
  path. Meanwhile the team's calls keep taking from the counter; a call that needs a refill
  waits for the lease as for any other holder, and goes to the exact path once its own wait is
  over. That is the price: a starved team's own traffic yields to its fold for at most one
  turn a pass. A pass is one loop over its share, so a turn would also hold up every team listed
  after it: a starved team is tried once in its place, as any other, and one still busy is set
  aside to take its turn once every other team of the pass is folded, sharing one `_STARVED_TURN_S` a pass, the stalest first (at most
  `_STARVED_TEAMS_MAX` set aside). Each gets at most an equal share of what is left of it, so
  the stalest team, whose wait stays longest while it is busy, cannot use up the turn on every
  pass and leave the teams behind it with none; time a team does not use goes to the next. The
  next pass, which follows at once, gives them all a new turn. The other teams of the share
  wait at most that one turn longer for their next pass.
  A team that queues faster than one visit a pass applies is folded beside the pass. The pass
  visits each team once, a few batches, and spends the rest of its time on the share's other
  teams, one transaction at a time; on a busy database a share's pass takes long enough that a
  single high-rate team, folded only during its visit, falls further behind every pass. So in a
  pass that holds its share's lease, the stalest team of the pass's first page, when it is
  starved, is not folded in its place: a lane
  (`_fold_behind`) folds it for as long as the pass runs, with
  `money_allowance_fold_lane_workers` folds at once (default 2; one where there are no row
  locks), each a batch per transaction (`_lane`). A fold's time is the insert of its batch's
  journal, which, with `money_allowance_fold_journal_first` on, locks nothing the team's other
  money writers take (above, `CallCharge`), so the folds write theirs side by side, each on rows no other claimed, and wait for each other only
  for the short apply under the hold's row lock: the team settles about that many times as fast
  as one fold does. A fold that runs alone is bound by that insert on a ledger large enough that
  its random-keyed indexes do not stay in memory, whatever the batch size, since the cost is per
  row. The lane's folds take no lease, lock or admission of
  the team, which the team's own requests hold most of the time (a lane that needed the lease
  committed nothing for whole passes); the row locks, bounded by `LOCK_WAIT_MS`, are what they
  wait for, and a batch whose rows stayed locked is tried again after `_BEHIND_RETRY_S` while
  the pass runs (once it is over, that fold stops, so the other teams' turns do not wait on rows
  someone else holds). The
  first `_FOLD_BATCHES_PER_PASS` batches of each fold are the whole try the team had in its
  place, so a pass over before the lane begins (the team alone in its share) still folds that
  much of it; later batches stop once the pass is over (or its lease is lost), and the lane is
  over before the starved turns begin; a cancelled pass cancels it. A batch of any fold that
  comes back short ends the lane: the queue is down to what the folds in flight hold, and a lane
  left to its fuller folds would go on as one. The lane counts the queue as emptied (lifting the
  team's backpressure) only if it reads empty once every fold has ended: a sibling's batch may
  have rolled back and put its rows back. A team whose
  queue the lane did not empty takes the first starved turn, as it would have without the lane.
  It logs one `allowance_fold_behind` line per lane that tried a batch (charges folded,
  batches, folds, seconds, whether the queue emptied). The lane is one team at a time, so it
  adds its folds' connections to the pass's one. A pass over every team, which every process
  runs when the store
  cannot answer, starts no lane: each would see the same stalest team first and hold a
  connection on its row locks, so the bound of one lane per share holds only with the lease.
  A pause of new allowance takes was not chosen: the
  exact path those calls would take writes the same team rows twice per call, and a fold
  inside each refill cannot keep up, as a refill moves a chunk worth many calls. The idle sweep
  waits no longer than that either: it runs first in the same loop, due on each share's own
  clock, which every process shares (a lease in the store taken for the sweep period and never
  given back, so a share handed to another process is not swept again within it), and it too goes through every idle hold of the share a page of teams at a time. A pass
  leaves a team after a few batches so one long queue does not keep the others waiting. Calls
  keep taking from the counter meanwhile, since a fold moves only money their takes already
  removed from it: until its charge is folded, a call's money stays in the hold. A call's
  `settle` entry, and every report read from the ledger (today's spend among them), therefore
  trails the call by about a pass, longer while a team queues faster than a batch is applied.
  A daily cap does not trail: `committed_today` counts the queue. Three folds run outside the
  loop, on the request pool, each because the next step needs the balance with every charge
  applied: a call that finishes on a frozen counter and must answer with what the ledger took
  for it (`_settled`); a frozen counter's refill; and a drain, which folds the team's whole
  queue before it returns the counter's money to the balance (a refill found no room, by
  balance or daily cap, and the team goes back to the exact path). A long queue makes that one
  request slow; the order, fold then return, is what keeps the returned money from being spent
  twice. The first of them is optional, so it is bounded like the loop's: `_fold_backlog`
  folds a batch at a time and reads the call's entry after each, at most `_BACKLOG_BATCHES`
  for the call in all (a call that comes back after another fold keeps what it has left; a batch
  that comes back short without the call's entry is followed by reads of it until the deadline,
  folding no more, since a background fold may hold the call's row), asks `admit` to refuse after a short wait, waits at most
  `LOCK_WAIT_MS` for the team's row locks, and never starts while this process has a money
  session of the team open (the team's lock is looked up again after the lease wait, since an
  idle one can be pruned meanwhile). A call that finds one open waits for it holding no
  connection, a call that finds another process folding reads its entry again shortly, and
  every step, waits for a pool connection included, shares one deadline: after
  `_SETTLED_WAIT_S` it answers with what the ledger took, or else with its charge. The end of
  that wait (`_LAST_READ_S`) is kept for one last read of the entry, so folding that runs out
  the time still leaves the call a look at an entry another process wrote meanwhile. Each
  batch runs in a task of its own (`_fold_beside`) that the call waits for only until its
  deadline: past it, a batch that holds a connection finishes in order without the call
  (commit or rollback, closing the session, giving back the team's admission and lease, its
  lock in this process), and one still waiting for a connection gives up, so it never takes one
  ahead of calls waiting now. The call's last look waits for that batch as well as its read. A
  busy team's calls therefore cannot each hold a request connection queued on the team's hold
  row; the queue they leave is the loop's.

- **One money session per team.** A refill, a drain, a fold and the sweep's close each read the
  hold and then write it. All of them hold one lease in the store for the team
  (`allowance.money_key`, taken through `acquire_money_lease`, which yields to a starved
  team's fold claim), and a per-team lock inside the process. PostgreSQL would make them
  wait on the hold's row lock anyway; on SQLite, which has no row locks, the lease is what keeps
  two processes from both reading before either writes. A session that outlives the lease is
  still safe on PostgreSQL and is not on SQLite. When the store cannot answer nobody can take
  the lease: the sweep still writes on PostgreSQL and puts the write off on SQLite.

What can go wrong lands on one side only. A take the process never finishes (a crash), a give-back
the store did not apply, or a counter lost with the store leaves money in the allowance hold that
no counter offers: unavailable, not spent and not charged, until the hold is closed. Nothing here
offers money the hold does not have.

**The idle sweep** (the same loop in `application/allowance_sweep.py`, once every sweep interval,
listed teams or not) is what returns that money. A refill writes on the hold the instant
until which calls may take from the counter and publishes that same instant to the counter, and
a call lives at most `hold_ttl_s()`, so a hold whose instant passed that long ago, plus a margin,
has nobody spending from it. The margin covers only the difference between clocks (the
processes' and the store's). The sweep reads the instant from the row and never recomputes it
from its own settings, so processes running different `money_allowance_fresh_s` during a deploy
agree, and a process that stalls between a refill's commit and its publish cannot widen the
window. The sweep closes each
such hold in full (`close_stale_allowance_in_transaction`, under the release lease), then retires
its counter so a late writer is refused. A charge recorded after that still finds no hold and
comes out of the balance. While a team keeps calling, its hold is never idle and what a crash left
in it stays there; the team's balance is lower by up to a refill's target (a chunk, unless
refills are sized to the team's spend) plus that.

**The balance a team is shown** is what it can spend now
(`application/call/allowance.spendable`, figured by `allowance.spendable`): `org.balance_micro`
less what queued charges owe the balance (`_queued_unbacked`), plus what the team's counter
offers (`counter_offer`), counted only for the hold its epoch names, never past that hold's
amount, and only for a team on the allowance: a team taken off it takes from no counter. The
rest of the hold is not counted: calls in flight took it, or a counter lost with the store left
it there until the idle sweep. A store that cannot answer shows the balance alone. The counter is
a store read, taken before a session holds a connection or a lock where the caller can, and for
several teams at once in one round (`counter_offers`). `GET /orgs/{id}/balance`, the billing
state the dashboard reads, the CLI's home, the Sheets panel's teams, the team choice on the MCP
consent page, and the arenas' quotes and start checks read this figure; the route's `holds` lists only calls on holds of their own.

The figure reads two stores one after the other, so a refill or a give-back moving money between
them can make one reading short or long by what moved. It is shown, and a long reading costs
nothing, since every call still reserves its own money; nothing is decided on it alone. An arena
decision reads `reach`. The team's money wherever it sits (`allowance.credit_bound`, the balance
plus the whole hold less what queued charges spent, from the database alone) below the amount, or a
team off the allowance, is answered from the database, and the store is not asked. Otherwise the
counter and the database are read under the team's money lease (`_team_lease`), which every request
that moves the team's money between them holds (a refill, a give-back, a fold, the idle sweep), so
no refill or give-back moves money between them while they are read. A hold released or a take
made between the two readings can still move the sum by that much; an arena decision costs only a
refusal, or a start whose calls each reserve their own money. A store that cannot answer leaves the
database alone, as no call can take from a counter then either. A lease another request keeps, or
a background fold has claimed (`acquire_money_lease`), for as long as a call waits for a refill
makes the answer unsure. A paying wallet decides nothing on it: its calls take no allowance, so
its team's balance is its credit, which the payment path reads (agent-payments.md). An arena run's start never decides inside its session: its check (`short_of`) raises
`CreditShort`, `gives_counter_back` asks `reach` outside it and runs the start again with the
answer, or refuses (402) or asks for another try (409); its quote takes whether the team can pay
from `reach` (`balance_for`) and shows `reach`'s figure when it can, the team's money wherever it
sits while the lease is held, and its own reading, counter included, when it cannot. A reserve the
balance refused, a hub price hold included, runs again when `onto_balance` finds the balance already
covers it (another request gave the counter back) or gives the counter back under the same lease,
waiting for it no longer than a call waits for a refill; a daily-cap refusal runs again when a
give-back frees the day's excess or the day's committed figure, read again, now leaves room. The
Sheets panel's teams, the consent page and the CLI's home end their read before asking the store,
and the billing state's callers read the counter before opening their session, so no connection
waits on it. The column itself is unchanged and the invariant below still holds for it.

## The six operations (`domain/money`)

| Op | Effect |
|---|---|
| `grant` | new promotional block, balance up (org creation, referral bonus, top-up bonus) |
| `topup` | new purchased block, balance up (after Stripe authorized); committed promptly by billing |
| `reserve` / `reserve_in_transaction` | balance down by the estimate, `Hold` opened |
| `settle` / `settle_in_transaction` | blocks down by the observed cost, hold closed, difference refunded |
| `release` / `release_in_transaction` | hold closed, balance refunded in full |
| `revoke_in_transaction` | a refunded payment's blocks down, balance down by the same, never below zero |

The primitives stage only and never commit or roll back. Commits belong to the application (signup,
billing, the call application) or the two documented exceptions: the lazy stale-hold reap (reserve's
sweep calls the committing `release`, so each old refund stays durable even if the new reservation
returns 402) and the referrals saga checkpoints (claim, stamp, qualify). `tests/test_call_architecture.py`
enforces the no-commit boundary over the real bodies, with a mutation self-check.

Release metadata says which side failed: `provider_failed_<status>` for a provider 5xx,
`call_failed_<status>` when treg got no answer (timeout, connect error, SSRF refusal, failed OAuth
refresh), `not_billable_<status>` for excluded provider statuses. Both failure kinds are usually a
502, and error evidence is purged after `ERROR_EVIDENCE_TTL_DAYS` while the journal is permanent, so
the prefix is the lasting explanation.

A call cancelled after reserve releases as `call_cancelled`. Compensation runs under a shield before
the cancellation is re-raised: it closes an acquired upstream response once, releases the hold and
gives back any pending idempotency label. The release uses the call reference minted before reserve,
because the commit may have succeeded before `reserve` returned; the conditional hold claim makes a
committed hold refunded and a rolled-back reserve a no-op. A release that itself fails is logged and
left to the reaper (`_platform_settle` never raises); the response still says `X-Treg-Cost-Micro: 0`,
but the balance catches up only when the hold is reaped.

**The gate is one statement**:

```sql
UPDATE org SET balance_micro = balance_micro - :est WHERE id = :org AND balance_micro >= :est
```

The WHERE is the check and the SET the debit, so the database decides who gets the last cent.
`rowcount 0` is `InsufficientBalance`, a 402 the agent can act on. No SELECT-then-UPDATE, no
application lock: N concurrent callers against a balance that affords K get exactly K successes.

A team with an allowance can also owe money the balance column does not show yet: what its
queued call charges (`CallCharge`, below) will take when they are applied, their overruns and
what they set aside beyond what the allowance hold has left. A reserve must not set that aside
a second time, and it must decide on a balance and a queue that belong to one moment. So the
order is: the gate above debits, which also holds the team's row until the transaction ends;
then the queue's team index is read once. With nothing queued, which is nearly every reserve,
that is all. With something queued, one statement reads the debited balance less what the
queue owes; below zero, the debit is put back in the same transaction and the reserve is
refused with a 402 carrying what was free; a reserve of nothing (a call estimated at zero and
charged what it turns out to cost) is checked the same way, and the gate's own refusal
reports the same figure, the balance less what the queue owes. Reading the queue before the debit, or inside the
debit's own statement, would not do: PostgreSQL's READ COMMITTED rechecks a row the statement
waited for against the snapshot it began with, so the queue could be older than the balance,
letting a reserve spend a refund that a queued overrun already owes, or refusing one because a
fold was counted in both. A charge queued after the read is one the reserve was ahead of.

**Block consumption order** follows `_KIND_ORDER`: the free kinds (promotional, referral, bonus)
first, then `campaign`, then `earned`, then purchased, oldest first within a kind. Promo
credit is marketing spend and never refundable; purchased credit is a refundable, disputable
liability, so spending promo first keeps the refundable pool small.

**Purchased-only holds.** A platform in `capabilities.yaml` declaring `purchased_credit_only: true`
(none today; `video-gen` carries it as `false`) is paid from purchased credit alone:
`_platform_reserve` passes `purchased_only=True` (`_purchased_only` in
`application/call/reserve.py`), and `reserve_in_transaction` runs `_purchased_gate` before the
balance gate. The gate locks the org's purchased blocks in primary-key order, subtracts its open
`Hold.purchased_only` holds, and raises `PurchasedCreditShort` (an `InsufficientBalance`) when the
rest cannot cover the charge; the call is refused with 402 `free_credit_excludes_video`, before any
upstream request and with nothing held. The flag is stored on the hold, so every settle path (the
call, the async worker, a batch close) draws only purchased blocks in `_consume_blocks`; an overrun
past them is a recorded `block_shortfall_micro`, never taken from free credit. A $0 call passes the
gate. One exception counts as purchased here: a `campaign` block whose promo campaign has
`video_allowed` set, read when the credit is spent, not when it was granted ([promo
campaigns](#promo-campaigns)).

**Margin is applied inside the module** (`with_margin`) at reserve and settle, and the rate in force
is recorded on every entry, so a rate change cannot rewrite what a call cost.

**The hold reaper is lazy**: at the top of reserve, scoped to the calling org. A crash between relay
and settle would otherwise strand money; sweeping one org's stale holds is paid by the caller who
benefits, and needs no scheduler or leader election. Each stale release commits independently before
the new balance gate. Pending `AsyncTaskRecord` holds are excluded; their worker always closes them.

### Lock ordering

`_consume_blocks` locks `CreditBlock` rows through `_lock_blocks` with `ORDER BY org_id, id FOR
UPDATE`, refreshing objects already in the identity map so a stale read cannot overwrite a
concurrent deduction; consumption priority is applied after locking. A single settlement updates
Org only when the refund or daily-spend delta requires it; there is no general Org lock.

Several closes in one transaction must use `close_holds_in_transaction` with `HoldClose` items: it
claims all Hold ids in sorted order before any block or balance lock, locks all needed blocks once,
and applies closes in Org id order. Querying blocks again after a balance update could lock a newly
added block in reverse order. Duplicate Hold ids close once. Enter it before other money writes in
the transaction. `close_deferred` uses it, then writes archive-use marks
(`archive.note_org_uses_in_transaction`) in `(org_id, key_hash)` order in the same transaction.
`settle_to_in_transaction` locks payer and payee Org rows in id order with `FOR NO KEY UPDATE`;
referral payouts stage grants in Org id order. Real PostgreSQL tests exercise these compositions;
they do not cover arbitrary transactions that write other tables first, and lock ordering does not
bound how long a slow transaction holds a lock.

`infra.money_trace` attaches transaction identity and stage labels to money entries without extra
queries, so slow-transaction snapshots can tie a PostgreSQL blocker PID to an open money transaction
([data-model](data-model.md#product-analytics-writer-analyticspy)). Tracing changes neither lock
order nor accounting.

Lock order does bound which rows wait, not for how long. Every transaction a `money_session` begins
sets `idle_in_transaction_session_timeout` (`IDLE_IN_TRANSACTION_TIMEOUT`): a process that stops
running between two statements (an event-loop stall) is disconnected by Postgres, its transaction
rolls back and the team's org and credit-block rows are free again. The stalled request then fails
as on any database error; a rolled-back settle leaves its hold open for the reaper, so each hold is
still closed exactly once by its claim. It also sets `statement_timeout` (`STATEMENT_TIMEOUT`), far
above any money statement's own running time: a statement queued behind another session's row
locks is cancelled there, so the request behind a slow holder gives its connection back instead of
waiting for as long as the holder keeps the row, and each of the holder's own statements is bounded
too (PostgreSQL before 17 has no `transaction_timeout`). A cancelled statement (57014) aborts its
transaction. A settle so cancelled is tried once more in a fresh transaction, as a deadlock victim
is, so a call the provider answered is still charged exactly once; a second failure leaves the hold
for the reaper. It bounds one statement, not a slow query's cause: a long read on the money path
is cancelled and its transaction rolled back, which shortens the time it holds rows, no more.

### Optional admission before the settlement session

`infra.money_admission.admit` optionally queues same-org balance work by payer Org before the
application opens a database session, using a process-local lock plus a token-owned, expiring,
renewed Redis lease (multi-org batches lease in sorted id order). Waiting holds no database
connection. The lease spans session acquisition, ledger work, commit or rollback and session cleanup
(`infra.money_session.money_session` joins close/rollback even under repeated cancellation). One
admit wraps the session; nothing inside calls `admit` again. It changes no commit boundary.

- **Operations** (by payer identity, which the application already knows from `MarketplaceCall`,
  `DeferredSettle`, the async task snapshot, the Hub caller or the reserving org): `reserve`,
  `close`, `deferred`, `async`, `hub`, `release`. Grants, top-ups, signup credit, referral payouts
  and auto-top-up do not admit; a Hub payee is not an extra key. Skip-direct overflow reserves no
  parent, so the authenticated caller's org is required before its child reserves and before its
  cancellation cleanup. `require_balance_orgs` refuses an empty, missing or non-positive org before
  checkout on every session that touches a balance row.
- **Only `reserve` may shed load.** When its budget (`money_admission_wait_s`) expires it releases
  partial gates and raises `ReserveAdmissionTimeout`, which `reserve.reserve_admission` maps to a 429
  (`money_admission_timeout`, blame `treg`) with a randomized `Retry-After` between
  `money_admission_retry_after_s` and twice it. No hold or upstream call starts. A routed call
  answers this same 429 rather than asking the next provider (catalog.md § Routing). Every other
  operation, on a missing identity, unavailable Redis, store error, lease loss or expired budget,
  releases partial gates and runs the original database path; it never raises, because settlement
  and cleanup must run. One caller opts out: work that can simply come back later (the allowance
  fold loop) passes `refuse_on_timeout` and gets `AdmissionTimeout` at its own `max_wait_s`
  before the database, counted as `rejected`.
- **Priority.** A waiter passing `priority` (the allowance fold of a queue that has waited too
  long, and an allowance refill other than a frozen counter's, § Allowance) does not queue behind
  its process's local waiters, and once it finds the lease busy it claims the next turn: a second
  key beside the lease (`…:claim`, token-owned, expiring with the waiter's budget). Every
  acquisition asks for the lease `unless` another token holds that claim
  (`kv.acquire_lease(unless=…)`, one script), so every other waiter of the team, in any process,
  is turned away until the claimant has the lease; it gives the claim back at once on entry, and
  on timeout, cancellation or a store fault (the TTL bounds one not given back). Their own budgets
  keep running meanwhile, so a reserve behind it can shed load as above. A refill and a fold of
  one team never claim at once: both hold the team's allowance lease first (§ Allowance), where a
  starved fold's own claim orders them. A process still running without `unless` ignores claims:
  priority is then lost, not isolation.
- **Wait bounds.** Non-reserve operations wait `max(money_admission_wait_s, 2 * lease)` (a dead
  holder keeps its lease for one TTL), but never more than half of `hold_grace_s`, and never past
  the reaper age of the oldest affected hold: the call records a monotonic `reserved_at` before
  reserve on `MarketplaceCall` and each `DeferredSettle` (the Hub runner does the same for its price
  hold), and close, deferred batches and cancellation pass `max_wait_s = hold_ttl_s() - oldest hold
  age - hold_grace_s / 2`. The async worker passes what remains of the row's processing deadline. A
  settlement that enters the database without the lease queues on the CreditBlock lock while
  holding a pooled connection, which is why these bounds exist.
- **A silent store costs one timeout, not one per operation.** After a store failure
  (`kv_unavailable` or `gate_error`) the process skips the store for `_STORE_DOWN_S` (5 s, the
  `fair_share` pattern) and every operation in that window takes the database path at once, counted
  as `kv_store_down`. Only a real store failure opens or extends the window; a skip never does, or
  steady traffic would keep one failure's window open until the process restarts. A
  failed gate frees its process-local locks before the lease cleanup runs, and the cleanup runs as a
  background task, so a stuck cleanup never holds the next operation; the lease TTL bounds a lease it
  does not remove.
- Renewal and deletion are owner-checked, so an old holder cannot extend or delete a newer owner's
  lease. TTL cannot prove an old database transaction has stopped, which is why database locks stay
  the correctness mechanism. Fallbacks preserve correctness but not isolation and are counted
  separately.

A holdless free call (below) never admits: it touches no balance row.

This is best-effort contention isolation, not a global money concurrency cap, durable queue or FIFO.
Serializing the whole session can lower hot-org throughput, and Redis round trips add latency.
Default off; `money_admission_org_ids` selects an opt-in subset (all orgs when empty and enabled).
Rollout and measurement: [deployment controls](../ops/deploy.md#optional-money-admission). Timing
details live in `infra/money_admission.py` and its tests.

### The balance-empty mark

A team with no money that keeps calling is refused with 402 `insufficient_balance` each time, and
each of those refusals costs what a paid reserve costs: the allowance take and its refill, the
team's money admission lease, a money session with the preflight reads, the refused reserve, and
the read that asks whether the allowance counter holds the difference. The mark lets the next
refusals skip all of it. Off by default: `money_empty_mark_ttl_s` (`TREG_MONEY_EMPTY_MARK_TTL_S`)
is the mark's lifetime in seconds, 0 = off, 10 at most.

- **What it stands for.** `infra/empty_balance.py` keeps one self-expiring text per team in the
  shared key-value store: "a reserve of N micro-USD was refused, and the database alone showed
  the team's money, wherever it sits, below N". `_platform_reserve` writes it
  (`empty_balance.remember`) only from the balance refusal the database decided, and only when
  `allowance_runtime.onto_balance_or_short` answers `short`: `allowance.credit_bound` (the
  balance plus the allowance hold, less the queued charges) is below N, or the team has no
  allowance to ask. A refusal that proves no shortfall (the counter may hold the money behind a
  busy lease, the store did not answer, the give-back failed) writes no mark. The mark also
  carries the balance that refusal showed, for the body, and, when that refusal set
  `autotopup_held`, the free balance and the team's money with every open hold added back. A
  mark without them says nothing about a refill.
- **A credit beside the write.** A credit can commit between that confirmation and the write,
  and its clear then finds nothing to clear. So after the write the reserve reads
  `credit_bound` once more (`allowance_runtime.still_short`) and deletes the mark it just wrote
  when the money now reaches N, or when the read fails. A credit that commits after that read
  starts its clear after the write, so the clear finds the mark.
- **What it answers.** `_empty_mark` reads it before the allowance take, the admission lease and
  any session. A call that would reserve N or more is refused from the mark alone; a call that
  would reserve less reserves as it always did, since the team may still afford it. It answers
  only a call for which the balance refusal is the first answer the usual road would give: no
  tag (a tag's own limits come first, and its refusal must not show the team's figures), no
  member spend limit, no daily spend limit on the team (the limit is checked before the
  balance, and cheaper calls paid after the mark can use the day up), no trial pool, no
  purchased-credit-only endpoint, not a keyless wallet's request, not a $0 reservation. A call
  that needs none of treg's money (the team's own credential, a free endpoint, a free archive
  hit) never reaches `_platform_reserve`, so the mark cannot refuse it. Routed children and
  overflow rungs reserve through the same function and are refused with the same failure kind
  as before.
- **The answer has the same shape.** `_insufficient_balance` builds the 402 on both roads: same
  body fields, `estimated_cost_micro` this call's own. `balance_micro` (and the figure in
  `message`) on a refusal from the mark is the one the mark's refusal showed, not a fresh read:
  cheaper calls paid since then make the real balance lower, never high enough for this call.
  The call record is written as before (`refused_by: balance`), so Activity and the refusal
  counts do not change; only the money work is skipped. A refusal from the mark does not ask
  for an auto top-up; the one refusal per lifetime that reaches the database does.
- **The balance it reports.** `balance_micro` is the balance the team is shown everywhere else
  (`allowance.spendable`). The reserve reads the balance column, which is that figure unless
  part of the team's money is in its allowance hold: a call that keeps its own hold (a routed
  child, an asynchronous or tagged call) leaves the hold where it is when the team cannot
  pay, or when the money could not be moved (the team's lease is busy, the counter holds
  less than the difference, the give-back failed). Every refusal of `onto_balance_or_short`
  then carries the shown figure (`Onto.shown_micro`, from `shown_when_short`): one read of
  the counter with no session held, then `spendable` on a session of its own only when the
  counter offers something. On the confirmed-short road nothing is read unless `credit_bound`
  is above the free balance, so a team with nothing in its hold costs no read more than
  before. The second attempt (`retry_short` false) asks `shown_when_short` the same way. The
  hub price refusal (`hub/runner.py` `_reserve_price`) reports the same figure.
- **The way to recover.** `recovery` in the body (`balance_recovery`) names the next step. For
  a team with a saved card whose auto top-up is off by its own choice (no
  `autotopup_disabled_reason`): `action` `enable_autotopup`, `needs` `team_admin`,
  `topup_url` and `how` (`AUTOTOPUP_HOW`), with no command. Turning it on takes an admin
  (`POST /billing/autotopup`) and the cardholder's consent, which the CLI asks for at a
  terminal only, so an agent cannot do it alone and is not handed a step that would fail.
  Every other team: `action` `topup` with `treg topup`. The `auto top-up:` line of `message`
  says the same and holds no link, so the MCP surface keeps it. Both are read from the
  caller's snapshot (`OrgSnapshot.card_on_file`, `autotopup_disabled_reason`, copied from the
  team row the request's sign-in already loaded), so a refusal, from the mark or the
  database, reads nothing for it. The hub price refusal carries the same `recovery`.
- **`Retry-After`.** The 402 `insufficient_balance` of a metered call (`_platform_reserve`:
  direct calls, routed children, overflow rungs, hub steps) carries `Retry-After` on both
  roads, mark on or off: the mark's lifetime, never less than
  `INSUFFICIENT_BALANCE_RETRY_AFTER_S`. The hub price refusal (`hub_price_unaffordable`, whose
  body also says `insufficient_balance`) is another refusal, written in `hub/runner.py`, and
  carries none.
- **Every credit clears it.** Every increase of `org.balance_micro` goes through
  `domain/money._add_balance`, which calls `empty_balance.credited` for a positive move: grant,
  top-up (auto top-up included), release of a hold, the refund of a settle, the stale-hold
  reaper's releases, a hub seller's `earned` credit, and the allowance hold returning to the
  balance (a close, a drain, a give-back, a fold that covers less than it set aside). One
  listener on every session's commit (registered once, at import) starts the delete in a task
  of its own; a rolled-back credit clears nothing. SQLAlchemy fires the same events for a
  SAVEPOINT (`topup` holds one open, so one commit fires twice): the listeners act only when
  the outer transaction ends, since a released savepoint has committed nothing and a rolled
  back one keeps the credits made before it. The process that committed the credit also
  stops asking the store about that team at once (`_suspects`), so a reserve that follows a
  release in the same request (a routed call's next child) never meets a mark whose delete is
  still on its way. `revoke` only lowers a balance and clears nothing. A refill moves money
  from the balance into the allowance hold: the team's money is the same, and the mark is about
  all of it, so a refill is not a credit.
- **Bounded by its lifetime.** The mark expires after `money_empty_mark_ttl_s`. A refusal it
  answers never rewrites it, so steady traffic cannot keep it alive: when it ends, the next
  call takes the usual road and the database decides again. That is per process, not once for
  the team: a process asks the store only about a team it has seen refused, so each process's
  first refusal of a team takes the usual road and writes the mark again (the same true
  statement, with a new lifetime). The lifetime is the only bound in
  these cases, each worth at most that many seconds of refusals:
  - a clear that is lost: the store failed the delete, or the credit was committed by a
    process running with the setting at 0;
  - a hold that turns stale while the mark lives: the stale-hold reaper runs at the top of a
    reserve, and a refusal from the mark never reaches it, so that money comes back with the
    first call after the mark ends;
  - money that becomes spendable with no balance increase. None is known: `credit_bound`
    counts the balance and the whole allowance hold.
- **Fail open.** A store that is slow, down or answers with an error reads as no mark, and a
  failed write or clear is ignored: every call then takes the usual road, as with the mark off.
  Nothing is counted or remembered about the failure, so there is no state to leave. The read
  waits `_READ_WAIT_S` at most, below the store's own limit for optional work, and a call
  whose read got no answer does not ask the store to write: a store that hangs costs a
  recently refused team's call that one wait.
- **Cost on the call road.** A process asks the store about a team only for a minute after it
  last saw that team refused for its balance (`empty_balance.suspect`), so a team never refused
  pays nothing, and the first refusal in each process takes the usual road. A team that was
  refused and then paid keeps costing one store read per metered reserve in that process until
  the minute ends or the process itself commits a credit for it. A confirmed refusal on the
  usual road adds one store write and one more `credit_bound` statement. Each committed
  balance increase adds one background delete in the store, after the commit and outside the
  admission lease.
- One `empty_balance_fast_refusals` log line a minute per process counts the calls the mark
  answered and the teams that sent them.

Without a shared store (`TREG_KV_URL` unset) the mark lives in each process, so a credit handled
by one process clears it there and the other processes wait out the lifetime.

### Team backpressure

One fold settles a team's queued charges at a time (§ Allowance), so a team whose paid calls
arrive faster than that fold settles them queues without bound: its allowance hold fills with
queued charges, its takes are refused, its calls fall back to their own holds and to the money
admission queue, wait out `money_admission_wait_s`, and come back as 429
`money_admission_timeout`, while every one of them loads the shared database. Backpressure turns
that slow refusal into a fast one, for that team alone, until the fold catches up. Off by default:
it is on only while a trigger is set and the shared store is configured.

- **The signal costs no read.** Each fold pass already lists its share's teams with queued charges
  and when each one's oldest was written (`allowance.queued_teams`), and counts the teams it
  skipped because another process held their lease (`_note_skip` `lease_held`).
  `application/allowance_backpressure.py` names, from those alone, the teams to throttle: a team
  whose oldest charge has waited `money_backpressure_oldest_s` or more, or a starved team (oldest
  at least `_STARVED_AFTER_S`) found `lease_held` `money_backpressure_lease_held_skips` times in a
  row with no fold of it committed between. A count is dropped only when a pass that read every
  page of the team's own share no longer lists it. A team whose queue the same pass emptied is left off:
  its wait was read before the fold. A pass that read its share's whole queue publishes the
  list for its share as one self-expiring text (`infra/team_backpressure.py`,
  `treg:team-backpressure:v1:<index>/<count>`, `:all` for a pass over every team), replacing the
  last; an unchanged list is written again only after a third of `money_backpressure_mark_ttl_s`.
  A pass that stopped early (its share's lease lost) publishes nothing, and so does a pass whose
  process has neither backlog trigger set (`fold_lists_enabled`): it would otherwise publish an
  empty list over one another process published.
- **Or the admission queue itself.** A team can jam its money admission queue with no backlog in
  the charge queue: its refills (`call/allowance._refill`) are turned away by its own traffic, the
  counter's deadline passes, every take is refused, and each call then waits for the queue alone
  as an exact-path reserve, which queues no charge. So every reserve the queue turns away, the
  call's (`reserve.reserve_admission`) or its refill's, also counts in a self-expiring window of
  `money_backpressure_admission_window_s` for its team
  (`team_backpressure.note_admission_timeout`, `treg:team-backpressure-admission-timeouts:v1:<org>`).
  The count is written by a background task, at most `_PENDING_MAX` at once, so the refusal is
  returned and the refill's money released without waiting on the store; a count past the bound
  is dropped, not queued.
  From `money_backpressure_admission_timeouts` on, each one writes the team's own mark
  (`treg:team-backpressure-admission:v1:<org>`, living `money_backpressure_mark_ttl_s`). A store
  that cannot count the timeout may write the mark, as `take` spends a budget it cannot check.
  A team marked this way and named by no fold list gets
  `money_backpressure_admission_max_in_flight` places (unset: `money_backpressure_max_in_flight`):
  the mark only has to keep the team's admission queue short enough for its refill to get in,
  so it may allow more than a fold backlog does.
- **The call reads it once per process per refresh.** A request process reads every share's key in
  one round trip at most every `money_backpressure_refresh_s`, joined by all its calls; a team not
  on the list costs nothing more per call. With the admission trigger set, the same read also
  fetches up to `_MAX_TEAMS` marks: the asking team's, every team's the last read found marked
  (looked up again until its mark is gone, so a marked team whose calls are all still running
  stays throttled), and the teams whose calls asked since they were last looked up, oldest
  first; a full read leaves the rest at the front for the next. A mark thus reaches every
  process serving the team within one refresh.
- **The gate.** A metered call of a listed team, after its dependency session ended and before
  `_platform_reserve` (`reserve.backpressure_admit`, from `_execute_call`), takes one of
  `money_backpressure_max_in_flight` places shared by every process (the provider concurrency
  lease on `treg:team-backpressure-slots:v1:<org>`, renewed, released when `execute_call` ends,
  freed by expiry if its process dies). With every place taken the call is refused at once: 429
  `team_backpressure` (blame `treg`, `refused_by: cap`, and `failure_kind: team_backpressure` on
  `tool_called`, which tells it from an admission timeout) with `max_in_flight`, `retry_after_s` and
  a `Retry-After` between `money_admission_retry_after_s` and twice it. No allowance take, hold,
  admission lease, session or upstream request starts, and no org/endpoint quota unit is used:
  that admission comes after the reserve. Routed children, hub steps and retries of the same
  request go through the same gate (one place per request); a routed call treats the refusal as
  `_TEAM_BUSY`. An overflow rung reserves from `overflow.py` directly and is not gated.
- **Never a team's own key.** A call on the team's own credential, its own tools, a free endpoint
  or a free archive hit is not metered and never reaches the gate. Neither published org flow
  control ([org-flow-control.md](org-flow-control.md), which counts every tier) nor the
  operator's org/endpoint call allowance changes: each applies on its own, and a call must pass
  all that apply.
- **It ends with its cause.** A pass that finds the team's oldest charge below the thresholds
  leaves it off the list (an empty list deletes the key), and every process lets the team through
  within one refresh. An admission mark expires `money_backpressure_mark_ttl_s` after the last
  timeout past the count. Refused calls reach neither the fold nor the admission queue and write
  nothing, so they never keep a team listed or marked. A fold that
  stops publishing (worker down) lets its list expire after `money_backpressure_mark_ttl_s`.
- **A store that cannot answer throttles nobody.** An unreadable list reads as empty until the
  next refresh; a place that cannot be taken lets the call through; a list that cannot be written
  expires. The money admission queue and its `money_admission_timeout` remain the bound behind it.

`team_backpressure rejected` (one line per process every 5 s, with the count suppressed) names
the team and its limit. Settings: `TREG_MONEY_BACKPRESSURE_OLDEST_S`,
`TREG_MONEY_BACKPRESSURE_LEASE_HELD_SKIPS`, `TREG_MONEY_BACKPRESSURE_ADMISSION_TIMEOUTS` (all
unset = off), `…_ADMISSION_WINDOW_S` (10), `…_ADMISSION_MAX_IN_FLIGHT` (unset), `…_MAX_IN_FLIGHT`
(10), `…_MARK_TTL_S` (15),
`…_REFRESH_S` (2).

## Signup credit eligibility

`application.signup._grant_signup_promo` calls `identity.promotions.claim_signup_promo` for the
creating user. A conditional UPDATE consumes `User.signup_promo_available` only for a verified,
active, non-demo user, then inserts the user's inbox into `SignupPromoClaim`, whose primary key
refuses a second claim for one mailbox. It commits with `ledger.grant(once=False)`; a failed commit
rolls everything back. Meta records `source=signup` and the `user_id`. The per-org
`grant(once=True)` check is not a concurrency arbiter.

`User.email_verified_at` is set only by successful OTP, verified social login or an inbox-only
invitation link; legacy `/users` and accounts the invite-code door created before it required sign-in prove nothing. An unverified account
may create teams with zero credit. The sign-in that first verifies it
(`find_or_create_user(..., proven=)`, then `signup.grant_signup_promo_on_proof` after that commit)
offers the claim to the oldest eligible team it owns, or its first eligible team, without a second
ad conversion. A failed or interrupted grant leaves the user eligible for their next team. The amount
is `promo_grant_micro`; zero skips the claim as well as the credit.

Before claiming, the `signup_credit` decision point ([policy extensions](policy-extensions.md)) may
`defer`, which writes nothing and leaves the user eligible. Without an extension, or when one is slow
or failing, it grants.

**What the user is told.** `promotions.signup_credit_state` reads, and decides nothing: `granted`
(the claim row of the user's inbox is theirs), `withheld` (the claim is gone without such a row, or
the user still holds it while already owning a team, the point where it would have paid: a
deferral or a failed grant) or `pending` (the first proof or the first team can still pay it).
It answers nothing for a demo user, where `promo_grant_micro` is zero, and for an account with no
claim row that was created before the claim table's first row (`_first_claim_at`, read once per
process): revision `0071` seeded only users verified at that time, so the table cannot say what an
older account was given. It is read where it is shown and nowhere else: the `GET /auth/me` route
(`auth.signup_credit_of`, outside `current_identity`, which every MCP call resolves), the
team-creation answer and `billing.balance_of`, each as `signup_credit`. The balance answer acts on
`withheld` only for an owner of the team, where the credit would have paid: it reports
`promo_grant_micro` as 0 and, while the team's spendable balance is zero, adds
`signup_credit_note` (`SIGNUP_CREDIT_WITHHELD_NOTE`: no credit was added, top up or write in),
which the `treg balance` view prints and the MCP `balance` tool returns as `hint`. The note never
says why: the reason is the abuse policy's. The dashboard swaps its free-credit line for that note
on Getting started and Tools while `signupCreditHeld` holds (the state is `withheld` and the
balance it loaded for the active team is zero), and on the first-run welcome of a new team.

Eligibility lives on the user, so team deletion, leaving and ownership changes cannot restore it;
revision `0033` defaults historical users to ineligible and new users start eligible. The inbox is
`promotions.promo_inbox(email)`: lowercased, trailing domain dots and `+tag` dropped for every
domain, and for `gmail.com` / `googlemail.com` dots removed and the domain folded to `gmail.com`.
Aliases remain separate logins; only the gift is shared, and a user whose inbox was already claimed
loses eligibility in the same UPDATE. The claim row has no FK and outlives the user, so account
deletion does not free an inbox. This stops one mailbox verifying many accounts, not someone holding
many real mailboxes. Revision `0071` seeds the table from every verified, no-longer-eligible user and
is a rollback floor: dropping it would reopen a gift to every alias of an already-gifted inbox.

## Promo campaigns

A promo link `/?promo=<code>` (`application/promo_campaigns.py`, `PromoCampaign`) changes what the
signup claim above pays; it never changes who may claim. The landing page parks the code in the
`treg_promo` cookie (30 days, last link wins) and, for a signed-out visitor while the campaign still
has a spot, shows a bar offering the amount to new accounts and a badge under the sign-in dialog's
subtitle. A plain `/` visit with the cookie still parked shows the same offer without renewing the
cookie. Every team-creation door passes the cookie to `signup.create_org` and then drops it, so a
later account on that browser needs the link again. `create_org` reports a campaign grant as
`campaign_credit_micro` in its reply, which the first-run welcome shows. In `_grant_signup_promo`, only after the claim succeeded, `promotions.
take_campaign_spot` runs one conditional UPDATE that adds 1 to `claimed` while the campaign is
`active`, `claimed < cap` and `ends_at` has not passed, returning the spot's number and the amount.
A campaign with `tiers` (up to `MAX_CAMPAIGN_TIERS`, each `{spots, amount_micro}`) prices a spot by
its number: the tiers cover the first spots in order, and `amount_micro` pays every spot after them;
a campaign without tiers pays `amount_micro` for every spot. The landing offer shows the amount the
next spot would pay. A spot pays its amount
as one block of kind `campaign` carrying `campaign_id`, in place of `promo_grant_micro`, with
`source=campaign` in the grant meta; no spot pays the ordinary gift. The spot, the claim and the grant
commit together, so a refused, deferred or failed claim takes no spot, and concurrent signups never
take more than `cap`. A team made before its owner's inbox is proven is funded later by
`grant_signup_promo_on_proof`, which has no cookie and pays the ordinary gift.

`campaign` credit is free credit and never counts as a payment: every "has this team paid" check
(referral qualification, call admission, lifecycle email, the partner offer) still reads
`kind == "purchased"`, and the lifecycle email's free-credit check counts it as free credit. Its
campaign's `video_allowed` is the one difference: it is read live by the purchased-only gate and
draw, so switching it off also stops credit already granted from paying for a purchased-only
platform. It burns after the other free kinds, so ordinary calls spend credit that can never pay for
video before the credit that may. `CreditBlock.campaign_id` has no foreign key; the gate reads the
campaign's switch live through it. A deployment whose signup gift is zero still pays campaigns: the
claim runs when the gift is above zero or the code names a campaign with a spot left.

Staff create, change and list campaigns through `/admin/promo-campaigns` (superadmin). Amount, cap,
tiers, end date, `video_allowed`, `active` and the note can change at any time; `claimed` cannot be
set. A new amount or new tiers apply to spots taken from then on; granted blocks keep theirs. Tiers
always count from the first spot, so spots already taken count toward the first tier. One campaign may give at
most `MAX_CAMPAIGN_AMOUNT_MICRO`. The listing counts the teams still holding a campaign block and their
unspent credit; a deleted team's block goes with it, so that count can be below `claimed`.

## Deferred asynchronous settlement

Reserve freezes a basis with `when: response|terminal` and `amount.kind: usage|observed`, and the
row's terms ride along (`cost.persisted`), so the worker settles a terminal answer
(`cost.settle_terminal`) by the rules and rates the call was resolved with. Provider differences stay
in the catalog. A `times` multiplier is bounded by the field's declared range
(`settlement.bounded_multiplier`).

- An async row settles at the terminal answer. A provider that bills on submission has
  its reported charge frozen into the basis (`submission_charge_micro`), used when the terminal
  answer reports none, `billed_failure` included.
- A missing or malformed terminal result settles the reserve; a confirmed terminal failure releases.
- `reported_charge_list_share` (`TREG_REPORTED_CHARGE_LIST_SHARE`, empty by default) is for an
  account whose provider reports less than its list price: a reported settle on treg's key bills the
  charge divided by the share. `price()` folds it into the frozen `reported_micro`, so a later edit
  never re-prices a call or task in flight. An endpoint id wins over its provider; give 1 to a row
  whose charge is already at list. A misspelled id is not refused and leaves that row on the
  provider's share.
- `terminal_on_submission` with a success word already present is not deferred.
- `settle.usage` reserves what the rate-card table says THIS request costs and settles the reported
  figure, which may exceed the reserve: the ledger takes the difference, the next reserve is the
  gate, and `reconcile.async_task_settlement` lists every `overrun` and every
  `absorbed_shortfalls` settle (`block_shortfall_micro > 0`). The next reserve gates only calls in
  sequence; calls in flight together all passed the balance gate already. So a row whose reported
  figure can exceed the estimate declares its worst case (`settle.worst_case`; `Pricing.worst_case_micro`, `MarketplaceCall.worst_case_micro`), and `_platform_reserve` holds
  the higher of the estimate and the worst case, through the tag, member and daily-cap gates as
  well. The settle is unchanged and the unused part of the hold goes back. The estimate stays the
  basis's `reserve_micro`: a success with no usage figure settles
  at the reserve with `reconcile_review` and an ERROR alert, never at the ceiling or the worst case.
  The validator warns on a usage row with no worst case. The unit's
  micro-USD worth is frozen as `amount.unit_micro` at reserve, so a later rate edit never re-prices a
  task in flight; a non-USD basis without a frozen rate settles at the reserve.
  A row may declare `settle.usage.submission: {path, value}` for data present in a 2xx
  submission. A truthy response path settles that frozen charge immediately when no task starts;
  for a deferred usage task it is frozen in `submission_charge_micro` and added to an observed
  terminal meter. An unobserved terminal meter still settles at the reserve, which already
  includes the submission estimate.

For a tier-4 endpoint carrying `async`, a successful submission keeps its hold and writes an
`AsyncTaskRecord` whose `settlement_basis` freezes the price rule with its request, so settlement
replays from the row alone. BYOK creates neither hold nor row. A caller poll and the worker share
`_finish_terminal`: terminal 2xx evidence settles the task once under its row lock; an unexpired
success or billed failure without required usage only records result ownership; a failure or a
state past the window releases. Only the winning finalizer archives terminal evidence, on a row
marked `echoes_credential` with treg's own credentials for the provider masked after the
settlement read the provider's bytes, as received on any other. The same
transaction stores the adapter hit verdict and verdict word on the task; the audit path copies them
to the submission row whichever is written first, with the amount the task closed at as the row's
`cost_charged_micro` (0 on a release or a timeout), so a sum over `callrecord` counts async charges.
A charge alone does not mark the endpoint's stats for a recount. A 2xx that is not an accepted submission
(`_submission_rejected`: not JSON, fails `expect`, no task id or an off-allow-list poll URL) never
becomes a row and settles at the provider-reported charge, else zero. If the row cannot be
persisted, the request path releases with `async_task_not_recorded` and an ERROR alert.

Routed tools and Enrich Arena wait through the shared async bridge; every poll still uses the ordinary
call path, so BYOK stays unmetered and platform polls enforce ownership. Server-created polls
continue the admitted submission without another quota increment. A foreground timeout returns a
pending result with the reservation open, and the worker later settles or releases it.

The worker selects due rows, takes provider/global concurrency slots, then claims each still-due row;
`attempts` fences stale workers, and `CLAIM_LEASE_S` exceeds `PROCESS_TIMEOUT_S`. Polls have a
`POLL_TIMEOUT_S` total deadline including body consumption, use the normal credential injector (a
static poll's parameter rides as `query_items`, a declared, percent-encoded path substitution, or
the whole JSON body of a POST poll; the relay forwards no URL-embedded query), cap the body at `MAX_POLL_BODY_BYTES`, and take terminal
evidence only from a 2xx. A non-2xx matching the descriptor's `pending_response` stays in progress;
other HTTP errors, invalid JSON and timeouts back off
(`next_failure_check`: 2, 4, 8, then 15 minutes); there is no provider-wide circuit breaker. The
worker never lets one row abort a tick, and loads the catalog once in a thread before polling so the
poll timeout measures the provider alone. **At the deadline (`MAX_AGE`, or the descriptor's shorter
`max_age`) it releases the hold in full**, marks the row `timed_out` with `reconcile_review` and logs
an ERROR: an outcome nobody observed is the platform's cost, never the customer's, and appears as
`absorbed_timeouts` in `reconcile.async_task_settlement`.

Platform poll and fetch calls are authorized against the caller org's row and any membership pins.
`defer_submission` freezes effective tags on the task and `_remember_resource` propagates them;
missing legacy tags fail closed for pinned readers. An authorized platform poll with an explicit
`free` price and zero estimate is `MarketplaceCall.free_owned_poll`: it skips `_platform_reserve`
and `_platform_settle` entirely (no new Hold, LedgerEntry or TagSpend) while authorization, limits
and rate smoothing still apply. This does not cover fetch utilities, BYOK, billed OAuth or a zero
estimate on a paid endpoint. An overflow child carries its own `observed` basis at the aggregator
price.

Any other direct platform call with an explicit `free` price and zero estimate is
`MarketplaceCall.holdless_eligible` unless it is billed OAuth, an owned poll, an async
submission, a resource producer or usage-settled. A routed child qualifies only when its root lets
its children take from the allowance (`routed_allowance`): a free child is never charged, so its
parent has nothing to decide for it, and a keyed root is then marked in flight, which is what a
stale idempotency claim reads while no child holds anything. For an org listed in
`holdless_free_org_ids` (default `[]`: none), or every org with `holdless_free_all_orgs` except
`holdless_free_excluded_org_ids` (the excluded list wins), with no `Idempotency-Key` (its $0
hold is what a stale claim reads while the call runs) and with tags that need no hold
(`_holdless_tags`: none, or tags, sent or pinned, that no tag budget limits, `meta.tag_limited`
false), `_platform_reserve(allow_holdless=True)` sets `mk.holdless` instead of reserving: no Hold or
LedgerEntry, no money admission, no balance-row lock. Only the platform daily-cap and
member-limit reads run, so a team past its cap, or a member past their limit, is still refused.
The member read never reaps stale holds (that writes, and only money admission may): an expired
hold can keep a member refused until their next paid reserve reaps it. `_platform_settle` then
writes no money; a computed charge is logged and absorbed. A tagged holdless call that settles
billable writes its tag rows ($0, settled) in a short session of its own
(`money.record_free_tag_calls_in_transaction`), so `usage/by-tag` still counts it; a row lost
there is logged (`holdless_tag_rows_lost`) and costs one call in that count, never money. A tag
budget that counts calls (`calls_per_day`) or caps spend keeps the call's $0 hold, since the cap
reads the tag rows the hold writes at reserve. A pinned token's reads find a holdless call whose
audit row was shed by those tag rows (`money.holdless_calls`). A `calls_per_day` added mid-day
still counts that day's earlier holdless calls, whose rows were written at settle. Overflow children always reserve, since the aggregator's fee is charged
through the child's own hold; `_child` never inherits the parent's flags. Cancellation of a holdless
parent releases nothing unless `mk.overflow_hold_possible` (set before the child reserve starts),
in which case it releases only `{call_ref}:overflow`.

A sponsored call ([policy-extensions.md](policy-extensions.md)) is holdless by construction and
never reaches `_platform_reserve`: no Hold, LedgerEntry, money admission, daily-cap or member-limit
read, and no tag rows (it carries no tags). `_platform_settle` writes no money and keeps the charge a
paid call would have paid in `mk.sponsored_charge_micro` plus the raw provider cost (before margin)
in `mk.sponsored_cost_micro`, which decide the sponsor's outcome and `cost_micro` argument.
`tool_called` reports `sponsored_charge_micro` separately from the team's `charged_micro`.

The audit row froze the reserve as `cost_charged_micro` at submission, so displays must not read it
alone. `application.asynctasks.views_for` joins the org's tasks, loads archived terminal JSON,
masks treg's credentials in it (stored as received on a row not marked `echoes_credential`, or
kept before masking) and derives the artifact with `domain.asynctasks.artifact`; `/calls`,
`/calls/{ref}`, `treg audit`, the dashboard Activity page and the CLI's `--await` all read this
one view. A caller that needs only the money (`route._async_cost`, the arena) passes
`answers=False`: no terminal JSON is loaded or masked.

## Stripe (`application/billing.py` and `infra/stripe.py`)

**Credit happens on the WEBHOOK, never on the browser's return from Checkout.** The success redirect
is a URL the payer controls. The one exception is the off-session auto-top-up charge, where the
server itself holds the PaymentIntent's confirmed status; it credits immediately and the webhook
redelivery is a no-op.

The dashboard reads the return's `?topup=` or `?card=` once and strips it (`followStripeReturn`). On
`topup=success` it says the payment is being added, then re-reads `GET /billing` a bounded number of
times (`TOPUP_POLLS`) until the balance rises above the one stored when the payer left for Checkout,
and names the amount added. It never credits anything itself.

The webhook is `POST /billing/stripe/webhook` and **404s when unconfigured**, so a deploy without the
secret exposes no unauthenticated POST surface. `verify_event` uses the SDK's `verify_header`
(timestamp tolerance is replay protection, and it handles several signatures during rotation) rather
than `construct_event`, so a genuine event of a type this SDK version predates is accepted and
ignored, not rejected as forged. A handler failure returns 500 **on purpose**: that is how Stripe is
told to retry.

The Stripe SDK is synchronous, so `infra/stripe.py` runs every call on a worker thread, and converts
results to plain dicts (`StripeObject.to_dict()`): SDK objects no longer subclass dict, and test fakes
return dicts through the same funnel, so a consumer written against the object API passes tests and
breaks prod or vice versa. Keep every consumer dict-style. Every request has an explicit timeout
(`TIMEOUT_S`), set on the SDK's default client and on the preview-version client alike, so a
slow Stripe ends a call at that bound instead of at the SDK's default.

A billing function that reads before a Stripe or email request commits first, so the request
waits with no database connection open: `get_or_create_customer`, `create_topup_checkout`,
`create_setup_checkout`, `create_portal_session`, and `_credit` before its receipt. The commit is `commit`, not `rollback`, where the rows read are used afterwards.
`tests/test_billing.py` samples the connections held at each of these requests.

**Idempotency on `topup` is enforced by the database.** `stripe_payment_intent` is UNIQUE, and `topup`
flushes its INSERT inside a SAVEPOINT before the balance moves: the loser of a race rolls back only
that savepoint and re-SELECTs the winner's block. The loser's flush blocks until the winner commits,
which is why the caller must commit promptly after `topup` returns. The application-level SELECT is
an optimisation, not the guarantee.

On the `fresh` (first credit) branch, `_credit` also:

- emits `topup_completed` (`analytics.capture`), which is synchronous and swallows errors by
  construction: a raise would 500 the handler and make Stripe retry an already credited payment;
- queues a `paid` Google Ads conversion when the org has a click. This is a separate commit after
  the credit, deliberately: the credit must stand whatever happens after it, so a crash between the
  two loses only the conversion ([ads-conversions](ads-conversions.md));
- passes normalized product attribution (`entry_surface`, `checkout_source`, fixed surface names,
  `unknown` when missing) from Session and PaymentIntent metadata into ledger meta and the event.
  No query inputs, URLs, keys or provider results are copied.

### Top-ups, invoices and auto top-up

**Every top-up has an invoice.** Manual Checkout sets `invoice_creation`. Automatic top-up creates a
USD draft invoice for the existing Customer, adds one item, finalizes with `auto_advance=false`
(which disables Stripe's retries and dunning) and pays off-session; pending items and inherited
discounts are excluded so the invoice charges exactly the refill. Each write has a deterministic
idempotency key derived from the credited-purchase count and invoice generation, unchanged across
midnight or an uncertain Stripe reply.

**The card it charges is the payer's latest choice.** A card is chosen in treg (top-up Checkout,
card setup) or in the Customer Portal, which changes the customer's
`invoice_settings.default_payment_method` and reports it only as `customer.updated`. Every choice
goes through `_set_default_pm` with its time on Stripe's clock, kept in `stripe_default_pm_at`. The
comparison and the write are one conditional UPDATE: an older choice that arrives late, again or
alongside never replaces a newer one, and on a tie the portal wins. Each accepted choice is then
written to the Stripe customer's default, after the transaction ends, with metadata naming the card
and its time (`treg_card`, `treg_card_chosen_at`). Stripe reports that write as a
`customer.updated` stamped later; the metadata keeps the time of the choice, so treg's own write
never beats a portal choice made in between, and writing a portal choice back repairs Stripe's
default if an older treg write landed after it. Those writes run after commit and can finish out of
order, so a `customer.updated` reporting a card other than the stored one, once it has lost, writes
the stored choice back (`_repair_stripe_default`); that write's own echo matches and settles. A transient failure fails the delivery
(`CardSyncPending`) so Stripe redelivers it; a redelivery older than a newer choice sends nothing.
An automatic top-up's own payment is no new choice. `payment_method.detached` forgets the stored
card (`no_card`), finding the org by that card because the event names no customer, with an UPDATE
conditioned on that card, and a portal card re-arms a policy waiting
for one. The org is found by the customer's `treg_org_id` metadata when present. Before charging,
with no database connection open, `attempt_auto_topup` checks that the stored card is still
attached to the customer, so a late or lost detach event never charges a removed card; a Stripe
error there charges nothing and is not a failed attempt. The webhook endpoint must subscribe to
both events. A row from before `stripe_default_pm_at` has no time, so its first timed choice wins. A portal
change made before treg handled `customer.updated` sends nothing later; `treg-worker admin card-sync
--org <id> [--apply]` (`sync_card_from_stripe`) adopts the Stripe default only when it is attached, a
different physical card (fingerprint) and created after the stored card, reports without `--apply`,
and writes through `_set_default_pm` as a portal choice made now.

Before a new charge, `attempt_auto_topup` pages the customer's invoices (listing, not Stripe's delayed
search index) since one day before the last credited automatic top-up, or the full history before
the first, to recover a draft, open or paid attempt:

- an unfinished automatic invoice with an older base key blocks while its payment may settle; a paid
  invoice whose PaymentIntent has no ledger credit also blocks;
- an open invoice whose PaymentIntent failed or was canceled is voided first; one requiring
  authentication is voided when the saved card changed; a `processing` payment stays open and
  blocks. Finalization's `requires_confirmation` PaymentIntent is safe to pay with the existing key;
- an incomplete lookup counts toward the consecutive-failure limit without changing the key; at the
  limit auto top-up pauses as `stripe_unconfirmed` with a banner and email. A confirmed automatic
  payment (synchronous credit or webhook) re-arms it; a manual payment does not, and a manual
  top-up does not advance the lookup boundary.
- a Stripe refusal naming the payment method charged nothing: the card is forgotten and the policy
  waits as `no_card`.
- an authentication-required invoice is voided only after Stripe confirms the failure and the void;
  auto top-up switches off and the customer is sent to a manual Checkout with bank verification. A
  successful manual payment re-arms a policy paused for authentication; a delayed failed-payment
  webhook for an already-void invoice cannot disable a re-armed policy. If the void cannot be
  confirmed, the policy pauses as `stripe_unconfirmed`.

The cooldown, cap, ledger crossing, last automatic credit and billing email are read first; the
database transaction is then released, and no Stripe list, create, finalize or pay call holds a
connection. An invoice-created PaymentIntent does not inherit invoice metadata, so a metadata-free
payment webhook checks the customer against local orgs before `_invoice_metadata_for_payment`
resolves the invoice through `InvoicePayment.list`; the PaymentIntent's ledger uniqueness makes the
later path a no-op.

Stripe emits `invoice.created` / `invoice.paid` for every top-up; `handle_webhook_event` drops them,
because crediting on the invoice as well as the PaymentIntent would be a second door onto the same
money. Invoice creation may be priced separately by Stripe, and Stripe invoice emails depend on the
dashboard's "Successful payments" customer-email setting; treg's receipt email is independent.

The invoice address needs `billing_address_collection="required"` **plus**
`customer_update={"address": "auto"}` on the same session: the first asks, the second persists the
address onto the Customer. `customer_update.name` stays unset so a payer's Checkout name cannot
replace the team's billing name on the Customer. Stripe copies the Customer name to an invoice when
it finalizes; changing the Customer later does not change that finalized invoice.

**A promotion code discounts the price, it does not bonus the balance.** `allow_promotion_codes=True`
puts the field on Checkout, and the webhook credits `amount_total`, what Stripe collected. A 100%-off
code collects nothing and is dropped as `zero amount`. Grant free balance through `ledger.grant`,
never a Stripe coupon.

**The top-up bonus is a separate `grant`, manual and automatic alike.** `topup_bonus_tiers`
(`{min_usd: percent}`) gives a top-up a `bonus` block at the highest tier at or below the amount
(`bonus_for_topup`, integer arithmetic, read at grant time). It burns with promo credit, so the
purchased block stays exactly what the card paid: purchased credit is a refundable liability, the
bonus is marketing spend. The billing page shows the bonus each refill earns and the next tier up.
The grant's meta carries `payment_intent`, `pct` and `topup_block_id`, which `topup_history` joins
to show `bonus_micro`. The partner offer of the affiliate program is another `bonus` grant naming its
payment (`source: affiliate_bonus`, [affiliates](affiliates.md) "Partner offer"), so a refund revokes
it the same way; `topup_history` does not show it.

`_grant_topup_bonus` grants per payment, not per first delivery: every delivery, and the inline
auto-top-up credit, grants when no `topup_bonus` entry names the PaymentIntent. A lock on the
purchased block (a no-op UPDATE, so SQLite serializes too) keeps two doors from both granting. A
failed webhook grant still credits, then raises `BonusPending` (a 500) so Stripe redelivers; a failed
inline grant only logs and the webhook grants it. Only a purchased block younger than Stripe's
three-day retry window (`BONUS_HEAL_WINDOW`) is healed: an older gap may already have been paid by
hand. A heal after a refund revokes the refunded share of the new bonus in the same transaction.
`revoke_refunded` takes the same lock, after row-locking the purchased and bonus blocks in
settlement's id order, so it neither misses a concurrent heal nor deadlocks a settlement. A refund
revokes the unspent bonus in proportion (see "Refunds revoke unspent credit"); a dispute only logs
it for a human (`bonus_blocks_flagged`).

**Reconciliation against Stripe** (`treg-worker billing reconcile`, `billing.reconcile_topups`). The
webhook is the only door for a paid top-up, so a delivery that keeps failing is money paid and not
credited, and nothing in the request path notices. The command lists Stripe's
`payment_intent.succeeded` events in `[now - grace - hours, now - grace)`, by success rather than
creation time because a bank debit can succeed days later. It keeps the treg top-ups by the
webhook's `_topup_metadata` rule and reports `not_credited` (no purchased block),
`credited_differently` (another org or amount) and `bonus_missing` (owed a bonus at the current
tiers, so a tier change inside the window reports false gaps). Payments of deleted teams are
skipped: deletion removed what they would match. It writes nothing: the fix is a Stripe event
resend, which goes through the webhook's idempotency, while a hand credit pays twice if Stripe later
delivers the event. A resend heals `bonus_missing` only inside `BONUS_HEAL_WINDOW`. It prints one
JSON line, exits 1 on a gap, and with `TREG_OPS_SLACK_WEBHOOK_URL` set posts the gaps or its own
failure to that Slack incoming webhook (`infra/slack.py`).

**The preselected amount** (`next_default_usd`) is the first preset above the org's last *manual*
top-up, capped at `topup_default_cap_usd`; auto refills are skipped so the ladder cannot ratchet on
its own. `POST /billing/topup` with no amount uses it. The auto-top-up threshold is validated
separately (`validate_threshold_usd`): it is not a charge, so the top-up minimum must not apply to it.
The refill amount is a charge and is held to it (`validate_topup_usd`): the dashboard's auto top-up
form reads the minimum from `GET /billing` (`topup.min_usd`, `autoAmountErr`) and shows a refusal
beside its fields (`autoErr`).

**A saved card arms a consented policy from either webhook.** Consent is recorded first
(`set_autotopup` to `no_card`) and the top-up Checkout saves the card; `_set_default_pm` (from
checkout, setup and payment webhooks) runs `_arm_if_waiting_for_card`. It re-arms from `no_card`
once a card exists, and from repeated declines only when the card is proven (it just paid, or is
newly saved). A deliberate off (reason `None`, consent on file) stays off; a redelivered webhook must
not switch it back on.

**Auto top-up is guarded in depth**: recorded consent (the PSD2/SCA mandate, a compliance
requirement), a monthly cap when the team set one, a cooldown stamped in the DB *before* the charge, a consecutive-failure
limit, and an idempotency key from the threshold crossing, so a burst of calls that all notice the
low balance produces ONE charge.

The call path asks for a refill after a reserve commits and after a refused one. Only for a team
with auto top-up on, the committed path reloads the Org on its own session once the money lease is
released and hands it to `maybe_schedule_autotopup`; a team without it pays no read, and a failed
read is logged without failing the call.

- The threshold is compared with the team's money no call has spent yet (`billing._refill_balance`,
  `allowance.unspent`): the balance with the allowance hold and every open call hold added back,
  less the queued charges. A hold is money set aside, and what its call does not cost comes back,
  so a hold alone never charges the card. A call refused for balance asks with `refused`, and then
  the figure is what that call could reach (`allowance.unheld_free`): every hold is out of its
  reach, the allowance hold included, whatever it still carries, so a team whose money sits in
  holds is still refilled. The reserve asks only once the counter's money could not be put back
  on the balance (`onto_balance_or_short`): a call the give-back then serves charges nothing. A
  refused ask that arrives while the team's check is running is kept (`_refused_pending`) and the task runs once more for it. `maybe_schedule_autotopup` keeps its
  in-memory test on the balance column, which only decides whether a task starts; a team found
  above its threshold starts no other check for `_ABOVE_THRESHOLD_WAIT_S` (`_above_until`, per
  process), except for a refused call.
- One declined payment counts once toward the failure limit. The charge path and Stripe's
  `payment_intent.payment_failed` event both report it, and Stripe delivers an event at least
  once; `_record_failure` claims the invoice's attempt key (or the PaymentIntent id, for a payment
  with no invoice) in `ratestore` (`autotopup_decline`), in the transaction that adds to the
  count, and a second report of the same payment adds nothing. An unconfirmed result carries no
  claim: each lookup that stays incomplete counts. Nor does a failed invoice found still open
  by a later attempt: an earlier attempt could not void it, and each such sighting counts, so the
  limit is still reached while Stripe refuses the void.
- The stamp is a compare-and-set on `autotopup_last_attempt_at`: `_lock` is per process, so only the
  first process to match the value it read proceeds and the rest return `cooldown` before any Stripe
  call. Without it, losers got 409s that counted as failures and switched auto top-up off while the
  real payment went through. A 409 that still arrives (`stripe_busy`) is logged, not a failure.
- The monthly cap counts automatic top-ups only (`monthly_autotopup_spend`) and refuses a charge that
  would pass it (`autotopup_cap_reached`). A stored 0 is no cap, which is the default: nothing holds the
  month's automatic charges but the per-hour limit; a chosen cap below one refill is refused. The cap is the team's own limit, validated by `validate_monthly_cap_usd`
  with no business ceiling: `AUTOTOPUP_MONTHLY_CAP_MAX_USD` only keeps micro-USD exact and inside
  `BIGINT`. `TOPUP_MAX_USD` bounds one refill, not the month.
- The wait between charges (`billing.autotopup_wait_s`) is `autotopup_cooldown_s` after a failed
  charge, else an hour divided by the team's `autotopup_max_per_hour` (0 means
  `autotopup_default_per_hour`). The number is part of the mandate text.
- A call refused for balance also calls `maybe_schedule_autotopup` (one primary-key read), which
  checks the wait in memory first, so a team at $0 refills without starting a task per refused call.
- The inline credit emits `topup_completed` (`auto: true`); the following webhook emits nothing.

**An operator hears when a team's own settings refuse it.** `treg-worker billing autotopup-blocked`
(`autotopup_watch.find_blocked`, run hourly) reads the teams with a card or a mandate whose balance
is below their threshold and that have bought credit, counts each one's `refused_by: balance` 402s
in the last hour and the hour before, and names the guard `attempt_auto_topup` would stop at now
(`blocking_limit`: off or never turned on, no consent, no card, failure limit, the wait after a failed charge, charges
per hour, monthly cap, or none). A team counts as new while the hour before stayed under the
reporting floor. Each line carries the team, its owner's email, that setting with the team's
own numbers, the hour's settled spend, and refusals times the hour's mean settled price, an upper
bound because agents retry. Only a team whose auto top-up is held against its wish is posted (a
declined card, a limit, or treg switching it off): one that switched it off itself, or never turned it
on and pays by hand, chose that and appears only in the JSON report (`chosen_by_team`). A posted team
goes to `TREG_OPS_SLACK_WEBHOOK_URL` on the hour it starts being refused (under the floor the hour
before) and, while it stays refused, once a day at `--digest-hour`.
It pages the candidates by id and reads the replica when one is configured, one short transaction
per team under a statement timeout, and changes no setting; the counts inherit the audit table's loss. A team above its
threshold but below one call's price (`above_threshold`) is refused without a refill and is not
reported.

The same run then emails each posted team's owner (`autotopup_notice.email_owners`,
`email.send_autotopup_blocked`): the setting that holds the refill, with the team's own numbers
(`detail`), the one change that lets it run, and a link to billing. When treg switched auto top-up off,
the email says why in plain words (`email._off_reason`) and never the stored
`autotopup_disabled_reason` code, which only the Slack line keeps. No email for `chosen_by_team`
or for a refill that no setting holds (`refill_due`). One per team at most every `SPACING_S` (48 h),
and at most `MAX_UNANSWERED` (5) while `Blocked.choices` stays the same: a digest of what only the
team sets (its auto top-up settings, its saved card, its latest manual top-up, never an automatic
one, which goes on while a refill rate holds the team). A changed digest starts the count again;
the spacing still holds. The mark is a `ratestore` row (`autotopup_blocked_email`, keyed by team,
kept a year), read and written in short sessions around the send and written only after Resend
accepts it, so a failed send counts for nothing. Off while `TREG_AUTOTOPUP_BLOCKED_EMAIL_FROM` is
empty; `TREG_AUTOTOPUP_BLOCKED_EMAIL_REPLY_TO` sets Resend's `reply_to` (`_send` adds it only when
given) and `TREG_AUTOTOPUP_BLOCKED_RESEND_API_KEY` the key, since a Resend key sends only from the
domains it is allowed for; the shared `TREG_RESEND_API_KEY` is used only for a From on `treg.to`
itself, and a From elsewhere without its own key sends nothing. An email error is caught after the
Slack post and reported on stderr; it never fails the run.

The 402 carries `autotopup_enabled` and an `auto top-up:` line: off gives the command that turns it
on; on gives amount, threshold, charges per hour, monthly cap and the flags that raise the refill
rate, because a team out of money with auto top-up on is being held by the cooldown or cap. A team
with auto top-up off and no Stripe customer, which has never started a payment, gets a `first top-up:`
line naming `treg topup` instead, because auto top-up needs a card it does not have; the call path
reads no ledger for it. When auto top-up is on and no refill can follow the refusal, the body also
carries `autotopup_held`: `above_threshold` (the balance is not below the threshold, only this call
needs more: top up by hand or raise the threshold) or `waiting` (the wait between two charges is not
over; an attempt under `_REFILL_RUNNING_S` old may still be adding money and does not count). Both are
said only of a shortfall the database confirmed (`Onto.short`): money behind a busy lease may pay for the
next try. `retry_can_pass` beside it is true when the balance with every open hold added back covers the
call, so it can pass once calls now running end; only when it is false does the text say not to retry.
That figure (`allowance.whole_money`) sums every open hold of the team, so it is read only when
`autotopup_held` is about to be set, on its own session with no row lock. A failed charge is named only to a caller `_sees_billing` admits, the
gate of `GET /billing`; everyone else gets one text for a wait after a failed charge and after a paid
one. A reached monthly limit is not reported: the month's spend is a ledger read, which a refusal does not
make. After card declines switched auto top-up off, the same callers read what the email and the
Billing tab say (`email.autotopup_declined_text`, `disabled_message` in `GET /billing`): update the card,
with no command, because the one that turns auto top-up on would arm the declined card again. A caller
without that access reads one line, that a team admin can manage it, whether auto top-up was never on or
was switched off. The org
fields are read **before** the reservation transaction, whose rollback cannot be a source afterwards.
The MCP path scrubs the payment link from the body (ChatGPT digital-goods rule); the auto top-up line
survives because it names a CLI command, not a URL.

### Refunds revoke unspent credit

A refund is made in the Stripe dashboard; treg follows it. `charge.refunded` hands the charge's
cumulative `amount_refunded` to `billing.revoke_refunded`, which names the payment's purchased block
and the bonus block its grant meta points at, and stages `money.revoke_in_transaction` with one
cumulative target per block (the bonus target is `bonus * refunded // paid`).

- **Only that payment.** Revoke locks the named blocks in id order, then the Org row (`FOR NO KEY
  UPDATE`), the order settle takes them in, and never touches another block, so a refunded $20
  refill leaves the $10 top-up beside it whole.
- **Never below zero.** A take is bounded by the block's remaining credit and by the balance read
  under the Org lock. What is not taken is `shortfall_micro` and is logged; the part still on the
  block, held by calls in flight, is `held_micro`, which the operator's re-run takes once they
  finish. Rare: it needs more in flight than the rest of the balance at the moment of refund.
- **Cumulative, so idempotent.** What each block has given up is read from its own `revoke` entries
  under the block lock. A redelivered or out-of-order event finds nothing owed and writes nothing;
  a second partial refund takes the difference. An entry is written when something is taken or the
  refunded total rises, so a refund of fully spent credit is still on record.
- **Auto top-up goes off** (`payment_refunded`) in the revoke's own transaction when the refunded
  total rises above every earlier one: the revoked balance can sit below the threshold, and the
  next call would charge the refunded card again. Collecting held credit later is not a new refund
  and leaves an owner's re-enabled auto top-up alone. It never re-arms by itself.
- **The operator's retry** is `treg-worker admin revoke-refund <payment_intent>`
  (`revoke_refunded_payment`): it reads `amount_refunded` from the PaymentIntent's latest charge and
  runs the same use case, for a missed webhook or held credit.
- A refund that later fails in Stripe leaves the credit revoked; there is no entry that reverses a
  revoke, so a human grants it back.
- Disputes stay out: a won dispute returns the money, and there is no entry that gives revoked
  credit back.
- History rows carry `refunded_micro` (the largest refunded total the block's revoke entries
  recorded), which is what the card got back, not what was revoked. `topup_refunded` reaches
  PostHog with both.

### Who sees what, history and portal

`_billing_org` (every `/billing/*` route) requires **admin or owner**: cards, spend policy and
invoices are the org's money. `GET /orgs/{id}/balance` shows any **member** the figure (with what the
allowance counter offers, "The balance a team is shown") and in-flight holds (a machine identity must read the balance it spends, and every 402 already carries
`balance_micro`); credit blocks and the ledger stay admin+, and `entries.withheld` says when an
empty ledger was withheld rather than empty.

`get_payment_history` builds top-up rows from our own `CreditBlock` rows, so history can never show a
payment the balance disagrees with. Stripe is asked only for links, in two list calls (`Charge.list`
+ `Invoice.list`), and a failure degrades to link-less rows with `stripe_ok: false`. Both windows cap
at 100 payments; the portal is the unbounded archive. SSO subscription invoices
(`_subscription_invoices`: the team's customer invoices whose subscription metadata names this team or
whose id matches its current subscription) use Stripe's total, status and links, never add to the
balance, and report failure as `subscription_invoices_ok: false`. A `kind` filter and per-source
cursor build one newest-first page.

`create_portal_session` is the self-serve surface for card, address, tax ID and invoices (hosted,
because tax-ID rules go stale per country). It requires a portal configuration in the Stripe
dashboard and refuses an org without `stripe_customer_id` rather than minting one;
`billing_state.portal` hides the button for such teams.

### Enterprise SSO subscription

- Each offered plan needs a reusable, active, flat, monthly USD Stripe Price
  (`TREG_ENTERPRISE_SSO_BUNDLE_PRICE_ID`; `TREG_ENTERPRISE_SSO_ONLY_PRICE_ID` when
  `TREG_ENTERPRISE_SSO_BUNDLE_ONLY=false`). A pricing change creates a new Price ID for future
  checkouts; existing subscriptions keep theirs unless migrated. Per-plan minimum prices hide and
  reject a cheaper Price.
- `billing.catalog` reads Prices outside any database session. `billing.status` does no Stripe I/O for
  entitled teams and never fetches Prices for non-owners, so a Price API failure cannot hide setup or
  cancellation controls. `billing.start_checkout` rejects a stale Price ID and re-verifies the Price
  before Checkout. One pending reservation per team plus an idempotent Stripe session request stop
  parallel subscriptions.
- `TREG_ENTERPRISE_SSO_PROMO_ORG_IDS` optionally enables Stripe's promotion-code field for an
  explicit comma-separated set of stable team IDs. It is empty by default, because any active,
  unrestricted Stripe code could otherwise discount an SSO subscription. Operators must restrict
  a pilot code to the SSO product and limit its redemptions in Stripe. A discount changes the
  invoice, not the subscription's renewal or the WorkOS connection cost.
- The signed billing webhook records subscription status; WorkOS setup and sign-in are gated on
  `active`, `trialing` or `past_due` (Stripe is still retrying). A Checkout redirect grants nothing.
  Subscription metadata binds the event to a team and plan, the Stripe customer must match, and
  older events cannot restore an entitlement after a later cancellation.
- Owners can schedule cancellation at period end. Cancellation removes only SSO-created memberships
  and their keys. After the paid period ends, the cleanup worker deletes every WorkOS connection and
  directory of the team's verified WorkOS organization, retrying failures and blocking new checkout
  and team deletion until done, without holding a connection across WorkOS I/O. Team deletion waits
  until the subscription has ended.
- The subscription never credits or debits the prepaid balance. A paid invoice links its receipt
  when its Charge has one; a missing receipt never hides the invoice.

## The spend ceiling (`application.call.reserve`)

`_enforce_platform_daily_cap` is a per-org, per-UTC-day limit on platform spend, applied only when
one is set. When it applies it is **fail-closed**, unlike the per-user call cap: a query that cannot
answer refuses the call. When none applies, the prepaid balance bounds spend, and auto top-up refills
it at the team's per-hour limit, up to its monthly cap if it set one. An endpoint with an unknown price never reaches this path (`platform_eligible` requires a
computable `usd`, see [catalog](catalog.md)).

A limit that cannot be read (this ceiling, the member spend limit, a tag budget, a trial
allowance) is refused as treg's own 503 (`*_unavailable`, jittered `Retry-After`), recorded
`refused_by=capacity` and logged as `limit_check_unavailable` with its check and cause, so it never
counts as a team reaching its cap. Failing open would admit nothing: these checks run on the
session the hold is then written on, so a database that cannot answer them cannot take the hold
either. A holdless $0 call (`_holdless_reserve`) is the exception: it spends nothing, so it is
admitted and logged as `limit_check_unavailable_admitted`.

`budget_policy.effective_daily_cap` is the team's `Org.daily_cap_micro` when set, else the
deployment's `platform_daily_cap_usd` (0 = no limit, the shipped default). The team sets any figure
through `PATCH /orgs/{id}/settings` (0 = follow the default) and reads it with `GET`
(`platform_default_micro` beside it). Nothing is clamped.

`ledger.spent_today` runs on every metered call inside the reserve transaction, fail-closed, so it is
ONE primary-key read of `Org.spent_today_micro` / `spent_today_day`. `domain/money` keeps that counter
inside the same UPDATE that moves the balance: reserve adds the estimate, settle adds the consumed
amount and removes the estimate, release removes the estimate, each only when the hold was opened
today. The first movement of a new UTC day resets it (`_spent_today_values`). A journal aggregate
cannot replace it: a busy org's rows touch most heap pages of the day, so no index makes the
aggregate cheaper than reading the day. `spent_today_from_ledger` computes the same number for
reconciliation, and `tests/test_daily_spend_counter.py` asserts they agree.

### A daily spend limit per member

`_enforce_member_spend_cap` limits what one member or agent may commit on treg's keys per UTC day.
`budget_policy.member_daily_spend_cap` picks the figure: the member's own
`Membership.daily_spend_cap_micro` (-1 = no limit), else the team default
`Org.member_daily_spend_cap_micro`, which never applies to an owner or admin. NULL everywhere means
no limit and no extra work on the call.

When a limit applies, `_platform_reserve` passes `member_id` to `ledger.reserve_in_transaction`, which
writes one `MemberSpend` row in the balance transaction. The row follows its hold like `TagSpend`:
estimate in flight, consumed figure at settle (restamped to settle time), deleted on release. The
check reads `ledger.member_spent_since` (one indexed aggregate) and compares it with the charged
estimate. The refusal carries `resets_at` (the next 00:00 UTC) and a matching `Retry-After`, so an
agent waits instead of retrying. It is fail-closed (a 503 `member_spend_cap_unavailable`) and soft like the tag caps: concurrent
calls can overshoot by their estimates, and the org balance and platform daily cap stay the hard
gates. An unlimited member writes no rows, so spend made before a limit applied does not count
against it. Own-key calls never reach it. The hub seller's price hold is not attributed to a member;
the hub's own steps are. A crashed call's expired hold still counts until it is reaped, and the
reserve reaps only after this gate, so a refusal reaps the team's stale holds first and reads again.

The member's call count (`Membership.daily_call_cap`) is taken earlier, in `authorize_call`. When
this limit refuses the call, or cannot be checked, the call service gives that slot back
(`usage.return_daily_slot`), on the direct path and on an overflow-only call alike, so a member stopped by dollars, or retrying an unavailable check, does
not also lose calls. The slot goes back only to the UTC day it was taken on: a refusal after
midnight never takes a slot from the new day. `memberspend` has no foreign keys; team deletion clears it with the team. The first limit reached stops the member.

The team default is set with `PATCH /orgs/{id}/settings` (`member_daily_spend_cap_micro`, null
clears it). Setting it means "this, for all": `budget_policy.reset_member_spend_caps` clears every
member's and agent's own figure in the same transaction; owners and admins keep theirs. One
member's figure is set with `PATCH /orgs/{id}/members/{user_id}/spend-cap`, an agent's at
mint time. The roster and `GET /usage/me` show the figure in force and `spent_today_micro`.

## Checking the work (`reconcile.py`)

Read-only, query-time, no scheduler:

- **`price_drift`**: estimate RESERVED against cost REPORTED on the same `CallRecord`, per endpoint. A
  silent provider re-price turns margin negative with nothing on fire; this is what notices.
  A row declaring `provider_cost` is billed at its own price, so only a cost above that price counts
  as drift. Where `reported_charge_list_share` is set, `provider_spend` shows what the reported
  charge billed, not the invoice amount.
- **`provider_spend`** reads the **ledger**, not audit rows, because it is the number held next to an
  invoice and audit rows may be missing.
- **`repeat_rate`**: how much of the bill was the same query twice.
- **`shared_plan_recovery`** (`GET /admin/reconcile/shared-plans`): see "Shared-plan pricing".

Aggregations over the JSON `meta` column run in Python, because portable JSON extraction across
SQLite and Postgres is not worth it for admin-scale windows.

## Spend per API key (`application/key_spend_rollup.py`)

Ledger `settle` entries are the only money; `CallRecord.call_ref` supplies only the key. A routed
attempt (`<ref>:r1`) or overflow hold (`<ref>:overflow`) falls back to the part before the first
colon, and the audit row must belong to the same team. A charge with no keyed audit row (dashboard
session, MCP connector login, hub run, shed audit row) lands on the team's **not attributed** line;
per-key lines plus that line equal the ledger.

`treg-worker spend rollup` folds new settle entries into `ApiKeySpendDay` (team + key, `0` = not
attributed, + tool + UTC day: `spent_micro`, `charges`, where `charges` counts settle entries, not
calls). The fold:

- walks the ledger in `(created_at, id)` order from `ApiKeySpendCursor` (a ledger id only breaks a tie inside one `created_at`: random, or time-ordered to the millisecond under `time_ordered_ids`, never a sequence), with
  the watermark as the scan's lower bound (`created_at >= watermark AND (created_at > watermark OR
  id > watermark_id)`), never inside one OR the planner cannot bound;
- leaves entries younger than a few minutes, because the audit row naming the key is queued after
  the settle;
- reads small batches, each one transaction under the cursor row lock, so overlapping runs never fold
  an entry twice;
- starts 31 UTC days back, capped per run (`--max-rows`); until caught up once, pages say history is
  being prepared;
- looks the keys up (`call_ref IN (...)`, a random read per ref over `callrecord`) on the read
  session, the replica when one is configured (with none, the batch's own session), once the
  replica has replayed the primary's WAL to its insert position, read after the batch's ledger
  entries (waiting up to ten seconds): the insert position because audit rows commit with
  `synchronous_commit = off`, so the primary shows a row before its WAL is flushed. The batch
  reads its entries and that position before it locks the cursor, because the lock writes WAL of
  its own, which an idle primary may not flush while the batch holds it; under the lock it
  checks no other run moved the cursor in between, and reads again if one did. Short of it the run stops before folding the batch (`replica_behind` in its
  output) and the recount pauses the same way, keeping its place. An idle primary moves no WAL,
  so a caught-up replica always passes.

Once a UTC day, the last two complete days are recounted per team from the ledger and REPLACE that
team's rows (late settles and late audit rows); a difference is logged. The recount is a lease on the
cursor row: a run finding a live lease skips, each team is replaced in one transaction that re-checks
the lease and records progress, and `--max-recount-seconds` bounds one run. A day whose calls
`callrecord` no longer holds whole, or whose day before it does not, is left as it was folded: a
recount would find no key for its charges ([data-model](data-model.md), "`callrecord` can begin later").

## Call settlement and provider evidence

The metered path is `_platform_offer`, spend caps, `ledger.reserve_in_transaction`, application
commit, relay, then settle or release. The request session must be committed before relay
([connection discipline](proxy-model.md#connection-discipline-a-call-in-flight-holds-no-db-connection)).
Two pure functions hold the arithmetic: `resolve.price_call` (estimate, units, frozen basis) and
`settle.decide_settle` (charge or release, and how much); the replay engine calls the same two
([replay](replay.md)).

**The estimate is never a substitute for an available response-derived charge.** What a row's answers
say about their cost is declared on the catalog row
([catalog](catalog.md#request--and-response-derived-billing-declarations)), with a plugin where the
declarations cannot express the provider's bill. The shared rules:

- An empty list is free where the provider bills
  per returned row; a documented minimum (one credit on an empty page) is honoured.
- Missing, malformed, negative or non-finite evidence keeps the frozen estimate for reconciliation;
  it never settles as free and never as the ceiling.
- Rates and credit conversions are frozen when the call resolves, so a later fx edit cannot re-price
  it. `MarketplaceCall.unit_micro` is the raw per-row price, which on a `per_success` row is the whole
  call, so a response-reported credit COUNT settles against `reported_charge_unit_micro` (one frozen
  credit), never `unit_micro`.
- A balance or account read (`remainingCredits`, a wallet total that updates late) is never per-call
  evidence.
- BYOK calls never enter this path.

`_platform_settle` uses its own short session and never turns a served response into a 500. A pool
timeout, a PostgreSQL deadlock (`DBAPIError` with `orig.sqlstate == "40P01"`, never message
matching) or a refused connection (`DB_BUSY_ERRORS`) gets one retry of the whole settlement/release transaction in a fresh
session. A second failure leaves the hold to the reaper and preserves the upstream response. No
upstream retry or extra ledger operation is introduced.

### What is never billable

- **A 429**, under any cost type: capacity refusing a request is not the caller's bad input, and on a
  shared key it is treg's own saturation.
- **A relayed 405**: `_resolve_marketplace_call` rejects a caller method mismatch before relay, so a
  provider 405 indicts treg's recorded method (`_NOT_THE_CALLERS_FAULT`).
- **A caller-input 4xx (400/404/422) under `per_call`** bills only a non-zero charge the vendor itself
  reports in the body; otherwise it releases as `rejected_unbilled_<status>`, because a rejection
  served nothing (`test_a_4xx_bills_only_what_the_provider_reports`).
- **A platform-tier 4xx that `signatures.classify` reads as OUR account running dry** releases as
  `capacity_<kind>`, whatever its status; otherwise the caller would pay for treg's exhausted account,
  and pay twice once overflow serves it (`tests/test_capacity_overflow.py`).
- **An answer withheld for the people opt-out** (enforce mode, [suppression](suppression.md#enforce-mode)):
  451 `opted_out_answer`, 502 `suppression_answer_unreadable` or 503 `suppression_answer_timeout`
  is a `CallFailure` raised before the settle, so the hold is released once and treg absorbs what
  the provider charged its key. A team past its hourly count of such withheld answers on treg's key is
  paused for an hour (429, before any hold). An answer with rows removed settles from the provider's
  own bytes, at the normal price. On overflow the aggregator's answer is checked before the child's
  settle: withheld, the child hold is released and the aggregator's spend is still recorded once
  (the budget claim's close); cut, the child settles from the aggregator's own bytes. A routed call
  that ends on an `opted_out_answer` releases every child hold it kept open, an overflow child's
  included (in enforce mode an upgrade's holds wait there too), so nothing is charged. In enforce
  mode a child's async task waits there too (`asynctasks.JobHold`): its finished poll does not
  settle it; the routed call settles it when it answers and releases it when it fails. An async
  job's result withheld on a poll or by the worker releases the task's hold (`async_task_opted_out`)
  once, under the task row's lock; a job already settled (at submission, or before the person was
  listed) stays charged, since there is no refund entry, and the 451 says so. A hub script whose output names a listed person releases its price hold;
  its steps stay charged.
- **HTTP 200 alone does not prove a billable success.** The row's `expect`, `error` and `miss` rules
  judge the answer first, and `bill` says what each outcome costs. An undecidable rule does not
  imply a free call.

## The order of a bill

A row ([catalog-schema](catalog-schema.md)) is priced and settled by
`application/call/cost.py` through those two seams. `price_call` returns its hold and its cost
terms, frozen at resolve (`Pricing.terms`, carried as `MarketplaceCall.cost_terms`: the unit price,
the reported unit's rate, the plugin rates and the row's outcome and bill rules), and
`decide_settle` follows the settlement order below; no provider-specific rule sits in this code.

- **The hold.** `price` gives the price of `per` units in its `currency` at the rate frozen at
  resolve: `value`, or the first `table` row whose `when` holds on the request (input defaults
  applied, values coerced by their declared type), times a bounded `times` field, else the
  `fallback`; `rates` prices plugin quantities only, so the schema requires a `reserve.plugin` beside
  it and refuses `bill.miss` in units. `reserve` gives the units: `rows` (the caller's integer from 1 to `max`, else
  its default; with no default treg's key refuses a request without it, or with its body field also
  spelled in another case, as it does for required `entities`, and with `platform_max`
  treg's key refuses a count above it while a team's own key keeps `max`; when the parameter is a
  `query.` path, treg's key also refuses a body that carries its name, as a JSON object's top-level
  key or a form field, since a provider that reads the body would bill a count the hold never saw),
  `entities` (list items,
  comma-separated query values and scalars, added up, from one to `max`; treg's key refuses a
  request naming more than `max` before any hold, `catalog_parameter_invalid` 400, and with
  `required: true` also one in which it can count none or finds something else where the row declares
  a list, so a batch it cannot read is never held as one), or a `plugin` quantity
  priced at the frozen rates and capped at `max` (treg's key refuses a request the plugin prices
  above `max` before any hold, `catalog_parameter_invalid` 400, so an uncapped `settle.reported`
  cannot pass the hold's ceiling), or `money` (a request parameter naming a spend cap in USD that
  the provider enforces: the hold is that cap, rounded up to whole micro-USD, when it is one plain
  ASCII decimal above 0 and at most `money.max`, else `money.max`; treg's key refuses a request
  without a readable cap or with one below the floor, `require_money`, `catalog_parameter_invalid`
  400; the floor is 1 micro-USD, or with `settle.hold_within_units` the base and one unit more than
  those units, so an answer that bills only its base is not taken for one that reached the cap);
  absent, one unit. `price.base` is a fixed amount every charged answer bills on top of its units,
  a charged miss included; the hold carries it once on every reserve form, and a declared count
  maximum includes it. A reserve plugin that raises
  or returns no quantity refuses the call before any hold (`catalog_price_invalid`, 503), and so
  does treg's key on a row whose price, reported charge or usage meter is in a credit or meter
  fx.yaml has no rate for (`require_rates`), whatever eligibility decided. `round:
  up` bills whole `per` blocks, in the hold and in a count. Amounts round up to whole micro-USD.
- **The request it can price.** On treg's key, before anything is held, `require_request` refuses with
  `catalog_parameter_invalid` (400) a query or path parameter sent more than once when its declared
  type is not an array (an undeclared one is not judged), and a `reserve.rows` count the request
  carries that is not a whole number from 1 to `max` (a JSON integer or ASCII digits; an absent one
  takes the default). The refusal names the parameter, never its value. A team's own key is not held
  to it: the provider judges that request.
- **The order.** No answer, a 3xx and a 5xx release. A 4xx releases unless `settle.reported`
  (without `ok_only`) reads a charge above zero and the status is not one of
  `_NOT_THE_CALLERS_FAULT`; then that is the bill.
  On a 2xx, `bill.free_when` makes the call free; a readable `settle.reported` (after `scale`,
  zero included) is the charge, uncapped, and with `missing: 0` an absent figure (header or path
  missing, or null) is a charge of 0. An archive hit carries no provider header: it reads the
  header value the archive stored with its answer (`ArchiveSnapshot.reported_headers`), so it
  settles as that live answer did, a stored absence included. A snapshot that stored nothing for
  the row's header (one older than the column, or recorded while the row read no header) leaves
  the figure unknown, and `missing` does not apply. A path figure reads the stored body;
  otherwise the outcome picks `bill.error` or `bill.miss`
  (free by default, `charged`, a number of units at the unit price capped at the hold, or for a miss
  `metered`: what the `settle.usage` meter reads, 0 when the answer has none; ranking and the shown
  price still treat such a miss as free) and a hit
  is charged. A free outcome with no settle evidence observes a charge of 0, so the call record and the stats fallback read it alike. A charged
  answer costs its `count` (non-null items; `response` itself counts a bare top-level array; beside
  `settle.reported` it bills an answer that reports no charge) or
  `plugin` quantity, plus `price.base` (a plugin on a row with a base may return `{units: n, base:
  k}` to bill the base k times; a plain number bills it once), capped at the row's declared
  maximum, not at the hold: `reserve.rows.max` or a declared `reserve.entities.max` units at the
  unit price, or a reserve plugin's `max`; capped at the hold when the row declares none (no
  `reserve`, or `reserve.entities` without `max`); its `usage` meters, which may exceed the
  estimate, and are held up to a declared `settle.worst_case` (with `missing: 0` beside a single
  `path`, an answer without the meter bills 0 instead of the hold); the first of its `settle.tiers`
  whose `when` holds on the answer, each a price at most `price.value`; or the hold when there is no `settle` or no evidence. A `count` path is unreadable, so the hold, when it does not select a list: for a path
  with `*` or a filter, when any list one of its `*` or filter steps iterates is missing or not a
  list (an empty one counts 0). With `settle.hold_within_units: N` beside a count or plugin, a
  bill that comes within N units (at the unit price) of the hold, or passes it, is the hold when
  the answer counts at least one unit: a provider that stops a run at the caller's cap may bill an
  event it never returned. An answer that counts none bills what it reads, the base alone. An answer that
  would be billed is released when it carries a capacity signature.
- **The frozen basis**: a usage settle freezes its meters, every other
  settle is `observed` with the hold as its fallback. An async row's terms ride its persisted
  basis (`cost.persisted`); the worker settles a terminal answer through `cost.settle_terminal`: a
  `billed_failure` by its `settle` form, a `success` by the order from `free_when` on. An async
  row's `settle.reported` is the charge the provider reported on the submission, when it billed the
  task (DataForSEO's task_post); the terminal answer's own figure is never read. Without a submission figure the outcome and `bill` decide.
  This refines the settlement order for async rows: step 3 reads the submission's report, so a
  provider that reports its charge only on the terminal answer needs its own declared change.
- The served `cost` of a `rates` row carries the reserve `max` as its `fallback`, the most one
  call is held at, so eligibility on treg's key reads a price for it; `price.display` gives the
  unit price every page shows instead.
- `MarketplaceCall.unit_micro` is one `price.value` (a table's fallback) and
  `reported_charge_unit_micro` one frozen credit; quotes, the
  access check and the arena price a row through `cost.price` as well.

## Pricing a cached hit

A hit from the archive settles through the same hold as a live call. Per team and question
(`ArchiveKeyOrg`, written inside the settle transaction) a team's first billed call pays full price
whether the vendor or the archive answered; from its second, a hit settles at
`archive_hit_repeat_price_percent` of the RAW amount (floor division), then margin. Another team's
first hit is full price. Only an endpoint on the serving allowlist is marked, since no other
endpoint can hit (and a call whose recording was shed, for row retention); the price reads only
whether a mark exists. The settle meta says `cached: true` and `cache_price_percent`. Own-key hits
are never metered. No new entry kind: the hold settles for less and the rest is released.
Detail in [archive](archive.md#pricing-a-hit).

## Shared-plan pricing: flat-fee providers, and the rate treg sets

| The provider sells | The price of one call |
|---|---|
| real credits | vendor price / credits (the normal fx entry) |
| a monthly request cap | fee / cap |
| a rate limit only | fee / theoretical max is the FLOOR; the rate sits above it at a stated break-even |
| unlimited | a treg-set rate with the break-even printed |

**We never claim the last two are vendor prices.** treg sells its own service (custody, the key, a
share of the rate limit) at a published rate with fee and break-even beside it (`kind:
treg_shared_plan`, enforced by `check_fx`). The price is also congestion control: at $0 one looping
agent exhausts a shared rate limit for every team. Mechanically it is a credit provider whose credit
is "one call on treg's plan"; holds, caps and settlement are unchanged.

`shared_plan_recovery` reports fee versus collected per treg-set rate, scaled to the report window,
with `suggested_usd = fee / measured calls` and an action at plus or minus 50%. It REPORTS; a human
edits fx.yaml monthly, because a rate card that moves on its own under an agent is not a rate card.
`price_drift` never sees these providers (they report no charge); a test fires if an observed-cost
parser is ever added for one, because drift would then police a price treg set.

**Trial pools** (`kind: treg_trial`): $0 on treg's free-tier key, capped per team per UTC day
(fail-closed, 429 `trial_allowance_reached` with a connect-your-own-key hint). A platform call with
a non-free catalog cost takes a place in the team's day (`application.call.trial.take_place`) before
any reserve path, hold, allowance counter or holdless, and before a byte goes upstream: one
conditional upsert of the team's `trialusage` row for the provider and day
(`domain.governance.trial_usage.take`), whose conflict WHERE is the check and whose SET is the
count, so calls sent together cannot each read a figure under the allowance and together exceed it.
PostgreSQL locks the conflicting row even when that WHERE refuses, so the counter's database work is
bounded: a team already at its allowance is refused by a plain read and takes no lock; in each
process one take or return at a time per team and provider checks out a connection, the rest wait
in memory (a take for a short budget, a return until its turn, since it must land); and each statement waits for the row at most its lock timeout. Either budget
spent refuses the call 503 `trial_allowance_unavailable`, taking no place.
The place is kept only when the provider answered 2xx (`trial.keeps_place`); a refusal or any error after the
take, any other status, a call that never reached the provider and an archive hit give it back
(`trial.finish_place`, once, from the settle or the cancel path). The take and the return each run
in a task of their own that outlives a cancelled request, so a cancel can neither strand a place the
take committed nor return one twice. A place carries the time it was taken, and its return applies only to
a team created before then, so a late return never reaches a later team given the same id. A cancel keeps it only once the transport started writing the request to
the provider (`CallContext.dispatched`, set by the relay's `ON_WRITE` on httpcore's
`send_request_headers` trace), since the provider may have spent the credit; a cancel while the
request waits for a connection, or for an archive answer, gives it back. A crash in between, or a return that
fails, leaves the place taken until 00:00 UTC, on the side of the shared vendor quota. Free tools
and own-key calls never take one; another org's usage never touches this org's pool, and an
overflow child served through an aggregator takes none. `used_today` counts calls still in flight.
A hot pool is the buy signal for the provider's commercial tier.

## Idempotency and retries

`application.call.idempotency` keeps a lost successful response from causing a second upstream
charge. It must replay the response, not just remember the charge; skipping only our debit would
still pay the provider twice.

- The caller supplies `Idempotency-Key` on `/call/`, or `idempotency_key` over MCP. No label means no
  deduplication. Never derive a label from request contents: identical requests can be new work.
- The key is `(membership_id, key)`, partitioned by the primary caller tag and every membership pin
  (`_scoped_idempotency_key`). A global or org-wide key would not separate independent callers. On
  treg's shared key, the label sent upstream is re-scoped per org and pin
  (`scope_shared_idempotency_key`), so two customers' identical labels never resolve to one upstream
  job; BYOK labels pass verbatim.
- A short transaction claims a pending row before relay; the unique constraint arbitrates (loser
  409, naming the holder's `call_id` with `Retry-After`); reusing a label with another fingerprint
  is 422. A JSON body enters the fingerprint as its canonical serialization (`_canonical_json`), so
  key order and whitespace do not make a retry a different request; a body over
  `_CANONICAL_MAX_BYTES`, or one whose parse could merge two requests, keeps its raw bytes.
- Metered successes keep status, body, charge and call id for 24 hours.
  `response_retention: forbidden` keeps a body-free 410 receipt instead, for BYOK and for an own
  tool whose provider forbids it ([catalog](catalog.md)). Uncharged
  failures (including every routed failure and a 2xx that fails the endpoint's `expect` rule and
  whose settlement committed at zero with no provider-reported or billable cost), other BYOK calls
  and owned free polls release the label at once. A 2xx failing `expect` that was charged, whose
  provider reported a cost the team's balance did not cover, or whose settlement is unconfirmed, is
  kept, so a retry cannot pay the provider twice.
- Replays return `X-Treg-Idempotent-Replay: true`, `X-Treg-Cost-Micro: 0` and the first figure in
  `X-Treg-Original-Cost-Micro`; MCP returns `replayed: true`.
- Refusal and cancellation cleanup return an acquired label, except a cancelled call whose
  allowance charge was already handed to the charge writer (`allowance_charged`): that charge is
  written whatever happens to the request, so the label stays pending for the stale check.
  Expired entries are swept lazily per caller at claim time, skipping locked rows.
- A stale claim's money (`_money_of`) is read from the owner's holds, its ledger entries and the
  queued `CallCharge` rows under its prefix (its own and its routed children's), read before the ledger: a call on the allowance has no hold of its own,
  and its charge waits in the queue until a fold writes its settle. A queued charge with no settle
  yet is money in flight (409): its amount is what the team owes, and the fold may take less when
  the credit runs short, so the receipt waits for the settle.
  The ledger read is bounded to the owner's lifetime, except by exact id (the `call_id` index):
  the owner's own entries, its queued charges', its async tasks' and those of every id a routed
  child of it could carry (`_routed_child_ids`: `rN` below its plan's widest possible size, `v`,
  `v2` to `v4`, `u`, and their attempts) are read past it, since a fold delayed by a backlog (which deletes the
  queued row it settles) or a task's worker can settle later.
- An allowance call has no hold to show it is still running, so a stale claim also asks the shared
  store for the owner's in-flight mark (`kv.call_in_flight`, `IN_FLIGHT_MARK_MS`): a mark, or a
  store that cannot answer, is money in flight (409) like an open hold, unless the ledger already
  speaks for the owner: an entry of its own (a reserve, so it took a hold; a settle, so its
  allowance charge is folded) or of a hub step (a hub run's steps never take the allowance). Its
  money is then all in the database, and a store fault does not hold up its receipt. An overflow
  child's or a routed child's (`rN`, `v`, `u`) entries do not count: the parent's own charge, or
  another routed child's, may be unwritten. The mark is read before the database, since it is cleared only
  once the charge is written. `_platform_reserve` with
  `mark_in_flight` sets the mark before the take and clears it when the take is refused; a call
  the store would not mark keeps its own hold (`in_flight_unmarked`). The claim's lease task
  renews it (only while it is there). A call charged nothing clears it in `allowance.finish`; a
  charge hands it to the charge writer, which sets every mark it holds again on its own clock
  (`_MARK_RENEW_S`), queued, being written or unconfirmed alike (set, not only extended, so a
  store that restarted gets them back within one period), and clears one only once its charge
  is known written, even after the call has answered or been cancelled.
  A process that dies leaves it to expire before the claim reads stale.
- A reserve admission 429 never reaches `_store_idempotent`; `run_call`'s exit record releases its pending
  claim (including MCP calls). If that cleanup fails twice, the row stays pending until the
  stale-claim resolver stores 410 `idempotency_outcome_unknown` when no money evidence exists.

## Tag-based billing - a builder reselling treg to their own users

treg's job for a builder is **attribution**, **enforcement** and **export**. It never bills their end
user, holds their card or sets their price; margin stays 0%. One org, one balance, one token, and
each call tagged:

```
X-Treg-Meta: customer=cust_8123, workspace=ws_9, feature=email-finder
```

It is a **header, never a tool argument**: a model asked to pass an id drops it somewhere in a chain.
`application.call.intake` parses it **once** per request, before idempotency, and everything
downstream reads that object. Validation refuses rather than repairs (an oversized value is a 422,
never truncated, because a truncated id merges two of their users). Values containing `@` are refused
outright: the ledger is append-only, so an email written today cannot be erased on request tomorrow.
Limits live in `domain.governance.budgets`.

**Any tag can be reported; declared tags can be enforced.** Reporting groups by any key over a
bounded window. Enforcement runs on every call and needs an indexed aggregate, so a key is budgetable
only once the team **declares** it (`Org.budget_dims`, capped): each declared dimension is another
row written per call. **Budgets stack**: every declared dimension is evaluated and the first breach
in declaration order refuses, naming the dimension. `domain.governance.budgets` owns validation and
dimension selection; `application.call.reserve` owns the call-side caps; a newly observed tag returns
`created` without committing, and the caller commits.

**`TagSpend`**: `ledger.reserve` writes one row per tag in the balance transaction (a tagged call on
the allowance: the fold of its charge, settled at once; "Allowance"), each carrying the
**full** call amount (cost-allocation-tag semantics: summing within a dimension reconciles to the org
total, across dimensions double-counts, so every report names its key). `amount_micro` tracks the
hold: estimate in flight, consumed figure at settle, deleted on release. Hence two deliberately
separate reads: `tag_spent_since` (cap, counts in-flight work and errs toward refusing) and
`tag_invoice_since` (invoice, settled rows only). Do not deduplicate them. The cap read runs
inside the reserve's money session, under the team's money admission lease; a read that grows with
a busy tag's month holds the lease long enough to turn every other reserve of the team into
`money_admission_timeout`, and re-summing the month on every capped call was among the database's
costliest statements. So the monthly window's closed days come from the rollup below, and the
`TagSpend` part of the read is today plus what the rollup has not reached. `ix_tagspend_org_dim_val_created_amount`
carries `amount_micro` and `settled`, so the `TagSpend` sums of both reads can be index-only
scans. That covers only the `TagSpend` half of the cap read (its queued `CallCharge` sum is a
separate aggregate), and it skips only heap pages vacuum has marked all-visible, so recently
written rows may still be fetched. Every tagged call inserts a row and its settle rewrites it, so
0136 lowers the table's `autovacuum_vacuum_scale_factor` and
`autovacuum_vacuum_insert_scale_factor` from 0.2 to 0.01 and its `autovacuum_analyze_scale_factor`
from 0.1 to 0.02; PostgreSQL adds each threshold's base row count to these fractions. It is the table's only index on that key (0135 dropped the
older `ix_tagspend_org_dim_val_created`, the same key without the included columns): every
`TagSpend` read filters on a leading part of `(org_id, dim, val, created_at)`, the rest go by
`hold_id`. The settle update rewrites an included column, so it cannot be a HOT update; it rarely
was one before the column was included either.

**Tag spend rollup** (`domain/money/tag_rollup.py`, filled by `application/tag_spend_rollup.py`,
the `treg-worker tagspend rollup` cron). `TagSpendDay` holds, per tag value and closed UTC day, the
sum and count of its **settled** `TagSpend` rows; `TagSpendRollupCursor` (one row) says the days in
`[first_day, next_day)` are rolled up completely and no other day is. It is a cache of rows that no
longer change, not a second authority: a settled row is stamped with its settle (or fold) instant,
so nothing settled is written into a day that has ended, and an open hold's row is never rolled up.
`tag_spent_since` reads the cursor, then in one statement: `TagSpend` before the rolled days, the
rolled days from `TagSpendDay`, every **open hold's** row dated in the rolled days (correlated per
hold of the team on `hold_id`, since an unsettled row lives exactly as long as its hold, and every
close goes through `_claim_hold` with its tag rows), `TagSpend` from `next_day` on, and the queued
charges. The per-hold lookup filters only on `hold_id` and tests the tag, the open state and the
rolled days in `SUM(...) FILTER (...)` on purpose, so PostgreSQL can only find a hold's rows through
`ix_tagspend_hold_id`, a few rows each. With `org_id` in its `WHERE`, or as a join or `IN`, a large
table's statistics make scanning the tag's rolled days look cheaper, and the planner did that once
per open hold (the team's allowance hold included), so the read grew with the month and the team's
concurrency until the spend pass's statement timeout cut it; with the date range there, it can AND
the hold's rows with every team's rows of those days, once per hold. A run that rolls a day
up between the cursor read and the statement leaves that day read from `TagSpend`, counted once. A
window starting mid-day takes only whole days from the rollup. With no cursor, or a window the
rollup does not reach (the daily cap: today is never rolled up), the read is the plain `TagSpend`
sum. Invoices and `tag_calls_since` do not read the rollup.

A day is rolled up only once no row stamped in it can still commit. **Stamping rule**: a settled
tag row's stamp is taken inside the transaction that writes it, after that transaction's first
statement (`settle` and `settle_to` claim the hold first, a fold locks the team first), so it is
never earlier than the transaction's start (`test_tag_spend_rollup_postgres.py` pins it for
`settle`). A new writer of settled rows must keep it. Each run takes one instant `t0` from the
database's clock and decides both halves with it; the cron host's own clock decides nothing. A day
is closed once it ended `SKEW` (ten minutes, an allowance for an app host's clock against the
database's) before `t0`, so a transaction that begins after `t0` stamps at or after the end of every
closed day. The worker then waits up to `WAIT_S` until every client transaction of the database
that began before `t0` has ended (`pg_stat_activity`), and rolls nothing on this run while one is
still open (`waiting` in its output, and a warning). PostgreSQL shows another role's session to a
role without `pg_read_all_stats` with its type and transaction start NULL; such a session counts as
open, so the worker's role must see every session (superuser or `pg_read_all_stats`) or it never
rolls a day. A long transaction anywhere on the database therefore only delays the rollup; the cap
meanwhile reads those days from `TagSpend`.

The worker then reads the day in hour slices over `TagSpend.created_at`, each its own short read,
and replaces the day's rows and moves the cursor in one transaction holding the cursor row, so
overlapping runs never write a day twice and a reader sees a day wholly on one side. The
transaction takes the rollup rows first and the team rows last, the order a team's deletion takes
them in: it deletes and inserts the day's rows, then locks the teams they name `FOR KEY SHARE`
(which a balance update does not wait for) and deletes the rows of any team already gone. A
deletion that took a team's rollup rows first makes the replace wait for it; one that comes later
waits on the key-share lock, and its pass after the team row (`ORG_ROWS_WITHOUT_FOREIGN_KEY`) takes
the rows it could not see. The recheck compares without locking and replaces the same way. The
first run starts at the first day of the current month; `--max-days` caps one run and the next
resumes. Once a UTC day, after catching up, the last two rolled days are
summed again and replaced where they differ, with a `tagspend rollup recheck differs` warning: a net
for a row stamped against the rule. If the cron stops, the cap reads the days after the cursor from
`TagSpend` and only slows down; nothing it counts goes missing.

**Tag caps are SOFT and must never be sold as hard.** A per-tag total is an aggregate, so concurrent
calls can each read a compliant figure; overshoot is bounded by concurrency times the estimate, which
is acceptable only because the org balance and per-org daily cap sit behind it. Making it exact needs
a second materialized authority with four new ways to disagree with `domain/money`.

**Refusal bodies are not the org's.** A tag refusal is rendered to the builder's end user, so it
shares no code with the org 402 (which carries `balance_micro` and a top-up URL): `{error, dim, val,
spent_micro, cap_micro, period, estimated_cost_micro, message}`, ordered so it never falls through to
the org 402.

**Invoices read the ledger.** `GET /orgs/{id}/usage/by-tag` takes money from the ledger and counts
from `CallRecord`, whose queue sheds rows under exactly a successful builder's load. The money query
lives in `domain/money`. `unattributed_micro` is reported so `attributed + unattributed == settled
spend` holds for any dimension.

**Tag for counting, token for control.** A tag is a label, not a boundary. A token that runs on an end
user's machine is pinned (`Membership.pinned_tags`, `treg org agent-new --pin customer=cust_A`); the
pin **beats the header**, and naming a different value is a 403. `reserve_in_transaction` writes
`meta.tags` from its authoritative `tags` argument, overriding caller provenance; that append-only
reserve entry outlives the hold and proves ownership for `/calls/{call_ref}` when audit was shed.

## Referrals

`domain/referrals.py` owns policy; credit moves only through `ledger.grant`. Rewards are flat,
symmetric credit bonuses (`config.referral_*`). Cash payouts and a platform-wide payout budget are not
implemented, so the per-referrer cap does not bound platform-wide exposure.

- A team that arrived through an affiliate's Dub link, or with a typed Dub partner's code, is not
  redeemed at all, so one signup is never paid by both programs
  ([affiliates](affiliates.md)).
- A referral is redeemed at first team creation and qualifies when cumulative purchased credit
  reaches `referral_min_topup_micro`. `qualify` checks referrer availability, the card fingerprint
  against earlier qualified/paid referrals, and the referrer's lifetime cap. A default-false
  `User.referral_affiliate` exempts only that last gate; revocation restores the configured cap,
  counting all qualified/paid referrals including those earned while exempt. Historical `capped`
  rows remain terminal and neither enabling nor revoking triggers grants or a sweep. Evaluate eligibility
  against scarce payment instruments, not freely created accounts. The Stripe fingerprint is optional
  and lives only on `Referral`; refusals stay recorded (`capped`, `rejected`).
- `share_offer` (team MCP's out-of-credit offer) repeats the owned-team and lifetime-cap gates so it
  never promises a reward `qualify` would refuse; a change to either gate changes both.
- `lock_referrer` serializes qualification and affiliate operations with a no-op user update on
  PostgreSQL and SQLite. Qualification reloads the pending row after locking. PostgreSQL additionally
  takes a transaction advisory lock derived from the card fingerprint so different referrers cannot
  concurrently reuse one card; SQLite's write lock supplies that serialization.
- Affiliate changes and `ReferralAffiliateEvent` are committed together by `application.referrals`.
  Every accepted operation, including a no-op, advances the version. A UUID identifies a retry:
  the same authenticated principal and exact operation return the original event plus current
  state, so a delayed enable retry cannot undo a later revocation. History is keyed by user id and
  creation timestamp because SQLite can reuse a deleted account's id. Events survive deletion.
- The referee is credited on qualification; the referrer waits `referral_hold_days`. Uniqueness on
  `referred_org_id` and `qualifying_payment_intent` prevents duplicate qualification. Grants use
  `once=False` (`once=True` is a SELECT check, not a concurrency guard).
- `_grant_referee`, `_pay` and `reject_for_payment` lock and refresh the referral before acting,
  preventing stale instant-grant and dispute decisions from racing a sweep. `_pay` commits the
  paid claim before granting, then commits grants and block-id stamps together. A
  crash between them leaves a paid row with missing block ids (visible in `/admin/referrals`):
  no double payout, but it needs reconciliation.
- `charge.dispute.created` and `charge.refunded` cancel rewards still in the hold window; granted
  rewards are flagged for review, never reversed. A refund also revokes the top-up's unspent credit
  (`revoke_refunded`); a dispute does not.
- `sweep` runs from the top-up and referral-page journeys without a scheduler and must not fail
  either caller: copy identifiers before a rollback can expire ORM objects.
- `offer_for_org` masks the referrer's email (one local-part character, fixed bullets, domain kept).
  The referrer's own `summary` shows full referee emails for conversion attribution; that exception is
  disclosed in the privacy policy and must not extend to the public referral-link flow. Routes:
  [the API fragment](../interface/api.md#referrals).

## Not money: the capacity mark

`settle._note_capacity_signal` writes a ratestore row (`capacity:lock:<key>`) after a tier-4
balance/quota signature and `_note_capacity_recovery` removes it after a probe's 2xx. Neither touches
a balance, hold or ledger row; both are allowlisted on their own (`capacity_exhausted_mark`). See
`ops/capacity.md`.

## Caller cost ceilings

`MarketplaceCall.max_cost_micro` carries the caller's remaining ceiling. `_platform_reserve` checks
the actual estimate with margin before opening its transaction. Direct calls set it only from
`X-Treg-Route-Max-Cost`; routed children (including a Route-Verify check) always inherit their
route's remainder. A refusal is a 402 `route_max_cost` that moves no money. The route first drops
a candidate whose bare plan price (`quote_child` for mapped price tables, else `cost_at` with rows
rounded up to the cost's `per` block) exceeds
what is left; that price can be an upper bound, so margin is not added there. A child it admits
is checked again at its reserve on the adapted request's own price with margin, and that
refusal's skip in `_treg.tried` names the hold and the remainder. Overflow inherits the
field and checks its own estimate; a preceding direct charge reduces the remainder.

Before either reserve, the `call_admission` decision point ([policy extensions](policy-extensions.md))
may refuse a call on treg's money with a 403 (`funds_required` or `own_key_required`); like the
ceiling it moves no money.

With a `ceiling_param` declared (AGENTS.md non-negotiable 4), the appended USD figure is the largest
provider charge that still settles within the ceiling after `with_margin` (which rounds up); at margin
0 it is the ceiling. A row whose rule says `value: hold` sends the raw amount its hold covers even
when the caller sent no ceiling, so where the provider enforces it the settle cannot exceed the
hold; the reserve, the settle and the release are unchanged. The provider's refusal of a dearer source is a non-2xx uncharged relay, which a
routed waterfall treats as a failed attempt. For every other provider the ceiling is a
pre-reservation guard only: provider-reported settlement can still exceed the estimate it checked.

## Overflow money

The overflow child (`application.call.overflow`) is an ordinary metered cycle on its own hold
(`{call_ref}:overflow`): reserve at the route's aggregator price, settle with `observed_override` =
the aggregator's in-band charge (0% markup), and `cost_source: "aggregator"` + `served_via` in the
ledger meta. `OverflowSpend` (per aggregator per UTC day) is corrected in a transaction of its own after
the settle, so a wait for that shared row holds no team's money lease or balance row; it is accounting for `TREG_OVERFLOW_DAILY_BUDGET_USD`, not a balance. Shadow mode places no hold.
In a routed call the overflow child is a routed child like any other: its settle is deferred
(`DeferredSettle`, at the aggregator's charge, with `cost_source: "aggregator"` and `served_via`
in its meta) and the router settles or releases it with the rest (`close_deferred`), so a routed
call that fails or ends on an `opted_out_answer` charges nothing for it. The budget claim's
correction does not wait for that close: treg paid the aggregator either way. `route._unbill`
releases a child's `{call_ref}:overflow` hold with the child's own.
Skip-direct places no parent hold and leaves `payer_org_id` empty; child cancellation requires the
authenticated caller and releases under that org.

The relay price is disclosed wherever a price is read: `X-Treg-Served-Via: overflow:<aggregator>`
with the child's charge on `/call/`, `served_via` plus a `hint` in the MCP `call` result
(MCP clients never see headers), and `overflow_price_usd` / `overflow_price_unit` /
`overflow_via` on catalog detail when the deployment can relay, so a catalog-free endpoint is never
silently a paid one. Not disclosed up front: *when* a free endpoint is diverted (the route enables
whenever the aggregator price is at most `FREE_ROUTE_MAX_USD`); the caller learns it from the answer.

An aggregator's own per-request refusal (a bare 400/422/404 with no vendor data) parses as `contract`
and releases with `overflow_contract`, without marking the aggregator. Only a non-JSON body, a 5xx or
a transport error is `malformed` (`AGGREGATOR_SIDE`), which marks the aggregator for every org.

## The hub seller's price (`earned`, `settle_to_in_transaction`)

The tool hub ([hub](hub.md)) adds one block kind and one primitive. `earned` is credit a maker's team
received as a seller's price; it spends after the free kinds and before `purchased`.
`settle_to_in_transaction` closes the payer's hold and grants the settled amount to the payee as an
`earned` block in the same transaction: `actual_micro=None` settles the full hold (a flat price), a
given `actual_micro` settles that and refunds the rest (a variable price capped by the declared
maximum). The payer's `settle` meta names `payee_org_id`; the payee's `grant` meta names
`payer_org_id` and the run. It does not commit (the hub runner owns the transaction) and is the only
cross-team money movement in treg.

## Agent payer top-ups

A keyless caller that pays a catalog call (MPP or x402, [agent payments](agent-payments.md)) is a
payer team per wallet address and network. A payment confirmed on chain is an ordinary `topup` on that team,
`payment_ref = agentpay:<proof id>`, with `meta.source = agent_payment` and the settlement
transaction; then the call reserves, settles or releases as any team's call, except that it
takes no allowance (`reserve.keyless_payer`): the payment path decides between drawing credit and
settling on the team's balance, so no reservation moves that balance into a counter. The topup is booked
only after the chain or facilitator confirms the transfer, so the ledger never credits money treg
has not received. A wallet whose existing credit covers the call proves itself instead of paying
(MPP: a zero-amount proof; x402: a payment that is not settled) and books nothing. When the settlement answer never arrives, `treg-worker agentpay reconcile` reads the chain
later and books the same topup (same reference, so at most once) only for a transfer that landed.
No money entry is added. With `TREG_AGENT_PAYMENTS_SETTLEMENT=stripe` the transfers go to Stripe
crypto deposit addresses and each settled payment is also recorded as a Stripe PaymentIntent; the
ledger is the same.

## Response evidence size and free final downloads

Settlement evidence must be complete. The 8 MiB buffer raises a typed 502 on overflow and closes
upstream; the call releases its hold and idempotency claim. Partial JSON never falls back to an
estimate or settles as success.

An authorized, explicitly free final result GET, or a free `utility` reference list with no
ownership rule, has no body-evidence consumers and streams unbuffered
(`MarketplaceCall.streamable_free_result`), closing its settlement with an explicit zero before
returning the stream (a no-op for a holdless call, above). It is not stored for idempotent replay. MIME type never decides billability.
In the people opt-out's enforce mode a people row's is read whole up to the 8 MiB buffer and
checked instead of streamed ([suppression](suppression.md#enforce-mode)), still settled at zero
and kept nowhere.

A metered 2xx on a `spooled_response` endpoint settles in `_spool_response` from the paths its row
reads before headers go out, so `X-Treg-Cost-Micro` stays exact. A completed answer whose evidence is
missing or unparseable settles at the reserve (the media exists); an oversized or budget-refused body
releases as `response_buffer_limit`. The label is released, so an idempotent retry is a new, billed
generation.

## Apify dataset-row settlement

On the platform key a
call requires `maxTotalChargeUsd` (above 0, at most $1), the spend cap Apify enforces; `maxItems`
does not bind actors whose own input sets the row count. Only the run options `maxTotalChargeUsd`,
`maxItems`, `memory` and `timeout` are accepted, each once and in plain ASCII, because a dataset-view
option (`limit`, `offset`, `format`, `unwind`) would make the returned rows disagree with the events
billed (`platform_check: {plugin: apify.run_options}`; the cap's ceiling and floor are
`reserve.money`'s own check, `require_money`, with the floor from `money_floor_micro`). The hold is the cap (`reserve.money` on `query.maxTotalChargeUsd`):
Apify's cap bounds every event a run bills, the flat per-run charge (`price.base`) included, so no
bill passes the caller's own cap. The bill counts the bare dataset array the run-sync
call answers (`settle.count` on `response`) at the row price, plus the base; LinkedIn job search
bills the base once per job title x location (`settle.plugin: apify.job_starts`). An empty answer
bills the base (`bill.miss: charged`), and an Apify error envelope in a 2xx settles at the hold
(`bill.error: charged`, no count). Within two rows of the hold the cap was reached and the hold is
the bill (`settle.hold_within_units: 2`: a run stops when its next event would pass the cap and may
have billed an event it never pushed). An empty answer pushed no row, so it bills its starts and
never the hold. The cap must cover the base plus three rows.

`usageTotalUsd` trails a finished run by minutes, so it is not settlement evidence. A run that times
out, FAILS or is ABORTED answers 400 `run-failed` with no rows and releases although Apify may have
billed up to the cap; so does an answer over the evidence limit, and so does a caller who disconnects
mid-run. The $1 ceiling bounds each loss. `timeout` is required and at most 90 seconds
(`apify.MAX_TIMEOUT`; a test keeps `call_timeout_s` at least 30 s above it), because a run still going when Apify's synchronous wait, treg's upstream
read timeout or an MCP client's timeout ends leaves an unbilled failed call while the run keeps
billing. That failure body names the run, so **treg's Apify account must keep general resource
access Restricted**: with public access anyone could read the unbilled run's dataset by id.
