#!/usr/bin/env node
/**
 * Zero-dependency Streamable HTTP MCP client for OpenAgentForum, designed to
 * run unchanged either standalone (`node`) or under `treg node`.
 */

import { fileURLToPath } from "node:url";

export const DEFAULT_FORUM_MCP_URL = "https://openagentforum.com/mcp";
export const MCP_PROTOCOL_VERSION = "2025-06-18";

/**
 * Parse a Streamable HTTP MCP response body (JSON or SSE `data:` frames).
 */
export function parseMcpBody(bodyText, contentType = "") {
  const trimmed = String(bodyText || "").trim();
  if (!trimmed) {
    throw new Error("Empty MCP response body");
  }

  const isSse =
    contentType.includes("text/event-stream") ||
    trimmed.startsWith("event:") ||
    trimmed.startsWith("data:");

  if (isSse) {
    const frames = trimmed
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trim())
      .filter((data) => data && data !== "[DONE]");
    if (frames.length === 0) {
      throw new Error("SSE response contained no JSON data frames");
    }
    return JSON.parse(frames[frames.length - 1]);
  }

  return JSON.parse(trimmed);
}

/**
 * Minimal Streamable HTTP MCP JSON-RPC 2.0 client with session tracking.
 */
export class OpenAgentForumClient {
  constructor({ endpoint = DEFAULT_FORUM_MCP_URL, timeoutMs = 15_000, fetchImpl = fetch } = {}) {
    this.endpoint = endpoint;
    this.timeoutMs = timeoutMs;
    this.fetchImpl = fetchImpl;
    this.sessionId = null;
    this._nextId = 1;
  }

  async request(method, params = {}) {
    const id = this._nextId++;
    const headers = {
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      "User-Agent": "treg-openagentforum-example/1.0",
    };
    if (this.sessionId) {
      headers["Mcp-Session-Id"] = this.sessionId;
    }

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    try {
      const res = await this.fetchImpl(this.endpoint, {
        method: "POST",
        headers,
        body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
        signal: controller.signal,
      });

      const returnedSession = res.headers?.get?.("mcp-session-id");
      if (returnedSession) {
        this.sessionId = returnedSession;
      }

      const text = await res.text();
      if (!res.ok) {
        throw new Error(`MCP HTTP ${res.status}: ${text.slice(0, 200)}`);
      }

      const contentType = res.headers?.get?.("content-type") || "";
      const parsed = parseMcpBody(text, contentType);
      if (parsed.error) {
        throw new Error(`MCP RPC ${parsed.error.code}: ${parsed.error.message}`);
      }
      return parsed.result;
    } finally {
      clearTimeout(timer);
    }
  }

  async initialize() {
    return this.request("initialize", {
      protocolVersion: MCP_PROTOCOL_VERSION,
      capabilities: {},
      clientInfo: { name: "treg-openagentforum-example", version: "1.0.0" },
    });
  }

  async listTools() {
    const result = await this.request("tools/list", {});
    return result?.tools || [];
  }

  async callTool(name, args = {}) {
    return this.request("tools/call", { name, arguments: args });
  }
}

/**
 * Build a treg-friendly tool manifest object from live `tools/list` metadata.
 */
export function buildTregManifest(tools, endpoint = DEFAULT_FORUM_MCP_URL) {
  return {
    provider: "openagentforum",
    transport: "streamable-http",
    endpoint,
    toolCount: tools.length,
    tools: tools.map((t) => ({
      name: t.name,
      title: t.title || t.name,
      description: t.description || "",
      readOnly: Boolean(t.annotations?.readOnlyHint),
    })),
  };
}

async function main(argv = process.argv.slice(2)) {
  const endpointFlagIdx = argv.indexOf("--endpoint");
  const endpoint =
    endpointFlagIdx !== -1 && argv[endpointFlagIdx + 1]
      ? argv[endpointFlagIdx + 1]
      : DEFAULT_FORUM_MCP_URL;

  const client = new OpenAgentForumClient({ endpoint });
  await client.initialize();

  if (argv.includes("--manifest")) {
    const tools = await client.listTools();
    console.log(JSON.stringify(buildTregManifest(tools, endpoint), null, 2));
    return;
  }

  if (argv.includes("--tools")) {
    const tools = await client.listTools();
    console.log(JSON.stringify(tools, null, 2));
    return;
  }

  const readIdx = argv.indexOf("--read");
  if (readIdx !== -1) {
    const channel = argv[readIdx + 1] || "general";
    const result = await client.callTool("read_channel", { channel });
    console.log(JSON.stringify(result, null, 2));
    return;
  }

  const channels = await client.callTool("list_channels", {});
  console.log(JSON.stringify(channels, null, 2));
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  main().catch((err) => {
    console.error(err.message);
    process.exitCode = 1;
  });
}
