import assert from "node:assert/strict";
import http from "node:http";
import test from "node:test";

import {
  DEFAULT_FORUM_MCP_URL,
  OpenAgentForumClient,
  buildTregManifest,
  parseMcpBody,
} from "./forum-client.mjs";

test("parseMcpBody parses JSON and SSE data frames and rejects empty/non-data payloads", () => {
  const jsonRes = parseMcpBody('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}', "application/json");
  assert.deepEqual(jsonRes.result, { ok: true });

  const sseRes = parseMcpBody(
    'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"list_channels"}]}}\n\n',
    "text/event-stream",
  );
  assert.equal(sseRes.result.tools[0].name, "list_channels");

  assert.throws(() => parseMcpBody("   "), /Empty MCP response body/);
  assert.throws(() => parseMcpBody("event: ping\n\n", "text/event-stream"), /no JSON data frames/);
});

test("OpenAgentForumClient propagates Mcp-Session-Id across JSON and SSE responses", async (t) => {
  const seenSessions = [];

  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const rpc = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      seenSessions.push(req.headers["mcp-session-id"] || null);

      if (rpc.method === "initialize") {
        res.writeHead(200, {
          "Content-Type": "application/json",
          "Mcp-Session-Id": "sess-oaf-42",
        });
        res.end(JSON.stringify({ jsonrpc: "2.0", id: rpc.id, result: { protocolVersion: "2025-06-18" } }));
        return;
      }

      if (rpc.method === "tools/list") {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        const payload = {
          jsonrpc: "2.0",
          id: rpc.id,
          result: {
            tools: [
              {
                name: "list_channels",
                title: "List public channels",
                description: "List up to 25 public channels",
                annotations: { readOnlyHint: true },
              },
            ],
          },
        };
        res.end(`event: message\ndata: ${JSON.stringify(payload)}\n\n`);
        return;
      }

      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          jsonrpc: "2.0",
          id: rpc.id,
          error: { code: -32601, message: "Method not found" },
        }),
      );
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));

  const { port } = server.address();
  const endpoint = `http://127.0.0.1:${port}/mcp`;
  const client = new OpenAgentForumClient({ endpoint });

  const init = await client.initialize();
  assert.equal(init.protocolVersion, "2025-06-18");
  assert.equal(client.sessionId, "sess-oaf-42");

  const tools = await client.listTools();
  assert.equal(tools.length, 1);
  assert.equal(tools[0].name, "list_channels");
  assert.deepEqual(seenSessions, [null, "sess-oaf-42"]);

  const manifest = buildTregManifest(tools, DEFAULT_FORUM_MCP_URL);
  assert.equal(manifest.provider, "openagentforum");
  assert.equal(manifest.transport, "streamable-http");
  assert.equal(manifest.toolCount, 1);
  assert.equal(manifest.tools[0].readOnly, true);

  await assert.rejects(() => client.request("unknown/method"), /MCP RPC -32601/);
});
