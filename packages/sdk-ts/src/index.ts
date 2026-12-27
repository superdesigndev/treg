/**
 * treg SDK: call the catalog and your own tools, and let your end users connect their own
 * accounts through treg's apps, then call tools as one of them.
 */

export const DEFAULT_BASE_URL = "https://treg.to";
export const SDK_VERSION = "0.1.3";

export type Query = Record<string, string | number | boolean | Array<string | number | boolean> | null | undefined>;

export interface TregOptions {
  /** An org-scoped token (`treg org agent-new <name>`). Defaults to `process.env.TREG_TOKEN`. */
  token?: string;
  /** Defaults to `process.env.TREG_URL`, then https://treg.to. */
  baseUrl?: string;
  /** Only for an identity token that is in several teams: the team's slug. */
  org?: string;
  /** Replace the global `fetch` (tests, proxies, edge runtimes). */
  fetch?: typeof fetch;
  /** Headers sent on every request. */
  headers?: Record<string, string>;
}

export interface CallOptions {
  method?: string;
  params?: Query;
  /** A JSON body; sent as `application/json`. Use `rawBody` for anything else. */
  body?: unknown;
  rawBody?: BodyInit;
  headers?: Record<string, string>;
  /**
   * Act as one of your end users: their connection serves the call, never your team's. Leave it out
   * for a team call; `undefined` throws.
   */
  endUser?: string;
  /** Up to 5 tags for your own records, for example `{ customer: "cust_42" }`. */
  meta?: Record<string, string>;
  /** Refuse the call (402, nothing charged) when its hold would pass this many USD. */
  maxCostUsd?: number;
  /** A retry with the same key replays the first answer and is never charged twice. */
  idempotencyKey?: string;
  signal?: AbortSignal;
}

export interface CallResult<T = unknown> {
  status: number;
  headers: Headers;
  /** The parsed JSON body, text, or a `Uint8Array` for anything else (audio, images, files). */
  data: T;
  /** Store this: `calls.get(callId)` and `calls.result(callId)` resolve it later. */
  callId: string | null;
  /**
   * What this call cost in micro-USD (1e-6 USD); 0 when it was not billed. For a call that starts a slow job
   * it is the amount treg reserved: when the job is done, read `charged_micro` from `calls.get(callId)`.
   */
  costMicro: number;
  /** Set when the provider answered 2xx but its body reports a failure; `data` holds that body. */
  upstreamFailed: string | null;
}

export class TregError extends Error {
  readonly status: number;
  /** treg's error kind (`end_user_not_connected`, `route_max_cost`, ...) or null for a provider error. */
  readonly code: string | null;
  readonly body: unknown;
  readonly callId: string | null;
  readonly headers: Headers;

  constructor(status: number, body: unknown, headers: Headers) {
    // A provider's own error, relayed: its body is not treg's.
    const relayed = headers.has("x-treg-call-id")
      && (!headers.has("x-treg-error") || headers.has("x-treg-idempotent-replay"));
    const code = relayed ? null : errorCode(body) ?? headers.get("x-treg-error-code");
    super(`treg ${status}${code ? ` ${code}` : ""}: ${errorText(body)}`);
    this.name = "TregError";
    this.status = status;
    this.code = code;
    this.body = body;
    this.headers = headers;
    this.callId = headers.get("x-treg-call-id");
  }
}

/** `error` holds a code (`route_max_cost`) or, on some refusals, a sentence. */
function isCode(error: unknown): error is string {
  return typeof error === "string" && /^\S+$/.test(error);
}

function errorCode(body: unknown): string | null {
  if (body && typeof body === "object") {
    const b = body as Record<string, unknown>;
    if (isCode(b.error)) return b.error;
    const d = b.detail as Record<string, unknown> | null | undefined;
    if (d && typeof d === "object" && isCode(d.error)) return d.error;
  }
  return null;
}

