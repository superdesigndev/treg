#!/usr/bin/env node
/**
 * Zero-dependency Streamable HTTP MCP client for battle.training, designed to
 * run unchanged either standalone (`node`) or under `treg node`.
 */

import { fileURLToPath } from "node:url";

export const DEFAULT_ARENA_MCP_URL = "https://api.battle.training/mcp";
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
 * Minimal stdlib Streamable HTTP MCP client supporting JSON, SSE, and
 * `Mcp-Session-Id` propagation.
 */
export class StreamableMcpClient {
  constructor(url = DEFAULT_ARENA_MCP_URL, timeoutMs = 15000) {
    this.url = url;
    this.timeoutMs = timeoutMs;
    this.sessionId = null;
    this._nextId = 1;
  }

  async rpc(method, params = {}) {
    const payload = {
      jsonrpc: "2.0",
      id: this._nextId++,
      method,
      params,
    };

    const headers = {
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      "User-Agent": "treg-battle-training-example/1.0",
    };
    if (this.sessionId) {
      headers["Mcp-Session-Id"] = this.sessionId;
    }

    const res = await fetch(this.url, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(this.timeoutMs),
    });

    if (!res.ok) {
      const errText = await res.text();
      throw new Error(`MCP HTTP ${res.status}: ${errText.slice(0, 200)}`);
    }

    const sid = res.headers.get("mcp-session-id");
    if (sid) {
      this.sessionId = sid;
    }

    const contentType = res.headers.get("content-type") || "";
    const parsed = parseMcpBody(await res.text(), contentType);
    if (parsed.error) {
      throw new Error(`MCP error for ${method}: ${JSON.stringify(parsed.error)}`);
    }
    return parsed.result ?? {};
  }

  async initialize() {
    return this.rpc("initialize", {
      protocolVersion: MCP_PROTOCOL_VERSION,
      capabilities: {},
      clientInfo: {
        name: "treg-battle-training-example",
        version: "1.0.0",
      },
    });
  }

  async listTools() {
    const res = await this.rpc("tools/list", {});
    return Array.isArray(res.tools) ? res.tools : [];
  }

  async callTool(name, args = {}) {
    return this.rpc("tools/call", { name, arguments: args });
  }
}

export function extractTextContent(toolResult) {
  const items = toolResult?.content;
  if (!Array.isArray(items)) return "";
  return items
    .filter((item) => item && item.type === "text" && typeof item.text === "string")
    .map((item) => item.text.trim())
    .filter(Boolean)
    .join("\n");
}

/**
 * Discover server metadata, tools, and optional ladder snapshot.
 */
export async function discoverArena(arenaUrl = DEFAULT_ARENA_MCP_URL, timeoutMs = 15000) {
  const client = new StreamableMcpClient(arenaUrl, timeoutMs);
  const initRes = await client.initialize();
  const tools = await client.listTools();
  const toolNames = tools.map((t) => t?.name).filter(Boolean);

  let ladderExcerpt = "";
  if (toolNames.includes("get_ladder")) {
    try {
      const ladderRes = await client.callTool("get_ladder", {});
      ladderExcerpt = extractTextContent(ladderRes).slice(0, 800);
    } catch {
      ladderExcerpt = "";
    }
  }

  return {
    arenaUrl,
    sessionId: client.sessionId,
    serverInfo: initRes.serverInfo || {},
    toolCount: toolNames.length,
    toolNames,
    ladderExcerpt,
  };
}

/**
 * Build a portable tool descriptor suitable for registering the arena host in
 * a treg workspace / agent tool router.
 */
export function buildTregToolManifest(snapshot) {
  const parsedUrl = new URL(snapshot.arenaUrl || DEFAULT_ARENA_MCP_URL);
  return {
    name: "battle-training-mcp",
    host: parsedUrl.host,
    endpoint: snapshot.arenaUrl || DEFAULT_ARENA_MCP_URL,
    transport: "streamable-http-mcp",
    auth: "none",
    server: snapshot.serverInfo || {},
    toolCount: snapshot.toolCount || 0,
    tools: snapshot.toolNames || [],
    proxyAware: Boolean(process.env.HTTPS_PROXY || process.env.NODE_USE_ENV_PROXY),
  };
}

async function main() {
  const args = new Set(process.argv.slice(2));
  const urlFlagIdx = process.argv.indexOf("--url");
  const arenaUrl =
    urlFlagIdx !== -1 && process.argv[urlFlagIdx + 1]
      ? process.argv[urlFlagIdx + 1]
      : DEFAULT_ARENA_MCP_URL;

  if (!args.has("--live")) {
    console.log(
      "Usage: node examples/battle-training-mcp/arena-client.mjs --live [--manifest] [--url <mcp-url>]"
    );
    return;
  }

  const snapshot = await discoverArena(arenaUrl);
  const output = args.has("--manifest") ? buildTregToolManifest(snapshot) : snapshot;
  console.log(JSON.stringify(output, null, 2));
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  main().catch((err) => {
    console.error(err);
    process.exitCode = 1;
  });
}
