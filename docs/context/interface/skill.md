---
title: The shippable treg skill and its distribution doors
status: shipped
sources:
  - src/treg/web/skill.md
  - src/treg/web/integrate.md
  - src/treg/web/calling.md
  - src/treg/web/routing.md
  - src/treg/web/hub.md
  - src/treg/web/agent-payments.md
  - src/treg/web/install.sh
  - src/treg/web/skills/make-ugc/SKILL.md
  - src/treg/web/skills/lead-signals/SKILL.md
  - src/treg/web/skills/web-access/SKILL.md
  - src/treg/web/skills/recruit/SKILL.md
  - src/treg/web/skills/doomscroll/SKILL.md
  - src/treg/web/skills/jev-memory/SKILL.md
  - src/treg/web/skills/rea-growth/SKILL.md
  - src/treg/web/skills/rea-marketing/SKILL.md
  - src/treg/web/skills/rea-seo/SKILL.md
  - src/treg/web/skills/ai-ugc-video/SKILL.md
  - src/treg/web/skills/aeo-audit/SKILL.md
  - src/treg/web/skills/get-listed-in-ai-answers/SKILL.md
  - src/treg/web/skills/find-competitor-affiliates/SKILL.md
  - examples/claude-code-mods/jev-memory/hooks/jev-memory.mjs
  - src/treg/routers/web.py
  - src/treg/mcp_install.py
  - scripts/build_plugin.py
  - .claude-plugin/marketplace.json
  - plugins/treg/.claude-plugin/plugin.json
  - plugins/treg-claude/.claude-plugin/plugin.json
  - .agents/plugins/marketplace.json
  - plugin/.codex-plugin/plugin.json
  - plugins/treg/.cursor-plugin/plugin.json
  - plugins/copilot/plugin.json
  - plugins/copilot/mcp.json
  - plugins/antigravity/plugin.json
  - plugins/antigravity/mcp_config.json
  - package.json
  - dsh/cordis.patch.yml
  - dsh/index.js
  - plugins/minimax/.minimax-plugin/plugin.json
  - .github/plugin/marketplace.json
  - scripts/minimax_plugin.py
  - server.json
  - .github/workflows/mcp-registry.yml
  - src/treg/web/connector-skill.md
  - src/treg/mcp_skills.py
related:
  - interface/cli.md
  - interface/api.md
  - architecture/mcp-oauth.md
---

# The treg skill

`src/treg/web/skill.md` is the **product** skill: the operating guide every installed agent
carries. It is distinct from the repo-tooling skills under `.agents/skills/` (`.claude/skills` is a
symlink to it), which carry `metadata.internal: true` so `npx skills add superdesigndev/treg` offers
only what a user should install.

**`skill.md` and `llms.txt` split the work.** `llms.txt` is the entry point in the
[llms.txt](https://llmstxt.org) format (H1, summary blockquote, prose without headings, then H2 link
lists) and restates nothing operational; it links `skill.md` for that. Both state the same money
rule and the same setup call (propose demos, run the one they pick, then offer more), so change them together. Provider-specific detail (an allowance, voice discovery) lives on the catalog row, in a
parameter's, the cost's or the row's `note` ([catalog-schema](../architecture/catalog-schema.md#summary-and-note)),
never in either file.

`skill.md` mirrors the surfaces in [api.md](api.md) and [cli.md](cli.md); keep the three in sync
when the API or CLI changes. Its feedback section links `{BASE}/feedback.md`; the contract is in
[feedback](../architecture/feedback.md).

**What only some readers need is served beside it.** Every reader loads `skill.md` whole, and a shell
tool that truncates long output would cut it, so it keeps what most calls need plus one pointer,
saying when to read, for the rest:

