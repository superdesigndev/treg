---
title: SDKs - thin TypeScript and Python clients over the HTTP API, released apart from the CLI
status: building
sources:
  - packages/sdk-ts/src/index.ts
  - packages/sdk-python/src/treg_sdk/_client.py
  - .github/workflows/sdk-release.yml
  - src/treg/api.py
  - src/treg/application/end_users.py
  - src/treg/routers/call.py
  - src/treg/routers/catalog.py
  - src/treg/routers/connections.py
related:
  - architecture/end-user-connections.md
---

# SDKs

Two client libraries for a product that builds on treg, on its backend:
`@superdesign/treg-sdk` (npm, `packages/sdk-ts`) and `treg-sdk` (PyPI, import `treg_sdk`,
`packages/sdk-python`). The Python module is not `treg`: that name is the server and CLI package.

## What they wrap

The server files in `sources` serve these routes: a change there asks whether both clients change too.

Only the public HTTP API, never server code: `/call/<target>` with the request headers
(`X-Treg-Token`, `X-Treg-Org`, `X-Treg-End-User`, `X-Treg-Meta`, `X-Treg-Route-Max-Cost`,
`Idempotency-Key`), `/end-users` (connect, list with filters and paging, read, limits, disconnect, remove),
`/catalog/pricing` (public USD rate card), `/catalog/search` (with `free` for the tools a team may call with the `:free` variant),
`/catalog/endpoints/<id>` (both clients encode `<id>:free` as one path segment),
`/calls/<id>` and its `/result`. Each call result
carries the parsed body, `X-Treg-Call-Id` and `X-Treg-Cost-Micro`. A non-2xx answer raises
`TregError` with treg's error kind (`error` or `detail.error` when it is one word, else
`X-Treg-Error-Code`: some refusals put a sentence there) or none for a provider's own error. The body comes
first because it is often more exact than the header.
An answer that is neither JSON nor text stays bytes.
Neither client follows a redirect (it would resend `X-Treg-Token` to wherever an upstream points):
a relayed 3xx is returned as the answer.
`forEndUser`/`for_end_user` fixes the end user on every call; `mcpConfig`/`mcp_config` gives an MCP
runtime the URL and headers, the end user among them, so the model never chooses the account.
A blank end-user id raises an error: it never becomes a call on the team's own account.
`parseConnectReturn`/`parse_connect_return` reads `treg_connect`, `provider` and `reason` from the
return URL.

The TypeScript client has no runtime dependency (global `fetch`, Node 18+). The Python client uses
`httpx`, sync (`Treg`) and async (`AsyncTreg`), Python 3.9+.

## Tests

Each package tests its request shapes against a fake transport (`npm test`, `pytest` in the
package; the CI job `sdks` runs both, Python on 3.9 and 3.13). `tests/test_sdk_python.py` runs the
Python client against the real app through the test client, over the end-user flow.

## Release

Separate from the CLI and the server. A tag `sdk-ts-v<version>` or `sdk-py-v<version>` runs
`.github/workflows/sdk-release.yml`, which checks the tag against the package version, tests, then
publishes. Both registries use trusted publishing with no stored token: the npm package and the
PyPI project each name this workflow and one environment (`npm`, `pypi`), which needs a maintainer's
approval and deploys only its own tags. npm adds provenance on its own. The TypeScript version is
in `package.json` and `SDK_VERSION`; the Python version in `_version.py`.
