---
title: Multi-tenancy - orgs, memberships, invites, per-org scoping
status: shipped
sources:
  - src/treg/domain/governance/access.py
  - src/treg/domain/catalog/grants.py
  - src/treg/application/call/authorize.py
  - src/treg/application/call/route.py
  - src/treg/application/call/access.py
  - tests/test_tool_access_catalog.py
  - src/treg/domain/tools/names.py
  - src/treg/alembic/versions/0042_pinned_read_scope.py
  - tests/test_pinned_read_scope.py
  - src/treg/models.py
  - src/treg/api.py
  - src/treg/caller_metadata.py
  - src/treg/application/auth.py
  - src/treg/application/asynctasks.py
  - src/treg/application/call/resolve.py
  - src/treg/application/provider_resources.py
  - src/treg/domain/provider_resources.py
  - src/treg/routers/provider_resources.py
  - src/treg/alembic/versions/0043_provider_resources.py
  - src/treg/application/signup.py
  - src/treg/domain/governance/budgets.py
  - src/treg/domain/governance/teams.py
  - src/treg/domain/governance/usage.py
  - src/treg/domain/identity/access.py
  - src/treg/domain/identity/emails.py
  - src/treg/domain/identity/api_keys.py
  - src/treg/domain/identity/changes.py
  - src/treg/application/callers.py
  - tests/test_caller_cache.py
  - tests/test_identity_changes.py
  - src/treg/application/call/team_config.py
  - src/treg/infra/team_config_version.py
  - src/treg/alembic/versions/0176_team_config_version.py
  - tests/test_team_config.py
  - tests/test_team_config_version.py
  - tests/team_config_guard.py
  - src/treg/domain/identity/session.py
  - src/treg/application/enterprise_sso.py
  - src/treg/alembic/versions/0079_enterprise_sso.py
  - src/treg/alembic/versions/0080_enterprise_sso_audit.py
  - src/treg/alembic/versions/0081_sso_manual_block.py
  - src/treg/alembic/versions/0082_oauth_sso_provenance.py
  - src/treg/alembic/versions/0083_enterprise_sso_safety.py
  - src/treg/alembic/versions/0084_enterprise_workos_cleanup.py
  - src/treg/alembic/versions/0085_enterprise_sso_blocks.py
  - src/treg/worker.py
  - src/treg/routers/enterprise_sso.py
  - src/treg/infra/workos.py
  - tests/test_enterprise_sso.py
  - src/treg/domain/identity/promotions.py
  - tests/test_team_limit.py
  - tests/test_auth.py
  - tests/test_token_revocation.py
  - src/treg/routers/auth.py
  - src/treg/infra/turnstile.py
  - src/treg/infra/google_id_token.py
  - src/treg/web/media/one-tap.js
  - src/treg/client_ip.py
  - tests/test_client_ip.py
  - src/treg/web/captcha.js
  - tests/test_turnstile.py
  - tests/test_google_one_tap.py
  - frontend/tests/captcha.test.ts
  - src/treg/routers/orgs.py
  - src/treg/routers/resources.py
  - src/treg/application/connect.py
  - src/treg/domain/tools/bundles.py
  - src/treg/infra/db.py
  - src/treg/alembic/versions/0017_async_task_record.py
  - src/treg/alembic/versions/0018_async_resource_ownership.py
  - tests/test_asynctasks.py
related:
  - architecture/data-model.md
  - architecture/proxy-model.md
  - interface/api.md
---

# Multi-tenancy (orgs)

An **Org** (team) owns resources, a **User** is a global identity, and a **Membership** links them
with a role (owner > admin > member > viewer). A credential resolves to one membership, so every list,
create, mutation and the proxy are scoped to the caller's org. Every list filters by `caller.org_id`,
every create stamps `org_id` and `owner`, and `_resolve_call` scopes both the named lookup and the
host passthrough to the org ([proxy-model](proxy-model.md)). Health runs take an `org_id` filter so
`/health/run` never leaks other orgs' credentials.

## The model

