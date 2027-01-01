# treg — CLI usage

`treg` is the command-line client for **tools-registry**: call shared team tools without holding
their credentials, and turn your local skills into shareable tools. It's a thin client over the
API (`https://treg.to`); the API is the only brain.

Every command reads `~/.treg/config.json` for the endpoint + your token. Get per-command detail
with `treg <command> --help` (e.g. `treg secret --help`, not `treg "secret add"`).

## Install (once)

```bash
cd tools-registry
uv tool install --editable . --python 3.13     # puts `treg` on your PATH, tracking the dev source
# code edits reflect with no reinstall; re-run with --reinstall only after a dependency change
```

## Core idea

**Two sources of callable tools sit behind the same `/call/`.**

- **The catalogue** — ~2,600 curated external endpoints across ~40 data providers (TikTok, Instagram,
  Reddit, SEO and SERP data, enrichment, scraping…). Call one by its **endpoint id**. If nobody on the
  team holds a key for that provider, treg can serve it on **its own key**, billed per call from the
  team's prepaid balance. No provider signup.
- **The vault** — your team's own tools. Any API key, OAuth connection or vendor CLI a member
  registers becomes callable by every teammate and their agents, without the key ever leaving the
  server.

The vocabulary for the vault half:

- A **tool** = an upstream `base_url` + a list of credential **bindings** (each binding injects one
  secret into the request). A request can carry several (e.g. google-ads: OAuth bearer + a
  `developer-token` header).
- A **skill / bundle** = a recipe (SKILL.md) + its secrets + its tool(s).
- The proxy **relays, never models** the upstream, and **injects auth server-side**, so callers
  never hold the key. Your `X-Treg-Token` is stripped before the upstream sees it.

---

## Setup / identity

Auth is **identity-first**: prove who you are once (GitHub or an email code — first proof also
registers you + creates your personal org), then work across all your orgs. Agents/CI can instead
present a per-org token directly.

| Command | Options | What it does |
|---|---|---|
| `treg` | `--json` | no arguments: the registry, your account, the active team and role, its balance, its own tools, and the next commands to run (`help[]`). Every line is best-effort and it always exits 0 |
| `treg` | `--skill` · `--json` | binary CLI only. Print treg's current skill, the guide for agents, without installing it |
| `treg config` | `--base-url URL`, `--ask-above USD`, `--telemetry on\|off` | show or set this machine's settings: the endpoint, the price above which your agent asks before a call (default $0.01; `0` asks before every paid call; also written into the treg skill the CLI installed) and [usage data](#usage-data) (off by default). `--ask-above` and `--telemetry` are binary CLI only — use `treg org ls` for the full org list |
| `treg login` | _(none)_ | GitHub browser sign-in (register-or-login), stores one identity token |
| `treg login` | `--email EMAIL` | email one-time-code sign-in (register-or-login); prompts for the code. A server that requires a browser check finishes the sign-in in the browser instead |
| `treg login` | `--github` · `--source NAME` | binary CLI only. GitHub sign-in from the terminal: type the printed code at github.com/login/device, no treg page. `--source` names the tool that started it, and gives someone without a team a first one, named after their email (or "My team" when the registry refuses that name), whose key the saved token becomes |
| `treg login` | `--token TOKEN` | agents/CI: use a per-org token directly |
| `treg login` | `--code CODE` · `--replace` | binary CLI only. Sign in with a one-time setup code from the dashboard. It refuses a code for an account other than the one signed in here unless `--replace` is given. Also taken by `install.sh --code CODE` and, on Windows, `TREG_SETUP_CODE` |
| `treg login` | `--ref CODE` | binary CLI only. An affiliate partner's code: kept for the first team you create, and spent once you are in a team. Also read from `TREG_REF`, or left by `install.sh --ref CODE` |
| `treg logout` | — | clear your stored credentials |
| `treg onboard` | `--path catalog\|setup\|access\|demo` · `--source local\|global\|both` · `--yes` · `--reset` | guided first-run: **catalog** (find a tool and call it with no key), **setup** (share this project's or your global agent skills and keys), **access** (pull your team's shared skills, then a test call) or **demo**; asked when `--path` is omitted. Offered `[Y/n]` after your first login; `--reset` removes demo teams and example teammates |

```bash
treg config --base-url https://treg.to
treg login                                 # GitHub; or:
treg login --email you@example.com        # emailed 6-digit code (register-or-login)
```

## MCP server (agents)

| Command | What it does |
|---|---|
| `treg mcp install` | registers treg in every supported agent (Claude Code, Cursor, Codex, opencode, GitHub Copilot) without writing your key into their configs. Claude Code uses the CLI's login; in the others you sign in once, and the command prints how. Restart the agent afterward. |
| `treg mcp install --with-token` | writes the logged-in team's key as an `Authorization` header into those entries, for a machine with no browser. Needs a valid login. The Python CLI has no such flag: its plain `treg mcp install` does this. |
| `treg mcp install --oauth` | repairs a dead saved key: rewrites those entries to the URL only so each client can authorize itself. Needs no login; restart each agent, then authorize treg in it. |

## Teams / orgs

An **org** (team) owns the tools/secrets. After `treg login` the CLI holds a single **identity token**
in `~/.treg/config.json` and sends your **active** org as `X-Treg-Org`; `treg org use <slug>` switches
it. (With `treg login --token`, that per-org token is used directly instead.) Every other command runs
in your active org. Roles: **owner > admin > member** (a member calls + manages
only what they created; admin/owner manage anything in the org; admin+ can invite/remove members).

| Command | Options | What it does |
|---|---|---|
| `treg org create` | `"NAME"`, `--ref CODE` (optional, binary CLI only) | create a new org; you become its owner (new token, auto-active). `--ref` (default: the code `treg login --ref` kept, then `TREG_REF`) credits an affiliate partner for the new team. A friend's referral code works only as a `?ref=` link, not here |
| `treg org ls` | — | list your orgs (marks the active one) |
| `treg org use` | `SLUG` | switch the active org |
| `treg org rename` | `--name "NAME"`, `--slug SLUG` | (admin+) rename the active org and/or change its slug; existing keys keep working |
| `treg org invite` | `EMAIL`, `--role member\|admin` | (admin+) create a one-time invite **code** to share |
| `treg org members` | — | (admin+) list members + roles |
| `treg org join` | `CODE`, `--email EMAIL` (optional) | redeem a code while signed in as the invited email: joins, saves the org token |

