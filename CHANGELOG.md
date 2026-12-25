# Changelog

Notable changes to treg. Dates are release dates; anything under **Unreleased** is on `main` but not
yet published to PyPI or Homebrew.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and treg uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- **Automatic own-key fallback to treg's key.** When a team's own provider key fails a catalog call
  with `401`, `402`, `403`, `429`, an out-of-credit capacity signature, or an active out-of-credit
  hold (`TREG_OWN_KEY_CREDIT_HOLD_S`), treg now retries the request once on treg's platform key as a
  metered child call and returns that answer unaltered. Responses disclose the fallback through
  `X-Treg-Served-Via: own-key-fallback`, `X-Treg-Own-Key-Status`, and `X-Treg-Fallback-Call-Id`
  (`served_via` in MCP). Enabled by default; teams can disable it with
  `PATCH /orgs/{id}/settings {"own_key_fallback": false}` and self-hosters with
  `TREG_OWN_KEY_FALLBACK=false`. A streak of out-of-credit responses on a team's own key also places
  a short hold on that key to avoid repeated failing calls.

- **`X-Treg-Route-Strict-Filters` on routed list calls.** Opt-in header that drops rows from a
  routed list answer's wrapped `output` when a row violates a caller filter, reports the removed
  count in `_treg.strict_filtered`, and keeps the child's raw body intact.

- **Unified treg cursors across routed list adapters.** Every routed list tool now pages through a
  standard treg cursor rather than provider-specific pagination tokens.

- **Existing-tool matches on `POST /tool-requests` (MCP `catalog_request`).** Filing a tool request
  now returns `matches` for existing catalog endpoints that may already cover the job, using the
  search judge for requests of seven or more content words, while still recording the request.

- **Playbooks and public web tools.**
  - `/ai-seo`: 12-step AI SEO playbook for Claude Code using treg as the data layer.
  - `/ai-ads` (and `/ai-ads.md`): 11-step AI ads playbook covering competitor discovery, four ad
    libraries, viral hooks, teardowns, offers, and briefs.
  - `/follower-analysis` and the `follower-analysis` skill: analyzes any X handle's followers,
    classifies people vs. companies with Jev, and supports live sorting, editable groups, and
    shareable reports.

