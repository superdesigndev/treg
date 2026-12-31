# Treg (OpenRouter for Tools)

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-superdesigndev-treg-8b01562a/badge.svg)](https://www.tensorblock.co/mcp/servers/github-superdesigndev-treg-8b01562a)

![treg — the tool catalog for your agent](docs/assets/treg-hero.png)

**OpenRouter, but for agent tools instead of models.** Point an agent at one base URL with one token
and it can do the job: **a curated catalog of thousands of endpoints across many providers** — SEO and backlinks,
social and trends, people and company enrichment, ads, scraping, image and video generation —
**priced per call, from a cent**,
with no provider signup. Plus your own team's keys, skills and CLIs, callable by every teammate's
agent without the credential ever leaving the server.

**Ask for the task, not the tool.** You do not need to know which vendor sells backlink data, or to
hold an account with them. Search for what you want to do, read the price, call it.

Built for the Superdesign team, live at [treg.to](https://treg.to) — anyone can self-host.

## Why it exists

The tools an agent needs for real work sit behind subscriptions nobody buys for a single run —
Semrush $139/mo, Moz $99/mo, Crunchbase $99/mo, Apollo $59/seat — behind signup walls, or behind no
public API at all (invite-only, partner-only, app-review-only). treg carries those accounts and
bills fractions of a cent per call.

## Skills

### treg skill

[`treg`](skills/treg/SKILL.md) is the one every agent needs: it finds and calls any tool in the catalog, plus your own tools. `install.sh` and the Claude Code plugin install it for you (see [Quickstart](#quickstart)).

### Workflow skills

Ready-made recipes your agent runs end to end, every call through treg:

<table>
<tr><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2125546075855741424"><img src="src/treg/web/media/home-v2/launch/people.jpg" alt="People API" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2125546075855741424">People API</a></b> · <code>$0.07 / profile</code><br><sub>› who is behind this email?</sub><br><sub><a href="https://x.com/treg_ai/status/2125546075855741424">Post</a> · <a href="https://treg.to/people-search">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2128097126182010957"><img src="src/treg/web/media/home-v2/launch/local-business.jpg" alt="Local Business API" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2128097126182010957">Local Business API</a></b> · <code>$0.08 / business</code><br><sub>› plumbers in Sydney with no website</sub><br><sub><a href="https://x.com/treg_ai/status/2128097126182010957">Post</a> · <a href="https://treg.to/local-business">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2126270191881642236"><img src="src/treg/web/media/home-v2/launch/follower.jpg" alt="Follower API" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2126270191881642236">Follower API</a></b> · <code>$0.40 / 1k followers</code><br><sub>› find the buyers among our X followers</sub><br><sub><a href="skills/follower-analysis/SKILL.md">SKILL.md</a> · <a href="https://x.com/treg_ai/status/2126270191881642236">Post</a> · <a href="https://treg.to/follower-analysis">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2108151793603756185"><img src="src/treg/web/media/home-v2/launch/signals.jpg" alt="Signal monitor" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2108151793603756185">Signal monitor</a></b> · <code>$0.11 / 1k signals</code><br><sub>› monitor hot leads for our product every day</sub><br><sub><a href="skills/lead-signals/SKILL.md">SKILL.md</a> · <a href="https://x.com/treg_ai/status/2108151793603756185">Post</a> · <a href="https://treg.to/leads-signals">Page</a></sub></td></tr>
<tr><td width="25%" valign="top"><a href="https://x.com/jasonzhou1993/status/2113224780723961954"><img src="src/treg/web/media/home-v2/launch/recruit.jpg" alt="Recruiter" width="100%"></a><br><b><a href="https://x.com/jasonzhou1993/status/2113224780723961954">Recruiter</a></b> · <code>$0.20 / candidate</code><br><sub>› find 50 candidates for this job post</sub><br><sub><a href="skills/recruit/SKILL.md">SKILL.md</a> · <a href="https://x.com/jasonzhou1993/status/2113224780723961954">Post</a> · <a href="https://treg.to/recruit">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2122647673056735318"><img src="src/treg/web/media/home-v2/launch/jobs.jpg" alt="Jobs API" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2122647673056735318">Jobs API</a></b> · <code>$0.03 / job hunt</code><br><sub>› who started hiring RevOps this week?</sub><br><sub><a href="https://x.com/treg_ai/status/2122647673056735318">Post</a> · <a href="https://treg.to/jobs-api">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2118660249150427243"><img src="src/treg/web/media/home-v2/launch/social.jpg" alt="Social API" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2118660249150427243">Social API</a></b> · <code>$0.05 / 1k ads</code><br><sub>› pull every ad our competitor is running</sub><br><sub><a href="https://x.com/treg_ai/status/2118660249150427243">Post</a> · <a href="https://treg.to/social">Page</a></sub></td><td width="25%" valign="top"><a href="https://treg.to/reviews"><img src="src/treg/web/media/home-v2/launch/reviews.jpg" alt="Review analysis" width="100%"></a><br><b><a href="https://treg.to/reviews">Review analysis</a></b> · <code>$0.135 / 5,585 reviews</code><br><sub>› which release broke our app?</sub><br><sub><a href="skills/review-analysis/SKILL.md">SKILL.md</a> · <a href="https://treg.to/reviews">Page</a></sub></td></tr>
<tr><td width="25%" valign="top"><a href="https://x.com/jasonzhou1993/status/2111050345384452508"><img src="src/treg/web/media/home-v2/launch/web-access.jpg" alt="Web access" width="100%"></a><br><b><a href="https://x.com/jasonzhou1993/status/2111050345384452508">Web access</a></b> · <code>$0 / search & read</code><br><sub>› read this page my fetch tool can't open</sub><br><sub><a href="skills/web-access/SKILL.md">SKILL.md</a> · <a href="https://x.com/jasonzhou1993/status/2111050345384452508">Post</a> · <a href="https://treg.to/web-access">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2112137248200380614"><img src="src/treg/web/media/home-v2/launch/aeo.jpg" alt="AEO kit" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2112137248200380614">AEO kit</a></b> · <code>1¢ / prompt</code><br><sub>› which sources does ChatGPT cite for us?</sub><br><sub><a href="https://x.com/treg_ai/status/2112137248200380614">Post</a> · <a href="https://treg.to/aeo">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/jasonzhou1993/status/2116122945605222637"><img src="src/treg/web/media/home-v2/launch/rea.jpg" alt="REA growth" width="100%"></a><br><b><a href="https://x.com/jasonzhou1993/status/2116122945605222637">REA growth</a></b> · <code>$0.58 / teardown</code><br><sub>› how does competitor.com grow?</sub><br><sub><a href="skills/rea-growth/SKILL.md">SKILL.md</a> · <a href="https://x.com/jasonzhou1993/status/2116122945605222637">Post</a> · <a href="https://treg.to/rea-growth">Page</a></sub></td><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2128807264320696621"><img src="src/treg/web/media/home-v2/launch/rea-seo.jpg" alt="REA SEO" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2128807264320696621">REA SEO</a></b><br><sub>› how did Lovable grow its Google traffic?</sub><br><sub><a href="skills/rea-seo/SKILL.md">SKILL.md</a> · <a href="https://x.com/treg_ai/status/2128807264320696621">Post</a> · <a href="https://treg.to/rea-seo">Page</a></sub></td></tr>
<tr><td width="25%" valign="top"><a href="https://x.com/treg_ai/status/2120471820717719965"><img src="src/treg/web/media/home-v2/launch/ugc.jpg" alt="AI UGC" width="100%"></a><br><b><a href="https://x.com/treg_ai/status/2120471820717719965">AI UGC</a></b> · <code>$0.20 / second</code><br><sub>› turn this trending TikTok into our ad</sub><br><sub><a href="skills/make-ugc/SKILL.md">SKILL.md</a> · <a href="https://x.com/treg_ai/status/2120471820717719965">Post</a> · <a href="https://treg.to/ugc">Page</a></sub></td><td width="25%"></td><td width="25%"></td><td width="25%"></td></tr>
</table>

`install.sh` installs only `treg` and names the others in one line; your agent offers them after
sign-in and the first call. Name the ones you want with
`sh -s -- --skills lead-signals,recruit` (or `--skills all`; the opt-in `jev-memory` and `rea-growth` are never in that set). In Claude Code each one is
also its own plugin in treg's marketplace: `/plugin install recruit@treg`, or pick them from `/plugin`. To add
them to an existing agent instead ([skills.sh](https://skills.sh) CLI):

```bash
npx skills add superdesigndev/treg                        # every public skill
npx skills add superdesigndev/treg --skill lead-signals   # just one
treg skill bootstrap --skills all                         # the installer's set, with the treg CLI you already have
```

The workflow skills run on treg, so set it up first (the [Quickstart](#quickstart) below, or point your agent at
[treg.to/llms.txt](https://treg.to/llms.txt)).

---

# Part 1 · Using the registry

Visit [**treg.to**](https://treg.to) (hosted on Render) — the dashboard,
sign-in, and every URL below live there.

## Quickstart

Same flow as the dashboard's **Getting started** guide:

```bash
# 1. install the CLI — also points it at the registry
curl -fsSL https://treg.to/install.sh | sh

# 2. sign in (GitHub default · --email for a one-time code · --token for agents/CI)
treg login

# 3. do something useful immediately — no key, nothing registered
treg catalog search "backlinks for a domain"     # find a tool by what it DOES
treg call tikhub.tiktok.user.profile --query uniqueId=tiktok
treg balance                                     # exactly what that cost

# (or `treg onboard` for the guided walkthrough)
```

Fish Audio provides S2.1 Pro speech, public-voice discovery, and private voice cloning.
Speech is binary stdout, so redirect it to a file. A discovered voice's `_id` or a team voice id is
the TTS `reference_id`; voices created on treg's Fish account are durable team resources:

```bash
treg call fishaudio.tts.s2-1-pro --method POST --header model=s2.1-pro \
  --data '{"text":"Hello from treg","format":"mp3"}' > speech.mp3
treg call fishaudio.voices.discover --query self=false --query licensed=false --query language=en
treg resources list --provider fishaudio --kind voice
```

With your own Fish key, requests are an unmetered upstream relay and Fish owns the account boundary.

A client written for a provider's own API can switch by its base URL alone: `https://treg.to/call/<provider>` in place of the provider's base URL (`https://api.dataforseo.com/v3` → `https://treg.to/call/dataforseo`) runs the catalog tool on that method and path exactly as `/call/<id>` would; a path the catalog does not list is a 404, never relayed.

Catalog tool inputs are described by `treg catalog get <id>`. Tools marked `strict_query` reject undeclared or repeated query parameters, unsupported values and request bodies. Send each declared parameter within its declared type, allowed values and range, each single-valued one once, and a row count such as `limit` as a whole number within its stated maximum: a tool that enforces this answers a 400 `catalog_parameter_invalid` naming the parameter, and nothing is charged. Undeclared fields are forwarded as sent.

Your token identifies you on every call (`X-Treg-Token` header) and is the same for all tools.
Discover what your team has shared: `treg tool ls` · check credential health: `treg health`.

### Or install it as a Claude Code plugin

```
/plugin marketplace add superdesigndev/treg
/plugin install treg@treg
```

Installs the treg skill and treg's tools with no token and no configuration. Run `/mcp`, pick
treg and sign in; the tools appear after it. Other agents: `npx skills add superdesigndev/treg -s treg`
(or see [Workflow skills](#workflow-skills) for the rest).
See [docs/CLAUDE-PLUGIN.md](docs/CLAUDE-PLUGIN.md). MiniMax Code / MiniMax Agent users: the same
skill ships via the MiniMax Plugin Marketplace ([docs/MINIMAX-PLUGIN.md](docs/MINIMAX-PLUGIN.md)).

### Claude.ai connector

In Claude.ai, add `https://treg.to/mcp/` as a custom connector. Sign in to Treg with OAuth and
select the team Claude can use. The connector gives Claude access to the catalog and your team's
own tools without pasting a token or API key. See the [Claude.ai setup guide](https://treg.to/connectors/claude).

The old `/mcp/v2/` URL now leads to the same server. If you used that connector, reconnect at
`https://treg.to/mcp/` and confirm your team with `balance`. Replace `catalog_call_read` and
`catalog_call_write` with `call` using the same arguments.

## Call a tool you don't have a key for

The catalog is grouped by what endpoints **do**: keyword and rank tracking, backlinks and authority,
AI visibility, trending and discovery, publishing to socials, people and company enrichment, ads
management and creative, measurement.

```bash
treg catalog                                    # every platform, busiest first
treg catalog search "find a work email"         # by the job, not the vendor
treg catalog search --new                       # tools added in the last 30 days, newest first
treg catalog get hunter.people.email.find       # params, PRICE, example response
treg call hunter.people.email.find --query domain=reddit.com --query full_name="Alexis Ohanian"
```

**How a catalogued call is served** — the credential ladder, in order:

1. your team registered its own tool for that provider → that tool, that key;
2. your team stored a secret for the provider → injected through a virtual tool (never for a keyless
   public API, which has nothing to connect);
3. neither, and the endpoint has a verified public route → **no provider key**, free;
4. otherwise → **treg's own key**, billed to the team's prepaid balance.

The anonymous price assumes the caller does not send a provider credential header. The faithful
relay preserves caller headers, so a caller-supplied provider key can use that key's credits.
Your own credential always beats treg's, so connecting a key you already pay for makes those calls
free of the balance rather than duplicating them. What the team already made on treg's key (a cloned
voice, a phone number) stays in treg's account, so calls on it keep using treg's key. An endpoint treg has no published price for is
**refused**, not served free — you are told to connect your own key instead. Where several providers
serve one capability, `treg catalog search` shows them side by side with prices; **choosing is
yours** — treg does not silently pick or fail over between providers for you. (When treg's own
account for a provider is out it may serve the *same* endpoint through a treg-owned relay account,
disclosed on the response; a team can opt out.) The exception you opt into: `treg.<capability>` routed endpoints, where treg picks the provider for you and names it. For common jobs (scraping a page, web search, Google results, finding an email) start with the routed endpoint, such as `treg.web.extract` or `treg.web.search`, rather than a provider you remember by name. `treg.people.email.find` checks a found address in the same call, as its own charge, on the inputs Treg Router Pro (the default) covers, and returns one the check calls `valid` or could not check; add `:flash` to skip that check. On `treg.people.phone.find`, and on an email find Pro does not check, `X-Treg-Route-Verify: true` checks the found number or address, as its own charge, and says what the check found.

```bash
treg balance          # credit left, calls in flight, recent spend
treg topup            # add funds, or set up automatic top-ups
```

Out of balance is an HTTP **402** `error: insufficient_balance` carrying `balance_micro`, `estimated_cost_micro` and a `topup_url`,
so an agent can act on it without reading prose. Its `Retry-After` header says how long to wait before asking again.

**No account at all?** When the operator switches agent payments on, an agent with a stablecoin
wallet can pay for catalog calls one at a time over HTTP, with MPP (Tempo) or x402 (Base): a
`/call/<id>` without a treg token answers 402 with the payment challenge, and a client such as pympp
or the mppx library pays it and sends the call again. What the call does not use stays as that
wallet's credit for its next calls; it is never paid back as money. On x402 a wallet spends that
credit by signing in with the `sign-in-with-x` (SIWX) extension instead of paying again
([SIWX](https://docs.x402.org/extensions/sign-in-with-x.md)). The agent-facing rules are in
the skill's "Pay with a wallet" section, the design in
[agent payments](docs/context/architecture/agent-payments.md).

**Enrich Arena** lives at `/enrich-arena`, outside the dashboard. Compare enrichment answers with each vendor’s cost and speed,
vote for the best answer in one click, or watch a sequential waterfall. Capability-compatible
async providers participate too; Arena handles submit and polling internally. Browsing is
public; submitting requires login, and billable attempts use your team's credits. See the
[Arena guide](docs/context/interface/enrich-arena.md).

**Web Arena** compares Web Search, Web Fetch, and Sitemap providers at `/web-arena`.
Battle calls selected providers for the same input; Waterfall tries them in order. The
live leaderboard combines direct provider-call hit rates and response times with checked
Web Arena quality results over a rolling 30-day window. The pages open when the feature
is enabled. See the
[Web Arena guide](docs/context/interface/web-arena.md).

## Share & use your own tools

The zero-thought path — point treg at a project and it figures out what's shareable:

```bash
treg scan     # read-only preview: the keys, skills & CLIs upload would register
treg upload   # register them (encrypted server-side); idempotent, --replace to update
```

`treg upload` scans the `.env` (matching keys against ~80 known providers), every skill
subdirectory, and installed catalog CLIs. Three kinds of things go into the registry — here's how
to share and use each:

### 1. Endpoints (HTTP APIs)

**Share** — one upstream URL callable with a stored key, or bulk from a `.env`:

```bash
treg secret add STRIPE_KEY --value sk_live_123
treg add stripe --base-url https://api.stripe.com --secret STRIPE_KEY

treg upload env --select openai,stripe,resend     # or straight from the .env
```

**Use** — the agent-native way: build the **real** upstream request and prefix it with the proxy.
treg resolves the tool by host, injects the credential, and relays everything else faithfully
(your `X-Treg-Token` is stripped before the upstream sees it):

```
Real request:   GET https://api.intercom.io/conversations?per_page=5
Through treg:   GET https://treg.to/call/https://api.intercom.io/conversations?per_page=5
                    header:  X-Treg-Token: <your token>
```

Or the CLI shorthand — and `treg calls` for the audit log:

```bash
treg call intercom conversations --query per_page=5
treg call stripe v1/balance
```

### 2. CLIs

**Share** — automatic: `treg upload` detects installed catalog CLIs (`stripe`, `gh`, `vercel`, …)
and registers them; a recipe-only catalog CLI skill (e.g. `stripe-cli`) auto-becomes runnable too.

**Use** — `treg run` executes the vendor CLI **with the org's credential injected**, so you never
hold the key or log in:

```bash
treg run stripe -- get /v1/balance
treg run gh -- pr list
```

`--local` (default) runs on your machine. Server-side CLI execution (`--server`) is disabled globally.
`treg runs` is the audit log.

### 3. Skills

**Share** — a skill is a whole capability (`SKILL.md` recipe + its secrets + its tool(s)),
registered together so the whole team runs the same skill, maintained in one place:

```bash
treg upload skills --dir ~/.claude/skills --all   # register a folder of skills in one pass
```

**Use** — pull any shared skill into your agent; its API calls go through treg with your token,
so the key stays on the server, never in the skill:

```bash
treg skill install seo-blog-writer      # writes into ./.claude/skills/  (--all for the library)
```

### Manual registration — when the heuristics can't figure a tool out

```bash
# multi-credential tool (e.g. google-ads: OAuth bearer + a developer-token header)
treg tool add google-ads --base-url https://googleads.googleapis.com \
  --bind "secret=<oauth-id>,injector=oauth" \
  --bind "secret=<dev-id>,name=developer-token,format={secret}"

# one skill, step by step
treg skill init --dir ./my-skill          # drafts treg.json (guesses base_url, finds secrets)
treg skill add  --dir ./my-skill          # registers recipe + secrets + tool, atomically

# OAuth via the browser (mints the first token, treg holds it and auto-refreshes)
treg oauth connect gsc --client-secret client_secret.json \
  --scopes https://www.googleapis.com/auth/webmasters.readonly
```

Use **Reconnect** to keep a tool’s name and existing automations. When a provider identifies
the account at sign-in, treg reuses its connection automatically. For other providers, the
dashboard and Go CLI ask you to choose an existing tool or add a separate login.
For X and Instagram, find your sending account with `treg connections ls`, then run
`treg dm list ID --inbound`. See [how to reply and automate inbox checks](USAGE.md#x-and-instagram-messages-go-cli).
For SMS and MMS, use the AgentLine catalog tools. Sending requires your team's AgentLine key.

Full options for every command: [`USAGE.md`](USAGE.md).

The CLI sends usage data (which command ran and how it ended, never request content or credentials)
only if you turn it on with `treg config --telemetry on` (binary CLI). See [usage data](USAGE.md#usage-data).

Your agent asks before a single call over $0.01. Set your own threshold with the
binary CLI's `treg config --ask-above <usd>` (`0` asks before every paid call), which also writes the number into
the treg skill your agents have. It guides the agent; to have treg refuse a call above a price, send
`X-Treg-Route-Max-Cost`.

## Teams

An account can own up to 10 teams. Joining other teams as a member does not count toward this limit.

Everything is scoped to an **org**: a token = a `(user, org)` membership, and every secret, tool,
and skill belongs to the active org. Roles: **owner / admin / member / viewer**.

```bash
treg org create "Acme"                        # make a team, become owner
treg org invite teammate@acme.com             # invite by email (pick role + tool access)
treg org join <code>                          # accept an invite (sign in as the invited email first)
treg org ls | use <slug> | members            # switch orgs, see the roster
treg org access <member> --tools a,b          # per-member tool access (admin+)
```

Team owners can enable enterprise SSO from the dashboard's **Team → SSO** tab. WorkOS connects the
company's identity provider; owners can invite their IT admin to finish setup. Employees can enter
their work email in any sign-in dialog or use the team's direct sign-in link. treg keeps its team roles and API keys. The
Directory Sync plan removes a deactivated employee's team access. See
[enterprise SSO setup](docs/enterprise-sso.md).

## Going deeper

- **Feedback:** `treg feedback submit friction "The pagination example is unclear."`
  Share problems or suggestions without private information. See [feedback instructions](https://treg.to/feedback.md).
- **Review:** `treg review CALL_ID useful`
  Rate a catalog call after using its result; `not_sure` is fine. An agent sends one only when you ask. Omit private data.

- **Playbooks**, each a sequence of prompts to type into your agent: [GTM engineering](https://treg.to/gtm-engineering), [AI SEO](https://treg.to/ai-seo) and [AI ads](https://treg.to/ai-ads).
- [`USAGE.md`](USAGE.md) — the full `treg` CLI reference.
- [`/llms.txt`](https://treg.to/llms.txt): the agent entry point, in the [llms.txt](https://llmstxt.org)
format: what treg is, setup for each kind of agent, the search-read-call loop and the rules, with
links to [`/skill.md`](https://treg.to/skill.md), the operating guide, for everything else.
- **The dashboard** at [treg.to](https://treg.to) — full CRUD, a guided
tutorial (Help → Tutorial), and copyable setup instructions for your agents.
- **The API** — everything the CLI does is plain HTTP; interactive OpenAPI docs live at `/docs`.
The proxy endpoint is `/call/{...}`; all endpoints take the `X-Treg-Token` header.

---

# Part 2 · Self-hosting & development

## Run it locally

One command (needs `tmux` + [`uv`](https://docs.astral.sh/uv/); it syncs the venv itself):

```bash
scripts/dev-local.sh up        # server on http://localhost:18790, dev-safe settings
```

That runs the server in tmux with hot-reload, its own sqlite DB (`treg-dev.db`), and email OTP dev
mode (sign-in codes shown on the page — no mail sender needed). Day-to-day:

```bash
scripts/dev-local.sh cli login   # sandboxed CLI: never touches your real ~/.treg/config.json
scripts/dev-local.sh logs        # server output          · status / restart / down
scripts/dev-local.sh reset       # wipe the dev DB + CLI sandbox for a fresh start
```

Or run the server directly, without tmux:

```bash
bash scripts/build-dashboard.sh # Node 22.12+ and npm; build the Dashboard
uv sync                        # create the venv from uv.lock (pulls the server deps for dev)
uv run python -m treg upgrade  # prepare schema + run idempotent release tasks without serving
uv run python -m treg          # serve on 0.0.0.0:18790 (add --reload for dev)
uv run python -m treg keygen   # print a fresh Fernet key for TREG_SECRET_KEY
```

> **Installing to run a server (not from source):** the base package is the **CLI only**. To run a
> registry, install the server extra — `pip install "tools-registry[server]"` — which adds FastAPI, the
> database drivers, and encryption. `pip install tools-registry` alone gives just the `treg` command for
> talking to an existing registry.

The official hosted service is available at `treg.to`. Its production topology and live settings are
maintained in the private [operator runbook](https://github.com/superdesigndev/treg-internal/blob/main/docs/production/deploy.md).

## Configuration

Environment variables (prefix `TREG_`, read from `.env`):


| Var                                       | Default                         | Purpose                                                                                                                                                                    |
| ----------------------------------------- | ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TREG_DATABASE_URL`                       | `sqlite+aiosqlite:///./treg.db` | DB URL (SQLite for dev, Postgres in prod)                                                                                                                                  |
| `TREG_READ_DATABASE_URL`                  | *(empty)*                       | Optional SQLite / PostgreSQL read datasource; empty reuses the primary. Requires callers to opt in; existing queries are unchanged. See [read datasource setup](docs/context/ops/deploy.md#optional-read-replica). |
| `TREG_SECRET_KEY`                         | *(empty)*                       | Fernet key for secrets-at-rest; empty → an ephemeral key is minted (secrets won't survive a restart). During a rotation, a comma-separated list: the first key encrypts, every key decrypts                                                                       |
| `TREG_AWS_SECRET_ID`                      | *(empty)*                       | ARN of an AWS Secrets Manager secret holding a JSON object of `TREG_*` settings, read once at startup and winning over the environment; AWS credentials come from the standard `AWS_*` variables |
| `TREG_KMS_KEY_ID`                         | *(empty)*                       | KMS key or alias ARN for stored credentials: this process can open KMS-sealed values (AWS credentials from the standard `AWS_*` variables) |
| `TREG_KMS_ENCRYPT_NEW`                    | `false`                         | also seal new credential writes with that key; set only once every process that reads credentials has `TREG_KMS_KEY_ID` |
| `TREG_PUBLIC_URL`                         | `https://treg.to`  | treg's public base, used to build the OAuth callback URI                                                                                                                   |
| `TREG_SESSION_SECRET`                     | *(empty)*                       | signs the dashboard session cookie; falls back to `TREG_SECRET_KEY`. Set a real value in prod                                                                              |
| `TREG_GITHUB_CLIENT_ID` / `_SECRET`       | *(empty)*                       | GitHub OAuth sign-in (callback `<public_url>/auth/github/callback`); empty hides the button                                                                                |
| `TREG_GITHUB_DEVICE_CLIENT_ID`            | *(empty)*                       | `treg login --github` (GitHub device flow); empty uses `TREG_GITHUB_CLIENT_ID`, whose app then needs Device Flow enabled |
| `TREG_GITHUB_DEVICE_MIN_ACCOUNT_AGE_DAYS`  | `30`                            | a new account from `treg login --github` gets signup credit only if its GitHub account is this old; `0` = any age |
| `TREG_GOOGLE_CLIENT_ID` / `_SECRET`       | *(empty)*                       | Google OAuth sign-in (redirect `<public_url>/auth/google/callback`); empty hides the button                                                                                |
| `TREG_WORKOS_API_KEY` / `_CLIENT_ID` / `_WEBHOOK_SECRET` | *(empty)* | WorkOS enterprise SSO; configure callback and signed directory webhook as described in [enterprise SSO setup](docs/enterprise-sso.md) |
| `TREG_ENTERPRISE_SSO_BUNDLE_ONLY` | `true` | Show only the SSO + Directory Sync plan by default; set to `false` to offer both monthly plans. |
| `TREG_ENTERPRISE_SSO_BUNDLE_PRICE_ID` / `TREG_ENTERPRISE_SSO_ONLY_PRICE_ID` | *(empty)* | Reusable monthly Stripe Price IDs in the same account as `TREG_STRIPE_SECRET_KEY`; an unset or unusable Price hides its plan. Stripe's Price supplies the displayed amount and Checkout charge. |
| `TREG_ENTERPRISE_SSO_BUNDLE_MIN_PRICE_USD` / `TREG_ENTERPRISE_SSO_ONLY_MIN_PRICE_USD` | `0` | Optional whole-dollar minimum for each monthly Stripe Price; lower prices are hidden and rejected at Checkout. |
| `TREG_AGENT_PAYMENTS_ENABLED` | `false` | Keyless callers pay per catalog call with MPP or x402. Startup checks the rest of the `TREG_AGENT_PAYMENTS_*` set (secret, rails, recipients, settlement) and names every problem; see [agent payments](docs/context/architecture/agent-payments.md#settings). |
| `TREG_INSTAGRAM_CLIENT_ID` / `_SECRET`    | *(empty)*                       | Instagram App ID and secret for direct Instagram Login (redirect `<public_url>/oauth/callback`)                                                                           |
| `TREG_META_CLIENT_ID` / `_SECRET`         | *(empty)*                       | Meta app credentials for Facebook Pages, Meta Ads, and optional Instagram `page-tools`                                                                                     |
| `TREG_OAUTH_HOST_APPS` | *(empty)* | JSON `{"<alias>": {"<app>": {"client_id": ..., "client_secret": ...}}}`: a connect started on that `TREG_PUBLIC_HOST_ALIASES` host uses that app instead of `TREG_<APP>_CLIENT_ID` / `_SECRET` ([deploy](docs/context/ops/deploy.md)) |
| `TREG_OAUTH_REVIEW_PENDING`               | `instagram-login,page-messages` | Comma-separated registry review keys whose capabilities must remain gated; hosted review state is maintained privately.                                                   |
| `TREG_RESEND_API_KEY` / `TREG_EMAIL_FROM` | *(empty)*                       | transactional email via Resend (OTP codes + invites); From must be a Resend-verified sender                                                                                |
| `TREG_AUTOTOPUP_BLOCKED_EMAIL_FROM` / `_REPLY_TO` / `TREG_AUTOTOPUP_BLOCKED_RESEND_API_KEY` | *(empty)* | the owner email of `treg-worker billing autotopup-blocked`; empty From sends none; the key must be allowed to send from the From domain (the shared key is used only for a From on treg.to) |
| `TREG_BLOCKED_EMAIL_DOMAINS`              | *(empty)*                       | comma-separated email domains refused at every sign-up/sign-in door and at team creation (subdomains included, case-insensitive). Empty blocks nothing — no list ships in the code |
| `TREG_CLIENT_IP_HEADER`                   | *(empty)*                       | a header only your edge can set, used as the client address for every per-IP limit (`cf-connecting-ip` behind Cloudflare) |
| `TREG_TRUSTED_PROXY_HOPS`                 | `1`                             | without that header: the `X-Forwarded-For` entry this many hops from the RIGHT (the one your nearest proxy appended); `0` when clients connect directly. The first entry is client-written and never trusted |
| `TREG_RATE_LIMIT_EXEMPT_IPS`              | *(empty)*                       | comma-separated addresses or CIDR blocks exempt from every per-IP limit (an authorized security test, a monitoring probe); per-email, per-user and deployment-wide limits still apply. A malformed entry refuses to start |
| `TREG_REQUIRED_EXTENSIONS`                | *(empty)*                       | comma-separated policy extensions (`treg.extensions` entry points) that must be installed, else startup fails. treg.to runs a private abuse-policy extension this way; it can only restrict ([policy extensions](docs/context/architecture/policy-extensions.md)) |
| `TREG_TURNSTILE_SITE_KEY` / `_SECRET`     | *(empty)*                       | Cloudflare Turnstile on every email sign-in form and on a new address's first GitHub/Google sign-in; either empty = off. The site key is served in `/captcha.js`, the secret only reaches siteverify |
| `TREG_TURNSTILE_MODE`                     | `observe`                       | `observe` logs each outcome and changes nothing; `enforce` refuses a code to a missing or invalid token, gives no signup credit when Cloudflare cannot answer, and gives a new GitHub/Google user signup credit only on a passed check |
| `TREG_TURNSTILE_SOCIAL`                   | `true`                          | `false` skips the check on a new address's first GitHub/Google sign-in, which then gets signup credit as with no widget; the email door is unchanged |
| `TREG_TURNSTILE_HOSTNAMES`                | *(empty)*                       | comma-separated hosts a token must be solved on; empty = the `TREG_PUBLIC_URL` host (and its known aliases) |
| `TREG_ADMIN_TOKEN`                        | *(empty)*                       | cross-tenant **super-admin** bearer; the only credential `/admin/*` accepts. Empty closes `/admin`. Keep it long + secret. |
| `TREG_ADMIN_PORT`                         | *(empty)*                       | a second port the server listens on; `/admin/*` answers only there (404 on `PORT`). Never publish it; reach it over a private network. Empty = `/admin/*` on `PORT` |
| `TREG_EMAIL_DEV_MODE`                     | `false`                         | when true, `/auth/email/start` returns the OTP in its response (no mail sender needed) — **dev/local only**, never in prod.                                                |
| `TREG_KV_URL`                             | *(empty)*                       | shared key-value store (Redis protocol) for counters every worker must agree on, today the per-team review-invitation budget. Empty = an in-process fallback, fine for one worker |
| `TREG_KV_MAX_CONNECTIONS`                 | `100`                           | connections each process may hold to the key-value store; an operation that finds them all busy waits, then treats the store as unavailable |
| `TREG_KV_POOL_WAIT_S`                     | `0.5`                           | how long an operation waits for a free key-value connection, within its own deadline |
| `TREG_KV_IDLE_CLOSE_S`                    | `60`                            | a key-value connection unused this long is closed, so connections opened for a peak do not stay open |


No `.env` is needed for local dev — every setting has a working default (ephemeral key, sqlite).

> **⚠️ Back these up before moving or redeploying:** the Fernet key (`TREG_SECRET_KEY`) and the
> database (Postgres in prod; `treg.db` for a local sqlite run). Lose the Fernet key and every
> stored secret it sealed becomes unrecoverable; the same holds for a KMS key that is deleted.

## Architecture

**Request flow for `/call`:** resolve tool (by URL host + longest `base_url` prefix, or by name) →
decrypt its secret(s) → apply each binding's injector → stream to the upstream → fire-and-forget
audit record. The infra relay streams bytes without business logic. The call application buffers
responses needing settlement or ownership evidence up to 8 MiB; larger responses return a 502
without charging instead of a truncated success. Endpoints that inline media (Gemini images)
declare `spooled_response`: their metered answer is read to a temp file instead, settled from its
reported usage, and relayed whole. Authorized free final downloads needing no body
evidence stream in full, as do own-key and own-tool responses.

**Module map** (`src/treg/`):


| Module                                     | Role                                                                                                             |
| ------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| `proxy.py`                                 | `relay()` — the whole product in one function: a faithful streaming proxy                                        |
| `injectors.py`                             | the auth-shape seam: `env`, `cli_auth`, `secret_file`, `oauth` place a secret into a header/query                |
| `oauth.py`                                 | token freshness (single-flight refresh) + the connect flow (consent URL, code exchange)                          |
| `health.py`                                | credential health: refresh oauth, probe tools, webhook the owner of anything broken                              |
| `convert.py`                               | scaffold a skill directory into a registerable bundle manifest                                                   |
| `api.py`                                   | the API — the only brain; CLI + skill are thin clients over it                                                   |
| `cli.py`                                   | the `treg` CLI                                                                                                   |
| `models.py`                                | SQLModel tables: `Org`, `User`, `Membership`, `Invite`, `Secret`, `Tool`, `Bundle`, `PendingOAuth`, `CallRecord` |
| `crypto.py` `config.py` `db.py` `audit.py` | Fernet encryption + tokens · settings · async DB · deferred audit writer                                         |


**The 4 auth shapes** (per binding `injector`): `env` (plain string / API key) · `secret_file` (a
JSON token file, pull a field) · `oauth` (a JSON OAuth token, auto-refreshed if refreshable) ·
`cli_auth` (material lifted from a CLI's keychain).

**Faithful-relay contract:** the proxy alters **only** three things, everything else is verbatim:

1. hop-by-hop transport headers (re-derived per hop),
2. treg's own control + edge-forwarding headers (`x-treg-token`, `x-treg-org`,
`ngrok-skip-browser-warning`, `x-forwarded-*`, `via`, …) and treg's session cookie — all stripped,
never leak upstream,
3. the injected credential(s).

**OAuth, three ways to get the first token:** *manual upload* (drop in a `token.json`) ·
*auto-refresh* (if the token carries `refresh_token` + client creds, treg keeps it fresh, you never
re-upload) · *hosted connect flow* (`treg oauth connect` → browser consent → treg captures the
token itself).

**Health checks:** give a tool an optional probe (`{method, path, expect_status}`); a periodic run
(on demand or via cron) validates every credential, refreshes OAuth, and webhooks the owner of any
that break.

Deep design lives in [`docs/context/`](docs/context/README.md) (per-subsystem fragments).

## Tests

```bash
uv run --with pytest-xdist pytest -n auto -q   # daily local default (same shape as CI)
uv run --frozen python -m pytest -q            # serial: debugging one test, or order
```

Coverage: proxy walking-skeleton, all injector shapes, per-user auth + CRUD + audit, skill composer,
URL-passthrough + faithful relay, OAuth refresh + connect flow, health checks, `treg run`/shell,
upload/scan, orgs + invites, the dashboard API, CLI.

## Contributing & docs

```
treg/
├── src/treg/            # the package (api, cli, proxy, injectors, oauth, health, convert, models, …)
│   └── web/             # dashboard, landing, tutorial, llms.txt, skill.md, install.sh
├── tests/               # pytest suite (CI + local default: pytest-xdist -n auto)
├── docs/
│   └── context/         # design fragments (codemap system) + generated index
├── USAGE.md             # full treg CLI reference
└── pyproject.toml
```

Per-subsystem design docs are **fragments** in `docs/context/`, each citing its `src/treg/*`
sources. Working in this repo with an AI agent? The `/tools-registry-context` skill loads the
right fragment for what you're touching, and `/tools-registry-context sync` lists the fragments a
change touches before you push.

**Roadmap:** MCP support · finer permission tiers · at-rest key-management hardening · possible
Loopni merge.

## License

Apache 2.0 with additional terms ([`LICENSE`](LICENSE)): use it freely — including commercially,
inside your own organization (self-hosting your own registry is encouraged). The restriction: don't
redistribute the code to third parties as a competing hosted/managed registry service without written
permission (`dev@treg.to`). **Using the hosted treg.to API** inside your own product —
with pass-through billing via `X-Treg-Meta` and `usage/by-tag` — is allowed without permission;
that's calling our API, not redistributing our software.

### Pinned customer read scopes

For a restricted customer agent, `treg org agent-new bot --pin customer=cust_A` enforces attribution
and scopes call/run history, archived results and shared-provider async ownership to that pin.
Foreign or unattributed ids return 404; an unpinned operator keeps the org-wide view and shared
balance. BYOK account access and public media URLs retain their existing permissions. See the
[multi-tenancy contract](docs/context/architecture/multi-tenancy.md#caller-tags-and-pinned-read-scopes)
for multiple pins, migration and replay behavior.