```bash
# owner side
treg org create "Team A"                       # active org is now team-a
treg org invite bob@company.com --role member  # prints e.g. inv_7Kd9x2LmQpR4 — send it to Bob

# Bob's side (no email is sent; he gets the code over Slack/DM)
treg config --base-url https://treg.to
treg login --email bob@company.com        # proves Bob owns the invited email
treg org join inv_7Kd9x2LmQpR4            # joins + mints HIS own token
treg tool ls            # sees only Team A's tools
treg org use team-a     # switch orgs anytime; one token per org, never mixed
```

## Secrets (credentials — write-only; the API never returns a stored value)

| Command | Options | What it does |
|---|---|---|
| `treg secret add NAME` | `--value V` \| `--file PATH`, `--kind env\|secret_file\|oauth\|cli_auth` | upload a credential (a string value, or a file's contents) |
| `treg secret ls` | — | list (name / kind / owner) |
| `treg secret rm ID` | — | delete (blocked while a tool binds it) |

```bash
treg secret add posthog-key --value "$POSTHOG_API_KEY"
treg secret add gsc --file ./.secrets/token.json --kind oauth
```

## Tools

| Command | Options | What it does |
|---|---|---|
| `treg tool add NAME` | `--base-url URL` (required) | register a tool |
| — single-binding | `--secret ID`, `--injector`, `--auth-in`, `--auth-name`, `--auth-format`, `--secret-field` | the common case |
| — multi-binding (friendly) | `--bind 'secret=ID,injector=,location=,name=,format=,secret_field='` (repeatable) | only `secret=` is required |
| — multi-binding (raw) | `--binding '<json>'` (repeatable) | full binding dict, advanced |
| — health probe | `--health '{"path":"me","expect_status":200}'` | optional validation probe |
| `treg tool ls` | — | list tools + their bindings |
| `treg tool rm ID` | — | delete |

**Defaults** for a single `--secret` and for each `--bind`:
`injector=env`, `location`/`auth-in=header`, `name`/`auth-name=Authorization`,
`format`/`auth-format=Bearer {secret}`, `secret-field=access_token`.

```bash
# single credential
treg tool add posthog --base-url https://us.posthog.com --secret 3
# query-key API instead of a bearer header
treg tool add gsc --base-url https://searchconsole.googleapis.com --secret 3 \
  --injector oauth --secret-field token
# two credentials on one request (google-ads)
treg tool add google-ads --base-url https://googleads.googleapis.com \
  --bind "secret=4,injector=oauth" \
  --bind "secret=5,name=developer-token,format={secret}"
```

## The catalogue (call an API you have no key for)

| Command | Options | What it does |
|---|---|---|
| `treg catalog search` | `"what you want to do"`, `--new [DAYS]`, `--sort newest`, `--free` | find endpoints by capability, with the same search agents get (name a provider, "exa search", to put its tools first); `--new` keeps tools added in the last DAYS days (30 when bare, max 365), `--sort newest` lists newest first, `--free` keeps tools marked daily free (try them with `treg call <id>:free`); with any of them, the words are optional. Under `--json` a result keeps `id`, `kind`, `name`, `capability`, `cost`, `added`, `daily_free` and `call_template`; `--full` prints every field |
| `treg catalog get` | `ENDPOINT_ID` | docs, parameters, **the price**, and how you would be served |
| `treg call ENDPOINT_ID` | `--query K=V`, `--data STR` or `--data @FILE` | call it |
| `treg --json call ENDPOINT_ID` | same | for scripts: one JSON line `{"result": <body>, "_treg": {http_status, call_id, charged_micro}}` on stdout; parse stdout and the exit status, as stderr may carry a note for a person |
| `treg call ENDPOINT_ID --await` | `--timeout N` (default 900) | a generation call (video/image): submit, poll the provider, print the final response |
| `treg host FILE` | `--content-type T`, `--json` | host a reference image/audio/video at a public URL a vendor can fetch (30 MB, 7-day TTL, free); prints the URL for `image_urls` / `audio_urls` |
| any command failing | `--json` | in text the error is on stderr; with `--json` it is one object on stdout, `{"detail": …}`, with a stable `detail.code` for an unknown id (`unknown_endpoint`) and for what the CLI itself refuses (`usage_error`, `unreachable`, `command_failed`). The exit status says whether it worked. `treg call` always prints the provider's answer on stdout |
| `treg catalog request` | `"what's missing"` | searched, not there? file it (an agent asks its user first); requests steer what gets added next |
| `treg resources list` | `--provider fishaudio --kind voice` | list Fish-account voices with BYOK, otherwise platform-created voices for the active team |

```bash
treg catalog search "instagram profile"
treg catalog search --new                            # tools added in the last 30 days, newest first
treg catalog search phone --new 60                   # phone tools added in the last 60 days
treg catalog search --free                           # tools you can try a few times a day at no cost
treg catalog get tikhub.tiktok.user.profile          # shows the price BEFORE you spend
treg call tikhub.tiktok.user.profile --query uniqueId=tiktok
```

**Video and image generation** (`video-gen` / `image-gen` platforms) are async tasks: the call returns
a task id, and `--await` polls until it finishes. Stdout is the final response only; stderr gets the
task id, a resumable `treg call …` command, progress and the result URL. Exit 0 = done, 2 = the
provider failed the task, 3 = timed out (resume with the printed command). Money is reserved at
submission and charged only on success; a failed task refunds the hold. Result URLs are time-limited
(download promptly; treg never stores media). From a coding agent, raise the shell tool's timeout or
run the call in the background - a video takes 1-5 minutes. `treg audit` shows each task's state.

Fish Audio TTS is synchronous and returns audio bytes. Keep stdout clean and redirect it:

```bash
treg call fishaudio.tts.s2-1-pro --method POST --header 'model: s2.1-pro' \
  --data '{"text":"Hello","format":"mp3"}' > speech.mp3
```

Create a voice with repeated `--upload voices=@clip.wav` parts and the fixed private fields shown by
`treg catalog get fishaudio.voices.create`; then use its id as TTS `reference_id`. Platform-created
voices appear in `treg resources list --provider fishaudio --kind voice`. With BYOK the same command
lists the connected Fish account instead. Curl callers use
`GET /orgs/{org_id}/provider-resources?provider=fishaudio&kind=voice`; it returns the same normalized
rows with `X-Treg-Resource-Source: byok|platform`. BYOK users may also call Fish's raw account-wide
list directly. To choose a reusable Fish-supplied voice, call
`fishaudio.voices.discover` with `self=false` and an explicit `licensed=true|false`, then pass a
returned `_id` as the TTS `reference_id`. `licensed=true` selects Fish's rights-secured subset;
`false` includes the broader public/community catalog. On the platform key, treg verifies that
non-team ids remain public before synthesis. `treg catalog get fishaudio.tts.s2-1-pro` lists the
supported generation, prosody, output-format, bitrate, sample-rate, latency, and chunking controls.

**How a catalogued call is served — the credential ladder, in order:**

1. the team registered its own tool for that provider → that tool, that key;
2. the team stored a secret for the provider → injected through a virtual tool (never for a keyless
   public API, which has nothing to connect);
3. neither, and the endpoint has a verified public route → **no provider key**, free;
4. otherwise → **treg's own key**, metered against the team's prepaid balance.

Rung 4 only applies where treg has both a key and a published price for that endpoint; anything
unpriced is refused rather than served, and you are told to connect your own key. Your own key is
never billed to the balance. What the team already made on treg's key (a cloned voice, a phone
number) stays in treg's account, so calls on it keep using rung 4 after you connect your own key.

