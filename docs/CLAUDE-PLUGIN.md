# The Claude Code plugin, and where it gets listed

treg is a Claude Code plugin served from this repo as its own marketplace, live on merge:

```
/plugin marketplace add superdesigndev/treg
/plugin install treg@treg
```

Then `/mcp`, pick `plugin:treg:treg`, and Authenticate. Every plugin variant, its layout and the
host constraints behind it are in [docs/context/interface/skill.md](context/interface/skill.md).
The plugin path never asks an agent to run a downloaded script, which Claude Code's auto mode
blocks by default.

The marketplace `source` must stay `./plugins/treg`: `./` would make the repo root the plugin and
ship the whole repository. Never edit a generated `SKILL.md`; change `src/treg/web/skill.md` and
run `uv run python scripts/build_plugin.py` (`--check` is also a test). Bump `version` in
`pyproject.toml` and every manifest together (`test_plugin_version_tracks_the_package`).

## Skills from the team MCP connection

With `TREG_MCP_SKILLS_ENABLED=true`, a client that supports Skills over MCP can discover
`treg`, `lead-signals`, `web-access` and `recruit` on its team `/mcp/` connection (the same
bearer gate as `tools/list`; skill Markdown is public). The server sends each skill's Markdown
when the client reads it.
See [MCP authentication and capabilities](context/architecture/mcp-oauth.md#skills-over-mcp).

## Claude.ai custom connector

In Claude.ai, add `https://treg.to/mcp/` as a custom connector and sign in to Treg with OAuth.
See the [Claude.ai setup guide](https://treg.to/connectors/claude).

The Claude plugin directory bundle in `plugins/treg-claude/` also connects to `/mcp/`. Its
connector-only skill comes from `CLAUDE_DIRECTORY_SKILL` in `scripts/build_plugin.py` and focuses
on data APIs.

The old `/mcp/v2/` URL is an alias. Reconnect at `/mcp/` to replace the old OAuth grant, verify
the selected team with `balance` and use `call` with the arguments previously passed to
`catalog_call_read` or `catalog_call_write`.

## Listing runbook

Self-serve listings first, review queues last.

### ClawHub (clawhub.ai)

`https://clawhub.ai/submit` 404s; publish through the npm CLI (`npm i -g clawhub`, `clawhub login`):

```bash
clawhub skill publish "$PWD/plugins/clawhub/skills/treg" --owner superdesigndev \
  --slug treg --name "treg" --version <version> --changelog "..." \
  --topics "api,seo,enrichment,scraping,image-generation" \
  --source-repo superdesigndev/treg --source-commit "$(git rev-parse HEAD)" \
  --source-ref main --source-path plugins/clawhub/skills/treg \
  --dry-run                       # drop --dry-run to publish for real
clawhub scan --slug treg --version <version> --update    # completes publication; can take a while
```

- **Publishing is two phases, and the second is undocumented.** `skill publish` only submits: the
  version sits at `pending.publication`, hidden everywhere, until `scan --update` attaches a scan.
  `skill publish` has no `--wait` and no progress endpoint. Check
  `GET https://clawhub.ai/api/v1/skills/treg/moderation` (bearer `clawhub token`):
  `legacyReason` moves from `pending.publication` to `scanner.llm.review`.
- **Publish the marketplace build**, `plugins/clawhub/skills/treg/`, not the bare `skills/treg/`.
  ClawHub scans the skill and rates an installer piped to a shell, a token in a command and paid
  calls without a budget as high risk. The marketplace build has no installer or token. Its money rule is
  every edition's: calls of $0.01 or less go ahead, so check that rating after publishing
  ([skill.md fragment](context/interface/skill.md)).
- **Pass an absolute path.** Paths resolve against `--workdir` + `--dir` (default `skills`), so a
  relative path is looked up under `skills/`.
- `--owner superdesigndev` publishes as the organization; a publisher or admin member of it can.
- Fill the `--source-*` flags: they are the only provenance signal on the listing.
- `--categories` takes slugs the public API does not enumerate; use free-form `--topics`. ClawHub
  accepts at most five topics and refuses the whole publish (HTTP 400) past that.
- Moderation is what hides a skill (only `isMalwareBlocked` hard-blocks). The `clawscan` rating is
  an advisory on the listing and does not change visibility.
- ClawHub forces MIT-0 on every skill. Licensing the `SKILL.md` prose permissively is deliberate;
  it says nothing about the server code's licence.
- After publishing, install it back into a scratch dir and confirm the delivered `SKILL.md` is
  byte-identical to `plugins/clawhub/skills/treg/SKILL.md`. ClawHub feeds Hermes' Skills Hub at `community` trust.

### Skill Store and skills.sh

Do not open a PR against `aiskillstore/marketplace` (its README says such PRs are closed). Submit
`https://github.com/superdesigndev/treg/tree/main/skills/treg` at <https://skillstore.io/submit>;
its audit is report-only. It is one of Hermes' `KNOWN_MARKETPLACES`.

Every published `npx skills` line must carry `-s treg`: the bare form offers every repo skill
without `metadata.internal: true`, and `skills.sh.json` does not prevent that.

### anthropics/claude-plugins-official

Submit at <https://claude.ai/settings/plugins/submit>; it is a review queue. Entries use
`git-subdir` with a pinned `ref` and `sha`, so tag a release (`claude plugin tag` creates
`treg--v{version}` and checks `plugin.json` against the marketplace entry) and give them the tag.

## Before you submit anywhere

- `uv run --frozen python -m pytest tests/test_plugin.py tests/test_skill_md.py -q`
- `claude plugin validate .` catches shape errors the JSON schema does not.
- Install from a scratch clone (`claude plugin marketplace add <clone>`, `claude plugin install
  treg@treg`). `claude plugin details` counts a server Claude Code later rejects; `claude mcp list`
  must show `plugin:treg:treg` as HTTP, needing authentication.
- The listing copy must not overstate provider choice (AGENTS.md non-negotiable 4); a store
  listing is much harder to correct than the landing page.
