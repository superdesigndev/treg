"""Executable boundaries for the Stage 4 call runtime."""

from __future__ import annotations

import ast
import inspect
import textwrap
from pathlib import Path

import pytest

from treg import archive, archive_bodies
from treg.application import billing, asynctasks as task_app, call_object_writer, media
from treg.application import team_accounts as team_accounts_app
from treg.application.hub import runner as hub_runner
from treg.application.call import allowance as call_allowance
from treg.application.call import (
    authorize, first_free_call, idempotency, overflow, overflow_budget, reserve, route, service, settle, sponsored,
    suppression_answer, suppression_paid, trial,
)
from treg.domain import money
from treg.domain.capacity import fair_share, marks as capacity_marks, rate_observe
from treg.domain.governance import usage as usage_policy
from treg.infra import (
    empty_balance, own_key_credit, provider_concurrency, provider_rate, team_backpressure,
)


_SRC = Path(__file__).parents[1] / "src" / "treg"

_DATAPLANE_DERIVED_WRITES = {
    "org_endpoint_quota": ((service._admit_org_endpoint, "org_endpoint_quota.admit"),),
    # A best-effort external admission lease precedes the balance session.
    "money_admission_lease": (
        (reserve._platform_reserve, "reserve_admission"),
        (reserve.reserve_admission, "money_admission.admit"),
        (settle._platform_settle, "money_admission.admit"),
        (settle.close_deferred, "money_admission.admit"),
        (settle._close_alone, "money_admission.admit"),
        (settle._finish_cancelled_call, "money_admission.admit"),
        (task_app._finish_balance, "money_admission.admit"),
        (hub_runner._reserve_price, "reserve_admission"),
        (hub_runner._close_price, "money_admission.admit"),
    ),
    "answer_copy": (
        (service._execute_call, "_offer_answer_copy"),
        (service._offer_answer_copy, "media_app.start_answer_copy"),
        (media.keep_answer, "st.put_named_stream"),
        (media.keep_answer, "db.add"),
    ),
    # Body objects preserve the paid response. Upload completes before the archive DB transaction
    # starts, and only its verified content hash can be published on the snapshot.
    "archive_body_object": (
        (service._execute_call, "archive.record"),
        (archive._store, "archive_bodies.prepare"),
        (archive_bodies.prepare, "_store.put"),
    ),
    # A call kept as an object of its own: handed over where its row is queued, uploaded off the
    # request, and left in the queue table when storage fails.
    "call_object": (
        (service._execute_call, "call_object_writer.record"),
        (call_object_writer._upload, "bucket.create_call"),
        (call_object_writer._handed_over, "call_object_jobs.queue_put"),
        (call_object_writer._delete, "call_object_jobs.queue_deletes"),
    ),
    "auto_topup_task": (
        (reserve._platform_reserve, "billing.maybe_schedule_autotopup"),
        (billing.maybe_schedule_autotopup, "loop.create_task"),
    ),
    "end_user_call_slot": (
        (service._execute_call, "take_end_user_slot"),
        (authorize.take_end_user_slot, "end_user_rules.take_call_slot"),
    ),
    "first_call_adconversion_outbox": (
        (settle._record_first_call, "adsconv.queue"),
    ),
    # A served free call leaves no call record and no `first_call_at`, so the team's first one is
    # marked on its own column: one conditional UPDATE beside the call, on a session of its own.
    "first_free_call_mark": (
        (sponsored._note_first, "first_free_call.note"),
        (first_free_call._record, "update"),
    ),
    "lazy_stale_hold_reap": (
        (money.reserve_in_transaction, "reap_stale_holds"),
        (money.reap_stale_holds, "release"),
        # A member spend refusal reaps first, so a crashed call's expired hold cannot block them.
        (reserve._enforce_member_spend_cap, "ledger.reap_stale_holds"),
        # An allowance refill is the only money session some teams open, so it reaps too.
        (call_allowance._refill, "ledger.reap_stale_holds"),
    ),
    # A tagged free call served without a hold writes its $0 tag rows after the answer, on a
    # session of its own outside money admission: no balance row, no hold.
    "holdless_tag_rows": (
        (settle._record_free_tag_calls, "ledger.record_free_tag_calls_in_transaction"),
    ),
    # Plan §4.1 / refactor plan §1.6 "platform-account capacity marks": a confirmed balance/quota
    # signature on treg's own key marks the provider exhausted in ratestore (the shared Ephemeral
    # table) AFTER the settle, so the next call is refused before a hold exists.
    "capacity_exhausted_mark": (
        (settle._note_capacity_signal, "capacity_marks.strike"),
        (settle._note_capacity_recovery, "capacity_marks.clear"),
        (overflow._maybe_overflow_attempt, "capacity_marks.strike"),
        (capacity_marks.strike, "ratestore.kv_put"),
        (capacity_marks.clear, "ratestore.kv_pop"),
        (settle._note_capacity_recovery, "capacity_marks.clear_sweep_state"),
        (capacity_marks.clear_sweep_state, "ratestore.kv_put"),
    ),
    # The repeat-hit price needs to know whether a team has paid for a question before: the
    # metered settle marks (org, key) in the SAME transaction as the charge, so the mark lands
    # with the money or not at all.
    "archive_org_use_in_settle": (
        (settle._platform_settle, "archive.note_org_use_in_transaction"),
        (settle.close_deferred, "archive.note_org_uses_in_transaction"),
        (settle._close_alone, "archive.org_use_with_settlement"),
    ),
    # The aggregators' daily budget row: claimed before an overflow attempt, corrected after it,
    # each in a short transaction of its own.
    "overflow_budget": (
        (overflow_budget.take, "overflow_spend_ledger.reserve_in_transaction"),
        (overflow_budget._write_waiting, "overflow_spend_ledger.add_in_transaction"),
    ),
    "async_result_ownership": (
        (service._execute_call, "async_task_app.observe_owned_poll"),
    ),
    # People opt-out, enforce mode: a job's result withheld from a caller's poll releases the job's
    # task (its hold, once, under the task row's lock), and a routed call that waited for a child's
    # task settles or releases it with its other children.
    "async_result_withheld": (
        (service._job_result_withheld, "async_task_app.withhold_owned_poll"),
        (route._close, "async_task_app.close_jobs"),
    ),
    "async_resource_ownership": (
        (service._execute_call, "async_task_app.remember_platform_resources"),
    ),
    # Which end user a job id was given to, on every tier: only they may read the job.
    "end_user_job_ownership": (
        (service._remember_end_user_jobs, "async_task_app.remember_end_user_jobs"),
    ),
    # `/tasks/{call_id}` follows the task an async answer names for the team that made the call, on
    # every tier: a team's own key has no hold and no AsyncTaskRecord, and a routed caller holds
    # the parent's id. One row per root async answer, written after the answer is read whole.
    "call_task_record": (
        (service._remember_task, "async_task_app.remember_relayed_task"),
        (route._remember_pending_task, "async_task_app.remember_routed_task"),
    ),
    # Shared-key resource lifecycle state is part of the call's security boundary: create must
    # establish ownership before returning the upstream id, and update/delete change local state
    # only after the provider succeeds. All three mutations share the post-relay transaction.
    "provider_resource_ownership": (
        (service._apply_managed_resource_result, "provider_resources.register"),
        (service._apply_managed_resource_result, "provider_resources.rename"),
        (service._apply_managed_resource_result, "provider_resources.tombstone"),
    ),
    # The per-user daily cap takes its slot with one conditional UPDATE of the member's row
    # (revision 0024) instead of counting the member's callrecord rows per call.
    "member_daily_cap_slot": (
        (authorize.authorize_call, "usage_policy.enforce_daily_cap"),
        (usage_policy.enforce_daily_cap, "take_daily_slot"),
        # A call the member's spend limit refuses gives the slot back, on the direct and the
        # overflow-only path alike.
        (service._execute_call, "return_daily_slot"),
        (authorize.return_daily_slot, "usage_policy.return_daily_slot"),
    ),
    # A trial-pool call takes its place in the team's day with one conditional upsert before any
    # reserve path, on its own short session, and gives it back unless the provider answered 2xx.
    "trial_allowance_place": (
        (service._execute_call, "trial.take_place"),
        (service._execute_call, "trial.finish_place"),
        (settle._platform_settle, "trial.finish_place"),
        (settle._finish_cancelled_call, "trial.finish_place"),
        (trial._take, "trial_usage.take"),
        (trial._give_back, "trial_usage.give_back"),
    ),
    # A hold on a member with a daily spend limit is attributed to them in the SAME transaction
    # (revision 0102); settle and release move or drop that row with the hold.
    "member_spend_attribution": (
        (money.reserve_in_transaction, "MemberSpend"),
    ),
    # A platform call holds a renewed lease on the provider account's shared concurrency places
    # (Redis, after the DB phase ended) until its answer is read; expiry frees a crashed holder's.
    "provider_concurrency_lease": (
        (service._execute_call, "fair_share.acquire"),
        (fair_share._Pool._ask, "provider_concurrency.try_acquire"),
        (provider_concurrency.try_acquire_slot, "store.acquire_slot"),
        (provider_concurrency.Lease._renew, "self.store.renew_slot"),
        (provider_concurrency.Lease._release, "self.store.release_slot"),
    ),
    # A metered call of a team the fold is behind on takes one of the team's places (Redis, after
    # the DB phase ended, before the reserve), released when the call ends; expiry frees a
    # crashed holder's. A team that is not throttled writes nothing.
    "team_backpressure_slot": (
        (service._execute_call, "backpressure_admit"),
        (reserve.backpressure_admit, "team_backpressure.admit"),
        (team_backpressure.admit, "provider_concurrency.try_acquire_slot"),
    ),
    # A reserve the money admission queue turned away (the call's own, or its allowance refill's)
    # counts once in a self-expiring per-team window (Redis, in a bounded background task, no
    # session open); past the count it writes the team's self-expiring throttle mark.
    "team_backpressure_admission_mark": (
        (reserve.reserve_admission, "team_backpressure.note_admission_timeout"),
        (call_allowance._refill, "team_backpressure.note_admission_timeout"),
        (team_backpressure._count_timeout, "store.take"),
        (team_backpressure._count_timeout, "store.set_text"),
    ),
    # A shared rate window: a platform call about to go upstream takes a self-expiring member of its
    # bucket's window (Redis, after the DB phase ended), given back when it is refused before sending.
    "provider_rate_window": (
        (service._execute_call, "rate_observe.observe"),
        (rate_observe.observe, "provider_rate.admit"),
        (provider_rate.admit, "store.rate_window"),
        (rate_observe.release, "provider_rate.release"),
        (provider_rate._release, "store.release_slot"),
    ),
    # A listed team's eligible call reserves from the team's allowance counter (Redis) instead of
    # a hold: one atomic take, and a give-back of what it did not use. A released call writes
    # nothing else.
    "allowance_counter": (
        (reserve._platform_reserve, "allowance_runtime.take"),
        (call_allowance._take, "store.allowance_take"),
        (call_allowance._refill, "store.allowance_add"),
        (call_allowance._drain, "store.allowance_drop"),
        (call_allowance.finish, "store.allowance_give_back"),
        (settle._platform_settle, "allowance_runtime.finish"),
        (settle._finish_takes, "allowance_runtime.finish"),
    ),
    # The counter is refilled from the balance into the team's one allowance hold, under the
    # same money admission lease as a reserve, by whichever call found the counter short. While
    # refills are sized to the team's spend, a call on the exact path that the balance alone
    # cannot pay for gives the counter back to the balance first, under the team's lease.
    "allowance_hold_refill": (
        (call_allowance._refill, "money_admission.admit"),
        (call_allowance._refill, "allowance.refill_allowance_in_transaction"),
        (call_allowance._drain, "allowance.close_allowance_in_transaction"),
        (call_allowance._fold_backlog, "allowance.fold_charges_in_transaction"),
        (call_allowance.give_back_for_exact_path, "_give_back"),
        (call_allowance._give_back, "allowance.close_allowance_in_transaction"),
        (reserve._platform_reserve, "allowance_runtime.give_back_for_exact_path"),
    ),
    # What a call spent from the allowance is queued as a `callcharge` row, a batch per insert,
    # committed before the call answers; a refill applies the queue to the blocks and the ledger.
    "allowance_call_charge": (
        (call_allowance._ChargeWriter._write_team, "allowance.record_charges"),
        (call_allowance._ChargeWriter._write_team, "archive.note_org_uses_in_transaction"),
    ),
    # A keyed call on the allowance has no hold, so it marks itself running in the shared store
    # (one self-expiring key per call), renewed with its claim's lease and cleared once its charge
    # is written; a stale claim reads it as money in flight.
    "allowance_in_flight_mark": (
        (reserve._platform_reserve, "idempotency.mark_in_flight"),
        (idempotency.mark_in_flight, "mark_call_in_flight"),
        (idempotency._hold_claim_lease, "renew_call_in_flight"),
        (idempotency.clear_in_flight, "clear_call_in_flight"),
        (call_allowance._ChargeWriter._committed, "clear_calls_in_flight"),
        (call_allowance._ChargeWriter._keep_marks, "mark_calls_in_flight"),
        (call_allowance.finish, "store.clear_call_in_flight"),
        (call_allowance._ChargeWriter.release_mark, "clear_calls_in_flight"),
    ),
    # A refusal for the balance that the database confirmed leaves a self-expiring per-team
    # mark in the shared store (one bounded write, no database), which answers the team's next
    # refusals before the money queue; every balance increase clears it once it is committed.
    "empty_balance_mark": (
        (reserve._platform_reserve, "empty_balance.remember"),
        (empty_balance.remember, "set_text"),
        (money._add_balance, "empty_balance.credited"),
        (money.close_hold_alone, "empty_balance.credited"),
        (empty_balance.clear, "clear_flag"),
        # a mark written just after a credit committed is taken back by the refusal itself
        (reserve._platform_reserve, "empty_balance.clear"),
    ),
    # A team's own key drawing a streak of out-of-credit answers writes one self-expiring mark in
    # the shared store (after the answer, no database); a success clears it.
    "own_key_credit_mark": (
        (service._execute_call, "own_key_credit.observe"),
        (own_key_credit._write, "set_text"),
        (own_key_credit._clear, "clear_flag"),
    ),
    # People opt-out, enforce mode: a withheld answer treg paid for counts against the team and
    # may pause it (a self-expiring count and flag), and a cut answer kept for idempotent replay
    # leaves how many rows it lost (a self-expiring text). Shared store only, no database.
    "optout_answer_marks": (
        (service._execute_call, "suppression_paid.note"),
        (service._job_result_withheld, "suppression_paid.note"),
        (overflow._maybe_overflow_attempt, "suppression_paid.note"),
        (suppression_paid.note, "use"),
        (suppression_paid.note, "set_flag"),
        (service._execute_call, "suppression_answer.remember_removed"),
        (suppression_answer.remember_removed, "set_text"),
    ),
    # A call on a provider with team accounts opens the team's account there on its first call:
    # the row is claimed, its provider id noted and its sealed key stored under a lease, each in
    # its own short session before any hold; the provider and KMS are asked with none open.
    "team_account_open": (
        (service._execute_call, "team_accounts_app.hold_key_for_call"),
        (team_accounts_app.key_for, "team_accounts.claim"),
        (team_accounts_app._open, "team_accounts.note_account_ref"),
        (team_accounts_app._open, "team_accounts.activate"),
        (team_accounts_app._give_up, "team_accounts.give_up"),
    ),
}
_EXPECTED_DATAPLANE_WRITES = frozenset({
    "org_endpoint_quota",
    "money_admission_lease",
    "archive_body_object",
    "call_object",
    "answer_copy",
    "auto_topup_task",
    "end_user_call_slot",
    "first_call_adconversion_outbox",
    "first_free_call_mark",
    "lazy_stale_hold_reap",
    "holdless_tag_rows",
    "capacity_exhausted_mark",
    "archive_org_use_in_settle",
    "overflow_budget",
    "async_result_ownership",
    "async_result_withheld",
    "async_resource_ownership",
    "end_user_job_ownership",
    "call_task_record",
    "provider_resource_ownership",
    "member_daily_cap_slot",
    "trial_allowance_place",
    "member_spend_attribution",
    "provider_concurrency_lease",
    "team_backpressure_slot",
    "team_backpressure_admission_mark",
    "provider_rate_window",
    "allowance_counter",
    "allowance_hold_refill",
    "allowance_call_charge",
    "allowance_in_flight_mark",
    "empty_balance_mark",
    "own_key_credit_mark",
    "optout_answer_marks",
    "team_account_open",
})
_DERIVED_WRITE_FILES = {
    _SRC / "application" / "asynctasks.py": {"money_admission.admit"},
    _SRC / "application" / "hub" / "runner.py": {"money_admission.admit", "reserve_admission"},
    _SRC / "archive.py": {"archive_bodies.prepare"},
    _SRC / "archive_bodies.py": {"_store.put"},
    _SRC / "application" / "billing.py": {"loop.create_task"},
    _SRC / "application" / "call" / "authorize.py": {
        "usage_policy.enforce_daily_cap",
        "usage_policy.return_daily_slot",
    },
    _SRC / "domain" / "governance" / "usage.py": {"take_daily_slot"},
    _SRC / "application" / "call" / "sponsored.py": {"first_free_call.note"},
    _SRC / "application" / "call" / "first_free_call.py": {"update"},
    _SRC / "application" / "call" / "trial.py": {"trial_usage.take", "trial_usage.give_back"},
    _SRC / "application" / "call" / "reserve.py": {
        "billing.maybe_schedule_autotopup", "money_admission.admit", "reserve_admission",
        "ledger.reap_stale_holds", "allowance_runtime.take",
        "allowance_runtime.give_back_for_exact_path",
        "idempotency.mark_in_flight", "idempotency.clear_in_flight",
        "empty_balance.remember", "empty_balance.clear",
        "team_backpressure.note_admission_timeout",
    },
    _SRC / "infra" / "empty_balance.py": {"set_text", "clear_flag"},
    _SRC / "infra" / "own_key_credit.py": {"set_text", "clear_flag"},
    _SRC / "application" / "call" / "suppression_paid.py": {"use", "set_flag"},
    _SRC / "application" / "call" / "suppression_answer.py": {"set_text"},
    _SRC / "application" / "call" / "allowance.py": {
        "money_admission.admit", "ledger.reap_stale_holds",
        "allowance.refill_allowance_in_transaction", "allowance.close_allowance_in_transaction",
        "allowance.fold_charges_in_transaction",
        "allowance.record_charges", "archive.note_org_uses_in_transaction",
        "store.allowance_take", "store.allowance_take_up_to", "store.allowance_give_back",
        "store.allowance_freeze",
        "store.allowance_add",
        "store.allowance_drop", "store.acquire_lease", "store.release_lease",
        "store.clear_call_in_flight", "clear_calls_in_flight", "mark_calls_in_flight",
        "team_backpressure.note_admission_timeout",
    },
    _SRC / "application" / "call" / "settle.py": {
        "allowance_runtime.finish", "trial.finish_place",
        "money_admission.admit", "adsconv.queue", "capacity_marks.strike", "capacity_marks.clear",
        "capacity_marks.clear_sweep_state",
        "archive.note_org_use_in_transaction",
        "archive.note_org_uses_in_transaction",
        "archive.org_use_with_settlement",
        "ledger.record_free_tag_calls_in_transaction",
    },
    _SRC / "application" / "call" / "overflow_budget.py": {
        "overflow_spend_ledger.add_in_transaction",
        "overflow_spend_ledger.reserve_in_transaction",
    },
    _SRC / "application" / "call" / "overflow.py": {
        "capacity_marks.strike",
    },
    _SRC / "domain" / "capacity" / "fair_share.py": {"provider_concurrency.try_acquire"},
    _SRC / "infra" / "provider_concurrency.py": {
        "store.acquire_slot", "self.store.renew_slot", "self.store.release_slot",
    },
    _SRC / "infra" / "team_backpressure.py": {
        "provider_concurrency.try_acquire_slot", "store.take", "store.set_text",
    },
    _SRC / "domain" / "capacity" / "rate_observe.py": {"provider_rate.admit", "provider_rate.release"},
    _SRC / "infra" / "provider_rate.py": {"store.rate_window", "store.release_slot"},
    _SRC / "application" / "call" / "idempotency.py": {
        "mark_call_in_flight", "renew_call_in_flight",
        "clear_call_in_flight",
    },
    _SRC / "application" / "call" / "service.py": {
        "org_endpoint_quota.admit",
        "fair_share.acquire",
        "rate_observe.observe",
        "rate_observe.release",
        "archive.record",
        "call_object_writer.record",
        "media_app.start_answer_copy",
        "async_task_app.observe_owned_poll",
        "async_task_app.withhold_owned_poll",
        "async_task_app.remember_platform_resources",
        "async_task_app.remember_relayed_task",
        "provider_resources.register",
        "provider_resources.rename",
        "provider_resources.tombstone",
        "return_daily_slot",
        "own_key_credit.observe",
        "suppression_paid.note",
        "suppression_answer.remember_removed",
        "trial.take_place",
        "trial.finish_place",
    },
    _SRC / "application" / "call" / "route.py": {"async_task_app.remember_routed_task",
                                                 "async_task_app.close_jobs"},
    _SRC / "domain" / "capacity" / "marks.py": {"ratestore.kv_put", "ratestore.kv_pop"},
    _SRC / "domain" / "money" / "__init__.py": {
        "reap_stale_holds", "release", "MemberSpend", "empty_balance.credited",
    },
    _SRC / "domain" / "money" / "one_statement.py": {"empty_balance.credited"},
}
_EXPECTED_DERIVED_WRITE_SITES = {
    ("application/call/allowance.py", "_drain", "allowance.close_allowance_in_transaction"),
    ("application/call/allowance.py", "_drain", "money_admission.admit"),
    ("application/call/allowance.py", "_drain", "store.allowance_drop"),
    # a refill that folded a full batch leaves the rest of the queue to a background fold
    ("application/call/allowance.py", "_fold_backlog", "allowance.fold_charges_in_transaction"),
    ("application/call/allowance.py", "_fold_backlog", "money_admission.admit"),
    ("application/call/allowance.py", "_release_lease_soon", "store.release_lease"),
    ("application/call/allowance.py", "_refill", "allowance.refill_allowance_in_transaction"),
    ("application/call/allowance.py", "_refill", "ledger.reap_stale_holds"),
    ("application/call/allowance.py", "_refill", "money_admission.admit"),
    ("application/call/allowance.py", "_refill", "store.allowance_add"),
    ("application/call/allowance.py", "_write_team", "allowance.record_charges"),
    ("application/call/allowance.py", "_write_team", "archive.note_org_uses_in_transaction"),
    ("application/call/allowance.py", "finish", "store.allowance_give_back"),
    # the charge writer freezes a team's counter once an overrun's charge is committed, and
    # a refill takes back whatever a counter holds above its hold
    ("application/call/allowance.py", "_write", "store.allowance_freeze"),
    ("application/call/allowance.py", "_refill", "store.allowance_take_up_to"),
    # a call near the counter's deadline refills it beside itself, under the same lease
    ("application/call/allowance.py", "_refresh_once", "store.release_lease"),
    ("application/call/allowance.py", "_take", "store.allowance_take"),
    # every taker of the team's lease (a refill, its refresh, the request-path fold, a
    # give-back) asks for it through one helper, which yields to a starved team's fold claim
    ("application/call/allowance.py", "acquire_money_lease", "store.acquire_lease"),
    ("application/call/allowance.py", "_take", "store.release_lease"),
    # an exact-path call the balance alone cannot pay for gets the sized counter back first:
    # the team's lease asked for once, then admission, the drop and the release in one session
    ("application/call/allowance.py", "_give_back", "money_admission.admit"),
    ("application/call/allowance.py", "_give_back", "store.allowance_drop"),
    ("application/call/allowance.py", "_give_back", "allowance.close_allowance_in_transaction"),
    # a release that fails after the drop puts the money back on the frozen counter
    ("application/call/allowance.py", "_give_back", "store.allowance_give_back"),
    ("application/call/reserve.py", "_platform_reserve",
     "allowance_runtime.give_back_for_exact_path"),
    ("application/call/reserve.py", "_platform_reserve", "allowance_runtime.take"),
    ("application/call/reserve.py", "_schedule_autotopup_after", "billing.maybe_schedule_autotopup"),
    ("application/call/settle.py", "_cleanup", "allowance_runtime.finish"),
    ("application/call/settle.py", "_finish_cancelled_call", "allowance_runtime.finish"),
    ("application/call/settle.py", "_platform_settle", "allowance_runtime.finish"),
    # a routed parent finishes its children's allowance takes when it closes their holds
    ("application/call/settle.py", "_finish_takes", "allowance_runtime.finish"),
    # a keyed call on the allowance: its in-flight mark, set before the take and cleared after
    # the charge is written, or at once when the take was refused
    ("application/call/reserve.py", "_platform_reserve", "idempotency.mark_in_flight"),
    ("application/call/reserve.py", "_platform_reserve", "idempotency.clear_in_flight"),
    ("application/call/allowance.py", "_committed", "clear_calls_in_flight"),
    # a keyed routed root's mark, held while its children take, cleared once nothing keeps it
    ("application/call/allowance.py", "release_mark", "clear_calls_in_flight"),
    ("application/call/allowance.py", "_keep_marks", "mark_calls_in_flight"),
    ("application/call/allowance.py", "finish", "store.clear_call_in_flight"),
    ("application/call/idempotency.py", "mark_in_flight", "mark_call_in_flight"),
    ("application/call/idempotency.py", "_hold_claim_lease", "renew_call_in_flight"),
    ("application/call/idempotency.py", "clear_in_flight", "clear_call_in_flight"),
    ("application/call/service.py", "_admit_org_endpoint", "org_endpoint_quota.admit"),
    ("application/call/reserve.py", "_platform_reserve", "reserve_admission"),
    ("application/call/reserve.py", "reserve_admission", "money_admission.admit"),
    ("application/call/settle.py", "_platform_settle", "money_admission.admit"),
    ("application/call/settle.py", "_close", "money_admission.admit"),
    ("application/call/settle.py", "close_deferred", "money_admission.admit"),
    ("application/call/settle.py", "_close_all", "money_admission.admit"),
    ("application/call/settle.py", "_close_alone", "money_admission.admit"),
    ("application/call/settle.py", "_finish_cancelled_call", "money_admission.admit"),
    ("application/call/settle.py", "_cleanup", "money_admission.admit"),
    ("application/asynctasks.py", "_finish_balance", "money_admission.admit"),
    ("application/hub/runner.py", "_reserve_price", "reserve_admission"),
    ("application/hub/runner.py", "_close_price", "money_admission.admit"),
    ("application/call/service.py", "_archive_answer", "archive.record"),
    ("application/call/service.py", "_execute_call", "archive.record"),
    ("application/call/service.py", "_audit", "call_object_writer.record"),
    ("application/call/service.py", "_execute_call", "call_object_writer.record"),
    ("application/call/service.py", "_offer_answer_copy", "media_app.start_answer_copy"),
    ("application/call/service.py", "keep", "media_app.start_answer_copy"),
    ("archive.py", "_store", "archive_bodies.prepare"),
    ("archive_bodies.py", "prepare", "_store.put"),
    ("application/billing.py", "maybe_schedule_autotopup", "loop.create_task"),
    ("application/call/authorize.py", "authorize_call", "usage_policy.enforce_daily_cap"),
    ("domain/governance/usage.py", "enforce_daily_cap", "take_daily_slot"),
    ("application/call/service.py", "_execute_call", "return_daily_slot"),
    ("application/call/service.py", "_serve_overflow_instead", "return_daily_slot"),
    ("application/call/authorize.py", "return_daily_slot", "usage_policy.return_daily_slot"),
    ("application/call/service.py", "_execute_call", "trial.take_place"),
    ("application/call/service.py", "_execute_call", "trial.finish_place"),
    ("application/call/settle.py", "_platform_settle", "trial.finish_place"),
    ("application/call/settle.py", "_finish_cancelled_call", "trial.finish_place"),
    ("application/call/settle.py", "_cleanup", "trial.finish_place"),
    ("application/call/trial.py", "_take", "trial_usage.take"),
    ("application/call/trial.py", "_give_back", "trial_usage.give_back"),
    ("domain/money/__init__.py", "reserve_in_transaction", "MemberSpend"),
    ("application/call/reserve.py", "_platform_reserve",
     "billing.maybe_schedule_autotopup"),
    ("application/call/settle.py", "_record_first_call", "adsconv.queue"),
    ("application/call/sponsored.py", "_note_first", "first_free_call.note"),
    ("application/call/first_free_call.py", "_record", "update"),
    ("application/call/settle.py", "_note_capacity_signal", "capacity_marks.strike"),
    ("application/call/settle.py", "_note_capacity_recovery", "capacity_marks.clear"),
    ("application/call/settle.py", "_note_capacity_recovery", "capacity_marks.clear_sweep_state"),
    ("application/call/settle.py", "_record_free_tag_calls",
     "ledger.record_free_tag_calls_in_transaction"),
    ("application/call/settle.py", "_platform_settle", "archive.note_org_use_in_transaction"),
    ("application/call/settle.py", "_close", "archive.note_org_use_in_transaction"),
    # a routed parent closing its children's deferred holds marks the paid question the same way
    ("application/call/settle.py", "close_deferred", "archive.note_org_uses_in_transaction"),
    ("application/call/settle.py", "_close_all", "archive.note_org_uses_in_transaction"),
    ("application/call/settle.py", "_close_alone", "archive.org_use_with_settlement"),
    ("application/call/overflow.py", "_maybe_overflow_attempt", "capacity_marks.strike"),
    ("application/call/overflow_budget.py", "take", "overflow_spend_ledger.reserve_in_transaction"),
    ("application/call/overflow_budget.py", "_write_waiting", "overflow_spend_ledger.add_in_transaction"),
    ("application/call/service.py", "_execute_call",
     "async_task_app.observe_owned_poll"),
    ("application/call/service.py", "_execute_call",
     "async_task_app.remember_platform_resources"),
    ("application/call/service.py", "_remember_task", "async_task_app.remember_relayed_task"),
    ("application/call/route.py", "_remember_pending_task", "async_task_app.remember_routed_task"),
    ("application/call/service.py", "_job_result_withheld", "async_task_app.withhold_owned_poll"),
    ("application/call/route.py", "_close", "async_task_app.close_jobs"),
    ("application/call/route.py", "work", "async_task_app.close_jobs"),
    ("application/call/service.py", "_apply_managed_resource_result",
     "provider_resources.register"),
    ("application/call/service.py", "_apply_managed_resource_result",
     "provider_resources.rename"),
    ("application/call/service.py", "_apply_managed_resource_result",
     "provider_resources.tombstone"),
    ("application/call/service.py", "_execute_call", "fair_share.acquire"),
    ("domain/capacity/fair_share.py", "_ask", "provider_concurrency.try_acquire"),
    ("domain/capacity/fair_share.py", "_team_place", "provider_concurrency.try_acquire"),
    ("infra/provider_concurrency.py", "try_acquire_slot", "store.acquire_slot"),
    ("infra/provider_concurrency.py", "_renew", "self.store.renew_slot"),
    ("infra/team_backpressure.py", "admit", "provider_concurrency.try_acquire_slot"),
    ("application/call/reserve.py", "reserve_admission", "team_backpressure.note_admission_timeout"),
    ("application/call/allowance.py", "_refill", "team_backpressure.note_admission_timeout"),
    ("infra/team_backpressure.py", "_count_timeout", "store.take"),
    ("infra/team_backpressure.py", "_count_timeout", "store.set_text"),
    ("infra/provider_concurrency.py", "_release", "self.store.release_slot"),
    ("application/call/service.py", "_execute_call", "rate_observe.observe"),
    ("application/call/service.py", "admit_outbound", "rate_observe.observe"),
    ("application/call/service.py", "_execute_call", "rate_observe.release"),
    ("application/call/service.py", "admit_outbound", "rate_observe.release"),
    ("domain/capacity/rate_observe.py", "observe", "provider_rate.admit"),
    ("domain/capacity/rate_observe.py", "release", "provider_rate.release"),
    ("infra/provider_rate.py", "admit", "store.rate_window"),
    ("infra/provider_rate.py", "_release", "store.release_slot"),
    ("domain/capacity/marks.py", "strike", "ratestore.kv_put"),
    ("domain/capacity/marks.py", "clear", "ratestore.kv_pop"),
    ("domain/capacity/marks.py", "clear_sweep_state", "ratestore.kv_put"),
    ("domain/money/one_statement.py", "close_hold_alone", "empty_balance.credited"),
    ("domain/money/__init__.py", "reap_stale_holds", "release"),
    ("domain/money/__init__.py", "reserve_in_transaction", "reap_stale_holds"),
    ("application/call/reserve.py", "_enforce_member_spend_cap", "ledger.reap_stale_holds"),
    # the balance-empty mark: written by a confirmed balance refusal, cleared once a
    # transaction that raised a balance is committed
    ("application/call/reserve.py", "_platform_reserve", "empty_balance.remember"),
    ("application/call/reserve.py", "_platform_reserve", "empty_balance.clear"),
    ("infra/empty_balance.py", "remember", "set_text"),
    ("infra/empty_balance.py", "clear", "clear_flag"),
    ("domain/money/__init__.py", "_add_balance", "empty_balance.credited"),
    # the own-key out-of-credit mark: written after a streak of out-of-credit answers, cleared by
    # a success on the same key
    ("application/call/service.py", "_execute_call", "own_key_credit.observe"),
    ("infra/own_key_credit.py", "_write", "set_text"),
    ("infra/own_key_credit.py", "_clear", "clear_flag"),
    ("application/call/service.py", "_execute_call", "suppression_paid.note"),
    ("application/call/service.py", "_job_result_withheld", "suppression_paid.note"),
    ("application/call/suppression_paid.py", "note", "use"),
    ("application/call/suppression_paid.py", "note", "set_flag"),
    ("application/call/service.py", "_execute_call", "suppression_answer.remember_removed"),
    ("application/call/service.py", "_serve_overflow_instead", "suppression_answer.remember_removed"),
    ("application/call/suppression_answer.py", "remember_removed", "set_text"),
}