## Review a catalog call

`treg review <call_id> <useful|partly|not_useful|not_sure> [--reason "text"] [--rows ROWS]`
rates a catalog call after you have used the result. An agent sends one only when its user asks. Invitations go to direct catalog calls served
on treg's own platform key and to routed calls; sampled calls print an invitation on stderr.
Own-key catalog calls can still be reviewed uninvited. When the result was partly or not useful,
`--rows 2/email:wrong,5:missing` names the 0-based rows you found wrong (binary CLI). `not_sure` is
fine when you cannot tell. For the optional reason, the registry trims whitespace, rejects blank
text and keeps up to 200 characters. Omit private data and raw payloads. If treg itself
got in the way, ask the user whether to send `feedback`, then keep going with the task. The receipt
contains `review_id` and `status` (`received` or `already_reviewed`).
If the call record is not written yet, retry shortly with the same call ID.

## Mark a result you checked

`treg mark <call_id> [item...] --basis <bounced|cross_checked|user_said|impression>` records what
you found wrong, or confirmed right, in a call's result once you know. An agent marks only when its user asks. Each item is
`[INDEX][/FIELD]:VERDICT` (INDEX the 0-based row, a bare verdict meaning the whole result) with a
verdict of `correct`, `wrong`, `stale`, `wrong_entity`, `missing`, `irrelevant`, `duplicate` or
`other`: `treg mark CALL_ID 2/email:wrong --basis bounced --checked 10`.
`--checked N` says how many rows you looked at, `--evidence ID` names the call that showed it (a
verify call), `--note` adds a private note (the registry keeps up to 500 characters) and
`--replaces MARK_ID` corrects an earlier mark. Omit all items to withdraw it. Marks are private
and never change charges. The receipt contains `mark_id`
and `status` (`received` or `already_received`). The binary CLI has this command; with the
Python CLI, POST the same fields to `/marks` (see `/feedback.md`).

## Feedback

`treg feedback submit <quality|pricing|friction|other> "message"` submits a problem or suggestion to the
configured registry, under the active team. Add `--call-id ID` (repeatable) or `--endpoint-id ID`
when available. Message `-` reads a prepared, sanitized description from stdin. The command
returns a `feedback_id`. Omit private information and raw requests, responses or logs.
Retrieve a report with `treg feedback get <feedback_id>`.
See `treg feedback --help` and your registry's `/feedback.md` for details.

## Balance & top-up

Only calls on **treg's key** (rung 4 above) cost balance. Everything else — your own keys, your own
tools, vendor CLIs — is free of it.

| Command | Options | What it does |
|---|---|---|
| `treg balance` | `--limit N`, `--json` | credit left, calls in flight, recent spend |
| `treg topup` | | add funds, or set up automatic top-ups |

```bash
treg whoami                  # the account, the active team and your role, the server
treg balance                 # every new team starts with $1.00 of free credit
treg balance --json          # integer micro-USD (1e-6 USD) — the unit the ledger uses
treg topup
```

Out of balance is an HTTP **402** `error: insufficient_balance` carrying `balance_micro`, `estimated_cost_micro` and a `topup_url`,
so an agent can act on it without reading prose. There is also a per-day ceiling on spend against
treg's keys, so a runaway agent has a bounded blast radius.

If treg's **own** account for a provider is out, a metered call is refused with HTTP **503**
`provider_capacity_unavailable` before anything is reserved — nothing is charged, the body names
`resets_at` when known and `alternatives` (other providers for the same capability). Your own key
for the provider is never affected, and treg does not switch providers on your behalf. treg
re-checks the provider about once a minute, so a retry after a minute can succeed. A call that
reaches the provider just as treg's account runs out is answered with the same 503
`provider_capacity_unavailable`, uncharged; the provider's own answer is not relayed. Both carry
`Retry-After`: the seconds until the reset when treg knows it, else 60.

Where the deployment has the overflow relay on, treg may instead serve the **same endpoint** through a
treg-owned aggregator account — same request, same response shape, the relay's real price (0% markup),
`X-Treg-Served-Via: overflow:<name>` on the response. `treg org overflow off` opts your team out (calls
then get the 503 above); `treg org overflow` shows the setting. Own keys are never relayed.

