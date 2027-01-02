---
title: Call gateway - a separate service that runs some teams' calls
status: building
sources:
  - src/treg/domain/gateway.py
  - src/treg/application/gateway_export.py
  - src/treg/application/gateway_teams.py
  - src/treg/routers/gateway.py
  - src/treg/alembic/versions/0182_gateway_team.py
  - tests/test_gateway.py
related:
  - architecture/money.md
  - architecture/proxy-model.md
  - architecture/suppression.md
  - architecture/team-accounts.md
  - architecture/route-rules.md
---

# Call gateway

An operator can run the calls of some teams on a separate service, a **gateway**, with its own database. treg
still manages those teams: people, keys, payments, credentials and the dashboard. The gateway asks treg every few
seconds for what it needs. It runs calls, and holds and spends the balance. Off unless `TREG_GATEWAY_TOKEN` is set.

Not built yet: tokens of OAuth connections for the gateway, and reporting its charges back. Until the second is,
the dashboard shows a moved team's balance without what the gateway spent, and a team cannot come back once its
balance was handed over.

## Moving a team

One balance must never be spent in two places, so a move has two steps, both for staff
(`POST /admin/gateway/teams/{org_id}/{step}`):

1. `begin` sets `Org.on_gateway`. From then `execute_call` refuses every call of the team here with 409
   `team_on_gateway`, on every way in and also on the team's own keys. The gateway knows the team but refuses its
   calls too.
2. `finish` hands the balance over as the team's first grant. It is refused until `SETTLE` has passed, because a
   process remembers a caller for a minute, and while a hold, a queued charge or an unfinished job is left. It
   holds the team row's lock, which every change of the balance takes.

`cancel` undoes `begin`. After `finish`, each new `grant` and `topup` entry becomes one more grant, told apart by the
entry's id. `GatewayTeam.counted` names the entries that the opening balance already holds: an entry is stamped
before it commits, so a time alone could count one twice or never.

Credit that a refund takes back (`revoke`) is not reported. Take it back at the gateway by hand.

## The export

`GET /gateway?have=VERSION` with `Authorization: Bearer TREG_GATEWAY_TOKEN` answers 204 when nothing changed, or all
of it. `GET /gateway/companies/{sha256}` is the segment lookup table that the export names.

- **Nothing announces a change.** Each request reads everything in one short transaction under the lock of the one
  `GatewayExport` row, and raises the version when the digest differs. A new kind of change cannot be forgotten.
- **What the gateway cannot keep closes the team or key**, with the reason, rather than being ignored: a daily
  limit, a budget on a tag, a chosen provider, a deny rule, a list of allowed tools, tags on a key. A new team-level
  limit needs a line in `gateway_export`. The limits of the operator (org traffic, endpoint allowances, the
  deployment's daily cap) and a policy extension's `call_admission` do not reach it. To stop a team there, suspend it.
- **An own credential that cannot be sent also closes the team**, because the gateway would use treg's key and charge
  for it. That is a tool of the team's own bound to anything but the provider's own named secrets, a credential that
  lacks a part, and one that is empty, too long or does not open. One that did not open is tried again on each request,
  as treg's key may have been wrong. `_hosts` must name every host where a call looks for the team's own tool, or its
  calls there would be charged.
- **Only keys stored as a hash are sent.** A default key is a signed identity that treg alone reads, so such a team
  calls with an agent key or an additional key.
- Credentials are locked with HPKE under `TREG_GATEWAY_PUBLIC_KEY`, bound to the account and provider. They are opened
  after the transaction, and only when the gateway lacks the version. A key service that is away makes the export a
  503 and closes nobody.
- **One request cannot hold up the calls of a process.** A process makes one export at a time, on the admin pool, and
  ends it before the gateway gives up.
- Without a readable opt-out list the export is a 503, and the gateway goes on with the list it has.
- What past calls say of each tool (`routing.measured`) moves all the time and only orders providers, so it is not part
  of the version. The rules and the table's digest are read from the shared store each time, not from a process's
  memory, or two processes would raise the version in turns. While the store is away, `GatewayExport` holds the last
  ones.
