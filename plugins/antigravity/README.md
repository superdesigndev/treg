# treg for Google Antigravity

This plugin connects Google Antigravity to treg's hosted MCP server (`https://treg.to/mcp/`) and
adds the `treg` skill. Through it, Antigravity can search and call a catalog of external data tools
and generative models - SEO and SERP data, keyword volume, backlinks, social profiles and trends,
people and company enrichment, ad libraries, web scraping, and image, video, voice and music
generation - plus your own tools that your team registered in treg, without holding provider API
keys locally.

## What's included

- `mcp_config.json`: connects to `https://treg.to/mcp/` over Streamable HTTP with OAuth sign-in.
  The plugin holds no credentials, runs no local code, and installs no hooks or scripts.
- `skills/treg/SKILL.md`: teaches Antigravity how to search the catalog by the job, inspect
  parameters, price and observed reliability with `catalog_get`, ask before any
  call over $0.01 or a batch loop, and call tools cleanly.

## Install

From the Antigravity CLI:

```bash
agy plugin install https://github.com/superdesigndev/treg/tree/main/plugins/antigravity
```

Then sign in to the server once:

- **Antigravity App**: open **Customizations > Installed**, open `treg`, and complete OAuth sign-in
  on its **Accounts** or **MCP** tab.
- **Antigravity CLI**: run `/plugin` (expand `treg` under **Installed** and choose **Sign in**) or
  `/mcp` to complete browser sign-in.

When you want a free connection check that makes no provider call, ask Antigravity:
`"Use catalog_get to show the inputs and pricing for treg.web.search, then stop."`

## Cost and data

treg uses a prepaid team balance. Catalog calls made on treg's keys are billed at the price
`catalog_get` shows before the call, and the skill tells Antigravity to
ask you before any call over $0.01 or a batch loop. Calls on your own tools (API keys and connections your team
registered) are not billed by treg, except X connections using treg's own X app where X bills per
call.

For each tool call, treg injects the provider credential on the registry server, relays your
request to that endpoint's provider, and returns the provider's answer.

Privacy policy: https://treg.to/privacy · Terms: https://treg.to/terms · Support:
https://treg.to/support · Docs: https://treg.to/llms.txt