function errorText(body: unknown): string {
  if (typeof body === "string") return body.slice(0, 300);
  if (body && typeof body === "object") {
    const b = body as Record<string, unknown>;
    const d = b.detail ?? b.message ?? b.error;
    if (typeof d === "string") return d;
    if (d && typeof d === "object") {
      const inner = d as Record<string, unknown>;
      const text = inner.detail ?? inner.message;
      if (typeof text === "string") return text;
      const e = inner.error;
      if (typeof e === "string" && !isCode(e)) return typeof inner.hint === "string" ? `${e} (${inner.hint})` : e;
      const nested = e && typeof e === "object" ? (e as Record<string, unknown>).message : null;
      if (typeof nested === "string") return nested;
    }
  }
  return JSON.stringify(body)?.slice(0, 300) ?? "";
}

export interface EndUserConnectOptions {
  /** A provider treg holds an app for, for example `google-search-console` or `instagram`. */
  provider: string;
  /** How much to ask for, for example `post`. Defaults to `read` where the provider has it. */
  capability?: string;
  /** Where to send the end user after consent. Its host must be on the team's connect return hosts. */
  returnUrl?: string;
  /** Your readable name for this end user, shown in the dashboard. */
  label?: string;
}

export interface ConnectLink {
  /** Send your end user here. It works once, for `expires_in_seconds`. */
  consent_url: string;
  state: string;
  end_user: string;
  provider: string;
  expires_in_seconds: number;
  [key: string]: unknown;
}

/** One end user's own limits per UTC day. null follows the team's limit, -1 is no limit. */
export interface EndUserLimits {
  /** From your team's treg balance, in micro-USD (1e-6 USD). */
  daily_cap_micro: number | null;
  calls_per_day: number | null;
}

export interface EndUserSummary {
  end_user: string;
  label: string | null;
  created_by: string | null;
  created_at: string;
  providers: string[];
  needs_attention: boolean;
  limits: EndUserLimits;
}

export interface EndUserPage {
  end_users: EndUserSummary[];
  total: number;
  /** Pass back as `after` for the next page; null on the last one. */
  next: string | null;
}

export interface EndUserConnection {
  provider: string;
  authorization_method: string;
  account: string | null;
  /** The chosen account's id at the provider, for example the Facebook Page id. */
  account_id: string | null;
  /** The levels your end user granted, for example `["post", "read"]`. */
  capabilities: string[];
  status: string;
  expiry_state: string;
  expires_at: string | null;
  needs_reconnect: boolean;
  added_by: string | null;
  connected_at: string;
}

export interface EndUser {
  end_user: string;
  label: string | null;
  created_by: string | null;
  created_at: string;
  connections: EndUserConnection[];
  limits: EndUserLimits;
}

export interface EndUserListOptions {
  after?: string;
  limit?: number;
  /** Matches the start of your id or any part of the label. */
  q?: string;
  provider?: string;
  /** Only end users with a broken connection or one about to stop working. */
  attention?: boolean;
}

/** The outcome treg appends to your `returnUrl` when it sends your end user back. */
export interface ConnectReturn {
  status: "connected" | "failed";
  provider: string | null;
  reason: string | null;
}

/** Read `treg_connect`, `provider` and `reason` from the URL treg sent your end user back to. */
export function parseConnectReturn(url: string | URL): ConnectReturn | null {
  const params = new URL(url).searchParams;
  const status = params.get("treg_connect");
  if (status !== "connected" && status !== "failed") return null;
  return { status, provider: params.get("provider"), reason: params.get("reason") };
}

function trimSlashes(text: string, side: "start" | "end"): string {
  let start = 0;
  let end = text.length;
  if (side === "start") while (start < end && text[start] === "/") start++;
  else while (end > start && text[end - 1] === "/") end--;
  return text.slice(start, end);
}

/** A missing id must not turn an end user's call into a call on the team's own account. */
function endUserId(id: string | undefined): string {
  if (typeof id !== "string" || !id.trim()) throw new TypeError("endUser must be your end user's id, not blank");
  return id;
}

/** One id as one path segment. `.` and `..` would name another path, a missing id another end user. */
function enc(segment: string): string {
  if (typeof segment !== "string" || /^\.{0,2}$/.test(segment)) throw new TypeError(`not an id: ${segment}`);
  return encodeURIComponent(segment);
}

