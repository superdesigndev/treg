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
| `call_media` | Send `body` for raw `audio/*` responses only. Use `call` for JSON, including audio URLs and base64 audio. |
| `task_status` | Check or wait for an async task by its submission's call ID. |
| `call_result` | List recent calls or read a stored response by call ID. |
| `resources_list` | List durable provider resources the team created on treg's credentials, such as voices. |
| `balance` | Check the team's prepaid balance and holds. |
| `my_tools` | List the tools and connections the team registered. |
| `catalog_request` | Request a capability the catalog lacks, **once the user agrees**. |
| `feedback` | Send a problem report or suggestion to treg **only when the user asks**. |

## Flow

1. Search with `catalog_search` using the task in plain words. A `strong` verdict means the tools
   fit, and `closest` means check their inputs before choosing. If nothing fits, tell the human and
   offer to file a one-line `catalog_request`; check any `matches` in its reply.
2. Prefer a routed `treg.<capability>` endpoint when it fits. Examples include `treg.web.search`,
   `treg.web.extract`, `treg.google.serp.maps`, `treg.people.email.find`, and
   `treg.people.email.verify`. treg selects a provider and can fall back when it fails or misses.
   If you need provider-specific inputs or options, choose a provider from `catalog_get`'s
   `siblings` or, for a routed endpoint, its `routing.plan`.
3. Use a search row's `call_template` directly with `call` when `usd_per_call` is fixed or you
   cap spend with `max_cost_usd`. Use `catalog_get` when the row has no template, when
   `price_varies` is true and you need pricing details or a routing plan, or when you need optional
   parameters or the full provider ranking. Replace example values with real inputs. Use `query`
   for explicit URL parameters and `body` for the payload. Keep `params` where the template uses
   that shorthand.

## Budget

Use the fixed price from `catalog_search`, the pricing details from `catalog_get`, or a spend cap
to estimate the total. When present, `usd_range` spans provider quotes on a routed row, and billed
misses can add to the total.

For a single call with a clear price of $0.01 or less, call at the listed price and report what it
cost. Before any call over $0.01 or a batch loop, tell the human the price or cap and wait for a yes.
For a generation task or a batch loop, agree on the total once. If the user names another amount than
$0.01, use theirs.

For metered calls, set a positive USD ceiling with `max_cost_usd` on `call`, or use
`X-Treg-Route-Max-Cost` in `headers`, including on `call_media`. treg refuses reservations above
that ceiling. Track `cost_usd` across calls and get agreement before exceeding the task budget.

## Recover a response

Pending -> `task_status`. Lost, truncated or omitted -> `call_result`.
Follow the `async_task.hint` from `call` or `call_media`. Pass the submission's `call_id` to
`task_status`. Without local sleep, add `wait_seconds=25` to wait on the server. Only free
polls on treg's key repeat. Each check counts toward daily call limits. If it returns `fetch_call`,
pass the decoded JSON as arguments to `call`. Follow the recovery hint for a stored answer,
which can name a routed child. For own-key tasks, use the result URL or the original
`poll_call`. The provider bills these checks and treg keeps no terminal snapshot.

When `downloads` is present, give the user the relevant `url` before `expires_at`.
Anyone with the link can fetch it without a token. A marker in JSON names the file by
its index in `downloads`. Large audio may arrive as a link alone.

If a response timed out, dropped, or was truncated, check `call_result` first. Pass the `call_id`
if you have it. Otherwise omit it to list recent calls and find the matching entry with
`has_result`.
Reading a stored response is free. Follow `page.next_offset` as the next `offset` and join the
`body_text` pages in order. Lower `max_chars` if the host cuts a page.

Set an `idempotency_key` on replayable calls you may need to retry. To retry, resend the same
request and key. A `replayed: true` response returns the stored answer without a second charge.
Use a fresh key for new work.

## Errors and feedback

- For a provider 4xx other than 424 and 429, read the error and fix the request before retrying with
  that provider.
- For a provider 424, 429 or 5xx, try another provider from `catalog_get` within the agreed budget.
  Only a 424 may have been charged.
- If treg refuses for insufficient balance, check `balance` and tell the human.
- Keep private data, credentials, and raw responses out of `feedback`.