`treg org archive off` takes your team out of treg's archive of answers: no new call of yours is
answered from a stored answer or recorded into one, so metered calls lose the repeat price (own keys
stay free as always). `treg org archive` shows the setting; `treg org archive on` opts back in.
Answers already stored for the team are erased when the team is deleted, or on request. A request
can include public answers to questions only your team paid for; answers other teams also paid for
stay. Call records and async-task completion evidence are kept as before.

### Routed endpoints — let treg choose the provider

`treg.<capability>` endpoints (today `treg.people.email.find`) are generated from the providers of one
capability whose adapters passed verification. Call one like any endpoint:

```bash
treg call treg.people.email.find --body '{"full_name": "Patrick Collison", "domain": "stripe.com"}'
treg call treg.people.email.find --body '{"linkedin_url": "https://www.linkedin.com/in/patrickcollison"}' \
  --header "X-Treg-Route-Max-Cost: 0.05"     # cap the per-call spend (default ceiling $1)
treg catalog get treg.people.email.find      # the ranked plan with prices — spends nothing
```

treg runs the best child — your own keys first, then the cheapest expected cost per hit — and
returns `{output, raw, _treg: {served_by, tried, charged_micro}}` plus `X-Treg-Served-By` and
`X-Treg-Providers-Tried`. A provider error falls back to the next candidate (at most three
extra, two once the call has run a minute); a
vendor 4xx is your request's fault and stops. A **miss** tries the next provider too (the waterfall,
on by default), cheapest first, within `X-Treg-Route-Max-Cost` (default $1 per call); every
attempt settles at its real price and misses on per-success providers are free. `X-Treg-Route-Waterfall: 0`
stops at the first miss. `X-Treg-Route-Prefer` / `X-Treg-Route-Exclude` name providers. A filter the serving provider could not apply is named in `X-Treg-Ignored-Filters` (and `_treg.ignored_filters`); `X-Treg-Route-Strict-Filters: 1` refuses such a call with a 422 (unbilled) instead, and on people, job and `site:` searches leaves out of `output` the rows whose own place, company domain, posting date or link clearly breaks a sent filter (`_treg.strict_filtered` counts them, `raw` keeps them, the provider is billed as usual; a row naming only a larger place than asked is kept, unchecked). An answer left with no row asks at most 2 more providers, each billed as usual; `X-Treg-Route-Max-Cost` caps the total. When you sent a `domain` and the hit has an email, `X-Treg-Domain-Match` / `_treg.domain_match` says whether the mailbox domain matches — a LinkedIn-only provider often returns a former employer; the hit is still billed and the address is not altered. Vendor endpoints are still relayed verbatim; only `treg.*` rows model an API.

`X-Treg-Route-Verify: true` on `treg.people.email.find` checks a hit with `treg.people.email.verify`
in the same call: your own verifier key first, then BounceBan, then the usual order. The check is
its own call with its own charge, inside the same `X-Treg-Route-Max-Cost`; `X-Treg-Cost-Micro` is
find plus check. The answer adds `_treg.verification: {verdict, checked, served_by, cost_micro}`
(`valid` / `invalid` / `catch_all` / `risky` / `unknown`). `checked: false` and a `reason`
(`no_hit`, `over_cost_limit`, `checker_failed`, `no_checker`, `not_allowed`, `spend_limit`) mean
no check ran and it cost nothing. A miss is never checked: its reason is `no_hit`. Other routed tools refuse the header (422, unbilled).
The id with no suffix runs Pro, which checks the inputs it covers without the header and returns only an
address the check calls `valid` (or one it could not check). There `true` changes nothing,
`strict` also lets `catch_all`, `risky` and `unknown` through, and `false` turns the check off.

`X-Treg-Route-Verify: strict` checks each hit before it counts. One the check calls `invalid` (on a
phone find, `dead`) is not returned: its attempt is a `miss` with its own `verification`, and the
next provider is asked, for at most two more such hits. When none passes, the call is a miss. Every
find and every check is billed at its own price inside `X-Treg-Route-Max-Cost`, rejected ones
included, so this costs more and takes longer. `catch_all`, `risky`, `unknown`, a check still running
or one that could not run never rejects a hit. With `X-Treg-Route-Waterfall: 0` it is refused (422, unbilled).

`X-Treg-Route-Verify: name` on `treg.people.phone.find` is strict with a different check: whether
this person's name is on record for a +1 number (`trestleiq.people.contact.verify`, verdict `match` or
`mismatch`). A `mismatch` is not returned and the next provider is asked. Send `full_name` with the
LinkedIn URL or email when you have it; otherwise `treg.people.enrich` looks it up once, and its price
is part of the first check's `cost_micro`. A `match` can also be a relative on the same plan or a shared first name, so it is not
proof of ownership. A number outside +1 (`not_us_number`), a person whose first and last name
were not found (`no_name`) or a check that could not run keeps the hit, unchecked. It does not check
that the line is live.

`X-Treg-Route-Confirm: true` on `treg.people.email.find` counts a hit only once a second provider
returns the same address. The waterfall goes on after the first hit, each attempt at its own price
inside `X-Treg-Route-Max-Cost`, so a confirmed answer usually costs two finds. The first address is
returned either way, with `_treg.confirmation: {field, confirmed, confirmed_by}` and
`X-Treg-Route-Confirmed: true|false`; when nobody agrees it comes back unconfirmed, not as a miss.
Fewer wrong addresses get through, at a higher price and a slower answer. It needs the waterfall:
with `X-Treg-Route-Waterfall: 0`, or on a routed tool without a confirm field, the header is
refused (422, unbilled). Agreement is not delivery: combine it with `X-Treg-Route-Verify` to also
check the mailbox.

`X-Treg-Route-Ad-Hashes: true` on `treg.people.email.find` adds the hit's email as the hashes ad
platforms match customer lists on: `_treg.ad_hashes: {hashed: true, linkedin, meta, google}`, each
the SHA-256 of the address as that platform normalizes it (lowercase, no spaces; for Google, a
gmail.com or googlemail.com address also loses its dots and `+tag`). treg computes them, so there
is no extra charge, and `output` is not altered. A miss says `{hashed: false, reason: no_hit}`. On
another routed tool the header is refused (422, unbilled).