def _call_names(source: str) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if not isinstance(node, ast.Call):
            continue
        parts = []
        current = node.func
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
        if parts:
            names.add(".".join(reversed(parts)))
    return names


def _transaction_calls(source: str) -> set[str]:
    return _call_names(source) & {"db.commit", "db.rollback"}


def _validate_write_allowlist(allowlist) -> None:
    assert set(allowlist) == _EXPECTED_DATAPLANE_WRITES
    for anchors in allowlist.values():
        for owner, expected_call in anchors:
            assert expected_call in _call_names(inspect.getsource(owner))


def _derived_write_sites(overrides: dict[Path, str] | None = None) -> set[tuple[str, str, str]]:
    sites = set()
    for path, markers in _DERIVED_WRITE_FILES.items():
        tree = ast.parse((overrides or {}).get(path, path.read_text()))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in _call_names(ast.unparse(node)) & markers:
                sites.add((str(path.relative_to(_SRC)), node.name, call))
    return sites


def test_catalog_access_router_only_translates_the_application_result() -> None:
    tree = ast.parse((_SRC / "routers" / "call.py").read_text())
    owner = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "catalog_endpoint_access"
    )
    body = "\n".join(ast.unparse(statement) for statement in owner.body)
    assert _call_names(body) == {
        "get_catalog_endpoint_access",
        "_translate_call_failure",
    }


