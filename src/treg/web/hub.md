# Publish a tool made of tools (the hub)

The `treg hub` commands below are in the Python CLI only. With the binary CLI, use the MCP tools
`hub_create`, `hub_update` and `hub_mine`.

**A hub tool is a tool your team publishes, made of other tools:** a JSON steps recipe, or a script
that runs in a sandbox. Every step runs through the team's own tools and keys; a caller pays the
metered steps plus the price you set, and your price lands on your balance as `earned` credit,
spendable at once. It is callable the moment it is published, by id `<team-slug>.<name>`, from any
agent with a treg token. A new tool is not in search: share its id or its page `{BASE}/hub/<id>`. Ask
for a place in search with `treg hub list <id>`: once treg approves, it appears in `catalog_search`
as `kind: "hub"`. With `"capability": "<capability id>"` in recipe.json, an approved tool is also
listed beside that job's providers in `catalog_get`, its success rate an estimate until about 20 runs
by other teams. Once approved, every new version and every price change waits for treg's review
while the approved one keeps serving, even after `treg hub unlist`; you can try a new version as
`<id>@N`. A tool treg rejects serves only your own team.

**One folder, four files.** `treg hub init <name> --script` writes a skeleton:

```
recipe.json   the manifest: name, summary, inputs, uses, output, pricing; steps OR "script": "run.js"
run.js        export default async function run(ctx) { ... }   (script recipes only)
check.json    sample inputs and the output fields the check must find; run once for real at publish
              (or {"cases": [...]}, up to 5, for example one per path through your tool)
README.md     what it does, for a human
```

**recipe.json rules** (publish refuses anything else and names the field): `summary` is 1-200
characters, the first thing an agent reads. An input takes only `type` (string, int, float, bool,
list, object), `default`, `example`, `note` (its description), `min`, `max` and `secret`. An input
without a `default` is required; every non-secret input needs an `example` or a `default`, and an
`int` needs a `max`.

**Never paste a credential into a script.** Register a key the team does not hold yet first, then
name its tool; the script only ever sees the name:

```
treg secret add SUPABASE_SERVICE_KEY --value <the key>
treg tool add supabase --base-url https://<ref>.supabase.co \
  --bind "secret=<ID>,name=Authorization,format=Bearer {secret}"     # then list "supabase" in `uses`
```

**What a script gets:** `ctx.inputs` (checked against the manifest); `ctx.call(target, {method,
query, body, headers, timeout_s})` → `{status, headers, json, text, timed_out, cost_usd}`, where
calls in one `Promise.all` run four at a time and a call past its `timeout_s` returns `{status: 0,
timed_out: true}` while the run goes on; `ctx.charge(usd, note)`; `ctx.csv(text)`; `ctx.data`, the
rows of a `data.csv` uploaded with the tool (5 MB at most, read-only); and `ctx.log(text)`. No
network, no files, no `require`: `ctx.call` is the only road out, and its `target` must be in the
manifest's `uses`: a catalog id, one of the team's own tools as `<tool>/<path>`, or a full URL under
such a tool's base URL. Your own server is a tool too: `treg tool add my-api --base-url
https://api.mine.com` (a key is optional; a public Google Sheet needs none). Limits: 120 s, 20
calls, 64 MB, four runs at a time per team. None of the team's own tools may point at treg itself. A
steps recipe names its calls in `steps` instead and reads earlier answers with references
(`$input.x`, `$step.path`, `$step[]`, `$step.length`).

**Pricing is your price only.** The provider fees of the catalog steps are billed to the caller on
top, and a failed run pays no seller price, but the steps that ran are still billed.

- A steps recipe: `"pricing": {"price_usd": 0.02}`, a fixed price per successful run (0 is free).
- A script: `"pricing": {"max_price_usd": 0.05}`, and the price itself in run.js with
  `ctx.charge(usd, note)`, as many lines as needed: a fee (`ctx.charge(0.01, "fee")`), per result
  (`ctx.charge(rows.length * 0.002, "per row")`), a margin (`ctx.charge(r.cost_usd * 0.2, "20%
  margin")`). The caller sees the cap before the run, the run settles at the sum of the lines, and a
  line that would pass the cap stops the run. Without a `pricing` block the tool is free and
  `ctx.charge` is refused.
- The whole run is capped by the caller's `X-Treg-Run-Max-Cost`, else the tool's own
  `"limits": {"cost_usd": 3}`, else $1.00. A run that would pass it stops and returns nothing, so a
  script making several paid calls adds up `cost_usd` and stops early with what it has.

**The road:**

```
treg hub run . --input domain=figma.com   # a real run on your own token; nothing stored; read the trace
treg hub publish .                        # validate, run check.json once on your balance, live on pass
treg hub ls · treg hub earnings <id>      # your tools and their review state; what one earned per day
treg hub list <id> · treg hub unlist <id>  # ask for a place in catalog search, or leave it
treg hub log <id> --public off             # hide the run log on your share page (shown by default)
```

A refusal names the exact field and rule to fix. Over MCP the same moves are `hub_create`,
`hub_update` and `hub_mine`. A caller runs a hub tool with `treg call <team>.<name> --data '{...}'`
or `POST {BASE}/call/<id>`, and gets `output`, `usage` (the steps' cost plus your price) and the
`trace`. The newest live version serves; `<id>@N` pins an older one for 30 days after a newer one
lands. The share page's run log shows the last 20 runs (time, outcome, duration, steps, price),
never who called, nor inputs or output.