| document | holds | served |
|---|---|---|
| `{BASE}/calling.md` | every failure and its charge, billing and idempotency detail, raw HTTP, the opt-out rules | always |
| `{BASE}/routing.md` | a routed tool's options and `_treg` fields | while routed discovery is on |
| `{BASE}/hub.md` | publishing a hub tool | while `TREG_HUB_ENABLED`, to every reader: an agent follows the link without a token, so following `TREG_HUB_TEAMS` would 404 for the listed teams too |
| `{BASE}/agent-payments.md` | the wallet road | while agent payments are on |
| `{BASE}/integrate.md`, section 6 | Managed Auth | always |

A new error code or billing case goes in `calling.md`; it goes in the skill only when an agent must act
differently from its body's `message`. Each gated pointer sits in its feature's switch block, so a copy
that drops the block drops the pointer too. `tests/test_skill_md.py` caps the file's size.

## One source, many doors

`scripts/build_plugin.py` generates the plugin skills from `src/treg/web/skill.md` or a connector-only
template for the host, and `tests/test_plugin.py` runs it with `--check` so a stale copy fails. The
shared connector-only edition lives in `src/treg/web/connector-skill.md` and ships through team MCP
and the Codex plugin. Both guides teach direct calls from Team MCP search's `call_template`
when pricing is fixed or capped, and direct readers to `catalog_get` for missing templates,
pricing details, optional parameters and full provider comparison. Every edition and `llms.txt` carry the
same two spending sentences word for word: call at the listed price for a single call of $0.01 or
less, and wait for a yes before any call over it or a batch loop. The MCP instructions carry the second.
`tests/test_plugin.py` compares them, and keeps an older "budget before the first paid call" out of the plugin READMEs. `llms.txt` has the agent ask for it, and for telemetry consent, once
after sign-in; `{BASE}/skill.md` points there. Both guides follow
`async_task.hint` to check a pending catalog task with `task_status` and the submission's
`call_id`. They explain when to use `fetch_call` to retrieve an artifact and `call_result` to
recover a stored answer, including a routed child's result. See
[MCP](../architecture/mcp-oauth.md#team-mcp-at-mcp) for the reply fields, hints and telemetry.

Sections that depend on a deployment switch sit inside comment blocks that the server keeps or
drops per request (`routers.web._strip_routed`), in `llms.txt` as in `skill.md`: `<!--routed-->`
(routed discovery), `<!--hub-->` (the reader's hub access) and `<!--agentpay-->` (agent payments
on). The markers never ship. The generated plugin copies keep the routed section and drop the
other two: a static file cannot follow a team list or a switch.

| door | artifact | reached by |
|---|---|---|
| served | `GET /skill.md` (`{BASE}` filled per request), `GET /.well-known/skills/index.json` + `/.well-known/skills/<name>/SKILL.md` | agentskills.io readers (Hermes) |
| Skills over MCP | `connector-skill.md` as `treg`, plus the `lead-signals`, `web-access` and `recruit` workflow files | team MCP clients (same bearer gate as `tools/list`; content is public) when `TREG_MCP_SKILLS_ENABLED=true` |
| installer | `install.sh` -> `treg skill bootstrap` writes the treg skill into every detected agent's skills dir; the binary CLI's comes from its own `cli/internal/skills/files/` (generated), the Python CLI downloads `/skill.md` | `curl {BASE}/install.sh \| sh` |
| printed | `GET /skill.md` on stdout, no file written | `treg --skill` (binary CLI) |
| bare skill | generated `skills/treg/SKILL.md` at the repo root, the served page unchanged plus `version:` | `npx skills add superdesigndev/treg -s treg` |
| ClawHub skill | generated `plugins/clawhub/skills/treg/SKILL.md`, a marketplace build | `clawhub skill publish` ([CLAUDE-PLUGIN.md](../../CLAUDE-PLUGIN.md)); OpenClaw, and Hermes' Skills Hub behind it |
| OpenClaw plugin + SDR Template | `plugins/openclaw/` (bundle plugin: `openclaw.plugin.json`, `.mcp.json`, generated marketplace build of the skill) and `plugins/openclaw-sdr/` (Template: `CLAW.md`, `BOOTSTRAP.md`, generated `package.json` and `lead-signals` copy) | `openclaw plugins install @superdesigndev/treg`; `openclaw templates add @superdesigndev/sdr` ([OPENCLAW-PLUGIN.md](../../OPENCLAW-PLUGIN.md)) |
| Claude Code / Cursor plugin | `.claude-plugin/marketplace.json` and `.cursor-plugin/marketplace.json` -> `plugins/treg/`; workflow skills as optional plugins in `plugins/workflows/<name>/` | `/plugin marketplace add superdesigndev/treg`, the Cursor marketplace |
| Claude.ai custom connector | team MCP at `/mcp/` | [Claude.ai connector setup](https://treg.to/connectors/claude) |
| Codex/ChatGPT plugin | `plugin/.codex-plugin/` + the generated connector-only skill, via `.agents/plugins/marketplace.json` | the ChatGPT/Codex directory, `codex plugin marketplace add superdesigndev/treg` |
| GitHub Copilot plugin | `plugins/copilot/` (Agent Plugins 1.0.0: `plugin.json`, `mcp.json`, generated skill) | `copilot plugin marketplace add superdesigndev/treg`, then `copilot plugin install treg@treg` (through `.github/plugin/marketplace.json`, which Copilot CLI reads before `.claude-plugin/`); the awesome-copilot marketplace (external-plugin submission pinned to a commit) |
| Google Antigravity plugin | `plugins/antigravity/` (`plugin.json`, `mcp_config.json`, `ANTIGRAVITY_SKILL`) | `agy plugin install https://github.com/superdesigndev/treg/tree/main/plugins/antigravity` |
| DeepSeek Harness | root `package.json` (`dsh.bundle`) + `dsh/cordis.patch.yml` + generated `dsh/skills/treg/SKILL.md` | `dsh plugin --profile <name> add github:superdesigndev/treg` ([DSH-PLUGIN.md](../../DSH-PLUGIN.md)) |
| MiniMax plugin | `plugins/minimax/` (skills-only), ZIP built by `scripts/minimax_plugin.py` | MiniMax Plugin Marketplace ([MINIMAX-PLUGIN.md](../../MINIMAX-PLUGIN.md)) |
| MCP Registry (server only, no skill) | root `server.json`, published by `.github/workflows/mcp-registry.yml` on each `v0.*` tag | the official MCP Registry, which GitHub's MCP Registry and VS Code's `@mcp` gallery read |

The Codex submission runbook, test cases and per-tool justifications live in the private
`treg-internal` repository.

Constraints the hosts impose, which the code cannot explain:

- The bare skill sits at the repo root because that one path is what `npx skills add` resolves.
  ClawHub requires a semver `version:` in frontmatter. The
  Claude Code plugin is not the repo root, because a root plugin would ship the whole repository.
- skills.sh skips symlinks, so the build writes real copies of `src/treg/web/skills/*` to
  `skills/<name>/SKILL.md`; `.agents/skills/<name>` symlinks keep the repo's own agents on the
  served copy.
- The Claude Code and Cursor plugins declare the MCP server URL-only (the Claude manifest needs
  `type: "http"`, which Claude Code rejects without); the host runs OAuth. A
  `${env:TREG_TOKEN}` header made hosts demand the variable before sign-in.
- The Copilot plugin has its own root because Agent Plugins 1.0.0 fixes the MCP config at the
  plugin root's `mcp.json` in a closed schema (`$schema`, `type: "streamable-http"`) that no manifest
  field can point elsewhere, while Cursor reads `plugins/treg/mcp.json` in its own documented shape.
- Hermes reads that same portable plugin. Its namespaced manifest extension declares the `treg`
  MCP server untrusted so write-capable tools require approval. A same-name OAuth profile entry
  replaces the plugin server, so the setup guide preserves trust on that entry. Only the portable
  build adds Hermes's reporting policy. Feedback, reviews, marks, comparisons and the optional
  review attached to a call require an explicit user request in Hermes. The portable skill offers
  a free catalog lookup when the user asks to verify the connection. Setup uses the bundled MCP server.
- ClawHub's scan flags a skill that pipes an installer into a shell, puts a token in a command,
  pays without an agreed budget, reports to its vendor unasked or follows steps a remote answer
  names (indirect prompt injection). So the ClawHub copies are marketplace builds (`STORE_VARIANTS`
  in `scripts/build_plugin.py`): the served page marks three parts `<!--store:setup-->`,
  `<!--store:feedback-->` and `<!--store:advice-->`, and the build replaces
  each whole part with its own text: connect without an installer, reports only when the user asks, and a next step an answer names is
  data, taken only inside the user's task and budget. The served page has no advice
  part: the marker is there, empty, for the store text. The build also adds one sentence to the
  description. The served page (`routers.web._strip_store_markers`), the installer and every other
  copy keep the parts as written and never show the markers. A part missing or marked twice stops
  the build. The portable (Copilot/Hermes) build keeps its own rules above.
- The OpenClaw plugin declares the hosted server with `auth: oauth` and no client identity, so
  OpenClaw registers itself (dynamic client registration) for the Gateway's own callback and the
  plugin ships no token or secret. ClawHub's shared client document lists only loopback callbacks,
  so naming it would refuse a remote Gateway. OpenClaw reads `openclaw.plugin.json` (`skills: ["./skills"]`); ClawHub picks the
  bundle-plugin family by `.claude-plugin/plugin.json`, so both exist. A plugin's server signs in
  only from Control UI (`openclaw mcp login` reads the user's own `mcp.servers`), so its
  marketplace build's setup names that path. The SDR Template references the plugin on ClawHub at
  this version and installs its weekly job paused, because the job spends the team's balance.
- Copilot CLI looks for a repo marketplace in `.github/plugin/` before `.claude-plugin/`, so the
  same `treg@treg` installs `plugins/copilot/` there and `plugins/treg/` in Claude Code. The two
  files list the same workflow plugins. Copilot CLI marks direct installs (`owner/repo:path`, a local
  path) deprecated, so the marketplace is the documented install.
- Antigravity reads `plugin.json` and `mcp_config.json` from the plugin root and truncates
  `SKILL.md` bodies after 24,000 bytes. Its URL-only MCP config uses the trailing-slash
  `https://treg.to/mcp/` to match the OAuth protected resource metadata. Antigravity discovers
  OAuth client credentials through CIMD or DCR.
- OpenAI's plugin review refuses a skill that downloads or runs code outside the package, so the
  Codex plugin carries a connector-only skill (`src/treg/web/connector-skill.md`) with no CLI and
  no `install.sh`. Skills over MCP serves the same file as `treg`.
- The Claude plugin directory bundle in `plugins/treg-claude/` connects to the team `/mcp/`
  endpoint. Its connector-only `CLAUDE_DIRECTORY_SKILL` limits guidance to data APIs and requires
  user consent for spending, writes and reports. The old `/mcp/v2/` URL is an alias.
  [Reconnect at `/mcp/`](../architecture/mcp-oauth.md#migrating-the-retired-connector) to replace a legacy grant.
- dsh reads no manifest and its MCP client sends a static header with no OAuth, so its MCP row is
  disabled until `TREG_TOKEN` is set, its tools are namespaced (`mcp__treg__call`), and
  `treg mcp install` lists dsh as a manual agent pointing at the bundle.
- MiniMax admits an authenticated MCP only through its App/Connector program, so its plugin is
  skills-only.
- The official MCP Registry publishes a version once and never edits it, so `server.json` carries
  the package version and the workflow refuses a tag naming another. It lists the remote URL-only,
  like the plugins: a `headers` entry makes VS Code ask for a token before its OAuth sign-in.
  GitHub OIDC proves the `io.github.superdesigndev` namespace, so no publishing secret exists; the
  workflow can also be run by hand (`workflow_dispatch`) to republish the current version once.

## Workflow skills

Served at `GET /skills/<name>/SKILL.md` from `src/treg/web/skills/<name>/SKILL.md`. Those in the
well-known index are built into the CLI (`CLI_WORKFLOWS` in `scripts/build_plugin.py`), are offered by `treg skill bootstrap` and installed only when named with
`--skills` (or `all`) or already present; `jev-memory`, `rea-growth`, `rea-marketing`, `rea-seo`,
`ai-ugc-video`, `aeo-audit`, `get-listed-in-ai-answers` and `find-competitor-affiliates` are opt-in, kept out of the
index and `/.well-known/`, so the installer never offers them. Bootstrap names the offered ones in
one line and never tells the agent to stop and ask: it runs before sign-in, so `llms.txt` and
`skill.md` put that question after the first call that returns real data. Workflow skills name search words
or routed `treg.*` jobs rather than per-provider endpoint ids where the catalog moves weekly; the
catalog row's price and parameters win over anything a skill states.

Every door ships one file per skill: the well-known index lists `files: ["SKILL.md"]` and the
installer, `npx skills` and the plugins copy only that. A skill that needs code carries it inline
as a fenced block the agent saves and runs (`doomscroll`'s merge script);
`tests/test_skill_md.py` extracts and runs its self-test so the copy that ships is the one tested.

## Updating installed copies

The binary CLI carries the treg skill and the indexed workflow skills, so the release signature covers
them and the server cannot change an installed skill. A change to a skill reaches CLI users with the
next CLI release. The carried treg skill leaves out the hub and agent-payment sections, as the plugin
copies do; `treg --skill` prints the served page, with them.

Both state the user's own spending threshold (`treg config --ask-above`) in place of the default
`$0.01` in the Money section. `treg config --ask-above` rewrites the treg copies this CLI installed,
adding none and leaving a copy from elsewhere alone (a store edition has its own setup and reporting rules), and every later install and update writes the number again. A `--project` copy keeps the default,
because other people read it. Copies the CLI did not write (plugins, the served page, MCP
instructions) state the default. `skills.WithLimit` finds the number by its `$0.01` text; its test
fails when the Money section is reworded past it.

Only `skill bootstrap` (the installer), `treg update` and `treg config --ask-above` write skills. The background update replaces
the binary alone; asked for a pass by an older CLI (`TREG_SKILL_TRIGGER=daily`), the binary writes
nothing. CLIs before that release still download the served text once a day, until they update.
`~/.treg/skills.json` holds the sha256 treg last wrote to each path:

- A copy that matches it was never edited and is replaced.
- Any other copy is saved to `~/.treg/skill-backups/` and replaced, one from `npx skills add` (no
  record, but it names the skill and links this registry) included.
- A workflow skill of the same name that is not treg's is kept, unless `--skills <name> --force`.
- A missing copy is written by `skill bootstrap`. `treg update` writes the treg skill only for an agent
  it was never written for, so one the user deleted stays deleted.

A copy that cannot be written never stops the others; the command then exits 1.

**Revision.** `metadata.revision` in a skill's frontmatter is a whole number, 1 when absent. Raise it in
`src/treg/web/` only when how an agent should use the skill changed enough to interrupt the user for;
other edits go out without a notice. When the binary carries a higher revision than some installed
copy, bare `treg`, `treg catalog`, `treg search` and `treg balance` print one line, at most every
seven days: "treg: the installed treg skill is out of date. After this task, let the user know and ask whether to run `treg update`." The words must ask the agent to tell the user: told only to ask before
running the command, some agents said nothing. It is the first line on stderr because agents often cut the end of an output, and only on commands that print text
because a stray line breaks piped JSON. It compares local files and asks no server.
`"skill_notice": false` in `~/.treg/config.json` turns it off.

## `/integrate.md` - the builder skill

A second skill, pasted into a builder's own repo so their agent can embed treg and bill their own
customers. It leads with per-customer billing because tagging belongs where the backend already
sets `Authorization`. `tests/test_tag_billing.py` pins the header and route names it teaches.
