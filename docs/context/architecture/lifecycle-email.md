---
title: Lifecycle email - telling a team owner about their team's state
status: shipped
sources:
  - src/treg/application/lifecycle_email.py
  - src/treg/routers/lifecycle_email.py
  - src/treg/email.py
  - src/treg/worker.py
  - src/treg/models.py
  - src/treg/alembic/versions/0142_lifecycle_email.py
  - tests/test_lifecycle_email.py
  - tests/test_lifecycle_balance_refused.py
---

# Lifecycle email

Email a person gets because of their team's state, not because they asked for something (a sign-in
code, an invitation, a receipt). One module sends it, `application/lifecycle_email.py`, run by
`treg-worker lifecycle <flow>`; one table records it, `LifecycleEmail`. That module is the only
writer of `LifecycleEmail` and `user.lifecycle_email_off_at`. The auto top-up owner email
(money.md, "An operator hears when a team's own settings refuse it") predates this and keeps its own
mark.

## Words

- **Free credit**: credit blocks of kind `promotional`, `referral`, `bonus` or `campaign`. Spent before purchased
  credit and never refunded.
- **Never paid**: the team has no `purchased` credit block.
- **Out of free credit**: never paid, had free credit, balance under `EMPTY_BELOW_MICRO`, not
  suspended, not a demo team. The balance is `org.balance_micro` plus the team's allowance hold
  ([money](money.md), "Allowance"): an active team's credit sits in that hold, not in the column.
- **Refused for balance**: an audit row with status 402 and `refused_by = 'balance'`.

## `free_credit_used_up`

Who: the first owner of a team that is out of free credit and was refused for balance between the
run's lookback (`--lookback-hours`, 3 by default) and `SETTLE_S` (one hour) ago. The owner must have a
verified address, not be suspended, a demo user or a superadmin, and not have turned lifecycle email
off. One person is one recipient, whichever of their teams brought them in.

- **Step 1** when found: the free credit used, the charges and active days it covered (from
  `apikeyspendday`), the team's balance refusals of the last day (named only from
  `REFUSED_WORTH_SAYING` up), and how many calls and how long `topup_min_usd` lasts at the team's
  own pace (calls per active day). Totals only, never which tools or agents: the owner may not be
  the one who called, and an email travels further than the dashboard.
- **Step 2** `REMINDER_S` (three days) after step 1, while the same team is still out of free credit:
  the calls are still on hold, and this is the last email about it.
- Nothing after step 2. A team that pays, is suspended or gets credit above the floor before a step
  is due does not get it, and a step 2 not sent within `REMINDER_LATE_S` (two days) of falling due
  is dropped, so the step 1 rows a run reads stay bounded.

The hour before step 1 leaves abuse checks time to suspend a team that only signed up to burn its
free credit; the send-time check reads the primary.

The hourly run with the default lookback sees each refusal twice. A longer lookback catches up a
backlog once; the refusal probe walks every call of a team in the window, so it runs `CHUNK` teams
per statement on the replica.

## `balance_refused`

Who: the first owner (same reach rules, and never the next owner when the first cannot be
emailed) of a team that has bought credit, has a saved card, has
auto top-up off by its own choice (no `autotopup_disabled_reason`), has a balance under
`EMPTY_BELOW_MICRO` and had a call refused for balance in the same window as above. Only a
call the caller sent counts, and only when the stored refusal says `insufficient_balance`
(`_low_balance`): `refused_by = 'balance'` marks every 402, a caller's own `X-Treg-Route-Max-Cost`
included. A refusal stored without its text (an endpoint whose answers may not be kept) does not count. A team that never
paid belongs to `free_credit_used_up`; one whose auto top-up something else switched off belongs to
the auto top-up owner email. It charges nothing and turns nothing on.

At most one per team every `REFUSED_SPACING_S` (48 hours), and at most `REFUSED_MAX_UNANSWERED` (5),
counted per team and not by `step`, while the team changes nothing; a top-up or a new consent to auto top-up starts the count again.
`step` counts the person's emails of this flow, so the unique row still stops two runs at once.
The email names no figure, balance or count: a retry after a lost answer from Resend must send the
same body for the `Idempotency-Key` to hold.

Off until `TREG_LIFECYCLE_BALANCE_REFUSED_ENABLED` is true and the sender is set. `--dry-run`
counts who would get it, on or off, and writes nothing.

The dashboard shows a team admin a banner for the same settings (`balanceRefused` in
`frontend/src/state/billingComputed.js`), from the billing state it already loads. It has no
refusals to read, so it names the balance and shows below `EMPTY_BELOW_MICRO`, which `GET /billing`
carries as `refused_banner_below_micro`: 0, and no banner, until
`TREG_BALANCE_REFUSED_BANNER_ENABLED` is true. The page's balance (`allowance.spendable`) leaves out
money calls in flight hold; the job's (`_balance`) counts the whole allowance hold, because the job
cannot see the counter. The job's is never the lower one, so every team it emails is under the
banner's limit too.

## Sending once

A step is claimed before Resend is asked: a `LifecycleEmail` row, unique on person, flow and step.
Resend gets an `Idempotency-Key` naming the same three. Accepted, the row takes Resend's id; refused,
the row is deleted and the next run tries again. A row without an id is a send whose outcome is
unknown (the process stopped between the two); it is never retried, so nobody gets a step twice.

`--limit` bounds the emails one run sends. Off while `TREG_LIFECYCLE_EMAIL_FROM` is empty;
`TREG_LIFECYCLE_EMAIL_REPLY_TO` sets Reply-To and `TREG_UPDATES_RESEND_API_KEY` the key, on the
same rule as the auto top-up email (the shared key only for a From on treg.to).

## Unsubscribe

Every lifecycle email carries `List-Unsubscribe` and `List-Unsubscribe-Post: List-Unsubscribe=One-Click`
(RFC 8058) and the same link in its footer. The link names the person and an HMAC of their id under a
key derived from the session secret (`identity.session.derived_key`), so it cannot be read as a
session or an identity token, and rotating the session secret voids old links. `GET
/email/unsubscribe` only shows a button, because mail scanners open links; `POST` sets
`user.lifecycle_email_off_at`, which every lifecycle flow checks. Sign-in codes, invitations,
receipts and the auto top-up owner email are not lifecycle email and still go out.
