import { test } from "node:test";
import assert from "node:assert/strict";

import { Treg, TregError, parseConnectReturn } from "../dist/index.js";

function fake(answer = { status: 200, body: { ok: true }, headers: {} }) {
  const sent = [];
  const fetch = async (url, init) => {
    sent.push({ url: new URL(url), ...init });
    const { status, body, headers } = typeof answer === "function" ? answer(sent.at(-1)) : answer;
    const text = typeof body === "string" ? body : JSON.stringify(body);
    return new Response(status === 204 ? null : text, {
      status,
      headers: { "content-type": typeof body === "string" ? "text/plain" : "application/json", ...headers },
    });
  };
  return { fetch, sent };
}

test("a call sends the token, the params and the end user, and reads cost and call id", async () => {
  const { fetch, sent } = fake({
    status: 200, body: { siteEntry: [] },
    headers: { "x-treg-call-id": "c_1", "x-treg-cost-micro": "1500" },
  });
  const treg = new Treg({ token: "tok", baseUrl: "https://example.test//", fetch });
  const r = await treg.call("//google-search-console.sites", {
    params: { siteUrl: "sc-domain:a.com", dims: ["query", "page"], skip: undefined },
    endUser: "cust_42", meta: { customer: "cust_42", feature: "seo" }, maxCostUsd: 0.5,
    idempotencyKey: "k1",
  });
  assert.deepEqual(r.data, { siteEntry: [] });
  assert.equal(r.callId, "c_1");
  assert.equal(r.costMicro, 1500);
  const [req] = sent;
  assert.equal(req.method, "GET");
  assert.equal(req.url.origin + req.url.pathname, "https://example.test/call/google-search-console.sites");
  assert.deepEqual(req.url.searchParams.getAll("dims"), ["query", "page"]);
  assert.equal(req.url.searchParams.has("skip"), false);
  assert.equal(req.headers.get("X-Treg-Token"), "tok");
  assert.equal(req.headers.get("X-Treg-End-User"), "cust_42");
  assert.equal(req.headers.get("X-Treg-Meta"), "customer=cust_42, feature=seo");
  assert.equal(req.headers.get("X-Treg-Route-Max-Cost"), "0.5");
  assert.equal(req.headers.get("Idempotency-Key"), "k1");
});

test("a JSON body makes a POST", async () => {
  const { fetch, sent } = fake();
  await new Treg({ token: "t", fetch }).call("acme/v1/things", { body: { a: 1 } });
  assert.equal(sent[0].method, "POST");
  assert.equal(sent[0].body, '{"a":1}');
  assert.equal(sent[0].headers.get("Content-Type"), "application/json");
  assert.equal(sent[0].url.origin, "https://treg.to");
});

test("a refusal inside detail shows its message, not JSON", async () => {
  const { fetch } = fake({ status: 403, body: { detail: { error: "end_users_disabled", message: "not turned on" } } });
  await assert.rejects(new Treg({ token: "t", fetch }).endUsers.connect("c", { provider: "x" }), (err) => {
    assert.equal(err.code, "end_users_disabled");
    assert.equal(err.message, "treg 403 end_users_disabled: not turned on");
    return true;
  });
});

test("a refusal throws TregError with treg's error kind and the call id", async () => {
  const { fetch } = fake({
    status: 404, body: { error: "end_user_not_connected", detail: "cust_9 has not connected" },
    headers: { "x-treg-call-id": "c_2", "x-treg-error": "1" },
  });
  const treg = new Treg({ token: "t", fetch });
  await assert.rejects(treg.forEndUser("cust_9").call("google-search-console.sites"), (err) => {
    assert.ok(err instanceof TregError);
    assert.equal(err.status, 404);
    assert.equal(err.code, "end_user_not_connected");
    assert.equal(err.callId, "c_2");
    assert.match(err.message, /cust_9 has not connected/);
    return true;
  });
});

