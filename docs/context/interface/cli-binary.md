---
title: The binary CLI (cli/, Go) - compatibility, releases, self-update and usage events
status: building
sources:
  - cli/.goreleaser.yaml
  - cli/cmd/treg/main.go
  - cli/internal/agents/agents.go
  - cli/internal/agents/jsonedit.go
  - cli/internal/agents/mcp.go
  - cli/internal/api/client.go
  - cli/internal/api/failure.go
  - cli/internal/api/failure_unix.go
  - cli/internal/api/failure_windows.go
  - cli/internal/api/proxy.go
  - cli/internal/api/proxy_darwin.go
  - cli/internal/api/proxy_other.go
  - cli/internal/api/proxy_parse.go
  - cli/internal/api/proxy_windows.go
  - cli/internal/api/url.go
  - cli/internal/api/view.go
  - cli/internal/app/app.go
  - cli/internal/buildinfo/buildinfo.go
  - cli/internal/commands/account.go
  - cli/internal/commands/args.go
  - cli/internal/commands/audit.go
  - cli/internal/commands/await.go
  - cli/internal/commands/balance.go
  - cli/internal/commands/call.go
  - cli/internal/commands/catalog.go
  - cli/internal/commands/connections.go
  - cli/internal/commands/dm.go
  - cli/internal/commands/env.go
  - cli/internal/commands/feedback.go
  - cli/internal/commands/ref.go
  - cli/internal/commands/feedback_get.go
  - cli/internal/commands/health.go
  - cli/internal/commands/help.go
  - cli/internal/commands/helpers.go
  - cli/internal/commands/home.go
  - cli/internal/commands/host.go
  - cli/internal/commands/invites.go
  - cli/internal/commands/mcp.go
  - cli/internal/commands/mediatype.go
  - cli/internal/commands/org.go
  - cli/internal/commands/resources.go
  - cli/internal/commands/review.go
  - cli/internal/commands/root.go
  - cli/internal/commands/secret.go
  - cli/internal/commands/skills.go
  - cli/internal/commands/tool.go
  - cli/internal/commands/topup.go
  - cli/internal/commands/update.go
  - cli/internal/commands/upload.go
  - cli/internal/commands/mark.go
  - cli/internal/commands/upload_clis.go
  - cli/internal/commands/upload_env.go
  - cli/internal/commands/upload_llm.go
  - cli/internal/commands/upload_skills.go
  - cli/internal/commands/usage.go
  - cli/internal/config/config.go
  - cli/internal/minisign/minisign.go
  - cli/internal/output/call.go
  - cli/internal/output/call_test.go
  - cli/internal/output/output.go
  - cli/internal/output/view.go
  - cli/internal/prompt/hidden_other.go
  - cli/internal/prompt/hidden_unix.go
  - cli/internal/prompt/prompt.go
  - cli/internal/prompt/termios_darwin.go
  - cli/internal/prompt/termios_linux.go
  - cli/internal/providers/catalog.json
  - cli/internal/providers/providers.go
  - cli/internal/ojson/ojson.go
  - cli/internal/session/proc_darwin.go
  - cli/internal/session/proc_linux.go
  - cli/internal/session/proc_other.go
  - cli/internal/session/session.go
  - cli/internal/skillscan/cliprofile.go
  - cli/internal/skillscan/skillscan.go
  - cli/internal/telemetry/lock_unix.go
  - cli/internal/telemetry/lock_windows.go
  - cli/internal/telemetry/telemetry.go
  - cli/internal/term/term.go
  - cli/internal/update/detach_unix.go
  - cli/internal/update/detach_windows.go
  - cli/internal/update/legacy.go
  - cli/internal/update/method.go
  - cli/internal/update/update.go
  - cli/scripts/check-beta.sh
  - cli/scripts/sign-release.sh
  - src/treg/application/cli_releases.py
  - src/treg/infra/github_releases.py
  - src/treg/infra/release_checksums.py
  - src/treg/routers/cli_client.py
  - src/treg/web/install-bin.sh
  - src/treg/web/install.ps1
  - tests/cli_go/cli_go_harness.py
  - tests/cli_go/cli_go_live.py
  - tests/cli_go/agent_sandbox.py