/**
 * `/call/<target>`, refusing a control character, and a `.` or `..` segment at any depth of
 * percent-encoding: it would send the token to another route. URL parsing reads `\` as `/` and drops
 * tabs, newlines and outer spaces, so the parsed URL is checked too.
 */
function callPath(baseUrl: string, target: string): string {
  const rest = trimSlashes(target, "start");
  let path = rest.split(/[?#]/, 1)[0];
  if (/\p{Cc}/u.test(path)) path = "";
  for (let round = 0; path && round < 4; round++) {
    if (path.split(/[/\\]/).some((s) => /^\.{1,2}$/.test(s.replace(/[\x00-\x20]/g, "")))) break;
    const decoded = path.replace(/%([0-9a-f]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
    if (decoded === path) {
      const root = new URL(`${baseUrl}/call/`).pathname;
      if (!new URL(`${baseUrl}/call/${rest}`).pathname.startsWith(root)) break;
      return `/call/${rest}`;
    }
    path = decoded;
  }
  throw new TypeError(`not a tool or path: ${target}`);
}

function appendQuery(url: URL, params?: Query): void {
  if (!params) return;
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null) continue;
    for (const v of Array.isArray(value) ? value : [value]) url.searchParams.append(key, String(v));
  }
}

function metaHeader(meta: Record<string, string>): string {
  return Object.entries(meta).map(([k, v]) => `${k}=${v}`).join(", ");
}

interface RequestOptions {
  params?: Query;
  body?: unknown;
  rawBody?: BodyInit;
  headers?: Headers;
  signal?: AbortSignal;
}

export class Treg {
  readonly baseUrl: string;
  readonly endUsers: EndUsers;
  readonly catalog: Catalog;
  readonly calls: Calls;
  private readonly token: string;
  private readonly org?: string;
  private readonly fetchImpl: typeof fetch;
  private readonly extraHeaders: Record<string, string>;

  constructor(options: TregOptions = {}) {
    const env: Record<string, string | undefined> =
      (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env ?? {};
    this.token = options.token ?? env.TREG_TOKEN ?? "";
    this.baseUrl = trimSlashes(options.baseUrl ?? env.TREG_URL ?? DEFAULT_BASE_URL, "end");
    this.org = options.org;
    this.fetchImpl = options.fetch ?? globalThis.fetch.bind(globalThis);
    this.extraHeaders = options.headers ?? {};
    this.endUsers = new EndUsers(this);
    this.catalog = new Catalog(this);
    this.calls = new Calls(this);
  }

  /**
   * Call a catalog tool by id (`google-search-console.sites`), a provider path
   * (`dataforseo/serp/google/organic/live/advanced`) or one of your own tools (`stripe/v1/charges`).
   * Throws `TregError` on any non-2xx answer, the provider's errors included.
   */
  async call<T = unknown>(target: string, options: CallOptions = {}): Promise<CallResult<T>> {
    // Case-insensitive, so a header the caller spelled another way is replaced, never sent beside.
    const headers = new Headers(options.headers);
    if ("endUser" in options) headers.set("X-Treg-End-User", endUserId(options.endUser));
    if (options.meta && Object.keys(options.meta).length) headers.set("X-Treg-Meta", metaHeader(options.meta));
    if (options.maxCostUsd !== undefined) headers.set("X-Treg-Route-Max-Cost", String(options.maxCostUsd));
    if (options.idempotencyKey) headers.set("Idempotency-Key", options.idempotencyKey);
    const method = (options.method ?? (options.body !== undefined || options.rawBody !== undefined ? "POST" : "GET")).toUpperCase();
    const response = await this.send(method, callPath(this.baseUrl, target), {
      params: options.params, body: options.body, rawBody: options.rawBody, headers, signal: options.signal,
    });
    return {
      status: response.status,
      headers: response.headers,
      data: (await readBody(response)) as T,
      callId: response.headers.get("x-treg-call-id"),
      costMicro: Number(response.headers.get("x-treg-cost-micro") ?? 0),
      upstreamFailed: response.headers.get("x-treg-upstream-failed"),
    };
  }

  /** A client whose every call acts as one of your end users. */
  forEndUser(endUser: string): EndUserClient {
    return new EndUserClient(this, endUserId(endUser));
  }

  /**
   * The MCP server address and headers for an agent runtime. With `endUser`, every tool call acts
   * as that end user; the model cannot pick or change the account.
   */
  mcpConfig(options: { endUser?: string } = {}): { url: string; headers: Record<string, string> } {
    const headers: Record<string, string> = { Authorization: `Bearer ${this.token}` };
    if (this.org) headers["X-Treg-Org"] = this.org;
    if ("endUser" in options) headers["X-Treg-End-User"] = endUserId(options.endUser);
    return { url: `${this.baseUrl}/mcp/`, headers };
  }

  /** @internal */
  async request<T>(method: string, path: string, options: RequestOptions = {}): Promise<T> {
    return (await readBody(await this.send(method, path, options))) as T;
  }

  private async send(method: string, path: string, options: RequestOptions): Promise<Response> {
    const url = new URL(this.baseUrl + path);
    appendQuery(url, options.params);
    const headers = new Headers({ "User-Agent": `treg-sdk-js/${SDK_VERSION}` });
    new Headers(this.extraHeaders).forEach((value, name) => headers.set(name, value));
    options.headers?.forEach((value, name) => headers.set(name, value));
    if (this.token) headers.set("X-Treg-Token", this.token);
    if (this.org) headers.set("X-Treg-Org", this.org);
    let body: BodyInit | undefined = options.rawBody;
    if (body === undefined && options.body !== undefined) {
      body = JSON.stringify(options.body);
      if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
    }
    // Never follow a redirect: fetch would resend X-Treg-Token to wherever an upstream points.
    // A relayed 3xx comes back as the answer, `Location` included.
    const response = await this.fetchImpl(url, {
      method, headers, body, signal: options.signal, redirect: "manual",
    });
    if (response.status >= 400 || response.type === "opaqueredirect") {
      throw new TregError(response.status, await readBody(response), response.headers);
    }
    return response;
  }
}

const TEXT = /^text\/|json|[/+]xml|javascript|urlencoded|yaml/;

async function readBody(response: Response): Promise<unknown> {
  const type = (response.headers.get("content-type") ?? "text/plain").toLowerCase();
  if (!TEXT.test(type)) {
    const bytes = new Uint8Array(await response.arrayBuffer());
    return bytes.length ? bytes : null;
  }
  const text = await response.text();
  if (!text) return null;
  if (type.includes("json")) {
    try {
      return JSON.parse(text);
    } catch {
      return text;
    }
  }
  return text;
}

export class EndUserClient {
  /** This end user's calls only. */
  readonly calls: Calls;

  constructor(private readonly client: Treg, readonly endUser: string) {
    this.calls = new Calls(client, endUser);
  }

  call<T = unknown>(target: string, options: Omit<CallOptions, "endUser"> = {}): Promise<CallResult<T>> {
    return this.client.call<T>(target, { ...options, endUser: this.endUser });
  }

  connect(options: EndUserConnectOptions): Promise<ConnectLink> {
    return this.client.endUsers.connect(this.endUser, options);
  }

  get(): Promise<EndUser> {
    return this.client.endUsers.get(this.endUser);
  }

  setLimits(limits: Partial<EndUserLimits>) {
    return this.client.endUsers.setLimits(this.endUser, limits);
  }

  disconnect(provider: string) {
    return this.client.endUsers.disconnect(this.endUser, provider);
  }

  remove() {
    return this.client.endUsers.remove(this.endUser);
  }

  mcpConfig() {
    return this.client.mcpConfig({ endUser: this.endUser });
  }
}

/** Your end users and the accounts they connected through treg's apps. */
export class EndUsers {
  constructor(private readonly client: Treg) {}

  /** A one-time consent link for this end user. Create it on your backend, never in the browser. */
  connect(endUser: string, options: EndUserConnectOptions): Promise<ConnectLink> {
    return this.client.request("POST", `/end-users/${enc(endUser)}/connect`, {
      body: {
        provider: options.provider,
        capability: options.capability,
        return_url: options.returnUrl,
        label: options.label,
      },
    });
  }

  /** One page, oldest first. `total` counts every match. */
  list(options: EndUserListOptions = {}): Promise<EndUserPage> {
    return this.client.request("GET", "/end-users", {
      params: {
        after: options.after,
        limit: options.limit,
        q: options.q || undefined,
        provider: options.provider || undefined,
        attention: options.attention ? "true" : undefined,
      },
    });
  }

  /** Every match, page by page. */
  async *iterate(options: Omit<EndUserListOptions, "after"> = {}): AsyncGenerator<EndUserSummary> {
    let after: string | undefined;
    do {
      const page = await this.list({ ...options, after });
      yield* page.end_users;
      after = page.next ?? undefined;
    } while (after);
  }

  /** The end user's connections, with status and expiry. No token material. */
  get(endUser: string): Promise<EndUser> {
    return this.client.request("GET", `/end-users/${enc(endUser)}`);
  }

  /** Give one end user their own daily limits. One you leave out stays. Needs an admin's token. */
  setLimits(endUser: string, limits: Partial<EndUserLimits>): Promise<{ end_user: string; limits: EndUserLimits }> {
    return this.client.request("PUT", `/end-users/${enc(endUser)}/limits`, { body: limits });
  }

  /** Forget the end user's connection to one provider. It is not revoked at the platform. */
  disconnect(endUser: string, provider: string): Promise<{ end_user: string; provider: string; removed: number }> {
    return this.client.request("DELETE", `/end-users/${enc(endUser)}/connections/${enc(provider)}`);
  }

  /** Forget the end user and every connection they made. */
  remove(endUser: string): Promise<{ end_user: string; removed_connections: number }> {
    return this.client.request("DELETE", `/end-users/${enc(endUser)}`);
  }
}

export class Catalog {
  constructor(private readonly client: Treg) {}

  /**
   * Find tools by the job they do. Each result has an id and a price. `free: true` lists only the
   * tools this team may call with the `:free` variant.
   */
  search(q: string, options: { limit?: number; free?: boolean } = {}): Promise<Record<string, unknown>> {
    return this.client.request("GET", "/catalog/search", {
      params: { q, limit: options.limit, free: options.free ? true : undefined },
    });
  }

  /** Public catalog rates in USD, grouped by capability. */
  pricing(): Promise<Record<string, unknown>> {
    return this.client.request("GET", "/catalog/pricing");
  }

  /** One tool: its parameters, method and an example. */
  get(id: string): Promise<Record<string, unknown>> {
    return this.client.request("GET", `/catalog/endpoints/${enc(id)}`);
  }
}

/** What treg kept of one call. An answer on your end user's own account is never stored. */
export interface StoredCall {
  stored: boolean;
  /** Identifies a routed answer's source or explains why an answer is unavailable. */
  note: string | null;
  /** Set when a routed call returns the served child's raw provider answer. */
  served_call_ref?: string;
  served_endpoint_id?: string | null;
  served_provider?: string | null;
  children?: Record<string, unknown>[];
  request: Record<string, unknown> | null;
  /** Temporary bearer URL for a direct answer delivered as a file. */
  download_url?: string;
  content_type?: string;
  size_bytes?: number;
  expires_at?: string;
  /** Inline answer with `body_text`, or null for a download. */
  response: Record<string, unknown> | null;
  [key: string]: unknown;
}

export class Calls {
  constructor(private readonly client: Treg, private readonly endUser?: string) {}

  /** The record of one call by its `X-Treg-Call-Id`. */
  get(callId: string): Promise<Record<string, unknown>> {
    return this.client.request("GET", `/calls/${enc(callId)}`, { headers: this.headers() });
  }

  /** The record of a call with its stored answer, when there is one (`stored`). */
  result<T = StoredCall>(callId: string): Promise<T> {
    return this.client.request("GET", `/calls/${enc(callId)}/result`, { headers: this.headers() });
  }

  private headers(): Headers {
    return new Headers(this.endUser === undefined ? {} : { "X-Treg-End-User": this.endUser });
  }
}

export default Treg;
