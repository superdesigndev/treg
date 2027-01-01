# @superdesign/treg-sdk

The treg SDK for TypeScript and JavaScript (Node 18+, Deno, Bun, edge runtimes).

- Call any catalog tool or one of your team's own tools, with no provider key in your code.
- **Managed Auth:** let your end users connect their own accounts (Instagram, Facebook Pages, Search
  Console, Google Analytics, Meta Ads, ...) through treg's approved apps, then call tools **as one of them**.

```bash
npm install @superdesign/treg-sdk
```

Use an org-scoped token (`treg org agent-new <name>`), on your backend only. A token pinned to a tag
cannot act for your end users.

```ts
import { Treg } from "@superdesign/treg-sdk";

const treg = new Treg({ token: process.env.TREG_TOKEN });

const r = await treg.call("google-search-console.sites");
console.log(r.data, r.callId, r.costMicro);
```

`await treg.catalog.pricing()` returns the public USD rate card. Each group lists its direct
endpoints and, when available, a routed ID. Multiply `price.usd` by billable
units for `fixed` rates. For `estimated` rates, the provider reports the final charge.
Other values of `price.kind` describe ranges, usage limits and own-key access.

For a call that starts a slow job, `costMicro` is the amount treg reserved, not the final charge. When the job
is done, read `charged_micro` from `treg.calls.get(callId)`.

`await treg.catalog.get(endpointId + ":free")` returns the base endpoint's details. Check
`endpoint.daily_free` for the offer before calling. If `unavailable_until` is present, wait until
that UTC time even when `left` is positive. A paused `:free` lookup has no call template.
The plain ID can incur the listed price.

Use `await treg.calls.result(callId)` to recover an answer without calling the provider again.
A large or binary answer may return `stored: true` with a temporary `download_url`, `content_type`,
`size_bytes` and `expires_at`. Anyone with the URL can read the file until it expires or is erased.
Keep the URL private and download it without sending your API token.

For a completed routed call, pass the parent's ID. When `stored` is true, `response.body_text`
holds the raw provider answer and `served_call_ref` names the child in `children` that supplied it.
When `stored` is false, check `note`. A routed 202 stays a receipt after the task finishes.

## Managed Auth: your end users' accounts

**1. Once:** Managed Auth is on for every team, for Google Search Console, Analytics, Tag Manager
and Business Profile (ask dev@treg.to for another platform). A team admin opens
**Team > Managed Auth** on the dashboard and sets the platforms, the limits for each end user, and the
domains treg may send end users back to.

**2. Make a consent link on your backend** and send the end user to it. Use your own id for them.

```ts
const link = await treg.endUsers.connect("cust_42", {
  provider: "instagram",
  returnUrl: "https://app.example.com/integrations/done",
  label: "Ana's bakery",
});
// redirect the end user to link.consent_url (it works once, for link.expires_in_seconds)
```

The link asks only to read, where the provider has that level. Pass `capability` (`post`, `write`,
`manage`) to ask for more; the end user's `capabilities` show what they granted.

**3. Read the outcome** when treg sends the end user back:

```ts
import { parseConnectReturn } from "@superdesign/treg-sdk";

parseConnectReturn(request.url); // { status: "connected" | "failed", provider, reason }
```

**4. Call a catalog tool as that end user.** On an account provider only their
connection serves the call, never your team's. Search and data tools run on your team's key or balance.
Send `meta` too (`{"customer": "cust_42"}`): spend reports and tag limits read only these tags.

```ts
const ana = treg.forEndUser("cust_42");
const sites = await ana.call("google-search-console.sites");
await ana.calls.get(sites.callId!); // that end user's calls only
```

**Manage them:**

```ts
await treg.endUsers.list({ q: "cust", provider: "instagram", attention: true });
for await (const c of treg.endUsers.iterate()) console.log(c.end_user, c.providers);
await treg.endUsers.get("cust_42");                     // connections, status, expiry
// their own limits per day: $2 from your balance, any number of calls (needs an admin's token)
await treg.endUsers.setLimits("cust_42", { daily_cap_micro: 2_000_000, calls_per_day: -1 });
await treg.endUsers.disconnect("cust_42", "instagram");
await treg.endUsers.remove("cust_42");
```

**An agent with MCP:** give the runtime this config. The model cannot choose or change the account.

```ts
const { url, headers } = treg.forEndUser("cust_42").mcpConfig();
```

## Errors

Any non-2xx answer throws `TregError` with `status`, `code` (treg's error kind, for example
`end_user_not_connected` or `route_max_cost`; `null` for the provider's own error), `body`,
`headers` and `callId`.

On a `:free` refusal (`sponsored_refused` 429 or `sponsored_over_cap` 400), check
`err.body.detail.limit_scope` and `err.headers.get("retry-after")`: `"concurrency"` means wait
`Retry-After` seconds and send free calls serially, while `"endpoint"` or `"team"` (and
`sponsored_over_cap`) carry `err.body.detail.paid_retry` for a paid retry without `:free`.

## Call options

`params`, `body` (JSON) or `rawBody`, `method`, `endUser`, `meta` (tags for spend reports and tag limits),
`maxCostUsd` (refuse the call when its hold would pass this many USD), `idempotencyKey`, `headers`,
`signal`.

Leave `endUser` out for a call on your team's own account. A missing id (`undefined`) raises an error.

The full guide: https://treg.to/integrate.md
