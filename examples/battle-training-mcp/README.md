# battle.training Streamable HTTP MCP Example

Zero-dependency Node.js (20+ / 24 LTS) example showing how an agent script can
talk to the hosted [battle.training](https://battle.training) Streamable HTTP
MCP server (`https://api.battle.training/mcp`) both standalone and wrapped with
`treg`.

Because Node 24 honors `NODE_USE_ENV_PROXY=1` (which `treg` sets automatically),
the same zero-dependency `fetch()` client runs unchanged directly or behind
`treg` for unified tool telemetry, routing, and credential injection.

## Files

- `arena-client.mjs`: stdlib-only Streamable HTTP MCP client supporting both
  `application/json` and `text/event-stream` (SSE) responses, `Mcp-Session-Id`
  propagation, live tool discovery (`initialize`, `tools/list`, `get_ladder`),
  and a `treg`-ready tool manifest export (`--manifest`).
- `arena-client.test.mjs`: deterministic offline `node --test` suite using a
  local `node:http` mock server (JSON + SSE + session propagation + manifest).

## Run it

```bash
# Run offline unit tests (no network required)
node --test examples/battle-training-mcp/arena-client.test.mjs

# Live discovery against https://api.battle.training/mcp
node examples/battle-training-mcp/arena-client.mjs --live

# Run the exact same script under treg (Node 24 uses NODE_USE_ENV_PROXY=1)
treg node examples/battle-training-mcp/arena-client.mjs --live

# Emit a treg-compatible tool inventory manifest
node examples/battle-training-mcp/arena-client.mjs --live --manifest
```
