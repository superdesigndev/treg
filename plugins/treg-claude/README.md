# treg for Claude

This plugin connects Claude to treg's catalog of external data APIs: SEO and search results,
backlinks, social profiles, company and business-contact enrichment, ad libraries and web data.
Claude searches the catalog by the task, reads an endpoint's parameters, price and measured
reliability, and then calls it. treg keeps the provider credentials on its server, so you never
paste an API key into Claude.

## What it contains

The skill in `skills/treg/SKILL.md` guides Claude through the tools on one remote MCP server,
`https://treg.to/mcp/`. The plugin runs no local code, installs nothing, and has no hooks or scripts.

- Find and compare data APIs with `catalog_search` and `catalog_get`. Request a missing
  capability with `catalog_request`.
- Use `call` for catalog APIs and your own tools. Claude asks for your approval before each
  write. Use `call_media` only for raw `audio/*` responses.
- Check a pending task with `task_status` or recover a stored answer with `call_result`.
- Check your team's `balance`, list your own tools with `my_tools` and find saved provider
  resources with `resources_list`.
- Claude uses `feedback`, `review`, `mark` or the optional `prior` review on `call` only when
  you explicitly ask.

## What it sends and where

- Tool calls go to `https://treg.to/mcp/`. You sign in to treg with OAuth the first time.
- For a catalog call, treg sends your request to the provider that serves that endpoint, with the
  provider credential added on treg's server, and returns the provider's answer unchanged.
- Metered calls use your team's prepaid treg balance. Claude makes a single call of $0.01 or
  less at the listed price and reports the cost. Before any call over $0.01 or a batch loop, it tells
  you the price or cap and waits for a yes.

Privacy policy: https://treg.to/privacy. Terms: https://treg.to/terms.

## Example prompts

- "Find the top backlinks pointing to example.com."
- "What are the Google search results for 'best crm for startups' in the US?"
- "Get the company profile and headcount for stripe.com."

## Help

Documentation: https://treg.to/plugins/claude. Support: https://treg.to/support.
