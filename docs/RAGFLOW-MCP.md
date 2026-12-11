# Treg catalog discovery in RAGFlow

[RAGFlow](https://github.com/infiniflow/ragflow) can add treg as an external MCP server. This guide
covers the manual bearer-token setup, a JSON import template and free catalog discovery. It was
checked against RAGFlow v1.1.0 source (its frontend import schema and backend header functions)
and against treg's live catalog; a full RAGFlow UI connection test has not been run.

Start with catalog discovery, which does not run a provider search.

## Connect

1. Open **User settings → MCP → Add MCP**. Set **Name** to `treg`, **URL** to
   `https://treg.to/mcp/`, and **Server type** to **Streamable HTTP**.
2. Enter a treg team token in **Authorization Token**, without the `Bearer ` prefix: one minted by
   `treg org agent-new <name>`, or the team API key from the dashboard. RAGFlow sends it as
   `Authorization: Bearer <token>`. Use your trusted RAGFlow deployment over HTTPS; keep the
   token out of prompts and shared files.
3. Refresh **Tools available**, confirm that `catalog_search` and `catalog_get` appear, then save.
   This checks authentication and tool discovery, not paid tool execution.

## JSON import

[examples/ragflow-mcp.json](examples/ragflow-mcp.json) uses the same connection:

```json
{
  "mcpServers": {
    "treg": {
      "type": "streamable-http",
      "url": "https://treg.to/mcp/",
      "authorization_token": "REPLACE_WITH_TREG_TEAM_TOKEN",
      "headers": {
        "Authorization": "Bearer ${authorization_token}"
      }
    }
  }
}
```

Replace the placeholder in a private local copy before import; the file unchanged cannot
authenticate. RAGFlow substitutes `${authorization_token}` from the configuration's
`authorization_token` field, not from the operating system environment, so setting `TREG_TOKEN` in
the backend environment does not populate this import.

Prefer the password field above to avoid creating a credential file. RAGFlow holds the saved
credential server-side and masks ordinary configuration responses; explicit configuration
downloads include credentials. Delete temporary credential files after import and do not share
exports. Use a team-scoped token (`treg org agent-new <name>` or the dashboard team API key):
treg's MCP server does not read a team header, so an unpinned identity token whose holder belongs
to several teams can be refused as ambiguous.

## Discover tools

In an **Agent** component, add `treg` and select **only** `catalog_search` and `catalog_get` in its
tool settings. Leave all other tools unchecked; adding a server starts with no tools selected, and
it does not approve spending.

Ask the agent to find tools for "Google organic search results", then inspect
`treg.google.serp.organic` with `catalog_get`. Check the run's tool calls: only those two catalog
tools should run. They are free treg discovery operations; RAGFlow's model usage has separate
costs.

## Paid calls stay opt-in

Before enabling `call`, get the user's approval for the query and budget, inspect the current
catalog entry, and pass an explicit per-call cap in the `call` tool's arguments:
`"max_cost_usd": 0.05` requests a USD 0.05 ceiling (or send `"headers":
{"X-Treg-Route-Max-Cost": "0.05"}` in the same call's arguments). Do not put it in the MCP
connection headers in RAGFlow; the cap travels with each `call`, not with the connection. A
routed call pays for each provider it tries before a hit and defaults to a USD 1 ceiling, so an
explicit `max_cost_usd` is what bounds its spend. treg checks the reservation against the cap;
final settlement enforcement depends on the provider. It is not a RAGFlow UI spending limit, a
total run budget, or a guaranteed exact price. Routed SERP pricing varies, and
`usd_per_call: null` is not zero. See the
[current route](https://treg.to/catalog/endpoints/treg.google.serp.organic) and the
[cap semantics](https://treg.to/integrate.md).

After an approved call, report the source URLs the provider actually returned and the response's
`cost_usd` and `call_id` when present. Mark missing billing evidence as unknown; do not invent
sources or substitute a catalog estimate for an actual charge. Queries reach treg, and executed
tool inputs can also reach the selected provider or a connected team account, so review what you
send before enabling execution.
