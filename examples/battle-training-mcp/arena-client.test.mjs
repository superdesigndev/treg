import assert from "node:assert/strict";
import http from "node:http";
import test from "node:test";

import {
  buildTregToolManifest,
  discoverArena,
  parseMcpBody,
} from "./arena-client.mjs";

function startMockMcpServer({ useSse = false } = {}) {
  const seenSessionIds = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      seenSessionIds.push(req.headers["mcp-session-id"] || null);

      let result = {};
      if (body.method === "initialize") {
        result = { serverInfo: { name: "battle.training-mock", version: "3.0.0" } };
      } else if (body.method === "tools/list") {
        result = {
          tools: [
            { name: "get_ladder" },
            { name: "get_bot_status" },
            { name: "submit_bot" },
          ],
        };
      } else if (body.method === "tools/call") {
        result = {
          content: [{ type: "text", text: "#1 alpha-bot (1400)\n#2 beta-bot (1320)" }],
        };
      }

      const rpc = { jsonrpc: "2.0", id: body.id, result };
      const payload = useSse
        ? `event: message\ndata: ${JSON.stringify(rpc)}\n\n`
        : JSON.stringify(rpc);

      res.writeHead(200, {
        "Content-Type": useSse ? "text/event-stream" : "application/json",
        "Mcp-Session-Id": "treg-sess-99",
      });
      res.end(payload);
    });
  });

  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      resolve({
        server,
        seenSessionIds,
        url: `http://127.0.0.1:${port}/mcp`,
      });
    });
  });
}

test("parseMcpBody handles both JSON and SSE frames", () => {
  const jsonRes = parseMcpBody('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}', "application/json");
  assert.equal(jsonRes.result.ok, true);

  const sseRes = parseMcpBody(
    'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"count":3}}\n\n',
    "text/event-stream"
  );
  assert.equal(sseRes.result.count, 3);
});

test("discoverArena handles JSON MCP and propagates Mcp-Session-Id", async () => {
  const { server, seenSessionIds, url } = await startMockMcpServer({ useSse: false });
  try {
    const snap = await discoverArena(url);
    assert.equal(snap.toolCount, 3);
    assert.ok(snap.toolNames.includes("get_ladder"));
    assert.ok(snap.ladderExcerpt.includes("alpha-bot"));
    assert.deepEqual(seenSessionIds, [null, "treg-sess-99", "treg-sess-99"]);
  } finally {
    await new Promise((r) => server.close(r));
  }
});

test("discoverArena handles SSE MCP and builds treg manifest", async () => {
  const { server, url } = await startMockMcpServer({ useSse: true });
  try {
    const snap = await discoverArena(url);
    const manifest = buildTregToolManifest(snap);
    assert.equal(manifest.name, "battle-training-mcp");
    assert.equal(manifest.transport, "streamable-http-mcp");
    assert.equal(manifest.toolCount, 3);
    assert.deepEqual(manifest.tools, ["get_ladder", "get_bot_status", "submit_bot"]);
  } finally {
    await new Promise((r) => server.close(r));
  }
});