def test_dataplane_derived_write_allowlist_is_explicit_and_live() -> None:
    _validate_write_allowlist(_DATAPLANE_DERIVED_WRITES)
    assert _derived_write_sites() == _EXPECTED_DERIVED_WRITE_SITES


@pytest.mark.parametrize(
    "owner",
    [
        money.reserve_in_transaction,
        # The private bodies, not the public delegating wrappers: settle_in_transaction and
        # release_in_transaction are 3-line pass-throughs, so inspecting them proves nothing —
        # a commit injected into the real logic sailed past the wrapper-keyed version of this test.
        money._settle_in_transaction,
        money._release_in_transaction,
        money._settle_claimed,
        money._release_claimed,
        money.close_holds_in_transaction,
        # The server commits it as it answers; the session's own commit stays with the application.
        money.close_hold_alone,
        money.settle_to_in_transaction,
        money.settle_in_transaction,
        money.release_in_transaction,
        # The funding primitives are their own real bodies - no committing wrapper exists to hide
        # behind, so listing them here scans the actual logic (the lesson from the wrapper-keyed
        # version above). Their savepoint (`begin_nested`) is invisible to this scanner on purpose:
        # it confines a lost idempotency race, it does not end the caller's transaction.
        money.grant,
        money.topup,
    ],
)
def test_call_money_transaction_primitives_never_commit(owner) -> None:
    source = inspect.getsource(owner)
    assert _transaction_calls(source) == set()
    mutated = source.rstrip() + "\n    await db.commit()\n"
    assert _transaction_calls(mutated) == {"db.commit"}


def test_lazy_reap_keeps_its_independent_committing_boundary() -> None:
    assert "reap_stale_holds" in _call_names(inspect.getsource(money.reserve_in_transaction))
    assert "release" in _call_names(inspect.getsource(money.reap_stale_holds))
    assert "db.commit" in _call_names(inspect.getsource(money.release))