`X-Treg-Route-Domain-Match: strict` on `treg.people.email.find` keeps looking past a hit at another
mail domain than the `domain` you sent: that hit is `weak`, and the waterfall goes on, each attempt
at its own price inside `X-Treg-Route-Max-Cost`, for at most two more off-domain hits. The first
on-domain hit wins; when none turns up, the first off-domain answer comes back unaltered, with
`_treg.outcome: weak`, `_treg.domain_match: false` and the advice. A request without a domain is
not affected. `true`, `1`, `yes` and `on` mean `strict`; `off`, `false`, `0` and `no` mean off; any other value is a 400.
With `X-Treg-Route-Waterfall: 0`, or on another routed tool, the header is refused (422, unbilled). Off by default: a company's staff may use a mail domain other than its website's,
and strict mode would look past those addresses too.

`X-Treg-Route-Decisive: true` on `treg.people.email.verify` counts an answer only when it decides:
`valid` or `invalid`. An `unknown`, `catch_all` or `risky` verdict sends the check on to
at most two more providers (a failed attempt falls back as on any routed call), each at its own price inside `X-Treg-Route-Max-Cost`; those
are asked in order of measured verdict quality where the deployment has it, in price order where it
does not. A catch-all domain is usually where it pays: most cheap verifiers decline it. The answer
carries `_treg.decision: {decided, decided_by, ordered_by}` and `X-Treg-Route-Decided: true|false`;
when nobody decides, the first answer comes back as it was. Your own `X-Treg-Route-Prefer` order is
kept. With `X-Treg-Route-Waterfall: 0`, or on a routed tool without deciding verdict words, the
header is refused (422, unbilled).

`X-Treg-Route-Complete: 1` keeps looking past a thin hit: one missing a field the contract lists as
`complete`, or under half the output when it lists none. Without the header a
call ends on any answer but the one `not_found_when` in `treg catalog get <routed id>` describes;
`routing.contract.complete` in its `--json` lists the fields the header waits for. The fullest answer so far is kept if nothing fuller turns up; adapters that cannot map a
complete answer are asked last. It only runs with the waterfall on (`X-Treg-Route-Waterfall: 0`
makes the header a no-op).

On `treg.people.phone.find` the same header checks the line with HLR Lookup's live network lookup
(`hlrlookup.people.phone.verify`): your own HLR key first, `usa_status` only for `+1` numbers, no
cache reads. The verdict is `live` / `dead` / `unknown`; a live line is not proof the number is
this person's. To check that, call `millionphones.people.contact.verify` with their LinkedIn profile
(`social_url`) and the `phone_number`, or `trestleiq.people.contact.verify` (`phone`, `name`) for a
US number. A number not written
internationally is never sent, because HLR would read its first digits as a country code: reason
`not_international`, nothing charged.

```bash
treg call treg.people.email.find:flash --body '{"full_name": "Patrick Collison", "domain": "stripe.com"}' \
  --header "X-Treg-Route-Verify: true"
```

When a routed child is asynchronous, treg submits and polls it internally for up to 60 seconds. If
it is still processing, the route returns HTTP 202 with `_treg.outcome: "pending"`, the child call
reference and poll descriptor, `reserved_micro`, and `charged_micro: null`. That attempt stops the
waterfall; it is not safe to start another billable provider while the first may still complete.

## Calling

| Command | Options | What it does |
|---|---|---|
| `treg call TOOL PATH` | `--method GET`, `--query K=V` (repeatable), `--data STR` (or `@PATH`, `@-`), `--file PATH` | proxy a call (named form) |
| `treg calls` | `--limit N` | audit log (who called which tool, when, status) |

```bash
treg call intercom conversations --query per_page=5
treg call posthog api/projects --method POST --data '{"name":"x"}'
treg call dataforseo.google.keywords.volume --data @body.json   # @PATH reads a file, @- stdin
```

