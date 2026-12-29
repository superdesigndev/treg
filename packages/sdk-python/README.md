# treg-sdk

The treg SDK for Python 3.9+, sync (`Treg`) and async (`AsyncTreg`).

- Call any catalog tool or one of your team's own tools, with no provider key in your code.
- **Managed Auth:** let your end users connect their own accounts (Instagram, Facebook Pages, Search
  Console, Google Analytics, Meta Ads, ...) through treg's approved apps, then call tools **as one of them**.

```bash
pip install treg-sdk
```

Use an org-scoped token (`treg org agent-new <name>`), on your backend only. A token pinned to a tag
cannot act for your end users. `Treg()` reads
`TREG_TOKEN` and `TREG_URL` from the environment.

```python
from treg_sdk import Treg

treg = Treg()
r = treg.call("google-search-console.sites")
print(r.data, r.call_id, r.cost_micro)
```

`treg.catalog.pricing()` returns the public USD rate card. Each group lists its direct
endpoints and, when available, a routed ID. Multiply `price.usd` by billable
units for `fixed` rates. For `estimated` rates, the provider reports the final charge.
Other values of `price.kind` describe ranges, usage limits and own-key access.

For a call that starts a slow job, `cost_micro` is the amount treg reserved, not the final charge. When the job
is done, read `charged_micro` from `treg.calls.get(call_id)`.

`treg.catalog.get(f"{endpoint_id}:free")` returns the base endpoint's details. Check
`endpoint.daily_free` for the offer before calling. If `unavailable_until` is present, wait until
that UTC time even when `left` is positive. A paused `:free` lookup has no call template.
The plain ID can incur the listed price.

Use `treg.calls.result(call_id)` to recover an answer without calling the provider again.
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

```python
link = treg.end_users.connect(
    "cust_42", "instagram",
    return_url="https://app.example.com/integrations/done",
    label="Ana's bakery",
)
# redirect the end user to link["consent_url"] (it works once, for link["expires_in_seconds"])
```

The link asks only to read, where the provider has that level. Pass `capability` (`post`, `write`,
`manage`) to ask for more; the end user's `capabilities` show what they granted.

**3. Read the outcome** when treg sends the end user back:

```python
from treg_sdk import parse_connect_return

parse_connect_return(request_url)  # ConnectReturn(status="connected" | "failed", provider, reason)
```

**4. Call a catalog tool as that end user.** On an account provider only their
connection serves the call, never your team's. Search and data tools run on your team's key or balance.
Send `meta` too (`{"customer": "cust_42"}`): spend reports and tag limits read only these tags.

```python
ana = treg.for_end_user("cust_42")
sites = ana.call("google-search-console.sites")
```

**Manage them:**

```python
treg.end_users.list(q="cust", provider="instagram", attention=True)
for c in treg.end_users.iterate():
    print(c["end_user"], c["providers"])
treg.end_users.get("cust_42")                     # connections, status, expiry
# their own limits per day: $2 from your balance, any number of calls (needs an admin's token)
treg.end_users.set_limits("cust_42", daily_cap_micro=2_000_000, calls_per_day=-1)
treg.end_users.disconnect("cust_42", "instagram")
treg.end_users.remove("cust_42")
```

**An agent with MCP:** give the runtime this config. The model cannot choose or change the account.

```python
cfg = treg.for_end_user("cust_42").mcp_config()  # {"url": ..., "headers": {...}}
```

## Async

```python
from treg_sdk import AsyncTreg

async with AsyncTreg() as treg:
    r = await treg.for_end_user("cust_42").call("google-search-console.sites")
```

## Errors

Any non-2xx answer raises `TregError` with `status`, `code` (treg's error kind, for example
`end_user_not_connected` or `route_max_cost`; `None` for the provider's own error), `body`,
`headers` and `call_id`.

On a `:free` refusal (`sponsored_refused` 429 or `sponsored_over_cap` 400), inspect
`err.body["detail"].get("limit_scope")` and `err.headers.get("retry-after")`: `"concurrency"` means
wait `Retry-After` seconds and send free calls serially, while `"endpoint"` or `"team"` (and
`sponsored_over_cap`) carry `err.body["detail"]["paid_retry"]` for a paid retry without `:free`.

## Call options

`params`, `json` or `content`, `method`, `end_user`, `meta` (tags for spend reports and tag limits),
`max_cost_usd` (refuse the call when its hold would pass this many USD), `idempotency_key`,
`headers`.

Leave `end_user` out for a call on your team's own account. A missing id (`None`) raises an error.

The full guide: https://treg.to/integrate.md
