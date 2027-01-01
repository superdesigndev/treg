# The OpenClaw plugin and Templates

ClawHub packages under the `@superdesigndev` org:

| Package | Folder | Family | What a user gets |
|---|---|---|---|
| `@superdesigndev/treg` | `plugins/openclaw/` | bundle plugin | treg's MCP server (OAuth) and a marketplace build of the treg skill |
| `@superdesigndev/sdr` | `plugins/openclaw-sdr/` | Template | an SDR agent: the plugin, the `lead-signals` skill, a first-run ICP setup and a weekly job that starts paused |
| `treg-<job>` (13) | `plugins/openclaw-templates/<name>/` | Template | one agent per treg demo page (local leads, company research, reviews, recruiting and more); each names its page in `homepage` |

`scripts/build_plugin.py` generates the plugin's skill and manifests and the Template's
`package.json` and skill copy; never edit them by hand. The Template's `CLAW.md`, `BOOTSTRAP.md`,
`workspace/` and both READMEs are hand-written. Both packages carry `OPENCLAW_VERSION` from
`scripts/build_plugin.py`, not the CLI version: ClawHub never takes a version twice, and a fix here
ships without a CLI release. Bump it to republish, and the Template's `CLAW.md` plugin `version`
with it (`test_the_sdr_template_needs_the_published_plugin_and_starts_paused`).

The collection in `plugins/openclaw-templates/` is hand-written and versions each Template on its own
(`package.json`). Each `CLAW.md` pins the plugin at the same version
(`test_every_collection_template_needs_the_published_plugin_and_starts_paused`): a plugin bump
moves every pin, and each changed Template needs its own version bump to republish.

Run `clawhub package validate` with `--out <elsewhere>`: without it the report lands in
`plugins/openclaw/reports/` and the next publish ships it.

## How sign-in works

The plugin's server entry carries `auth: oauth` and no client identity, so OpenClaw registers
itself with treg's authorization server (dynamic client registration) for the Gateway's own callback,
and the package holds no token and no client secret. It does not name ClawHub's shared client
document, `https://clawhub.ai/oauth/clients/openclaw.json`: that document lists only the loopback
callbacks on the default port, so a Gateway reached through Tailscale or on another port is refused
at sign-in. On treg's consent screen the client shows as "OpenClaw MCP" with the self-registered
warning and the callback host. The user signs in
from Control UI: Settings, Plugins, treg, **Sign in**, then picks the team on treg's consent screen.
`openclaw mcp login|probe|doctor` see only `mcp.servers` entries in the user's config, never a
plugin's server, so they are not a way to connect this plugin.

## Test locally

OpenClaw needs Node 24.16 or later. Keep its state out of your home directory:

```bash
export OPENCLAW_HOME=/tmp/oc OPENCLAW_STATE_DIR=/tmp/oc/state OPENCLAW_CONFIG_PATH=/tmp/oc/openclaw.json
openclaw plugins install "$PWD/plugins/openclaw" --force --accept-capabilities
openclaw gateway --allow-unconfigured --auth token --token <random> --bind loopback --port 18789
```

Open `http://127.0.0.1:18789/settings/plugins/treg` and **Sign in**. The page shows **Connected**.
An agent turn proves a tool call; with Claude Code installed, set
`agents.defaults.models["anthropic/*"].agentRuntime.id` to `claude-cli` in the config, then
`OPENCLAW_GATEWAY_TOKEN=<random> openclaw agent --agent main --message "call treg catalog_get for treg.web.search"`.

Template: `openclaw templates validate plugins/openclaw-sdr`, then `openclaw templates dev` and
`openclaw templates add plugins/openclaw-sdr --dry-run --json` (Settings, Labs, Templates on, or
`gateway.controlUi.experimental.templates: true`). Until the plugin is on ClawHub the plan reports
`package_not_found` for it; nothing else should block.

## Publish

The plugin first, because the Template resolves it on ClawHub:

```bash
clawhub package validate plugins/openclaw --out /tmp/oc-reports
clawhub package publish plugins/openclaw --family bundle-plugin --owner superdesigndev --dry-run
clawhub package publish plugins/openclaw --family bundle-plugin --owner superdesigndev --wait

openclaw templates build plugins/openclaw-sdr --out /tmp/sdr-<version>.tgz
clawhub package publish /tmp/sdr-<version>.tgz --family template --owner superdesigndev --dry-run
clawhub package publish /tmp/sdr-<version>.tgz --family template --owner superdesigndev --wait
```

Each collection Template publishes the same way as the SDR Template, from its own folder:

```bash
openclaw templates build plugins/openclaw-templates/<name> --out /tmp/<name>-<version>.tgz
clawhub package publish /tmp/<name>-<version>.tgz --family template --owner superdesigndev \
  --source-repo superdesigndev/treg --source-commit "$(git rev-parse HEAD)" \
  --source-path plugins/openclaw-templates/<name> --wait
```

Template publishing is experimental on ClawHub; it takes only a built `.tgz`, never a folder.