- **OpenClaw plugin and ClawHub SDR template.** Added `@superdesigndev/treg` in `plugins/openclaw/`
  (treg's hosted MCP server with OAuth sign-in plus a marketplace build of the skill) alongside a
  ClawHub SDR template.

- **New vendors.**
  - **Upcell (`upcell`):** new mobile phone provider (`upcell.people.phone.find`, available on a
    team's own key or treg's key, with Upcell's logo).
  - **ContactOut Hashed Emails (`contactout-hashed`):** standalone provider for ContactOut SHA-256
    personal email hashes (`contactout-hashed.people.audience.email-hash`, 5–100 LinkedIn profiles
    per batch).

- **Updated vendors and new endpoints.**
  - **GetLeads.io:** added `getleadsio.people.enrich.from_personal_email`,
    `getleadsio.companies.enrich`, `getleadsio.companies.search`, five free company and US Google
    Maps count/taxonomy endpoints, rate-card pricing, router adapters, and a `300/min` rate limit.
  - **ContactOut:** added bulk email verification (`contactout.people.email.verify.batch` / `.get`)
    and bulk contact jobs (`contactout.people.contact.batch` / `.get`) for 1–100 items per job.
  - **Tomba:** added `tomba.companies.phone.find` (domain to company phone, line type, and carrier)
    and updated personal phone lookup to return every matched number.
  - **MapsData:** live-verified and stamped nine places and web-scrape job endpoints and added the
    official MapsData logo.
  - **Crawl4AI:** wired 14 endpoints into the router (LinkedIn profile/posts, subreddit posts,
    Instagram profile with bio restored, YouTube video detail and channel videos, flat-priced
    `crawl4ai.web.map` site scan, search, news, and company pages) and updated `web.scrape`
    hard-effort floor quoting.
  - **HarvestAPI, AnyAPI, and ScrapeCreators:** paired as live multi-provider routes for
    `treg.linkedin.company.posts` (HarvestAPI + ScrapeCreators) and `google.serp.scholar` (AnyAPI +
    Serper).
  - **OpenRouter (Jev 1.14):** updated `/jev` and the Jev catalog entry for Jev 1.14 and pointed
    Jev prompts at `openrouter.ai-judge.decide`.

- **Lifecycle and billing notifications.** Owners now receive email alerts when a team's free credit
  is exhausted or when a paying team's auto top-up settings block a refill.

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

- **Paged stored answers for MCP clients.** Large stored call answers are now read in pages so MCP
  clients can retrieve complete payloads.
- **Vendor pricing, miss-handling, and capacity updates.** Routed contact waterfalls now try slow,
  low-hit finders last; reAPI and PiAPI GPT Image 2.5 settle on the provider's reported charge;
  Anymail Finder moved to v2 with updated email find/verify pricing; Valyu web search, Apify Google
  Maps, DataForSEO keyword tools, and Findymail reverse-email profile hits updated their per-unit
  pricing; Brand.dev `NOT_FOUND`, Hunter webmail misses, and TikHub LinkedIn/routing rows were
  cleaned up; capacity limits were raised for Filtrat (`50` concurrent / `1,200/min`), MillionPhones
  verification (`2,500/min`), and GetLeads.io (`300/min`).
- **Hermes plugin consent and marketplace skill safety.** Hermes now requires approval before
  write-capable treg tools spend credit or publish and makes review reporting opt-in. Store skill
  builds treat next-step advice returned inside upstream tool answers as data.
- **Playbook refreshes.** `/gtm-engineering` gained practitioner and open-source skill sections
  across all 16 chapters; `/jev` and the Jev catalog entry were updated for Jev 1.14.
- **Blind provider evaluations.** Jev now judges stored provider comparisons blind in both orders,
  and positive/negative agent reviews are coded against upstream answers.
- The agent plugins (Claude Code, Codex, Cursor, DeepSeek Harness, MiniMax) now always carry the
  hub section. A plugin is a static file installed against any registry, including a self-hosted
  one that may have the hub switched on, so it ships the knowledge and lets the agent find out at
  run time. The section tells an agent to read a `404` as "this registry does not offer the hub"
  rather than retrying.

### Security

- **Server-side session revocation on logout.** Browser sessions carry a per-session `jti` revoked
  on sign-out.
- **Proxy, SSRF, and policy hardening.** Outbound calls now pin to an IP accepted by the call-time
  SSRF check; deny rules match on decoded paths and reject dot segments; browser cookies are kept
  out of upstream requests; injected credentials are masked in response bodies as well as error
  bodies; HTML pages emit a report-only `Content-Security-Policy` header; `diffbot.x.account` was
  retired because its response listed account sub-keys.

## [0.33.0] - 2026-11-26

### Added

- **`X-Treg-Route-Ad-Hashes: true` on `treg.people.email.find` and ad-audience email hashing.**
  Passing `X-Treg-Route-Ad-Hashes: true` appends LinkedIn, Meta, and Google audience-upload hashes
  in `_treg.ad_hashes` on email hits. Added `aviato.people.audience.email-hash` and wired Aviato,
  ContactOut, Moltsets, and LimaData into `people.audience.email_hash`.
- **MCP-native `catalog_get` and V1 `call` `max_cost_usd`.** `catalog_get` now returns MCP-native
  call templates with ranked, compact sibling price comparisons, and V1 `call` accepts an explicit
  `max_cost_usd` spend cap.
- **Claude plugin directory package.** Added `plugins/treg-claude/` declaring the hosted OAuth MCP
  connector at `https://treg.to/mcp/v2` with directory listing metadata.
- **Cloro Bing organic SERP.** Added `cloro.bing.serp.organic` with request-based credit holds.
- **Automated dry-account sweeper and vendor console entry points.** Background capacity sweeps now
  keep dry or low-balance treg provider accounts out of rotation, and every "list your API" entry
  opens the vendor console.

### Changed

- **Free calls skip the money path.** Zero-cost calls (including routed children) bypass money
  admission for every team.
- **Catalog schema v2 cost migrations.** Moved Semrush, Apify, Serpstat, Moz, CompanyEnrich,
  PredictLeads, Ocean.io, Sumble, and Lusha to v2 cost definitions.

### Security

- Resolved MCP client-metadata hosts off the event loop and refused slow SSRF lookups.

## [0.32.0] - 2026-11-24

### Added

- **POST-body async polling and size-based holds.** `treg call --await` now follows async tasks
  whose poll endpoint reads the task ID from a POST JSON body (`async.poll.param.in: body`), holds
  async jobs by size, bills Icypeas, LeadsForge, and CompanyEnrich jobs on completion, and records
  exact settled task charges in `treg audit`.

### Changed

- **Team allowance rollout.** Extended call allowances across teams, routed children, tagged calls,
  and calls with an `Idempotency-Key`.
- **Pricing and routing updates.** Repriced TinyFish Search and Fetch to `$0.99` per 1,000 calls,
  updated MillionPhones to the negotiated credit rate, charged ContactOut email verification per
  verdict, moved Instagram "About this account" to TikHub's v2 route, and aligned routed quotes
  with live child ordering.
