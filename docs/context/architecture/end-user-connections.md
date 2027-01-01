---
title: Managed Auth - a team's end users connect their accounts, calls act as one of them
status: shipped
sources:
  - src/treg/domain/connections/end_users.py
  - src/treg/application/end_users.py
  - src/treg/domain/connections/team_secrets.py
  - src/treg/alembic/versions/0146_end_user.py
  - src/treg/alembic/versions/0147_enduserjob.py
  - src/treg/alembic/versions/0148_end_user_limits.py
  - src/treg/alembic/versions/0166_managed_auth_on_for_every_team.py
  - src/treg/application/signup.py
related:
  - architecture/auth-secrets.md
  - architecture/proxy-model.md
  - architecture/data-model.md
  - architecture/sdks.md
---

# Managed Auth

A team that builds a product can let its **end users** connect their accounts
(Instagram, Search Console, ...) through treg's approved OAuth apps, then call tools **as one of
them**. An end user never signs in to treg; the team names them with its own id (`cust_42`).

## Model

- `enduser`: one row per (team, the team's own id). Created by the first connect link for that id.
  Unique on `(org_id, external_id)`. No foreign key; team deletion removes the rows
  (`ORG_SCOPED_MODELS`).
- `secret.end_user_id` (indexed): set on an end user's connection, null on every team connection.
- `pendingoauth.end_user_id` and `return_url` carry the link's end user and return address to the
  callback.
- `enduserjob`: the job, task and result ids an answer gave to an end user ("Jobs" below). Deleted
  with the end user.
- `org.connect_return_hosts`: the hosts a connect may send an end user back to (team settings,
  admin).
- `org.end_users_enabled`: the feature is on for this team. A team made by `signup.create_org`
  starts with it on and `end_user_providers` set to `end_user_default_providers` (empty setting:
  off). Revision 0166 turned it on once for every team that existed then, adding the four Google
  providers to any list an operator had chosen; other team rows (demo, agent payer) start off. Only
  `POST /admin/orgs/{id}/end-users` changes it, because these people consent to treg's own apps. Off
  refuses new connect links and calls with the header (`end_users_disabled`, 403) and keeps every
  connection; reads and removals still work. The dashboard shows the tab only when it is on.
- `org.end_user_providers`: the providers this team's end users may connect, set by the same route
  (`providers`). Null or empty means none. `TREG_END_USER_PAUSED_PROVIDERS` (comma-separated ids) turns
  a provider off for every team's end users and wins over the list. Either one refuses new connect
  links and calls as an end user (`end_user_provider_off`, 403), keeps the connections, and leaves the
  team's own connections alone.
- `org.end_user_providers_off`: the providers the team itself turned off, out of that list
  (`end_user_providers` in the team settings, admin). Same refusal. Stored as what is off, so a provider
  treg allows later is on.
- `org.end_user_daily_cap_micro`, `org.end_user_calls_per_day`, and on `enduser` `daily_cap_micro`,
  `calls_per_day` and the day's counter (`calls_today`, `calls_today_day`): "Limits" below.
- `callrecord.end_user_id` (no index): the end user a call named, on every audit row of that call.

## Who may act for an end user

`governance/access.require_end_user`, on every `/end-users` route and every call with the header:
a key with pinned tags (`Membership.pinned_tags`) and a public demo team reach none; the team's server
uses a key without pins. A member's tool list (`tool_access`) must name the provider
for a connect link or a disconnect (every connected provider to remove the end user).
Calls using an end user's OAuth connection require unrestricted tool access. Even an exact
catalog ID leaves that connection closed to a restricted caller.

## Connect

`POST /end-users/{external_id}/connect {provider, capability?, return_url?}` reuses
`start_oauth_connection`: treg's own client only (no bring-your-own app), registry providers only,
no name and no `connection_id`. With no `capability` the link asks for `read` where the provider's default
sign-in method has it; a team's own connect keeps the provider's default. A connection's view carries `account_id` and the
`capabilities` its grant covers. One connection per (end user, provider, grant method): connecting
again replaces it. The callback finds that connection when the consent completes, not when the link
was made, so two links consented in turn leave one connection with the newest grant. The callback stores the connection with `end_user_id` and **provisions no tool**;
an end user's connection is reached through the catalog, never a tool of its own.

With `return_url`, the callback answers 303 to it with `treg_connect=connected|failed`, `provider`
and, on failure, `reason` (`turned_off` when Managed Auth is off for the team or the
provider); never the code or the state. A refused link request answers `{"error", "message"}`. `domain/connections/end_users.py` holds the
rules: https only, host exactly on the team's list, no user info, no fragment, no backslash or
control character.

The pages an end user sees name the team ("Acme uses treg to connect your account"), so a link sent to
the wrong person can be noticed: whoever consents connects their own account to that end user's id. A
team still called by its owner's email is shown as "This app".

A link stops working when the member who made it leaves the team. It also stops when the team disconnects that
end user's provider, or when Managed Auth is turned off for the team or the provider: the callback
checks before the code exchange and again just before it saves (`_end_user_off`). A reconnect whose account lookup
fails drops the old account name, because the new grant may be another account.

## Choosing the account (Facebook Pages, Instagram via a Page)

`connect.needs_end_user_pick`: a provider that derives a per-resource token (`resource_token_path`,
Facebook Pages) or requires discovery (`discovery_required`, Instagram's facebook-page grant) cannot
serve calls until one account is chosen. For those, the callback stores the connection, marks it
`setup_required` (so it shows under Needs attention), keeps a single-use token in `ratestore`
(15 minutes, `end_user_pick`) and sends the browser to `GET /oauth/pick?t=`. That page lists the
accounts live (`list_connection_resources`); `POST /oauth/pick` accepts only an id the live listing
returns, binds it (`select_connection_resource`), marks the connection ok, ends the token and goes on
to the return URL. Listing the choices leaves `setup_required` in place; only a choice clears it.
A reconnect re-derives the chosen Page's token; when the new grant no longer reaches it, the picker
opens again. A pick token belongs to the consent that made it: it carries a mark of that grant, and
once a newer consent replaced the grant the older picker has expired: it lists no account
(`list_connection_resources` checks the credential it is about to use), and the commit that binds the
choice checks the mark again. A callback whose grant was replaced before it finished gets no picker
(`choice_unfinished`), and its reselection leaves the newer connection alone. A binding that fails (the provider is
down) gives the token back, so the end user retries without a new consent. A callback opened again
before the choice answers `failed` (`choice_unfinished`) and never reopens the picker: whoever holds the
link holds its state. One connection holds one Page; a second Page needs its own end user id.
Google sites, GA4 properties, ad accounts and YouTube channels are never asked for: those calls name
the resource themselves, and the agent lists them as the end user.

## Manage

`application/end_users.py`: `GET /end-users` (oldest first, paged by an opaque `next` cursor, each
with its connected providers, `label`, `created_by` and `needs_attention`; `total` counts every match).
Filters run in SQL, never in the browser: `q` matches the start of the team's id or any part of the
label (case-insensitive, `%` and `_` literal); `provider` keeps end users connected to it;
`attention=true` keeps those with a broken connection, a failed renewal (`last_error`, kept by
`refresh.ensure_fresh` until a renewal succeeds; such a connection also reads `needs_reconnect`), or
a token treg cannot renew that expires
within `EXPIRING_SOON_DAYS` (the SQL twin of `health.needs_reconnect`). Also `GET /end-users/{id}` (connections with status and expiry, no token
material), `DELETE /end-users/{id}/connections/{provider}` (every grant method of that provider, and
its unused connect links; `removed` is 0 when there were only links) and
`DELETE /end-users/{id}` (all connections, unfinished links, the row). Deleting forgets the token
here; it does not revoke the grant at the platform. Team connection lists never show these rows.

The dashboard shows them on **Team > Managed Auth** (`frontend/src/pages/team/ManagedAuth.vue`, state in
`frontend/src/state/endUsers.js`, address `/app#orgs/managed-auth`; the old `/app#customers` opens it too): each
end user with its providers, expandable to its connections, with Remove and Disconnect for members who
may register, each behind a dialog that names the end user and the accounts. Admins also get the team's rules there, on a Settings pane (platforms, limits, allowed
redirect domains; each saves alone), and each end user's own limits. The list shows 20 at a time; Previous uses the
cursors the browser kept. Connect links are never made there; the team's backend makes them. A team switch clears
the list, open rows and the dialog and drops the previous team's late answers (`resetEndUsers`).

A connect link may carry `label`, the team's readable name for the end user; a later link with a
label replaces it. `created_by` is the email of the member or agent key whose link created the end
user; each connection's `added_by` is its `secret.owner`.

## Limits

- **Per end user and UTC day**, off until a team admin sets them: calls, and dollars from the team's balance
  (every metered call: treg's keys, and an end user's connection to a `platform_billed` provider, X). The
  team's figure is for every end user; `PUT /end-users/{id}/limits` gives one their own (null follows the
  team's, -1 is no limit). Past one, 429 (`end_user_call_cap_reached`, `end_user_spend_cap_reached`) with
  `Retry-After`. A root call takes its slot in one conditional update after idempotency intake, so a replay
  and a routed or fallback child take none. Spend is the ledger's, read through an internal tag on the
  call's hold (`intake.END_USER_TAG`) that no caller can send and no tag list shows; like tag budgets it can
  overshoot by the calls in flight.
- `end_users_max_per_team` (default 10,000): a link for a new end user beyond it is refused (409);
  an existing end user may always reconnect.
- `end_user_links_per_team_minute` (default 60): connect links per team per minute, a sliding window
  in `ratestore` (429).
- Deleting never revokes the grant at the platform. treg's apps are shared: a Google or Meta revoke
  withdraws treg's access for that person everywhere, including their connections in other teams.

## Calling as an end user

The header `X-Treg-End-User: <external_id>` names the end user. The relay never sends it upstream
(the `x-treg-` prefix rule).

- **Catalog calls** (`_resolve_catalog_tier`): for an account provider (`auth_kind == "oauth"`),
  the end user's connection is the only candidate. It skips the team's tool, the team's connection
  and treg's own key, and refuses with `end_user_not_connected` (404) when there is none. On any
  other provider a data call is the team's, on the team's own key first and then its balance. A tool
  there that would act on the team's account is refused before anything is sent
  (`end_user_own_account`, 403; `end_users.reads_team_account`): `scope: own_account` (Slack),
  `kind: account`, a row with `team_label`, and a `managed_resource` whose operation is not `use`.
- **Jobs.** On those providers an end user reads a job, task or result only when an earlier answer
  gave them its id, whichever key the call runs on; any other id answers `async_resource_not_owned`
  (404). An end user's 2xx answer writes the ids it names to `enduserjob`
  (`asynctasks.remember_end_user_jobs`), as the row's `async` descriptor and `resource_ownership`
  (`produces`, `returns`) declare them; `_enforce_end_user_job` checks them. A result that the
  background worker found belongs to the end user who started its task. `/tasks/{call_id}` with the
  header answers `task_not_found` (404) for a task that no answer gave to that end user.
- **Platform tokens.** An answer on an end user's connection never carries an access token the
  platform writes into it (`issued_token` on the provider; `proxy-model.md`, "Answers that quote a
  credential").
- **No fallback.** A call on an end user's connection is never sent again on treg's key (the own-key
  fallback, `proxy-model.md`): the fallback child refuses it before anything is sent.
- **Own tools** refuse the header (`end_user_unsupported`, 422), as hub tools do, and publishing or
  test-running one. A provider path
  (`/call/facebook/...`) is the team's own tool when the team has one, so call the catalog id.
- **A blank header** is refused (`end_user_invalid`): it never runs on the team's own account.
- **Isolation, without the header:** team code reads `secret` through
  `domain/connections/team_secrets.py`, by query or by id, which leaves end users' connections out, so
  none can be bound to a tool, released to `treg run`, renamed or removed as the team's own.
  `tests/test_team_secret_reads.py` lists every other read. The call path also refuses a loaded secret
  of an end user other than the one named.
- **The archive** neither serves nor records a call on an end user's connection: a key is scoped to the
  team or to the secret id, and a reconnect may put another account behind that id.
  `cache_outcome` reads `end_user`.
- **Idempotency labels** are scoped by the end user's row under a control-character prefix no tag
  value can carry, so one label never replays another end user's answer, a removed one's whose id was
  given again, or a tagged team call's.
- **MCP** takes the end user from the transport header and strips it from
  model-filled tool arguments, as it does `X-Treg-Meta`: the model cannot pick or switch the
  account.
- **Reading calls back.** `GET /calls`, `GET /calls/{call_ref}` (ledger and job details included) and
  `GET /calls/{id}/result` with the header keep only the calls made as that end user
  (`end_users.call_predicates`), child calls included; an unknown end user has none, and another's call
  answers as an unknown id does. The list covers the last 7 days (`CALL_LIST_DAYS`, because
  `callrecord.end_user_id` has no index); a read by id has no limit. The MCP `call_result` reads as
  the session's end user.
- **MCP sessions** take the end user from the connection's header (`mcp._caller_end_user`), never
  from a tool argument, and every tool acts as it. `balance`, `my_tools`,
  `resources_list` and `hub_mine` show the team's own account, so they refuse
  (`end_user_unsupported`). `review` and `mark` accept only that end user's calls, and `catalog_get`
  leaves out `your_values`.

Token-refresh locks are per secret id, so each end user is separate there with no extra code.

## Health

The team health run leaves end-user connections out: no probe, no reset, no line in the team's
report. They refresh when used (`oauth.ensure_fresh`).

The SDKs (`sdks.md`) wrap all of this: connect links, the end-user list, calls with the header and
the MCP config.