- **`ApiKey`** resolves a credential to a membership; the membership stays the only source of role,
  tool and project access, local-run permission, daily call cap, daily spend limit and billing
  identity, so more keys never mean more quota. A known disabled or revoked key never falls back to `Membership.token_hash`
  (legacy, left empty for new memberships). A signed Default token carries the row's team-local
  generation; rotation increments it, invalidating the prior token without touching other teams.
  Authentication requires the current membership and its active Default row. A removed
  membership's detached row remains for audit. Rejoining creates a fresh generation.
- **`Invite`** is attached to an email. Both accept doors require the caller to be signed in as that
  email (`require_team_joiner`). `POST /invites/accept` finds the invite by its one-time code,
  `POST /invites/{id}/accept` by id; both run `_join_invited_team`. The code is returned to the
  admin who created the invite, so it only names the invite: it never signs anyone in, never
  creates a `User`, and never yields a token for an account the caller has not proven.
  `email_token_hash` is the second secret in the emailed link; `/auth/invite-signin` resolves it
  to the invitee's address and redirects to the login with it prefilled, never a session, because
  an emailed secret is only as private as every system the mail passes through and any team admin
  can make one be sent to any address. The link's host is `public_url` or a configured alias, never
the request's raw `Host`. The invite carries the access (`tool_access`, `project_access`, `local_run_enabled`)
  copied onto the membership at both accept doors.
- **`Project`** is an optional label and ACL scope, not a namespace: `Tool.name` stays unique per
  `(org_id, name)`, `Tool.project_id` NULL means org-wide, and secrets stay org-level because one
  credential legitimately backs tools in several projects.
- **Machine identities** are users on an unroutable domain: agents (`AGENT_DOMAIN`) and verified
  agent payers (`PAYER_DOMAIN`), plus retired `@public-demo.treg.local` and `@sandbox.treg.local`
  rows refused at authentication time. Machine identities act only by token; `is_machine_email`
  keeps them out of every login door and `require_identity`. An agent is just a membership, which is
  what makes cap, ACL and audit per-agent. (`agents.py` is the unrelated skill-directory table.)
- [Enrich Arena](../interface/enrich-arena.md) runs require both the creating user and the active
  team to match; team membership alone does not expose another member's results.