test("connect links, lists, reads and removes end users", async () => {
  const { fetch, sent } = fake((req) => {
    if (req.url.pathname === "/end-users" && !req.url.searchParams.get("after")) {
      return { status: 200, body: { end_users: [{ end_user: "a" }], total: 2, next: "7" } };
    }
    if (req.url.pathname === "/end-users") {
      return { status: 200, body: { end_users: [{ end_user: "b" }], total: 2, next: null } };
    }
    return { status: 200, body: { consent_url: "https://consent" } };
  });
  const treg = new Treg({ token: "t", fetch });
  const link = await treg.endUsers.connect("cust/42", {
    provider: "instagram", returnUrl: "https://app.example.com/done", label: "Ana",
  });
  assert.equal(link.consent_url, "https://consent");
  assert.equal(sent[0].url.pathname, "/end-users/cust%2F42/connect");
  assert.deepEqual(JSON.parse(sent[0].body), {
    provider: "instagram", return_url: "https://app.example.com/done", label: "Ana",
  });

  const ids = [];
  for await (const e of treg.endUsers.iterate({ attention: true, q: "cu" })) ids.push(e.end_user);
  assert.deepEqual(ids, ["a", "b"]);
  assert.equal(sent[1].url.searchParams.get("attention"), "true");
  assert.equal(sent[2].url.searchParams.get("after"), "7");

  await treg.endUsers.disconnect("cust_42", "instagram");
  await treg.endUsers.remove("cust_42");
  assert.deepEqual(sent.slice(3).map((r) => [r.method, r.url.pathname]), [
    ["DELETE", "/end-users/cust_42/connections/instagram"],
    ["DELETE", "/end-users/cust_42"],
  ]);

  await treg.forEndUser("cust_42").setLimits({ daily_cap_micro: null });
  assert.deepEqual([sent[5].method, sent[5].url.pathname], ["PUT", "/end-users/cust_42/limits"]);
  assert.deepEqual(JSON.parse(sent[5].body), { daily_cap_micro: null });
});

test("mcpConfig carries the end user so the model cannot choose the account", () => {
  const treg = new Treg({ token: "tok", baseUrl: "https://example.test", org: "acme" });
  assert.deepEqual(treg.forEndUser("cust_42").mcpConfig(), {
    url: "https://example.test/mcp/",
    headers: { Authorization: "Bearer tok", "X-Treg-Org": "acme", "X-Treg-End-User": "cust_42" },
  });
});

test("parseConnectReturn reads the outcome treg appends to the return URL", () => {
  assert.deepEqual(
    parseConnectReturn("https://app.example.com/done?x=1&treg_connect=failed&provider=instagram&reason=access_denied"),
    { status: "failed", provider: "instagram", reason: "access_denied" },
  );
  assert.equal(parseConnectReturn("https://app.example.com/done"), null);
});

test("a redirect is returned, never followed with the token", async () => {
  const { fetch, sent } = fake({ status: 302, body: "", headers: { location: "https://elsewhere.example/x" } });
  const r = await new Treg({ token: "tok", fetch }).call("acme/v1/go");
  assert.equal(sent.length, 1);
  assert.equal(sent[0].redirect, "manual");
  assert.equal(r.status, 302);
  assert.equal(r.headers.get("location"), "https://elsewhere.example/x");
});

test("a blank end user never becomes a team call", async () => {
  const { fetch, sent } = fake();
  const treg = new Treg({ token: "t", fetch });
  for (const blank of ["", "  "]) {
    await assert.rejects(async () => treg.call("x.y", { endUser: blank }), TypeError);
    assert.throws(() => treg.mcpConfig({ endUser: blank }), TypeError);
    assert.throws(() => treg.forEndUser(blank), TypeError);
  }
  assert.throws(() => treg.forEndUser(undefined), TypeError);
  assert.equal(sent.length, 0);
});

test("the chosen end user replaces a header spelled another way", async () => {
  const { fetch, sent } = fake();
  const treg = new Treg({ token: "t", fetch, headers: { "x-treg-end-user": "cust_A" } });
  await treg.forEndUser("cust_B").call("x.y", { headers: { "X-TREG-END-USER": "cust_C" } });
  assert.equal(new Headers(sent[0].headers).get("x-treg-end-user"), "cust_B");
});

test("a binary answer keeps its bytes", async () => {
  const audio = new Uint8Array([0xff, 0xfb, 0x00, 0x80]);
  const fetch = async () => new Response(audio, { headers: { "content-type": "audio/mpeg" } });
  assert.deepEqual((await new Treg({ token: "t", fetch }).call("x.tts")).data, audio);
});

test("a missing end user throws instead of calling as the team", async () => {
  const { fetch, sent } = fake();
  const treg = new Treg({ token: "t", fetch });
  for (const endUser of [undefined, null, "", " "]) {
    await assert.rejects(treg.call("a.b", { endUser }), TypeError);
    assert.throws(() => treg.mcpConfig({ endUser }), TypeError);
  }
  assert.equal(sent.length, 0);
  await treg.call("a.b", {});
  assert.equal(sent[0].headers.has("X-Treg-End-User"), false);
  assert.equal("X-Treg-End-User" in treg.mcpConfig().headers, false);
});