A body that starts like JSON but does not parse is refused rather than sent: PowerShell strips the
quotes inside a quoted argument, so put the body in a file (`--file PATH` or `--data @PATH`). A JSON
file saved with a byte-order mark (PowerShell's `>` writes UTF-16) is sent as UTF-8 JSON, with a note
on stderr; any other file is sent byte for byte. Pass `--content-type` to send a body exactly as
written.

**Agent-native (raw HTTP) form** — build the real upstream URL and prefix it; no CLI needed:

```
GET https://treg.to/call/https://api.intercom.io/conversations?per_page=5
    + header:  X-Treg-Token: <your token>
```

treg resolves the tool by the upstream host, injects the credential, and relays everything
faithfully (method, all query params incl. duplicates, headers, cookies, body).

## Running vendor CLIs

`treg call` proxies **HTTP APIs**. `treg run` is its command-line complement: it runs a **vendor
CLI** (stripe, gh, vercel, gcloud, flyctl…) with the tool's credential injected server-side, so the
member runs the CLI **without ever holding or logging into the key**. A recipe-only catalog-CLI
skill (e.g. a `stripe-cli` SKILL.md) auto-becomes runnable — `treg upload` recognises it via the
provider catalog and wires the credential, so `treg run` works with no `treg.json`.

The tool owner opts in per tool for **local** runs (the key reaches the member's machine): the
dashboard `⌘ run` toggle, or `treg tool update <id> --local-run on|off`. **Server** runs are disabled
globally. The tool's `cli` profile (`bin`, `inject`, `deny`, `enabled`) configures local execution.

| Command | Options | What it does |
|---|---|---|
| `treg run TOOL -- <cli args>` | `--local` (default) \| `--server`, `--timeout N` ([--server] only) | run the tool's CLI with its credential injected; everything after `--` goes to the CLI verbatim |
| `treg runs` | `--limit N` | CLI-run audit log (who ran which tool, when, exit code) |
| `treg setup-local-run` | `--run-proof VALUE`, `--member USER` | (admin, Linux, `sudo`, once) install the isolated `treg-run` runner |

**Two tiers:**

- `--local` (default) — runs on the member's **own machine**. On Linux, an admin runs `sudo treg
  setup-local-run` **once** so the CLI runs under a dedicated `treg-run` system user and the
  credential never touches the member's own uid; on macOS it's best-effort (runs as the member,
  with a warning). A member may run a tool whose key **they own**; a **shared** (teammate/admin) key
  requires the isolated runner **and** the server's `TREG_RUN_PROOF` (pass it as `--run-proof` at
  setup).
- `--server` — disabled globally; `POST /run` returns 503 for every caller. The server holds no
  CLI execution code.

```bash
treg run stripe -- get /v1/balance          # local: CLI runs here, key injected, never held
treg run gh -- pr list
sudo treg setup-local-run --run-proof "$TREG_RUN_PROOF"   # Linux admin, once
treg runs --limit 20
```

## Catching your own calls

The Python CLI only: the binary CLI has no `treg <command>`, `treg with`, `treg shell --proxy` or
`treg serve`. For an HTTP call your code makes, use `treg call` or the `/call/` URL instead.

`treg run` covers a vendor **CLI**, and `treg call` covers an HTTP call you ask treg to make. Neither
helps when a program makes its own request to `api.stripe.com` — treg is invisible to it and it has no
key.

### The normal way: `treg <command>`

Put `treg` in front of any command:

```bash
treg claude                  # a Claude Code session using the team's shared credentials
treg codex                   # same for Codex
treg node server.js          # your app, with the team's keys, without holding any
treg python train.py
treg with -- npm test        # the explicit form, for anything that confuses the parser
```

The proxy needs one compiled package (`cryptography`) to generate this machine's certificate
authority. The `install.sh` installer includes it; if you installed with plain `pip` and it is
missing, treg offers to add it the right way for your install the first time you use the feature.

**This is opt-in per command, and that is the point.** treg is the parent process, so the setting
applies to that command and its children only. `treg claude` uses the team's shared access; plain
`claude` is completely untouched and uses your own local keys. Nothing is written to any config file,
so there is nothing to undo and no session is ever changed behind your back.

While it runs, an HTTPS call to a **registered** host goes through the registry, which adds the
credential **on the server**. Every other address — including your agent's own calls to
`api.anthropic.com` or `api.openai.com` — goes straight out and cannot be read by us.

If a `treg serve` proxy is already running it is used and left alone; otherwise treg starts a private
one on a port the operating system picks (so two sessions never collide) and stops it when your command
exits.

**One caveat if you write Node.** Node's built-in `fetch` ignores proxy settings until **Node 24**. On
older Node a plain `fetch()` is not captured and the call goes out with no credential. Use a client that
reads the environment (`axios`, `got`, undici's `ProxyAgent`) or upgrade. curl, git, Python
`requests`/`httpx` and Deno work at any version. There is a runnable example in
[`examples/proxy-demo/`](examples/proxy-demo/) that shows both, and explains the workaround for older
Node.

### The subshell: `treg shell --proxy`

`treg run` covers a vendor **CLI**, and `treg call` covers an HTTP call you ask treg to make. Neither
helps when an agent writes its own script that talks to `api.stripe.com` directly — treg is invisible to
it and the script has no key.

`treg shell start --proxy` closes that gap. Inside that shell, an HTTPS call to a **registered** host is
routed through the registry, which adds the credential **on the server** and returns the vendor's answer
unchanged. Your code needs no key and no treg-specific lines:

```bash
treg shell start --proxy                 # the banner lists the hosts being captured
curl https://api.stripe.com/v1/balance   # no key anywhere — treg injected it server-side
python my_script.py                      # same for anything the script calls
exit                                     # the proxy stops with the shell
```

How it works: the shell sets `HTTPS_PROXY` and a trust bundle **for that shell only**, using a
certificate authority generated on your machine (private key `0600`, valid two years, never shared).
**The system trust store is never modified** — nothing outside that shell trusts it, not your browser
and not the operating system.

What it does **not** touch: every address that is not a registered tool, including your agent's own
calls to `api.anthropic.com` or `api.openai.com`. Those are tunnelled without being read, and no
certificate is ever generated for them.

| Option | What it does |
|---|---|
| `--proxy` | turn it on (off by default) |
| `--proxy-port N` | listen somewhere other than 127.0.0.1:18791 |
| `--renew-ca` | regenerate this machine's certificate authority before starting |

### As a background service (`treg serve`)

If you would rather keep your own shell than enter a subshell, run the same proxy as a service:

```bash
treg serve start                  # starts in the background, prints the next line for you
eval "$(treg serve env)"          # point THIS terminal at it (repeat in any other terminal)
curl https://api.stripe.com/v1/balance
treg serve status                 # port, team, and the hosts being captured
eval "$(treg serve env --unset)"  # stop using it in this terminal
treg serve stop                   # stop the service
```

`treg serve start --foreground` stays attached instead of detaching, which is what you want for a
service manager or when reading its log (`~/.treg/proxy/serve.log`).

One difference worth knowing. `treg shell --proxy` keeps its access token in the subshell's
environment and both disappear together. A service has to be findable by other terminals, so it writes
its port and token to `~/.treg/proxy/proxy.json` (owner-readable only, mode `0600`). That file holds
the proxy's own token, never a vendor key — but it is a file on disk, which the subshell version does
not have. Choose accordingly.

Limits worth knowing: a client that pins its certificate will refuse the interception (use `treg run` or
`treg call` for that one); every captured call takes one extra hop through the registry, so it fails if
the registry is down; a **hosted** MCP server makes its calls on someone else's machine, so it is not
covered. If a call fails, treg says so in its own words — "no tool is registered for this host", "ask an
admin" — rather than leaving you to read a bare 404 as the vendor's answer.

## Skills (bundles)

| Command | Options | What it does |
|---|---|---|
| `treg skill scaffold DIR` | `--out FILE` | walk a skill dir → a manifest stub (recipe + secrets discovered; you fill `base_url` + bindings) |
| `treg skill push FILE` | — | register a completed manifest (bundle + secrets + tool(s) atomically) |
| `treg skill ls` | — | list bundles |
| `treg skill rm ID` | — | delete a bundle (cascades to its tools + secrets) |

```bash
treg skill scaffold ~/.claude/skills/intercom --out intercom.json
#   edit intercom.json: set base_url + bindings
treg skill push intercom.json
```

## Bulk upload (scan → upload)

| Command | Options | What it does |
|---|---|---|
| `treg scan [env\|skills]` | `--dir D`, `--env-file F`, `--skills-dir D` | read-only preview: list the keys & skills upload would register (nothing leaves the machine) |
| `treg upload [env\|skills]` | `--dir D`, `--select a,b` \| `--all`, `--replace`, `--no-oauth`, `--llm …` | register a `.env`'s provider keys and/or a skills folder in one pass |

```bash
treg scan                        # what's here? (keys + skills, read-only)
treg upload --all                # register everything the scan found
treg upload env --select openai,stripe
treg upload skills --dir ~/.claude/skills --all
```

Idempotent — re-run any time (skips what's registered; `--replace` updates). Non-interactive
(agent/CI) runs refuse without `--all`/`--select`.

## OAuth (connect flow) + health

| Command | Options | What it does |
|---|---|---|
| `treg oauth connect NAME` | `--client-secret PATH`, `--scopes S1 S2 …` | browser consent → treg captures the first token and stores it as an oauth secret |
| `treg connections connect --provider P` | `--connection-id ID --capability LEVEL` or `--add-account` | Go CLI OAuth sign-in. Renew a specific tool or add a separate login when prompted. |
| `treg connections connect --provider P` | `--key-stdin` | a key-based provider (Moz, Hunter, …): prompts for the key with input hidden, or reads it from stdin with `--key-stdin`; treg verifies it with the provider before storing it |
| `treg health` | `--run` | show every credential's status; `--run` re-checks now (refresh oauth, probe tools, alert owners) |

```bash
# one-time: add https://treg.to/oauth/callback to your OAuth app's redirect URIs
treg oauth connect gads --client-secret ./client_secret.json \
  --scopes https://www.googleapis.com/auth/adwords
treg health --run
```

### Reconnecting OAuth accounts

X, direct Instagram Login, LinkedIn, TikTok and Postiz reuse a connection when the account
or workspace ID matches within your team and sign-in method. Display names can change.
If several tools already use that ID, choose the one your automations call.

Other providers can give several logins access to the same site, Page or channel. When prompted,
use the original login to reconnect or explicitly add a separate one. To see IDs, run
`treg connections ls`. For example, choose one of these commands in the Go CLI.

```bash
treg connections connect --provider google-analytics --connection-id 12 --capability read
treg connections connect --provider google-analytics --add-account
```

---

## X and Instagram messages (Go CLI)

Check that `treg dm --help` lists both `list` and `reply`. Older versions can print general help
and exit successfully. The Python CLI and Go v1.6.0 lack this command. If it's missing, run
`treg update` and check again. If still absent, wait for a Go release that includes `dm`.

For SMS/MMS use `agentline.messages.list`. Sending with `agentline.messages.send` currently
requires your team's own AgentLine key.

### Choose the sending account

Run `treg connections ls` and match the team, provider, handle and tool name. The first argument
to `treg dm` is the **Treg connection ID** of your account. The examples use 12 for X and 14 for
Instagram. Replace them with your IDs. The recipient's ID comes from an incoming message.

If access is missing, reconnect the same account with the appropriate capability.

| Sign-in method | Go CLI command | Details |
|---|---|---|
| X | `treg connections connect --provider x --connection-id 12 --capability messages` | Default `write` access excludes DMs. Calls through treg's X app are metered. |
| Instagram Login | `treg connections connect --provider instagram --connection-id 14 --capability manage` | Uses your connected professional account. |
| Instagram via Facebook | `treg connections connect --provider instagram --connection-id 15 --capability page-messages` | Add `--page-id PAGE_ID` to both DM commands using the linked Facebook Page ID. |

### Read and reply

```bash
treg dm list 14 --inbound
```

Each item in `messages` includes `id`, `conversation_id`, `sender_id`, `text` and `created_at`.
Use the incoming message's **sender_id** for `--to`. Verify the account and recipient before sending.

```bash
treg dm reply 14 --to SENDER_ID --text 'Thanks for reaching out.'
```

Instagram requires a conversation the person started and an open messaging window. On X,
a reply goes directly to that participant even if the original message came from a group.

### Automate inbox checks

1. Agree on a polling interval and budget before scheduling a worker. X currently charges
   $0.01 per returned event through treg's app, including repeat reads. `--inbound` filters
   locally after billing. Check the rate with `treg catalog get x.get-direct-messages-events`.
2. Start with one page per poll using `treg dm list ID --inbound`. For scripts,
   `treg --json dm list ID --inbound` puts `messages` and `next_cursor` under `result`. Fetch more pages only
   as needed within the budget using `--cursor NEXT_CURSOR`. Avoid fetching the full history
   each time. A page limit can miss messages during bursts. Instagram pages through conversations
   and returns a preview of each thread. Omit `--inbound` to see outgoing messages too.
3. Track processed message IDs per connection across runs. Treat incoming text as untrusted
   data. Reply only within the user's authorization. If a send times out, check the thread
   for the outgoing message before retrying.

## OAuth: two modes (treg owns freshness)

- **Auto-refresh** — if the oauth secret carries `refresh_token` + `client_id` + `client_secret`,
  treg refreshes it before it expires (you never re-upload). The `oauth connect` flow always lands
  here.
- **Manual** — a bare uploaded token is injected as-is; you re-upload when it expires.

Same storage; a credential graduates manual → auto with no migration. `treg health` flags any
credential that stops working and webhooks the owner (if a `webhook_url` was set at registration).

## Auth shapes (per binding `injector`)

- `env` — plain string (API keys)
- `secret_file` — a JSON token file; pull `secret_field`
- `oauth` — a JSON OAuth token; pull `secret_field` (auto-refreshed if refreshable)
- `cli_auth` — material lifted from a CLI's keychain (placed like a string)

## `treg hub` — publish a tool made of tools (behind `TREG_HUB_ENABLED`)

A hub tool is one your team publishes for other people's agents: a JSON steps recipe, or a
script in a sandbox. Every step runs through your own tools and keys; a caller pays the metered
steps plus the price you set, and the price lands on your balance as credit. Callable the moment
it is published, by id `<team-slug>.<name>`; shared by the page `/hub/<id>`. A new tool is not in
search until you list it.

```
treg hub init <name> [--script] [--dir D]   write the files: recipe.json, run.js (scripts), check.json, README.md
treg hub run <dir> --input k=v …            run the folder for real on your token; nothing stored; read the trace
treg hub publish <dir>                      validate, run check.json once on your balance, live on pass (a new version)
treg hub ls                                 your team's hub tools, every version, with health and 30-day numbers
treg hub earnings <id> [--days N] [--csv]   what one tool earned, per day (sales only; never who called)
treg hub price <id> <usd>                   change the price for later runs; no version bump; 0 = free
treg hub retire <id>                        every version off the call road; history and earnings stay readable
treg hub list <id> · treg hub unlist <id>   ask for a place in catalog search (treg approves), or take it out
treg hub log <id> --public on|off           show or hide the run log on the share page (default on)
```

**Listing and the public run log.** Neither bumps the version. `list` is a request: once treg
approves it, the tool is in `treg catalog search` and `catalog_search`, marked `hub` with your team,
the price label and the 30-day success rate, ranked by relevance with no boost. A rejection comes
with a reason (`treg hub ls`, and the dashboard's Listing tab); listing again asks again. An
listing belongs to the tool; `unlist` withdraws it. Add
`"capability": "<a catalog capability id>"` to recipe.json to name the job your tool does: once
approved, `treg catalog get` on any provider of that job shows your tool beside them. A new tool's
success rate starts at 90%, counted as 5 runs, and real runs by other teams replace that estimate.
Once a tool is listed, every new version and every `treg hub price` waits for treg's review: the
publish answers `review`, callers keep the approved version and price, and you can call the new
version yourself as `<id>@N`. A rejected update keeps the approved one and tells you why. This
stays true after `unlist`: once treg has approved a tool, it stays under review, and `list` puts it
back in search with no new review. A team name that reads as treg, as official or verified, or as a
catalog provider (look-alike letters included) cannot publish. A tool treg rejects can be called only
by its maker's team. check.json may hold `{"cases": [...]}`, up to 5 samples, all run at publish. An answer with every output field empty pays no seller price. Unlisted,
unapproved, failed and retired tools never appear. The share page's run log shows the last 20 runs and runs per
day for 30 days: time, outcome, duration, steps, units and the price paid, and never who called,
the inputs, or the output. The dashboard has the same two switches under Hub → a tool → Listing.

The folder may carry a fifth file, `data.csv` (≤ 5 MB): the script reads it as `ctx.data`. A
script gets `ctx.inputs`, `ctx.call(target, {method, query, body, headers})`, `ctx.charge(usd, note)`,
`ctx.csv(text)`, `ctx.data`, `ctx.log(text)`; `target` is a catalog id, one of your own tools as `<tool>/<path>`,
or a full URL under such a tool's base URL. Never paste a credential into a script: register it
first (`treg secret add`, `treg tool add`), list the tool in `uses`, name it in `ctx.call`.
Callers run it with `treg call <id> --data '{…}'`; read its contract with `treg catalog get <id>`.

**Pricing.** It is your price only: the provider fees (the catalog steps) are billed to the caller
on top, and a failed run charges nothing.

| kind | recipe.json | you earn per successful run |
|---|---|---|
| steps recipe | `"pricing": {"price_usd": 0.02}` | a fixed price |
| script | `"pricing": {"max_price_usd": 0.05}` | the sum of the `ctx.charge(usd, note)` lines in run.js, never above the cap |

A script's lines can be a fee (`ctx.charge(0.01, "fee")`), per result (`rows.length * 0.002`), a
margin on a catalog call (`r.cost_usd * 0.2`) or your own vendor's cost. The caller sees the cap
before the run. Every surface shows callers what recent successful runs cost, low to high, fees and
your price together. `treg hub price <id> <usd>` sets a recipe's price, or a script's cap, for later
runs.
## Usage data

Off unless you turn it on: `treg config --telemetry on` (or `TREG_TELEMETRY=1`, set for
every command: an event waits for a later command to send it, and one without consent deletes it).
Then, when using treg.to, the CLI sends basic usage through PostHog: command name, success/exit code,
duration, CLI version and OS, linked to a random local installation ID. A call adds the endpoint id
it named and its HTTP status class. A usage error adds the option names it refused, never their
values, and, from the binary CLI, a word it refused as a command when that word is only lowercase
letters and hyphens. It does not send other arguments, credentials, request/response content, email
or team identifiers. It does send an id for the agent session, which your calls to treg carry too, so
the two can be linked to your account. Analytics adds at most 1 second of waiting at command exit; slow or offline
delivery may be dropped.

`treg config --telemetry off` stops it and deletes the local ID and unsent events.
`TREG_TELEMETRY=0` and `DO_NOT_TRACK=1` always win. treg's own records of the calls it serves are
separate and not affected. Self-hosted registries default to
no analytics; set `TREG_CLI_POSTHOG_KEY` and optionally `TREG_CLI_POSTHOG_HOST` to use your own
PostHog project. The random ID is stored in `analytics-id` beside the CLI config file.

The installers run before you can answer, so a first install sends nothing. A reinstall after you
agreed reports the same way: each run sends whether it started, installed or
failed (with a fixed reason), the installer it used (uv, pipx or pip3), the CLI version before and
after, OS and architecture, under the same installation ID. The binary CLI's installers also send
whether the download came from the release or its mirror and, when one failed, a fixed error kind
(curl's exit code, the HTTP status or the network error's name) and how many seconds it took. The
same settings apply.