- `OrgFlowControlVersion.org_id` intentionally has no foreign key; management writes must validate Org
  existence and coordinate with deletion ([configuration storage](data-model.md#org-flow-control-configuration-storage)).

## Tokens

`domain.identity.session`: sessions and identity tokens share one HMAC key but carry a signed
audience (`aud=session`, 7-day `exp`; `aud=identity`), and each reader rejects the other audience.
`token_version` revokes either family; a session's `jti` lets logout revoke that one session
alone ([api](../interface/api.md#auth)). A Default key (`scp=team`) and any earlier bearer
carrying an `org` claim identify the issuing team by its current or previous slug. Team routes
reject a conflicting `X-Treg-Org`. For a CLI team switch, validate the source key first, then
check membership and SSO eligibility in the requested team.

A seven-day `scp=bootstrap` token can list teams, see pending invites and dismiss onboarding.
`require_team_joiner` also accepts it to create or join a team while the user has zero
memberships. Each write rechecks this condition under the user lock through commit.
`require_member` refuses bootstrap even with `X-Treg-Org`.

Legacy tokens predate `aud`. A signed `org` marks a team-pinned Default key, usable past its former
`exp` as a bearer only. An untyped org-less token without `exp` is identity-only. With `exp` it is
indistinguishable from a browser session and works only until that timestamp.

`require_member` checks managed key state before the legacy hash fallback and returns 401 for a
missing, disabled or revoked key. Last-used metadata is a throttled background write after the
dependency commits; it never extends the auth transaction.

### The caller cache

The call road (`/call/`, `/table/`, `/tasks/`, MCP's call tools and `task_status`) and MCP's OAuth
exchange and team resolution learn a token's caller from `application.callers`, not from the
database on every call. It keeps `require_member`'s answer, as a `CallerSnapshot`, for 60 s from the start of the read, keyed on
what the token proves after its signature is checked: a short-lived identity token's claims without
`exp` (each MCP tool call mints a fresh one), otherwise the token's hash, plus `X-Treg-Org`. It is
bounded, one read serves concurrent misses, and refusals are not kept. A browser session and every
management route still read the database on each request. Deny rules, secrets, tools and balances
are not in it: each call reads them, or compares the version of its team snapshot (below).

A commit in this process that changes a `User`, `Org`, `Membership`, `ApiKey` or `EnterpriseSSO`
row drops every answer resting on that row at once (`domain.identity.changes`, listeners on every
session). A bulk `update()` or `delete()` names its row when its condition plainly
requires one id, and drops every answer otherwise.
Writes that touch only the columns in `_NOT_IDENTITY` (balance, daily counters, last-used stamps)
drop nothing; a column belongs there only if no caller's identity, rights or snapshot rests on it.

**A change made by another process reaches the call road within 60 s**, not at once: a suspension, a
token-version revocation, a removed membership, a disabled, revoked or rotated key, required SSO, a
role, tool or project access, caps, and the team settings the snapshot carries, the archive opt-out
among them.

### The team snapshot

With `TREG_TEAM_CONFIG_CACHE` on (off by default), `/call/` and every road that runs a call keep the
team's setup in the process: its tools, its credentials' metadata, its capability pins and its deny
rules (`application/call/team_config.py`). Never a credential's value: a call on the team's own key
reads that one row by id, as before. Balances, end users' connections and everything about the caller
are not in it. Off, each call reads the tables, and nothing below but the version's writes runs.

**Every call reads the version first.** `teamconfigversion` holds one number per team, and row 0 for a
change that names no single team. A call reads both in one statement outside a transaction and uses
the snapshot only when it was built at exactly those numbers; otherwise it reads the rows, version
first, in one `REPEATABLE READ` transaction that concurrent misses share. A change committed before a
call began is therefore in that call, whichever process made it. A call that had to
wait for its request body (`TeamConfig.body`), or whose version read is older than `RECHECK_S`, reads
the version again before tier 1 and before the deny rules, because those rows were always read after
the body; each routed child is a call of its own.

**Every write moves the version in its own commit** (`infra/team_config_version.py`, listeners on
every `Session`, installed by `infra/db.py` so that no process can open a session without them):

- `REMEMBERED` names the columns the snapshot holds. A write to any of them moves the team's number;
  one that touches only others (a health mark, a resealed value, `last_error`) does not. The views
  have exactly those fields, so a call that reads a new column fails until it is listed.
- An ORM change moves its row's team. A bulk `update()` or `delete()` moves the team its condition
  plainly names, or the team of the one row id it names, and row 0 otherwise. An end user's
  connection moves nothing.
- The move is the last statement before `COMMIT`, teams in ascending order. The version row is
  locked for those two round trips, no other lock is taken after it, and a reader takes none. Two
  commits that change one team's setup take turns there; calls and other teams never do.
- A team's row outlives the team: a number that started again could equal one still remembered.

SQL sent outside a `Session` moves nothing. `tests/team_config_guard.py` fails any test whose code
commits such a write, and a migration that changes these rows must run `MOVE_EVERY_TEAM`. End a
session with `await db.commit()`: a savepoint still open at the end of a `begin()` block commits its
rows without moving the version, so a test keeps such blocks out of the code. A snapshot is also read
again after `KEEP_S` (60 s) whatever its number says, which bounds a write nobody saw.

**Bounds.** `MAX_TEAMS` and `MAX_BYTES` per process, least recently used out first. A team over
`MAX_TEAM_BYTES` is not kept: its calls read the tables as before and it is tried again after
`KEEP_S`. A failed version read fails the call as a failed table read did.

**Turning it on, and back.** A build before alembic 0176 changes the rows without moving the version,
so the order matters: [deploy](../ops/deploy.md#the-team-snapshot). Who the caller is has no part in
this: suspensions, removed members and revoked keys keep the caller cache's own 60 s (above).

## Access control

- **Roles.** Admin and owner manage any resource in the org; a member only what it created
  (`resource.owner == caller.email`). Another org's resource is 404, a failed role gate 403. A viewer
  may call and list only (`require_can_register`). A tool name containing a dot is the shape of a
  catalog or hub id. Named calls try the team's own tool first, so choosing a dotted name
  needs admin or owner (`_require_admin_for_dotted_names`, on `POST /tools` and skill
  registration); an OAuth connection name, like a rename, must pass `_valid_tool_name`. Any other
  name a team chooses for a tool, secret or skill is 1-128 characters with no control or invisible
  characters. Tool and skill names exclude `:`, reserved for variants and catalog grants
  (`domain/tools/names.py`); names stored before the rule are not rechecked.
- **The roster is admin-only** (`list_members`); any member may read the team's human owners and
  admins (`list_admins`, email and role only) so a member out of credit knows whom to ask.
- **Team tools** require both the tool name and project scope. Owners always have full access.
  `project_access` stores IDs so renaming a project preserves access. With `project_access=[X]`
  and `tool_access=null` a member can use all tools in X, including future tools, and org-wide tools.
  Deleting a project frees its tools to the whole team and removes the ID from each member's scope.
  An emptied project list stays `[]`.
- **Tool access** defaults to `null`, which includes current and future team and catalog tools.
  An explicit list (up to 500 entries) stays restricted even when it names every team tool and skill.
  An empty list grants nothing. Member edits and agent rotations preserve omitted settings.
  Existing deleted or retired entries can be kept. New catalog entries must be live.
- **Catalog entries** can name one endpoint (`exa.web.search`), all current and future tools
  from a provider (`catalog:exa`), or the entire catalog (`catalog:all`). Former IDs still match
  and are saved under the current ID. A catalog ID takes precedence over an identical team name
  in a grant. Rename a colliding team tool or skill to grant it separately.
- **Catalog exclusions** require `catalog:all`. A `catalog:except:<provider>` or
  `catalog:except:<endpoint_id>` entry overrides every catalog grant for that provider or tool.
  Stored exclusions follow aliases, former provider names and replacement chains. Excluding
  `treg` or one routed tool blocks the corresponding routes while leaving direct child access
  unchanged. A route skips excluded catalog children and refuses the call if none are authorized.
  Exclude a job starter by ID. Shared poll and result reader IDs cannot be excluded individually
  because other starters need them.
- **Credentials** keep their normal priority. Catalog grants apply to treg's keys and anonymous
  calls. A registered tool requires its own grant. Bare team credentials and end-user OAuth
  connections require unrestricted tool access. A direct denial never triggers paid fallback.
  A routed call skips withheld credentials and can use another authorized candidate.
- **Routed tools** such as `treg.companies.search` authorize their own catalog children, including
  checks, only inside that route. A grant for an individual child also lets a route use that child.
  Arena legs need independent access. An async starter also grants its declared poll and result
  readers, subject to the usual task ownership checks. See [tasks](tasks.md).
- `_require_local_run` gates the local tier on `local_run_enabled`. Server-side CLI execution is
  disabled for every caller, owners included.
- Calls refused for tool access return 403 `tool_access_denied`. A restricted caller must still
  have access to replay an idempotent response. Denial preserves the saved answer.

### Agents

`/orgs/{id}/agents` (admin+) mints a machine member; re-POSTing a name rotates its token. Invariants:

1. Only a human identity can create or join a team. `require_team_joiner` rejects machine identities.
2. An agent can never be an owner (`create_agent` and `set_member_role`), for the same exemption.
3. Resolve the roster name within the team. `teams.agent_name` strips the current or previous
   slug and otherwise shows the full local part. Rotation keeps the original address. A new
   `agent-{org.slug}-{name}@...` address must be unused because hyphens can occur in both parts.
4. A rotate replaces the token, never the limits: `create_agent` writes only fields the caller sent
   (`model_fields_set`), because the dashboard's Rotate sends only name, role and cap.

**Observed agents** (`GET /orgs/{id}/agents/observed`) aggregate the CLI-reported `X-Treg-Client`
runtime per member. This is attribution, never authentication: anything holding a token can claim any
name, so nothing gates on it. Scoping a detected agent means minting it a token.

## Sign-in doors

- `application.signup.find_or_create_user` is the shared registration choke point for every identity
  door; it creates the user only, so a new user has zero teams and must create one. `create_org`
  therefore uses `require_team_joiner`. `create_org` stamps ad attribution
  ([ads-conversions](ads-conversions.md)). A new invitee signs in first (zero teams), then
  `accept_invite` joins them to the invited team only.
- `find_or_create_user` reports ids it actually inserted, so `signup_completed` fires only for new
  accounts and only after the door's commit.
- **Plain addresses only at email start.** The signup credit is shared per inbox, and `promo_inbox`
  folds only `+tag` and Gmail dots. A quoted local part (`"ab cd"@gmail.com`) is valid mail syntax
  that reaches the same mailbox under a key the fold never sees, so each spelling would take its own
  credit. `start_email_login` accepts only a dot-atom local part at hostname labels
  (`is_plain_address`) and refuses anything else with 400 before a code is sent.
- **Email-domain blocklist.** `TREG_BLOCKED_EMAIL_DOMAINS` is the only list (unset blocks nothing) so a
  new domain is a config edit, not a deploy. Rules, each because the obvious version is wrong: match
  the domain only, never the address; walk parent domains by whole labels, never the bare TLD, or
  `<random>.<listed>` bypasses it; drop dotless entries so a typed `com` cannot refuse the world;
  refuse at sign-in as well as sign-up. `signup.blocked_email(email, door)` decides, logs
  `event=signup_blocked_domain` (the only detection, since the refusal reveals nothing) and fails open
  on a classifier error. Doors: `start_email_login`, `find_or_create_user` and `create_org`; invite acceptance creates no `User`, so sign-in guards it. Every refusal is the same
  403 as a machine identity, so the caller learns nothing about the list. Live sessions keep working
  until suspension.
- **Client address.** Every per-IP limit keys on `client_ip.of(request)`: `TREG_CLIENT_IP_HEADER`
  when set and valid, else the `X-Forwarded-For` entry `TREG_TRUSTED_PROXY_HOPS` from the right, else
  the socket peer. Never the first `X-Forwarded-For` entry, which is the client's own claim. MCP's call
  tools run the call road with the MCP request's resolved address and ASN as the call's `Origin`
  (`mcp_calls`), and `catalog_request` is limited by that address. No MCP tool sends a request to
  treg's own HTTP API, so no tool argument can name an address or ASN. Every per-IP window is built with `ratestore.ip_limit`, which
  drops the address entry for an address `TREG_RATE_LIMIT_EXEMPT_IPS` names (`client_ip.exempt`);
  the per-email, per-user and deployment-wide entries beside it still decide, and no money cap is
  touched. The list is parsed at startup, so a malformed entry refuses to boot.
- **Turnstile on email start**, the only door minting an inbox proof from a bare HTTP call. Off unless
  site key and secret are set. Every page posting to `/auth/email/start` loads `/captcha.js` and sends
  `captcha_token` (a test enforces it); a script that cannot get a token sends `!blocked`, `!pending`
  or `!error`, never forwarded to Cloudflare. `infra/turnstile.py` only classifies (`pass`, `missing`,
  `invalid`, `unavailable`) and never raises; a rejected secret is `unavailable`, not every caller a
  bot. The rate window runs and commits before the check so junk tokens cannot drive unbounded
  siteverify calls and no connection waits on Cloudflare. `TREG_TURNSTILE_MODE=observe` (default) only
  logs; `enforce` refuses `missing`/`invalid` with 400 and lets `unavailable` through, but a new user
  created after a non-`pass` gets `signup_promo_available=false`. Captcha refusals carry
  `X-Treg-Captcha: required` so `treg login --email` falls back to the browser handshake.
  `TREG_FIXED_LOGIN_CODES` accounts skip the check.
- **Turnstile on social sign-in**, because a provider proves an identity, not a person, and fresh
  GitHub or Google accounts are cheap. The check runs where credit is decided: after the provider
  callback, and only for an address no verified user holds yet. The callback parks the proven login
  (encrypted, `HANDSHAKE_TTL`) under a nonce in the `treg_social_check` cookie and sends the browser
  to `GET /auth/social/check`, which runs `social_start` and posts its token back. `POST` takes the
  login once, classifies the token under a per-IP window (over it the token is not sent), and signs
  in. Nothing is refused: in `enforce` a check that is not `pass` creates the user without credit,
  or, for an unverified user this proof verifies first (an invitation-code member), withdraws its claim
  (`find_or_create_user`, shared with the email door's outage case). Verified users sign in
  without the check. Each first social proof logs `event=social_signup` with the outcome and, for
  GitHub, the account age in days. `TREG_TURNSTILE_SOCIAL=false` skips the check on both social doors
  (a new address signs in at once with credit, its log line reads `captcha=-`) while the email door
  keeps its own.
- **Google sign-in from X's in-app browser** starts with a handoff. X opens `accounts.google.com` in
  the system browser, where the state cookie set in-app does not exist. So `/auth/google` first asks
  Google with `prompt=none`, which returns at once, and the callback discards that answer (a `handoff.`
  state never signs anyone in) and starts the real login in the browser it landed in. That state carries only the page to return
  to, validated again on arrival. The state check is unchanged. Cookies kept in the in-app browser (referral, promotion, ad click) do not follow. A
  `treg login` pairing skips the handoff.
- **Google One Tap** (`TREG_GOOGLE_ONE_TAP`, off by default) is the Google door without the redirect:
  `/media/one-tap.js` on the homepage posts Google's ID token to `/auth/google/one-tap/callback`,
  which verifies it (`infra/google_id_token.py`) and then takes the same social check and credit rules.
  The token's nonce must match the browser's `treg_one_tap` cookie, or a cross-site form could sign a
  visitor in as someone else. Both arms of the `google-one-tap` flag are exposed when the prompt is
  due, not on page load, so the arms compare visitors who would have seen it.
- **GitHub account age on the device flow.** `treg login --github` passes no browser, so no
  Turnstile: a new address gets credit only when the GitHub account is at least
  `TREG_GITHUB_DEVICE_MIN_ACCOUNT_AGE_DAYS` old (default 30, 0 = any); younger or undated accounts
  sign in without it. Its log line reads `captcha=device`.

## Membership and team lifecycle

- **Owned-team limit:** at most `MAX_OWNED_TEAMS` current owner memberships (demo and suspended teams
  count). `require_owned_team_slot` locks the user (`lock_user`) through the write and commit; creation,
  demo creation and owner promotion share it. It caps current ownership, not creation rate. A new
  team's slug is chosen before that lock, so the lock covers only the count, the inserts and the commit.
- **New team slugs:** `unique_slug` reads the name's slug and `-2` through `-9` (current and retired)
  in two queries and takes the first free one, else adds a random six-character suffix. A popular
  name ("My team") never costs one query per team that already took it. A slug taken between the
  check and the insert fails on the unique index and `create_org` retries.
- **Owner changes:** `set_member_role` is owner-only and an admin may not issue an `admin` invite; a
  last-owner guard blocks demoting or leaving as sole owner (transfer = promote, then step down). Owners
  cannot be removed. Deleting a sole owner's account promotes the most senior person left
  ([super-admin](super-admin.md), "Deleting an account").
- **`delete_membership`** takes the user lock and rechecks the original membership before ending
  [OAuth grants and codes](mcp-oauth.md#codes-and-refresh), revoking keys and deleting that caller's
  `DenyRule`s and `IdempotentCall` rows. Directory and SSO batches remove one user at a time in
  ascending user ID order. Account deletion sweeps every org's rules for the user. Org-wide rules are
  untouched. SQLite does not enforce FKs, so the suite alone cannot catch a dangling row here.
- **`cascade_delete_org`** with `ORG_SCOPED_MODELS` (`domain/governance/teams.py`) is the only team
  deletion path: owner delete, admin force-delete, reapers and demo reset all use it, and
  `test_org_delete_clears_EVERY_org_scoped_table` refuses any table with `org_id` missing from the list
  or a private copy. One named exception: it first deletes every `HubRun` whose `caller_org_id` is the
  team, because a run belongs to its caller, and a maker's deletion leaves callers' history intact.
  It leaves one row behind on purpose, in `callrecordremoval` ([data-model](data-model.md), "Removals
  of call records").
  Workbench `TableDoc` rows go before their `TeamDatabase` ([workbench-storage](workbench-storage.md)).
  It takes the team's audit guard exclusive before the walk, the hold guard just before it
  locks the allowance hold and deletes queued charges (`teams.lock_allowance_holds`, so a charge
  write in progress commits first), and the team guard just before the team row's delete
  (`infra/team_guard.py`), and after it deletes `ORG_ROWS_WITHOUT_FOREIGN_KEY` (tables naming the
  team with no foreign key, [data-model](data-model.md)) once more: those deletes wait for every
  transaction that updated the team row or holds a guard (an audit batch, a fold), so the rows
  those committed while the walk ran are taken too.
  While `callrecord_partitioned` (the table the backfill fills) or `callrecord_legacy` (the table
  `callrecord` replaced) exists, that last pass deletes the team's rows there too
  ([data-model](data-model.md), "weekly partitions and a 64-bit id").
- **Invites** are one-time and expire after `INVITE_TTL_DAYS` (410). Inviting an existing member is
  409; a new invite supersedes the prior pending one for that email. Every
  invite, a repeat to the same address included, counts against a daily limit per team and per
  inviting account (`teams.take_invite_slot`, 429). Suspended users and orgs can neither view nor
  accept.
- **Email** is case-insensitive (`norm_email`) at every door and invite comparison.
- **Slug resolution:** `X-Treg-Org` resolves by slug first (an all-digit slug must not be read as an
  id), then `previous_slug`, then id. A rename moves the old slug to `previous_slug` instead of
  revoking every copied key; it still resolves and no other team may take it. One alias only. `sbx-`
  is reserved.
- **Reserved names:** `teams.reserved_reason` refuses a name or slug that reads as treg, "official",
  or a catalog provider or platform (a hub tool id is `<team slug>.<name>`), matching how text reads
  (NFKC, lookalike letters, leetspeak, separators stripped). Checked at `create_org` and `rename_org`; a superadmin may bypass.
- **Uniqueness races** on membership or slug return 409, never 500.

## Agent payer teams

`governance.teams.make_payer_team` creates the team of one agent-payments wallet address on one
network: a machine user `<address>.<network slug>@payers.treg.local` (`identity.emails.PAYER_DOMAIN`, a machine email per
`identity.emails.is_machine_email`, so no sign-in door and no signup credit), one
`member` membership with an empty `token_hash`, and the `AgentPayer` row. No token or session can
reach it; `routers.call._paid_call` acts for it only after a verified payment or proof from that
address on that network
([agent payments](agent-payments.md)). `AgentPayer` and `AgentPayment` are in
`ORG_SCOPED_MODELS`, so a deleted payer team takes them with it.

## Enterprise SSO

WorkOS handles the customer's SAML or OIDC connection; treg keeps its own users, memberships, roles,
sessions and keys. Rules a change must keep:

- A WorkOS code exchange is accepted only when the returned organization is this team's stored WorkOS
  organization and the connection is the one previously used. Email domain alone never grants access;
  discovery only routes to a team link, and membership comes only from the state-checked callback.
- `GET /auth/sso/{slug}/start` gives one `404 company sign-in not found` for a missing, suspended,
  unpaid or not-yet-linked team, so a guessed slug never tells whether a team exists.
- A profile links by stable profile and IdP ids; later email changes need review, never silent
  reassignment. A new account needs an email on a verified organization domain; an existing global
  account needs a concurrent normal treg session for the same verified user before first linking.
- After enforcement, non-owners need SSO proof for this team. Human keys inherit the verified
  sign-in scope even while enforcement is off. An owner's regular login can still mint keys, but
  they carry no SSO proof and lose team access if the owner is demoted under enforcement.
  Agent keys carry the team id when issued under enforcement. CLI pairing, OAuth issuance,
  exchange, refresh and use all recheck SSO scope.
- Directory Sync: once a directory is connected, sign-in requires a matching active roster user;
  inactive or deleted users lose membership and keys. Only directories in the `linked` state count,
  so a disconnected directory cannot authorize anyone. Groups never map to roles. WorkOS event ids
  make redelivery harmless, and a worker can reconcile the full roster. `EnterpriseSSOBlock` (a manual
  removal) beats active directory records until the owner restores access, across replacement
  connections.
- Access changes and their `EnterpriseSSOAudit` rows commit together.
- `past_due` keeps SSO active while Stripe retries. When the subscription ends, enforcement lifts and
  only SSO-created memberships are removed; the cleanup worker deletes the WorkOS directory and
  connection and records completion before a new checkout can start.

## Caller tags and pinned read scopes

`X-Treg-Meta` tags are attribution labels an unpinned caller chooses freely. A membership's
`pinned_tags` are enforced: a conflicting header is 403. `pinned_tag_predicates` requires every pinned
key/value and is applied before pagination or loading archive bodies on `/calls`, `/calls/{id}/result`,
`/calls/{call_ref}`, `/runs`, `/activity`, `POST /reviews` and feedback reads; a foreign or
unattributed id is 404 like an unknown one. Matching is by pin, not current membership: identities
sharing a pin share the view, and changing a pin does not relabel earlier records. Untagged historical
rows are readable by unpinned members only; attribution is never inferred from current membership.

Every audit writer stores the pin; async task and resource records snapshot submission tags in their
own transaction, and resources found later inherit the task's tags. The reserve ledger entry freezes
tags in `meta.tags` (an allowance call's `settle` entry, which has no reserve, or before its fold
its queued `CallCharge`), so `/calls/{call_ref}` and feedback verification can serve ledger-only
history when audit was shed. A free call served without a hold has no ledger entry; its `TagSpend`
rows, matched on every pin, serve the same two reads. An allowance call that was never billed, or
a holdless one that failed, leaves none of these. treg's
replay key includes the full pin; on the shared key the forwarded idempotency label is partitioned by
it too (unpinned and BYOK forwarding unchanged). Public media URLs stay bearer-by-possession. A
`TagBudget` is a ceiling on the shared balance, never a sub-account.

## Shared-provider objects are org-scoped

- **Async ids.** A platform-key poll or result fetch must resolve its id through an org-owned
  `AsyncTaskRecord` or `AsyncResourceRecord` before the upstream is contacted. Exactly one value is
  read (query, or the declared `in: body` parameter); in a body array every element must name that
  same id, so an owned first task cannot smuggle another team's id. A `produces` path may use `*`
  to own every task of one submission.
- **Durable resources.** A platform-key managed-resource call verifies every id against
  `ProviderResource` first. A `use` tool may declare a read-only public lookup for ids absent from the
  table, checked with no DB connection held; an id owned by another org or tombstoned is denied
  locally and never looked up. Every member may manage the team's objects. The dashboard inventory
  requests `source=platform` so a BYOK account never widens it.
- BYOK calls keep access to the team's own provider account; these scopes never partition it.

## Released CLI compatibility

Released CLIs that would save a bootstrap token or keep the previous team's token after switching are
stopped with 426 by `routers.auth_helpers.require_managed_cli` before email credentials are issued, a
team is created or an invite consumed. Current CLIs send `X-Treg-Key-Protocol: 1`. The legacy hint
(`python-httpx/` User-Agent plus `ngrok-skip-browser-warning: 1` without the marker) is a
compatibility check, not an authorization boundary: forging or omitting it never relaxes token
restrictions. `test_cli_key_compatibility` checks the refusal leaves credentials and the team unchanged.
