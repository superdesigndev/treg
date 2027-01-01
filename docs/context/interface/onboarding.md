---
title: Onboarding - first run in the dashboard and `treg onboard`
status: shipped
sources:
  - src/treg/application/auth.py
  - src/treg/application/onboard/__init__.py
  - src/treg/application/onboard/demo.py
  - src/treg/application/onboard/first_run.py
  - src/treg/web/sitetrack.js
  - src/treg/cli.py
  - src/treg/routers/auth.py
  - src/treg/routers/onboard.py
  - frontend/src/state/onboarding.js
  - frontend/src/state/onboardingComputed.js
  - frontend/src/pages/GettingStartedPage.vue
related:
  - interface/api.md
  - interface/cli.md
  - interface/dashboard.md
  - architecture/data-model.md
---

# Onboarding

## Dashboard: the first team is made, never asked for

For a non-onboarded session with no team and no pending invite, `maybeOnboard()` calls `autoTeam`,
which posts `POST /onboard/team` (`application/onboard/first_run.py`). The server claims the
account's one first run by flipping `User.onboarded`, so a second tab gets `created: false` and
makes nothing; a refused create hands the claim back so a retry can make it. The team goes through
the ordinary signup door (`signup.create_org`), so signup credit, utm, ads attribution and referral
behave as for a team the user named. Declining an invite on first run also goes through `autoTeam`.
An MCP client's OAuth consent makes the same first team for a new account that signs in mid-authorization
(architecture/mcp-oauth.md, "Sign-in mid-authorization").

When `created: true`, the welcome dialog opens over the view the user landed on; Getting started
carries the same agent picker and setup line for anyone who skipped it. A use-case landing's
`/app?ref=<page>` is stashed in `localStorage['treg-ref']` because sign-in reloads the page, and
`_welcomeAgentFromRef` preselects that agent (unknown refs are ignored).

Getting started reads `GET /orgs/{id}/first-call`. `startStage` shows "Waiting for your agent…"
until a team call or check-in identifies a caller, this member uses an active Default or Additional
key, or this user has a live MCP OAuth grant for this team. That last signal starts at token
exchange, so consent alone leaves the page waiting. "Connected" gives way to "First call made:
<tool>" after the team's first successful call. A free call counts too: `first_call.free` shows no tool,
and says that free calls are not listed in Activity instead of linking there.

Until the first call, "Run a first call here" (`openFirstCall`) opens the Try dialog on `FIRST_CALL_TOOL`,
a flat-priced read with its request filled in, and shows its price; nothing is sent before Run. It is an
ordinary `/call/` on the browser session. The dialog manages its [request key and recovery](dashboard.md#manual-catalog-calls)
and a recovered success restarts the first-call check if needed. A refused one
also counts as "Connected" (the server sees a call record with a caller), which is why that text does
not say an agent did it. The example must stay cheap, flat-priced and served on treg's key.

`pollFirstCall` reads on entry, then waits between reads for a bounded round. Leaving or switching
teams cancels the round. Returning to a visible tab (`visibilitychange`) restarts an exhausted
round without interrupting an active read. A 401, 403 or 404 blocks automatic retries for that
team until an explicit poll, such as "Check again", copying the setup line or opening a connector
or plugin link. Once the first call is known, polling stops for that team.

The setup Getting started copies carries the team and the member's own Default key, built by the
Welcome dialog's `setupText` and `directiveSetupText`; it is masked on screen until shown. `welcomeKey`
is empty, and the bare line is copied, when `GET /auth/cli-token` gives no key (disabled or refused) or
the key loaded belongs to another team.

Getting started shows the member's signed Default key, which is revealable again on purpose: the
server derives it from signed identity, team and Default generation. Additional and agent keys are
random secrets shown once. Rotating the Default changes only this team's generation.

## CLI: `treg onboard`

Four paths (`_PATHS`): **catalog** (default when interactive), **setup**, **access**, **demo**.
Non-interactive runs pick by team state: a team with tools -> access, an empty team you admin ->
setup, else catalog. After a first human `treg login`, `_maybe_offer_onboarding` offers it once
(TTY only); a decline posts `/onboard/skip`.

- **catalog** needs no team, secret or tool. It asks `/catalog/endpoints/<id>/access` how that
  exact call would be served and branches on the answer instead of hardcoding an endpoint: treg's
  key (price shown and confirmed), the team's own credential (not metered), a verified keyless
  public route (free, called), or a dead-end with nothing called. The dead-end names the command
  that fixes it from the access answer's `connect_command` (an older server that sends none gets
  `treg connections connect --provider <p>`); a keyless public API this server has not enabled sends
  it empty, so the dead-end gives only the server's reason. A server with no platform providers
  enabled (`TREG_PLATFORM_PROVIDERS` empty, the default) sends every user without a key there.
- **setup** imports the cwd `.env` and the chosen skill folders in one pass deduped by skill name.
  "This project" is hidden when the cwd is `/`, `$HOME` or its parent (`_is_rootish`), so setup
  never sweeps a whole account.
- **access** installs selected team skills and makes one test call. It never pulls keys.
- **demo** is illustrative: no team is created and nothing is uploaded. The one real call it makes
  uses a tool the active team already has; the teammates it shows are labelled examples.
  `--mode quick` maps to this path.

## Demo teams (legacy seed)

`application/onboard/demo.py` still seeds a real `Org.demo=True` team with fake `User.demo=True`
teammates on `demo.treg.local` and an `echo` tool. `POST /onboard/demo`, `/onboard/seed-tool` and
`/onboard/accept-teammate` have no first-party caller left; `POST /onboard/reset` (Help's "Remove
demo teammates", `treg onboard --reset`) deletes the caller's demo orgs through
`cascade_delete_org` and sweeps orphaned demo users. While demo rows can exist, these guards stay:

- `auth_email_start` refuses any `@demo.treg.local` address, so a fake teammate is never a login.
- Invites to `@demo.treg.local` send no email.
- `admin_stats` excludes demo users, demo orgs and everything scoped to them.
- A new demo team counts against the owned-team cap (`require_owned_team_slot`).