related:
  - interface/cli.md
  - interface/api.md
  - ops/deploy.md
---

# The binary CLI

`cli/` is a Go rewrite of `treg`, its own module, built into one static file per platform. The
Python CLI (`src/treg/cli.py`, [cli](cli.md)) stays the reference and is frozen: the binary prints
what it prints for the same registry answers, exits with the same statuses and reads and writes the
same files. It is not the default install yet: `/install.sh` installs the Python CLI and
`/install.sh?channel=beta` installs the binary. `TREG_CLI_BINARY_INSTALL_PERCENT` sends that share
of new installs (no working `treg` on the machine) to the binary instead, bucketed by `cksum` of the
`analytics-id` so a retry lands the same way. `TREG_CLI_BINARY_MIGRATE_PERCENT` does the same for
a run over a Python CLI (a `0.x` `treg --version`), which is what its `treg update` does; the binary
then removes the Python package (`update/legacy.go`). A run over the binary installs the binary
again, on the channel its config names, and never falls back to the Python CLI.

## Compatibility with the Python CLI

- **Connections.** The Go CLI adds `connections connect --connection-id`, `--add-account` and
  `dm list|reply`. Messaging resolves the selected connection to its named tool. The
  optional `--inbound` view is local to the CLI. The proxy continues to relay the provider response.

- **Config.** `config.Load` / `Save` read and write `config.json` in the Python layout (atomic
  write, `0600`, empty as `null`, a corrupt file reads as fresh, the legacy multi-org format
  migrates). Fields this version does not know are kept in their order, so a newer writer's
  additions survive; `channel`, `auto_update` and `skill_notice` are the binary's own. `admin_token`, the retired
  admin command's secret, is removed on save. `ad-link` beside it is the Python CLI's file too.
- **Sign-in (binary only).** The frozen Python CLI saves before its best-effort team lookup.
  The binary verifies `--token` with `/auth/me` and uses only the fresh credential or session
  throughout login. Email and GitHub select an explicit `--org` from `/orgs` before the active
  team and exchange the new session cookie for its Default key. A missing or inaccessible
  target leaves the saved login unchanged, including under `--source`. Only a successful empty
  list without a target saves a teamless credential.
- **Browser pairing (binary only).** Poll until the pairing expires (ten minutes by default),
  once a second for three minutes, then every three seconds. A token pinned to the approved
  team is ready to save. Refuse conflicting claims or an explicit `--org` for a different
  team. Legacy credentials still use `/auth/cli-token`, keeping the polled token on a 404.
- **Team selection (binary only).** `--org` and `TREG_ORG` select a team for one command.
  Check an Additional or Agent key's own team with `/auth/me` before acting, including before
  MCP installation. Keep a temporary Default key and canonical team slug in memory only.
  Account changes such as logout and team creation bypass that exchange. `org use` saves the
  canonical slug after a rename and `org ls` honors the registry's active marker. A disabled
  destination key leaves the old login intact whether the exchange returns 200 or 409.
  `TREG_TOKEN` never inherits the saved team. With it, `org use` refuses and `org create`
  leaves the local login alone. Explicit login still saves the newly authenticated identity.
- **Identity and refusals (binary only).** `whoami` trusts `/auth/me`, including an agent's
  team and role, consulting `/orgs` only for a missing team. A failed lookup never displays
  cached identity. `feedback`, `review` and `mark` keep a single JSON error line and add
  recovery advice for recognized key, SSO and suspension refusals.
- **Uploads and OAuth (binary only).** A registry 401 or 403 stops a batch immediately.
  Failed uploads exit 1 and are excluded from the registered items. Existing items skipped
  on conflict are not failures. Both OAuth connection paths stop polling on a 4xx except
  429, and retry pending responses and transient server errors.
- **Affiliate partner code (binary only).** `treg login --ref`, `treg org create --ref`, `TREG_REF`
  and the `ref` file beside the config (left by `install.sh --ref` or `install-bin.sh --ref`) exist
  only in the binary; the frozen Python CLI has none of them. `commands/ref.go` validates the code,
  the saved file wins over `TREG_REF` (an explicit `--ref` outranks an environment default), `treg org create` sends it as `ref` and removes the file once the team
  exists, a sign-in that lands in a team removes it, and the browser sign-in carries it as `&ref=`.
  `tests/cli_go` checks it against the binary alone.