test("a call never leaves /call/", async () => {
  const { fetch, sent } = fake();
  const treg = new Treg({ token: "t", fetch });
  for (const target of [
    "", "/", "?x=1", ".", "..", "../orgs", "a/../../orgs", "a/./b", "%2e%2e/orgs", "a/%2E./../b", "%252e%252e/orgs",
    "a%2f..%2f..%2forgs", "..\\orgs", "a\\..\\..\\orgs", ".\t./orgs", ".\n./orgs", "a/.. ", "%2525252525252e",
    "%2\te%2\te/secrets", "%2\ne%2\re/secrets", "acme/a\tb", "acme/\x00", "acme/\x7f",
  ]) await assert.rejects(treg.call(target), TypeError, JSON.stringify(target));
  assert.equal(sent.length, 0);
  for (const target of [
    "google-search-console.sites", "acme/items/", "acme/a..b/...", "acme/%ff/100%", "gsc/sites/https%3A%2F%2Fa.com%2F", "acme/x?up=../y",
  ]) {
    await treg.call(target);
    assert.equal(sent.at(-1).url.pathname, `/call/${target.split("?")[0]}`);
  }
  const behindPath = new Treg({ token: "t", baseUrl: "https://example.test/treg/", fetch });
  await behindPath.call("acme/items");
  assert.equal(sent.at(-1).url.pathname, "/treg/call/acme/items");
  await assert.rejects(behindPath.call("%2\te%2\te/secrets"), TypeError);
});

test("search asks for free tools only when told, and a call variant stays in the path", async () => {
  const { fetch, sent } = fake();
  const treg = new Treg({ token: "t", baseUrl: "https://example.test", fetch });
  await treg.catalog.search("serp", { limit: 5 });
  await treg.catalog.search("serp", { free: true });
  await treg.call("acme.search:free", { params: { q: "x" } });
  assert.deepEqual(Object.fromEntries(sent[0].url.searchParams), { q: "serp", limit: "5" });
  assert.deepEqual(Object.fromEntries(sent[1].url.searchParams), { q: "serp", free: "true" });
  assert.equal(sent[2].url.pathname, "/call/acme.search:free");
  await treg.catalog.get("acme.search:free");
  assert.equal(sent[3].url.pathname, "/catalog/endpoints/acme.search%3Afree");
});

test("catalog get preserves a paused offer without a template", async () => {
  const daily_free = { left: 1, limit: 2, sponsored_by: null, unavailable_until: "2030-01-01T15:00:00Z" };
  const body = { endpoint: { id: "acme.search", daily_free } };
  const { fetch } = fake({ status: 200, body });
  assert.deepEqual(await new Treg({ token: "t", fetch }).catalog.get("acme.search:free"), body);
});

test("sponsored refusals expose limit_scope, paid_retry and Retry-After on TregError", async () => {
  const cases = [
    [
      429,
      "sponsored_refused",
      { "x-treg-call-id": "sf1_c", "x-treg-error": "1", "x-treg-error-code": "sponsored_refused", "retry-after": "5" },
      { detail: { error: "sponsored_refused", endpoint_id: "acme.search", limit_scope: "concurrency", message: "wait" } },
    ],
    [
      429,
      "sponsored_refused",
      { "x-treg-call-id": "sf1_e", "x-treg-error": "1", "x-treg-error-code": "sponsored_refused", "retry-after": "900" },
      { detail: { error: "sponsored_refused", endpoint_id: "acme.search", limit_scope: "endpoint", paid_retry: { endpoint_id: "acme.search" }, message: "limit" } },
    ],
    [
      400,
      "sponsored_over_cap",
      { "x-treg-call-id": "sf1_cap", "x-treg-error": "1", "x-treg-error-code": "sponsored_over_cap" },
      { detail: { error: "sponsored_over_cap", endpoint_id: "acme.search", paid_retry: { endpoint_id: "acme.search" }, message: "over cap" } },
    ],
  ];
  for (const [status, code, headers, body] of cases) {
    const { fetch } = fake({ status, body, headers });
    await assert.rejects(new Treg({ token: "t", fetch }).call("acme.search:free"), (err) => {
      assert.ok(err instanceof TregError);
      assert.equal(err.status, status);
      assert.equal(err.code, code);
      assert.deepEqual(err.body, body);
      assert.equal(err.headers.get("retry-after"), headers["retry-after"] ?? null);
      return true;
    });
  }
});

