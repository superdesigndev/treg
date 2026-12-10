---
name: treg
description: Use the treg connector for live external data and media generation. The catalog covers people and company enrichment, SEO and SERP data, backlinks, Google Maps and local places and reviews, social and trends, ads, job listings, e-commerce, web scraping, and image, video, and audio generation.
---

# treg

Use the treg MCP connector at `https://treg.to/mcp/`. treg supplies provider credentials on its server.
If the tools are missing or say sign-in is required, have the human connect treg in the app's MCP
settings and wait for sign-in.

## Tools

| Tool | Use it for |
|---|---|
| `catalog_search` | Find tools by task, such as "work email" or "backlinks for a domain". |
| `catalog_get` | Read a tool's inputs, pricing, call template, and alternatives with measured reliability and speed. |
| `call` | Run a catalog tool by endpoint ID or one of the team's own tools by `<tool-name>/<path>`. |
| `call_media` | Get native MCP audio from an audio-producing tool, such as text-to-speech. |
| `call_result` | List recent calls or read a stored response by call ID. |
| `resources_list` | List durable provider resources the team created on treg's credentials, such as voices. |
| `balance` | Check the team's prepaid balance and holds. |
| `my_tools` | List the tools and connections the team registered. |
| `catalog_request` | Request a capability if the catalog has no match. |
| `feedback` | Send a problem report or suggestion to treg **only when the user asks**. |

## Flow

1. Search with `catalog_search` using the task in plain words. A `strong` verdict means the tools
   fit, and `closest` means check their inputs before choosing. If nothing fits, file a one-line
   `catalog_request`, check any `matches` in its reply, and tell the human.
2. Prefer a routed `treg.<capability>` endpoint when it fits. Examples include `treg.web.search`,
   `treg.web.extract`, `treg.google.serp.maps`, `treg.people.email.find`, and
   `treg.people.email.verify`. treg selects a provider and can fall back when it fails or misses.
   If you need provider-specific inputs or options, choose a provider from `catalog_get`'s
   `siblings` or, for a routed endpoint, its `routing.plan`.
3. Read `catalog_get` for the chosen endpoint before calling. Check the pricing and fill in its
   `call_template` with the task's values. Use `query` for explicit URL parameters and `body` for
   the payload. Keep `params` where the template uses that shorthand.

## Budget

Use the price and billing unit from `catalog_get` to estimate the total for the requested volume.
Agree on that budget with the human before the first paid call, including any planned batch loop.
For metered calls, set a positive USD ceiling with `max_cost_usd` on `call`, or use
`X-Treg-Route-Max-Cost` in `headers`, including on `call_media`. treg refuses reservations above
that ceiling. Track `cost_usd` across calls and get agreement before exceeding the task budget.

## Recover a response

If `call` or `call_media` returns `async_task`, follow its polling hint. For a directly submitted
task treg settles in the background, pass its `call_id` to `call_result` to read the stored answer.

If a response timed out, dropped, or was truncated, check `call_result` first. Pass the `call_id`
if you have it. Otherwise omit it to list recent calls and find the matching entry with
`has_result`.
Reading a stored response is free. Follow `page.next_offset` as the next `offset` and join the
`body_text` pages in order. Lower `max_chars` if the host cuts a page.

Set an `idempotency_key` on replayable calls you may need to retry. To retry, resend the same
request and key. A `replayed: true` response returns the stored answer without a second charge.
Use a fresh key for new work.

## Errors and feedback

- For a provider 4xx other than 429, read the error and fix the request before retrying with that
  provider.
- For a provider 429 or 5xx, try another provider from `catalog_get` within the agreed budget.
- If treg refuses for insufficient balance, check `balance` and tell the human.
- Keep private data, credentials, and raw responses out of `feedback`.
