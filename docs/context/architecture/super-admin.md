---
title: Super-admin - cross-tenant read + control
status: shipped
sources:
  - src/treg/api.py
  - src/treg/routers/admin.py
  - src/treg/application/account_deletion.py
  - src/treg/application/evidence_retention.py
  - src/treg/domain/identity/access.py
  - src/treg/config.py
  - src/treg/bootstrap_http.py
related:
  - architecture/multi-tenancy.md
  - interface/cli.md
---

# Super-admin

Everything else is org-scoped; super-admin is the one capability that sees across orgs, deliberately
separate from org roles.

## Authorization

`require_superadmin` (`domain.identity.access`) accepts only the env `TREG_ADMIN_TOKEN` in
`X-Treg-Token` (`hmac.compare_digest`, principal `"env-admin"`): nothing presented is 401, anything
else 403, and an empty setting closes `/admin`. A user's token or session never reaches `/admin`,
whatever `is_superadmin` says. That flag marks a staff account for the org-scoped rules that read
it (connection health across orgs, reserved team names, lifecycle email), and `POST
/admin/users/{id}/superadmin` sets it.

The token belongs to the operator's own console, the one caller. People and agents authenticate
there, and the console names who acted in `actor` (an email or a machine name such as an agent's),
recorded as `admin:<name>` (`domain.identity.access.staff_actor`); a credit's ledger entry keeps it
in `meta.principal`. treg ships no admin page or CLI command.

`TREG_ADMIN_PORT` keeps the routes off the public port: set, `python -m treg` also listens there, and
`/admin` and everything under it answer 404 before authorization runs unless the connection was
accepted on that port (`scope["server"]`, never a header). Publish only `PORT`; the operator console
reaches the admin port over a private network. Unset serves them on the one port.

The gate opens no database session. Handlers that write or need fresh rows use the primary (admin
pool, `get_admin_session`). Read-only reports may use `get_admin_read_session` (the read database,
else the admin pool); a reader failure never retries on the primary. Whole-window aggregates over
`callrecord` and the ledger (`/admin/archive`, `/admin/reconcile/*`) use `get_admin_report_session`
instead: the same reader choice, one report at a time per process (a second is refused at once),
each statement capped by a server-side timeout. A full gate, timeout or replica recovery conflict
returns `429 report_busy`. A client giving up does not cancel the query, so an uncapped one can
outlive the instance that started it. No admin path uses the API pool
(`ops/deploy.md`).

`require_member` returns 403 for a suspended user or org; super-admin routes are unaffected. On the
call road a suspension applies at once in the process that made it and within a minute in every
other ([the caller cache](multi-tenancy.md#the-caller-cache)).

## Rules the endpoints keep

Routes live in `routers.admin` (plus `GET /admin/feedback` and `/admin/reviews`, see
[feedback](feedback.md), and the people opt-out list's `/admin/suppression*`, see
[suppression](suppression.md)).

- **Failure evidence** (`admin_errors`) returns `CallRecord.error_request`/`error_response`, the
  redacted capture of customer request content ([data-model](data-model.md)). It is super-admin, not
  org-admin, for that reason, and `GET /calls` deliberately neither exposes nor fetches those columns.
  Past `ERROR_EVIDENCE_TTL_DAYS` a row is listed as `expired` even before `treg-worker admin
  purge-evidence` (`application/evidence_retention.py`) blanks it, and `/admin/calls` leaves its
  `error_reason` null.
- **Org and user lists** (`GET /admin/orgs`, `/admin/users`) page newest first: `limit` (default 50,
  at most 200) rows with ids below `before`, the last id received. `q` matches an id exactly or a
  case-insensitive part of the name or slug (orgs) or the email (users), `%` and `_` as plain text.
  Counts and memberships are read for the page only; the whole table never loads.
- **Reconciliation** (`admin_reconcile_*`, `src/treg/reconcile.py`) aggregates platform-tier spend
  across orgs, hence super-admin; query-time, read-only, no scheduler.
- **Deleting an account** (`application/account_deletion.py`) takes two requests.
  `GET /admin/users/{id}/deletion-plan` changes nothing and returns the teams that go, the teams that
  stay, unspent paid credit, blockers and a `fingerprint`. `DELETE /admin/users/{id}?fingerprint=`
  carries out exactly that plan.
  - A team goes when no other **person** is in it; an agent does not keep it alive and goes with it. It
    leaves through `cascade_delete_org` (`domain/governance/teams.py`, shared with the owner's own
    delete), its archive objects first. In a team that stays without an owner, the most senior person
    left becomes owner.
  - The fingerprint covers the account, the teams and their members, never activity, so an ordinary
    call does not void a reviewed plan and a new member does (409 `plan_changed`).
  - The account and every team it takes along must be suspended first (409 `not_suspended`): deletion
    has no undo and suspension does. Suspending the account alone leaves a team's agent keys working.
  - The rows go in one transaction with a time limit. 503 `deletion_unfinished` means it was rolled
    back and the same request may be sent again; 404 on a repeat means it had succeeded.
  - A table that names a person must be listed in that module as deleted or kept;
    `tests/test_account_deletion.py` fails until it is.
- **Org credit** (`POST /admin/orgs/{org_id}/credit`, HTTP twin of `scripts/manual_grant.py`) grants
  through `money.grant()` with `kind="promotional"` so it burns before purchased balance; `ref` is the
  idempotency key (duplicate for the same org is 409). `reason` stays internal; an optional
  `customer_note` is shown to the team with the amount under **Credits from treg** on its billing page.
- **User notice** (`PUT /admin/orgs/{org_id}/user-notice` with `id`, `text` and `days`) leaves one line for
  the team's person ([feedback](feedback.md), "User notices"). Up to 400 printable ASCII characters;
  409 once that `id` was shown to the team, so a batch can be run again. `DELETE` withdraws a waiting one.
- **Referral affiliates** use exact-user reads and a versioned, operation-idempotent flag update
  under `/admin/referrals/users`. The flag and authenticated-principal event commit together;
  shared-token events identify `env-admin`, not an individual approver. See the
  [API contract](../interface/api.md) and [reward rules](money.md).