test("an id of dots or no id is refused", () => {
  const treg = new Treg({ token: "t", fetch: fake().fetch });
  for (const id of [".", "..", "", undefined]) {
    for (const use of [
      () => treg.endUsers.get(id), () => treg.endUsers.remove(id), () => treg.endUsers.connect(id, { provider: "x" }),
      () => treg.endUsers.disconnect("cust_1", id), () => treg.catalog.get(id), () => treg.calls.get(id), () => treg.calls.result(id),
    ]) assert.throws(use, TypeError);
  }
});

test("a provider's error has no code, and a text refusal takes it from the header", async () => {
  const cases = [
    [{ "x-treg-call-id": "c" }, { error: "A sentence." }, null],
    [{ "x-treg-call-id": "c", "x-treg-error": "1", "x-treg-error-code": "unknown_endpoint" }, { detail: "no" }, "unknown_endpoint"],
  ];
  for (const [headers, body, code] of cases) {
    const { fetch } = fake({ status: 400, body, headers });
    await assert.rejects(new Treg({ token: "t", fetch }).call("a.b"), (err) => err.code === code);
  }
});

test("a refusal gives a short code and a clear sentence", async () => {
  const cases = [
    ["target_not_found", { error: "no tool 'a.b' in this org", hint: "your org has tool 'a'" },
      "no tool 'a.b' in this org (your org has tool 'a')"],
    ["end_user_not_connected", { error: { error: "end_user_not_connected", message: "Ana has not connected A" }, hint: "h" },
      "Ana has not connected A"],
  ];
  for (const [code, detail, text] of cases) {
    const { fetch } = fake({
      status: 404, body: { detail }, headers: { "x-treg-call-id": "c", "x-treg-error": "1", "x-treg-error-code": code },
    });
    await assert.rejects(new Treg({ token: "t", fetch }).call("a.b"),
      (err) => err.code === code && err.message === `treg 404 ${code}: ${text}`);
  }
});

test("the code in the body wins over the header's broader one", async () => {
  const { fetch } = fake({
    status: 503, body: { detail: { error: "provider_capacity_unavailable", message: "busy" } },
    headers: { "x-treg-call-id": "c", "x-treg-error": "1", "x-treg-error-code": "provider_capacity" },
  });
  await assert.rejects(new Treg({ token: "t", fetch }).call("a.b"), (err) => err.code === "provider_capacity_unavailable");
});

test("a failure inside a success is shown", async () => {
  const { fetch } = fake({ status: 200, body: {}, headers: { "x-treg-upstream-failed": "ok=false" } });
  assert.equal((await new Treg({ token: "t", fetch }).call("a.b")).upstreamFailed, "ok=false");
});

test("an end user reads their own calls", async () => {
  const { fetch, sent } = fake();
  const treg = new Treg({ token: "t", fetch });
  await treg.forEndUser("cust_42").calls.get("c_1");
  await treg.calls.result("c_1");
  assert.deepEqual(sent.map((r) => r.headers.get("X-Treg-End-User")), ["cust_42", null]);
});

test("a routed result keeps the served answer and its source on one read", async () => {
  const body = { stored: true, note: "raw provider answer", request: null, response: { body_text: '{"hit":true}' },
    served_call_ref: "c:r1", served_endpoint_id: "example.find", served_provider: "example",
    children: [{ call_ref: "c:r0" }, { call_ref: "c:r1" }] };
  const { fetch, sent } = fake({ status: 200, body });
  assert.deepEqual(await new Treg({ token: "t", fetch }).calls.result("c"), body);
  assert.deepEqual(sent.map((r) => r.url.pathname), ["/calls/c/result"]);
});

test("catalog pricing gets the public rate card", async () => {
  const body = { groups: [] };
  const { fetch, sent } = fake({ status: 200, body });
  assert.deepEqual(await new Treg({ token: "t", fetch }).catalog.pricing(), body);
  assert.equal(sent[0].url.pathname, "/catalog/pricing");
});

test("a file result returns its private link without fetching it", async () => {
  const body = { stored: true, response: null, download_url: "/m/file", content_type: "image/png", size_bytes: 42 };
  const { fetch, sent } = fake({ status: 200, body });
  assert.deepEqual(await new Treg({ token: "t", fetch }).calls.result("c"), body);
  assert.deepEqual(sent.map((r) => r.url.pathname), ["/calls/c/result"]);
});
