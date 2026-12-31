# Changelog

Notable changes to treg. Dates are release dates; anything under **Unreleased** is on `main` but not
yet published to PyPI or Homebrew.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and treg uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- **`required_fields` on `treg.people.enrich`.** An optional body key: the output fields the caller
  cannot do without. An answer missing one asks at most two more providers, each billed at its own
  price, and `_treg.missing_fields` names what is still missing. Without it nothing changes.

- **Old call records can be dropped (off by default).** With `TREG_CALLRECORD_RETENTION_DAYS=N` on
  PostgreSQL, `treg-worker usage rollup` drops each week of `callrecord` whose calls are all older than N
  days. Where old calls are kept in ClickHouse, a week stays until each of its days was compared equal
  there; without ClickHouse, `TREG_CALLRECORD_RETENTION_WITHOUT_COPY` must allow the loss.

- **Agent payments (off by default).** With `TREG_AGENT_PAYMENTS_ENABLED`, an agent with no treg
  account can pay for a catalog call from a crypto wallet, with MPP on Tempo or x402 on Base. treg
  charges only the real price after the call; the rest stays as that wallet's credit on that
  network. A wallet with credit proves itself with a signature that moves no money (MPP's
  zero-amount proof, x402's sign-in-with-x), and polls of its own async tasks are free.
  `GET /agentpay/credit` shows a wallet its credit and recent payments. Revision `0106` is a
  rollback floor (see the deploy guide).

- **`X-Treg-Route-Verify: strict` on the email and phone finds.** An opt-in value: a hit the check
  calls `invalid` (a phone: `dead`) is not returned. The next providers are asked, for at most two
  more such hits, and the call is a miss when none passes. Each find and each check is billed at its
  own price inside `X-Treg-Route-Max-Cost`. Without it nothing changes.

- **`X-Treg-Route-Verify: name` on the phone find.** An opt-in value: a +1 number on
  record under another name is not returned, and the next providers are asked as under
  `strict`. Each find and each check (TrestleIQ, and a name lookup when you sent no `full_name`) is
  billed at its own price inside `X-Treg-Route-Max-Cost`. Without it nothing changes.

- **`X-Treg-Route-Confirm` on `treg.people.email.find`.** An opt-in header: a hit counts only once
  a second provider returns the same address, so one provider's wrong guess no longer comes back
  alone. Each extra attempt is billed at its own price inside `X-Treg-Route-Max-Cost`. The first
  address is returned either way, with `_treg.confirmation` and `X-Treg-Route-Confirmed` saying
  whether another provider agreed. Without the header nothing changes.

- **`X-Treg-Route-Domain-Match: strict` on `treg.people.email.find`.** An opt-in header: when you
  sent a `domain`, a hit at another mail domain no longer ends the call. The next providers are
  asked, each billed at its own price inside `X-Treg-Route-Max-Cost`, for at most two more
  off-domain hits; the first on-domain hit wins, else the first off-domain answer comes back as
  `weak` with `_treg.domain_match: false`. Without the header nothing changes.

- **`X-Treg-Route-Decisive` on `treg.people.email.verify`.** An opt-in header: an answer counts only
  when it says `valid` or `invalid`. Unknown, catch-all or risky sends the check on to at most two
  more providers, each billed at its own price inside `X-Treg-Route-Max-Cost`, asked in order of
  measured verdict quality where the deployment has it. `_treg.decision` and `X-Treg-Route-Decided`
  say whether one decided. Without the header nothing changes.

- **`jev-memory`, a memory for Claude Code.** A workflow skill (`npx skills add superdesigndev/treg
  --skill jev-memory`, or `/skills/jev-memory/SKILL.md`) that installs the Claude Code mod in
  `examples/claude-code-mods/jev-memory`, or has Claude build the same mod from one prompt. After
  every answered prompt the mod asks Jev, through one `openrouter.ai-judge.decide` call, whether each
  sentence is a lasting preference; sentences at 0.8 or higher are saved to `.claude/jev-memory.md`
  and put back into the first message of later sessions.

- **The tool hub — publish a tool made of other tools.** A team can publish its own tool and let
  other people's agents call it. A hub tool is one folder of four files: `recipe.json` (the
  contract), either a JSON steps recipe or a `run.js` script, `check.json` (sample inputs, run once
  for real at publish), and `README.md`. A fifth file, `data.csv`, travels with the tool and a
  script reads it as `ctx.data`, so a spreadsheet becomes a callable tool with no database.

  Every step goes out through treg under its own hold: a catalog step runs as the caller, a step on
  one of the maker's own tools runs as the maker and is never metered. A caller therefore never
  sees the maker's keys, and `uses` in the manifest names every host a tool may reach. A script
  runs in a separate process with no network of its own; `ctx.call` is its only road out.

  **Three ways to price it**, one `pricing` block per version, in the maker's words: `per_call` (a
  fixed price per successful run), `per_result` (a price times the integer `results` the run
  returns, bounded by a `results_from` input), and `percent` (a percent of the run's provider fees).
  The provider fees are billed to the caller on top. A variable price holds the most the maker can
  earn on that run (derived from the caller's ceiling or the results input, no declared cap needed)
  and settles the real amount, refunding the difference. Callers never see the mode: every surface
  leads with what recent successful runs cost, fees and price together, as one number or a
  low–high range. The price settles to the maker as `earned` credit, spendable at once.

  **Two switches the maker controls**, neither bumping the version: `listed` puts the newest live
  version into catalog search, and `public_log` shows a run log on the tool's share page. A hub
  tool is out of search until its maker lists it. The run log shows outcomes only — time, result,
  duration, steps, units and the price paid — and never who called, the inputs, or the output.

  New commands: `treg hub init | run | publish | ls | earnings | price | list | unlist | log |
  retire`. New MCP verbs: `hub_create`, `hub_update`, `hub_mine`. Every hub tool gets a share page
  at `/hub/<id>`, with an agent twin at `/hub/<id>.md`.

  The whole feature sits behind `TREG_HUB_ENABLED` and is **off by default**. While it is off every
  `/hub/...` route answers `404`, the agent-facing files carry no hub text, and catalog search
  returns no hub row.

### Changed

- The agent plugins (Claude Code, Codex, Cursor, DeepSeek Harness, MiniMax) now always carry the
  hub section. A plugin is a static file installed against any registry, including a self-hosted
  one that may have the hub switched on, so it ships the knowledge and lets the agent find out at
  run time. The section tells an agent to read a `404` as "this registry does not offer the hub"
  rather than retrying.

- **The call record table is partitioned by week and its ids are 64-bit** (PostgreSQL; SQLite is
  unchanged). `python -m treg upgrade` replaces `callrecord` by rename and keeps the old table as
  `callrecord_legacy`. A small table is copied during the upgrade. A large one must be copied
  first: the upgrade stops with the command to run (`treg-worker admin callrecord-backfill
  --days N`), then continues when run again. PostgreSQL 14 or newer is required. Leave
  `TREG_CALLRECORD_RETENTION_DAYS` at 0, its default, until that is done.