- **Daily free filter (binary only).** `treg catalog search --free [words]` sends `free=1` instead of
  the agent engine; the frozen Python CLI has no filter. The marks themselves are the registry's
  text, so the binary prints them at any version; the Python CLI renders search and get from the
  JSON and shows `daily_free` only under `--json`.
- **GitHub device sign-in (binary only).** `treg login --github [--source NAME]` exists only in the
  binary; it prints GitHub's code, opens `github.com/login/device` and polls at GitHub's interval.
  With `--source`, a person still without a team gets a first one, named after their email, or "My
  team" when the registry refuses that name as reserved: the tool that started the sign-in copies
  the saved token, and a token without a team cannot call.
- **Requests.** `api/url.go` reproduces httpx's encoding, the only one the registry and every
  upstream behind `/call/` have seen: dot segments resolved after the path joins the base URL,
  existing `%XX` kept, everything outside httpx's `PATH_SAFE` percent-encoded; the query is
  urlencode over ordered pairs. Headers are the Python CLI's; `User-Agent` is
  `treg/<version> (<os>/<arch>)` (no server code reads the CLI's UA). `TREG_URL` applies to every
  request, the login, MCP and telemetry ones included. The proxy is httpx's: the `*_proxy`
  environment variables when any is set, else the macOS or Windows system proxy with its
  exceptions (`api/proxy.go`); a loopback host is never proxied.
- **Output.** stdout carries the answer and treg's lines go to stderr, as in [cli](cli.md). In text
  a refusal goes to stderr too, whoever decided it (the Python CLI printed the registry's on
  stdout). Two exceptions keep it on stdout: `call`, whose body is the provider's answer whatever
  its status, and `feedback`, `review` and `mark`, which always answer in JSON. Under
  `--json` stdout is one JSON value, on failure as on success: the registry's refusal as sent, or
  for one the CLI decided (`output.Refuse`) `{"detail": {"code", "error", "hint"}}` with `code`
  `usage_error`, `unreachable` or `command_failed`. stderr then holds only a note for a person (the
  large-answer hint, a byte-order mark taken off `--data`) or what followed an answer already
  printed, so a caller reads stdout and the exit status, never whether stderr is empty. A JSON
  body is re-indented by two spaces like the Python CLI's, but strings and numbers keep the
  upstream's spelling (the Python CLI escapes non-ASCII as `\uXXXX` and normalizes numbers): the
  parsed values are equal, the bytes are not. treg's own lines use a plain dash where the Python
  CLI wrote an em dash, quote a value as Go does (`"x"`, not Python's `'x'`), name a file it cannot
  read, or a request that got no answer, with the system's reason (`connection refused`, `timed
  out`) rather than Python's errno text or httpx's exception name, write an amount
  (`output.USD`) with cents from a dollar up and every micro-dollar under one, and print nothing (or `-`) where the Python CLI printed an absent value as `None`.
- **Call guidance.** `output.ShowCall` preserves the provider body and normal diagnostics.
  A classified miss adds a no-match line. A routed alternative suggests automatic fallback on a
  miss or provider failure and is a pointer for next time on other successes. The JSON envelope
  carries `_treg.result_state` and `_treg.routed_alternative`, including on failure. The Go output
  tests and the call parity suite check both forms.
  The Go CLI also reports early stops on a 200 free route on stderr. Its outer `--json` envelope
  adds `_treg.route_stopped` and reports positive `retry_after_seconds` from a stopped route or
  `Retry-After` on any 429 or 503. The frozen Python CLI reports waits only for saturation.
  For `sf1_` failures the binary keeps the support ID, omits the call history pointer and skips
  the skill hint for refusals about the free offer.
- **Views.** Bare `treg`, `catalog`, `balance` and `feedback get` send `X-Treg-View: 1` and print
  the registry's `text`; `--json` prints its `data` ([api](api.md), "Views"). A registry without
  views gets its JSON printed and one stderr line saying so. Catalog search sends
  `X-Treg-Catalog-Output` (`text` or `json`) to distinguish which half it will print, and under
  `--json` without `--full` (binary only) `X-Treg-Catalog-Rows: brief`. The client prints only what the
  registry cannot know: the `treg:` line (version and path) and a `registry:` line off treg.to.
  The `balance` view prints `signup_credit_note` when the registry sends it (an owner whose account
  was left without signup credit, on a team with nothing to spend); the frozen Python CLI builds its own text
  and shows that member only under `--json`.
- **`call --await`** follows the registry's task (`/tasks/{call_id}`, [tasks](../architecture/tasks.md))
  and never reads `X-Treg-Async` itself; a registry without the task endpoint gets exit 1 naming it and the registry release that has it.
- **Bodies and files.** JSON is `encoding/json/v2`, and `internal/ojson` the values whose member
  order matters, numbers kept as written: a request body is compact, a file the CLI writes or a
  value it prints is indented by two spaces, both UTF-8 with nothing escaped for HTML. They are not
  the Python CLI's bytes (its `", "` and `": "`, `\uXXXX` escapes and float `repr`); the parity
  suite compares the parsed values. `call --data` is sent as written, so its archive key does not
  depend on either CLI. A text file the CLI reads (`secret add --file`, `--env-file`, a skill's
  secret file) loses a byte-order mark and is converted from UTF-16 behind one, as Windows
  PowerShell 5.1 writes them; any other text that is not UTF-8 is refused. A skill's `treg.json`
  secret `file:` must stay inside the skill folder after symlinks resolve, as in the Python CLI
  (`skillscan.ResolveSecretPath`, `ErrSecretPath`); a path outside is a gap and is never read. A JSON argument that does not parse is refused in the decoder's words. A number argument is what Go's
  `strconv` reads: no surrounding spaces, no underscores in an integer, no negative count, where the
  Python CLI took whatever `int()` and `float()` take. A path is named as it was given, not
  normalized.
  `treg host` takes the media type from the extension: its own table for the image, audio and video
  formats vendors fetch, else the system's (`mime.TypeByExtension`).
- **Agent key rotation (`org agent-new`).** Omitted settings take the registry defaults on creation and
  stay unchanged on rotation. The frozen Python CLI always sends a role, daily call cap, local-run
  setting and tool access. Without a tool flag, the binary omits `tool_access` on Enter or when
  there is no terminal. Choosing all tools sends `null`, choosing none sends `[]`, and
  cancelling stops the command before it creates or rotates a key.
- **Prompts.** A command asks only where the Python CLI asks, and only a person at a terminal
  (`internal/prompt`): the tool-access checklist of `org agent-new`, a pasted key read without echo
  from the controlling terminal, the auto top-up consent. Without a terminal a pasted-key connect
  needs `--key-stdin` and the consent is no, even for a `y` piped in. No command reads an agent's
  idle pipe.
- **Settings only the binary has.** `treg config --ask-above <usd>` saves the price above which the
  agent asks before a call (`ask_above_usd`; bare `treg` prints it) and writes it into the installed
  treg skill ([skill](skill.md), "Updating installed copies"), and `--telemetry on|off` the
  consent. `treg config` shows `null` for one the user has not answered. The threshold is guidance the
  agent follows, not a limit: nothing in the CLI or server refuses a call over it.
- **Commands only the binary has.** `treg mark` and `treg review --rows`
  ([feedback](../architecture/feedback.md), "Call marks" and "Call reviews"). The binary sends
  `X-Treg-Hints: review,mark,feedback`. It prints the registry's `X-Treg-Hint-Text` when sent
  (under `--json`, `_treg.hint_text`) and uses built-in review and feedback lines otherwise.
  The frozen Python CLI sends no declaration and prints its own review and feedback lines.
- **`treg --skill` (binary only)** prints the registry's current `/skill.md` and writes nothing, for an
  agent with no copy or an old one: an installed copy changes only through the installer, `treg update`
  or `skill bootstrap`. It sends the key and team, so the page has the sections that team sees, and under `--json` prints
  `{"skill": <text>}`. The binary itself prints the lines that name it, never the registry, whose text
  also reaches CLIs without the flag: bare `treg`, `--help`, every usage error, and a call treg refused
  as a 400, 404 or 422. Other refusals say what to do in their body, and a provider's error is not
  treg's to explain. `normalize` drops those lines from the parity comparison.
- **`treg search` (binary only)** is `treg catalog search`, for agents that guess the short form. It is
  left out of `--help`, `USAGE.md` and the skill on purpose, so treg teaches one spelling. Its usage event
  is `catalog_search` with `alias: search`.
- **Crashes.** Where the Python CLI dies with a traceback (a `--file` that does not exist), the
  binary prints the exception's last line and exits 1.
- **Parity suite.** `tests/cli_go` runs both CLIs against a fake registry (canned status, headers
  and body) and a live one (`python -m treg` on a fresh sqlite database, a signed-up team, an echo
  upstream registered as its own tool) and compares exit status, stdout, stderr, config writes and
  the request each sent, JSON as parsed values; prompts run on a pseudo-terminal that is each CLI's
  controlling terminal, answered key by key. It runs with `TREG_GO_BIN` (or `TREG_GO_BUILD=1`); the
  `cli-go` CI job runs it, and Go's vet and unit tests on Linux, macOS and Windows, and the
  `modernize` analyzer, so code is written in the idioms `go.mod`'s Go version allows.

## Commands that write outside treg

`skill bootstrap|ls|install`, `mcp install|grants|use-team`, `scan`, `upload` and the hidden
`import` write into coding agents' directories and configs, so their parity covers files too:
`tests/cli_go/agent_sandbox.py` runs both CLIs in a fresh HOME with fake agent installs and a PATH
whose `claude` records its arguments, and compares every file left in HOME, modes included.

- **Same content.** `internal/ojson` reads JSON keeping member order (a repeated key keeps its
  first place and last value, a string that is not UTF-8 is read with replacement characters), so
  a file the CLI edits, an agent's MCP config, `skills.json` or a skill's `treg.json`, keeps its
  owner's order and holds the same values whichever CLI wrote it; files are read with universal
  newlines.
- **Where agents live.** `internal/agents` holds both tables: each agent's skill directories
  (honouring `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `XDG_CONFIG_HOME`) and the MCP writers. Every path
  is under the home directory, which is `%USERPROFILE%` on Windows.
- **Skill bootstrap differs on purpose** from the frozen Python CLI, so `test_skill_sync.py` runs the
  binary alone: it installs the skills it carries, where the Python one downloads them, stops at the
  first folder it cannot write and exits 0 for a skill it could not find.
- **CLI scan installed counts.** The Go CLI counts only CLIs actually on PATH as installed. The
  frozen Python CLI counts unsupported CLIs (like `az`) as installed even when their binary is
  absent, because it returns `unsupported` before checking installation. The parity suite
  normalizes these counts away.
- **MCP.** The server written is `<registry>/mcp/`, the registry this CLI talks to (`TREG_URL`
  included, where the Python CLI wrote the configured base URL). By default no entry holds the key,
  which is the Python CLI's behaviour and here `--with-token`'s; the parity suite compares those two.
  Claude Code's entry then names this binary, by the path that survives an upgrade: the `treg` on PATH
  when it is this binary, never a versioned package path or an installer's staged copy
  ([why](../architecture/mcp-oauth.md#two-ways-to-authenticate-oauth-or-a-header)). Files
  holding a token are replaced atomically and are `0600` from the first byte. Codex's table is cut
  and appended as text, as the Python CLI does, and must parse before it lands. In an existing JSON
  config (Cursor, opencode, Copilot) the binary rewrites only its own entry's bytes, in the file's
  indentation and line endings, and keeps an entry's headers when one names a value from the agent's
  environment (`{env:X}`, `${...}`) unless `--oauth`, so a user's token reference is never replaced
  with the token.
  The frozen Python CLI rewrites the whole file and writes the token; both hold the same values
  otherwise, which is what the parity suite compares.
- **GitHub Copilot** is an MCP target of the binary only. Its user file is
  `$COPILOT_HOME/mcp-config.json` (`~/.copilot/mcp-config.json` when unset; `COPILOT_HOME` replaces
  the directory), read by Copilot CLI and by Copilot in VS Code alike. The entry sits under
  `mcpServers` as `type: "http"`, `url`, `headers` and `tools: ["*"]`, merged like Cursor's, the header
  present only under `--with-token`. It is written when that directory exists or `copilot` is on PATH. The
  frozen Python CLI does not write it; `test_mcp_install_writes_github_copilot_go` holds the difference.
- **Copilot as a runtime** is named by the binary only. Copilot CLI sets `COPILOT_CLI=1` and
  `COPILOT_AGENT_SESSION_ID` on the shell its tool runs, under a process named `copilot`;
  VS Code sets `COPILOT_AGENT=1` only on the hidden terminals its Copilot agent runs, whose
  ancestors name no agent. So `X-Treg-Client` is `copilot-cli` or `copilot-vscode`, and the session
  label follows: the `copilot` process, or VS Code's mark when no nearer agent is on the tree. The
  frozen Python CLI sends `cli` for both; `test_only_the_binary_names_copilot` holds the difference.
- **`skill install <name>`** also installs one of the workflow skills the binary carries (what
  `skill bootstrap --skills` installs) when the team has no skill of that name; the
  Python CLI refused it as "no skill named ... in this org", which was most `skill install`
  failures, agents asking for `lead-signals` and the like.
- **Provider catalog.** `internal/providers/catalog.json` is the Python CLI's `providers.CATALOG`
  at its `CATALOG_VERSION`, the floor when the registry's `/providers.json` is older or
  unreachable; a test keeps the two equal and prints the regeneration command. The cache is keyed
  by the registry actually used.
- **Prompts.** The checkbox and the credential prompts run only on a terminal, as in the Python
  CLI. Where the Python CLI read stdin regardless (`upload clis --add` without `--env` or
  `--base-url`, the `--llm` confirmations), the binary does not read an idle pipe: `--add` refuses
  and names the flags, and each LLM suggestion is declined as on end of input.

## Releases and channels

- A release is a tag: `v1.2.3` for stable, `v1.3.0-beta.1` for beta. Pushing it runs the `CLI
  release` workflow (behind the `cli-release` environment's reviewers), and GoReleaser
  (`cli/.goreleaser.yaml`) builds six targets into `treg_<version>_<os>_<arch>.tar.gz` (`.zip` on
  Windows), writes `SHA256SUMS`, signs it with minisign and verifies the signature with
  `TREG_UPDATE_KEY` (`cli/scripts/sign-release.sh`) before it publishes the GitHub release, a
  pre-release when the version has one. A build without `TREG_UPDATE_KEY`, the public key compiled
  into each binary, is refused: it could never verify, and so never apply, an update. The
  repository's 0.x tags are the registry package's own releases; nothing here reads them, and
  versions compare as semantic versions (a pre-release before its release).
- The release then calls `CLI mirror` (`.github/workflows/cli-mirror.yml`), which downloads the
  published files, checks them against `SHA256SUMS` and copies them to an S3-compatible bucket under
  `cli/<tag>/` (the `cli-mirror` environment holds the bucket; without one it uploads nothing). Run
  by hand with a tag, it copies a release published before the mirror. The copy is a second source,
  not a second authority: `SHA256SUMS.minisig` proves the files wherever they come from.
- `GET /cli/latest?channel=&os=&arch=` (`routers/cli_client.py`, deciding in
  `application/cli_releases.py`, the GitHub lookup in `infra/github_releases.py`) names the release
  a CLI on that channel and platform runs: `TREG_CLI_STABLE_VERSION` for stable, `TREG_CLI_BETA_VERSION` for beta
  (beta falls back to stable; either may name a pre-release), else the newest GitHub release of `cli_release_repo` tagged
  `v<version>` from 1.0.0 up. A 0.x
  value names a Python CLI release and never an archive. Download URLs come from
  `TREG_CLI_DOWNLOAD_BASE_URL`; when `TREG_CLI_MIRROR_BASE_URL` is set and the registry can read the
  release's own `SHA256SUMS` (`infra/release_checksums.py`, kept for the process, a failure retried
  after a minute), the answer also names the archive's `sha256` and the mirror's files
  (`mirror_url`, `mirror_checksums_url`, `mirror_signature_url`), which a client tries when the
  first source fails. Without that sum there is no mirror: an installer cannot check a signature,
  so it takes nothing from the mirror on the mirror's word. On a channel the operator names, publishing a release moves no
  one and a bad release is held back without a new one; a channel left to GitHub moves with it. `GET /cli/latest/<os>-<arch>[?channel=beta]` is
  the same answer as a redirect to the archive, a download link that never changes.
- `install-bin.sh` runs as `sh -c` with no arguments, because every older `treg update` runs the
  served installer that way. It runs the binary with `TREG_NO_AUTO_UPDATE`: a Python `treg update`
  imports from its own package as it exits, so the binary removes that package on the next command,
  not during the install. `install.sh` runs it with `--channel stable` and its own `--token` and
  `--skills` for a new install in the binary's share, falling back to the Python CLI when it does not
  finish, and when its Python install fails on a machine with no working `treg`. It reads `/cli/latest`, checks the archive against the answer's `sha256`, or
  without one the release's `SHA256SUMS` (a shell has no signature tool; the binary verifies
  signatures on update), gives up a transfer that stalls, and when the first source fails or does
  not match takes only the mirror's archive, checked against that `sha256`, installs into
  `~/.local/bin` by same-directory copy and rename, installs the Windows binary from Git Bash, tells
  a stable-channel Homebrew user to `brew upgrade treg` instead of installing a second copy, prints
  the exact PATH line when the directory is not on PATH, records the channel, bootstraps the skill
  and signs in with `--code` (a one-time setup code, [api](api.md)) or `TREG_TOKEN`; with a code a
  Homebrew copy is signed in too. With a code `install.sh` tries the binary whatever
  its share, because the Python CLI cannot use one; the fallback to Python then asks for `treg login`. `install.ps1` reads the code from `TREG_SETUP_CODE`, does the rest the same in PowerShell and adds the directory
  to the user PATH.

## Self-update

`update.Latest` asks the registry's `/cli/latest`, and GitHub only when the registry is older than
that route (FastAPI's `Not Found`); any other failure fails the check, retried the next day, so a
channel the operator holds is never moved by a registry outage. `update.Install` takes only the
archive named for the answer's version and this platform, fetches `SHA256SUMS` and its signature,
verifies the signature with the key built into the binary (`internal/minisign`), checks the
archive's sum, extracts the binary and renames it over the running one (Windows renames the
running file to `.old`; the next run removes it). The signed `SHA256SUMS` names each archive by
version and platform, so no answer can pass off an older release or another platform's. When the
first source fails to download (each file has five minutes) or verify, it does the same from the
answer's mirror, if any. `treg
update [--channel stable|beta]` does it in the foreground, then installs the skills the new binary
carries ([skill](skill.md), "Updating installed copies"); a Homebrew or npm install is told its
package manager's command and gets the skills of the binary it has. Switching channels installs that channel's release even when it is
older, so leaving the beta returns to stable. A channel with no release yet (stable, during the
beta) is not a failure: the switch is kept, the binary stays as it is, and it takes the channel's
first release newer than itself.

A release build the installer placed also updates itself: at most once a day a command starts a
detached `treg __update` and never waits for it. That process removes the Python CLI's uv or pipx
package once, and only when the `treg` on PATH is this binary: their uninstallers delete the
`treg` entry point, now this binary's path, so a copy is put back the moment it goes, while a
binary run from anywhere else (an archive unpacked in Downloads) would leave no `treg` at all.
Until that removal has run, a command starts the process once a minute rather than once a day, so
a burst of commands right after an install starts one. It
then installs a newer release, if there is one, never touches an agent's skill, leaves its outcome in `update-state.json` and records it as
`cli_update_completed` (below). `TREG_NO_AUTO_UPDATE` or
`"auto_update": false` turn the background update off. `"skill_notice": false` turns off the notice
that a newer skill is ready.

## Usage events

The binary records the Python CLI's `cli_command_completed` (same vocabulary and opt-outs, [cli](cli.md)
"CLI usage data"; the command name is the Python handler's, so one command keeps one name)
plus `arch` and `channel`. A `usage_error` also names the command it happened in (`in_command`) and
a word it refused as a subcommand: a Python CLI command this binary lacks, or a program
`treg <program>` runs there, as that command's name from the fixed table in `app.go`
(`missing_command`); any other word only when it is lowercase letters and hyphens, at most 24
(`unknown_command`), so a path, key or email is never sent. A command without subcommands refuses an
extra argument with the same message, so its usage errors name no word. Option names count only
where they stand alone, so a subcommand list such as `agent-new` is not read as `-n`. A request
that got no answer notes why in `error` (`api.FailureKind`: `timeout`, `dns`, `proxy`,
`connection_refused`, `connection_reset`, `connection_closed`, `certificate`, `tls`, `other`),
and a `call` that failed with neither an answer nor such a note stopped at its own arguments,
`bad_input`.

Each background update records `cli_update_completed`: its `outcome` (`updated`, `up_to_date`,
`failed`, `no_release`, `check_failed`), `from_version` and `to_version`, for a failure the step
(`reason`, an `update.Failure` step), and the download fields the installers send (`source`,
`detail`, `mirror_detail`, `seconds`); a failed check's `detail` is its `FailureKind` or
`http_<status>`. The process sends nothing itself: the event waits in the queue for the next
command.

Each pass over the agents' skill folders records `cli_skills_synced`: what started it (`trigger`:
`install` or `update`; `daily` from CLIs that still refreshed skills in the background), its `outcome` (`ok`, `partial`, `failed`) and first failure's
`reason`, the public names of the skills present (`skills`) and how many copies were `installed`,
`updated`, `current`, `kept`, `backed_up` and `failed`. No path is sent. A command that printed the
newer-skill notice carries `skill_notice: shown`.

Nothing below happens until the user agreed ([cli](cli.md)). While telemetry is off a command deletes
any queued events, so none recorded before the answer is ever sent; `treg config --telemetry off` also
deletes `analytics-id`.

At the end of a command the event is appended to `telemetry-queue.jsonl` beside the config; a later
command sends the queue to its registry's `/cli/events` on a goroutine while it works, through the
command's own connection pool (one per process, `api.Transport`), so no command waits on analytics
and none is lost to a process that exits first. One process sends at a time, under a lock on
`telemetry.lock` the operating system drops when its holder exits, so no two senders read one
event. The sender takes the queue by renaming it, keeps what it could not send in
`telemetry-pending.jsonl` for the next sender, and drops events for a registry without the relay.
Every read stops at the queue's limit (256 KiB), so a relay that stays unreachable costs that much
disk and memory, never more. Each event carries a uuid, so PostHog drops a resend. The per-sender
claim files of earlier releases (`telemetry-*.sending`) are deleted unread, and
`cli_telemetry_cleanup` records how many there were (`files`), their size (`bytes`) and the queue's
(`queue_bytes`).

`POST /cli/events` takes no token: each event's properties are checked against a fixed vocabulary
and anything else is dropped, the caller's address is never forwarded (`$geoip_disable`), each
address has an in-memory window, and a well-formed batch is always a 204. A session's first successful
`call` command is relayed in full, so every session that reached a working call shows one; later
successful calls are relayed at `TREG_CLI_CALL_EVENT_SAMPLE_PERCENT` (default 10), every other
`cli_command_completed` in full, each with its `sample_weight`. A registry without a
PostHog key drops them, so a self-hosted CLI reports nowhere else. `install-bin.sh` and
`install.ps1` send `cli_install_step` the same way (`started`, then `installed` or `failed` with a
reason), under the same consent, so a first install reports nothing. Each says where the archive came from (`source`: `primary` or
`mirror`) and, when the first source failed, why (`detail`: curl's exit code as `curl_<n>`; in
PowerShell the HTTP status as `http_<n>`, `stalled`, `timeout`, or in snake case the socket error,
else Windows PowerShell's WebException status or PowerShell 7's HttpRequestError; for a mismatch
what the file holds, such as `got_html`), after how many `seconds`, and
the mirror's `mirror_detail` when it failed too; `reason` stays the first source's. A failure after
the download has its own reason: `archive`, `install_dir`, `install_command`, `run`.
