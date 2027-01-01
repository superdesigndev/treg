"""Deny rules — org policy over what may be called.

The third deny layer (the other two: `egress.py` = the OS firewall around an isolated local run,
`localrun.check_deny` = a local run's argv). This one sees the HTTP request the proxy is about to
relay: host + path + method.

Proves: an empty field means "any"; the path match can't be dodged by a lookalike prefix; a rule
aimed at one member leaves the rest of the team alone; it applies to the OWNER too (a guardrail, not
a permission tier); both run tiers are gated; and no rules = byte-for-byte the previous behavior.
A method rule also matches the method a request asks its upstream to run instead (`?method=post`,
`X-HTTP-Method-Override`), so an override cannot carry a write past a rule on writes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from conftest import make_upstream, statements_seen

from treg import crypto, oauth_providers
from treg.api import app
from treg.domain.governance.access import method_overrides
from treg.routers.orgs import _deny_match
from treg.infra.db import reset_db, session_maker
from treg.models import DenyRule, Membership, Org, User


def _h(t: str) -> dict:
    return {"X-Treg-Token": t}


async def _mint(email: str, org_id: int, role: str) -> tuple[str, int]:
    token = crypto.new_token()
    async with session_maker() as s:
        u = (await s.execute(select(User).where(User.email == email))).scalar_one_or_none()
        if u is None:
            u = User(email=email)
            s.add(u)
            await s.flush()
        s.add(Membership(user_id=u.id, org_id=org_id, role=role, token_hash=crypto.hash_token(token)))
        await s.commit()
        uid = u.id
    return token, uid


@pytest.fixture
async def env():
    await reset_db()
    app.state.http = AsyncClient(transport=ASGITransport(app=make_upstream()), base_url="http://upstream")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
        async with session_maker() as s:
            org = Org(name="Team", slug="team")
            s.add(org)
            await s.commit()
            await s.refresh(org)
            org_id = org.id
        owner, owner_uid = await _mint("owner@x.dev", org_id, "owner")
        member, member_uid = await _mint("m@x.dev", org_id, "member")
        sid = (await c.post("/secrets", headers=_h(owner), json={"name": "k", "value": "v"})).json()["id"]
        await c.post("/tools", headers=_h(owner),
                     json={"name": "alpha", "base_url": "http://upstream", "secret_id": sid})
        yield SimpleNamespace(c=c, org_id=org_id, owner=owner, owner_uid=owner_uid,
                              member=member, member_uid=member_uid)
    await app.state.http.aclose()


async def _rule(env, **body) -> dict:
    r = await env.c.post(f"/orgs/{env.org_id}/deny", headers=_h(env.owner), json=body)
    assert r.status_code == 200, r.text
    return r.json()


# ---- the pure matcher (no DB, like localrun.check_deny) -------------------------------------
def _r(**kw) -> DenyRule:
    return DenyRule(host=kw.get("host", ""), path_prefix=kw.get("path_prefix", ""),
                    method=kw.get("method", ""))


@pytest.mark.parametrize(("rule", "host", "path", "method", "denied"), [
    # an empty field means any
    ({"method": "DELETE"}, "any.host", "/x", "DELETE", True),
    ({"method": "DELETE"}, "any.host", "/x", "GET", False),
    ({"host": "api.stripe.com"}, "api.stripe.com", "/anything", "GET", True),
    ({"host": "api.stripe.com"}, "api.other.com", "/anything", "GET", False),
    # host matching is case-insensitive
    ({"host": "API.Stripe.com"}, "api.stripe.com", "/", "GET", True),
    # `/v1/charges` must not be dodged by `/v1/chargesX`, the same trap `_resolve_call` guards
    ({"path_prefix": "/v1/charges"}, "h", "/v1/charges", "GET", True),
    ({"path_prefix": "/v1/charges"}, "h", "/v1/charges/evt_1", "GET", True),
    ({"path_prefix": "/v1/charges"}, "h", "/v1/chargesX", "GET", False),
    # all three fields must match together
    ({"host": "h", "path_prefix": "/admin", "method": "DELETE"}, "h", "/admin/users", "DELETE", True),
    ({"host": "h", "path_prefix": "/admin", "method": "DELETE"}, "h", "/admin/users", "GET", False),
    ({"host": "h", "path_prefix": "/admin", "method": "DELETE"}, "other", "/admin/users", "DELETE", False),
])
def test_deny_match(rule, host, path, method, denied):
    assert (_deny_match([_r(**rule)], host, path, method) is not None) is denied


# ---- a method override is matched as the method it asks for --------------------------------
@pytest.mark.parametrize(("headers", "query", "overrides"), [
    ((), (("method", "post"),), ("POST",)),                                  # Graph's GET ?method=post
    ((), (("Method", " Delete "), ("_method", "put")), ("DELETE", "PUT")),   # names and values, any case
    (((b"X-HTTP-Method-Override", b"post"),), (), ("POST",)),
    (((b"X_HTTP_METHOD_OVERRIDE", b"post"),), (), ("POST",)),                # Rack/CGI fold `_` and `-`
    (((b"x-method-override", b"PATCH"), (b"X-HTTP-Method", b"MERGE")), (), ("PATCH", "MERGE")),
    (((b"x-http-method-override", b"GET, DELETE"),), (), ("GET", "DELETE")),  # a list is several
    (((b"x-http-method-override", b"POST"),), (("method", "post"),), ("POST",)),
    (((b"x-other", b"POST"),), (("q", "post"), ("method", "")), ()),          # nothing else counts
])
def test_method_overrides(headers, query, overrides):
    assert method_overrides(headers, query) == overrides


@pytest.mark.parametrize(("rule", "method", "overrides", "denied"), [
    ({"method": "POST"}, "GET", ("POST",), True),
    ({"method": "POST"}, "GET", (), False),
    ({"method": "DELETE"}, "POST", ("DELETE",), True),
    # The sent method still matches: an override can add a refusal, never remove one.
    ({"method": "GET"}, "GET", ("POST",), True),
    # A value that names no rule's method (an RPC API's `method=photos.search`) changes nothing.
    ({"method": "POST"}, "GET", ("PHOTOS.SEARCH",), False),
    ({"host": "h", "method": "post"}, "get", ("post",), True),
])
def test_an_override_adds_a_match_and_never_removes_one(rule, method, overrides, denied):
    assert (_deny_match([_r(**rule)], "h", "/x", method, overrides) is not None) is denied


async def test_a_post_rule_blocks_a_get_that_asks_to_run_as_post(env):
    await _rule(env, method="POST", note="no writes from agents")
    asks = [("?method=post", {}), ("?Method=POST", {}), ("?_method=post", {}),
            ("", {"X-HTTP-Method-Override": "POST"}), ("", {"X-Method-Override": "post"}),
            ("", {"X-HTTP-Method": "POST"})]
    for query, override in asks:
        r = await env.c.get(f"/call/alpha/thing{query}", headers={**_h(env.member), **override})
        assert r.status_code == 403, (query, override, r.text)
        assert "no writes from agents" in r.text and "asks the upstream to run it as POST" in r.text
    passthrough = await env.c.get("/call/http://upstream/thing?method=post", headers=_h(env.member))
    assert passthrough.status_code == 403, passthrough.text
    assert (await env.c.get("/call/alpha/thing", headers=_h(env.member))).status_code == 200


async def test_a_get_rule_is_unaffected_by_an_override(env):
    await _rule(env, method="GET")
    assert (await env.c.get("/call/alpha/thing?method=post", headers=_h(env.member))).status_code == 403
    assert (await env.c.get("/call/alpha/thing", headers=_h(env.member))).status_code == 403
    assert (await env.c.post("/call/alpha/thing", headers=_h(env.member))).status_code == 200


async def test_a_delete_rule_blocks_a_post_that_tunnels_a_delete(env):
    await _rule(env, method="DELETE")
    r = await env.c.post("/call/alpha/thing", headers={**_h(env.member), "X-HTTP-Method-Override": "DELETE"})
    assert r.status_code == 403, r.text
    assert (await env.c.post("/call/alpha/thing?_method=delete", headers=_h(env.member))).status_code == 403
    assert (await env.c.post("/call/alpha/thing", headers=_h(env.member))).status_code == 200


async def test_an_override_no_rule_refuses_is_relayed_as_sent(env):
    await _rule(env, method="DELETE")
    r = await env.c.get("/call/alpha/thing?method=post",
                        headers={**_h(env.member), "X-HTTP-Method-Override": "PATCH"})
    assert r.status_code == 200, r.text
    echo = r.json()
    assert echo["query"] == {"method": "post"}
    assert echo["headers"]["x-http-method-override"] == "PATCH"


async def test_a_method_rule_blocks_that_method_only(env):
    await _rule(env, method="DELETE", note="no deletes from agents")
    blocked = await env.c.delete("/call/alpha/thing", headers=_h(env.member))
    assert blocked.status_code == 403, blocked.text
    assert "blocked by a policy rule" in blocked.text and "no deletes from agents" in blocked.text
    assert (await env.c.get("/call/alpha/thing", headers=_h(env.member))).status_code == 200


async def test_a_path_rule_blocks_that_path_only(env):
    await _rule(env, path_prefix="/admin")
    assert (await env.c.get("/call/alpha/admin/users", headers=_h(env.member))).status_code == 403
    assert (await env.c.get("/call/alpha/public", headers=_h(env.member))).status_code == 200


async def test_a_host_rule_blocks_the_whole_upstream(env):
    await _rule(env, host="upstream")
    assert (await env.c.get("/call/alpha/anything", headers=_h(env.member))).status_code == 403


async def test_a_rule_aimed_at_one_member_leaves_the_team_alone(env):
    await _rule(env, method="DELETE", user_id=env.member_uid)
    assert (await env.c.delete("/call/alpha/x", headers=_h(env.member))).status_code == 403
    assert (await env.c.delete("/call/alpha/x", headers=_h(env.owner))).status_code == 200


async def test_an_org_rule_applies_to_the_owner_too(env):
    """A deny rule is a guardrail, not a permission tier — an owner who disagrees deletes the rule."""
    await _rule(env, method="DELETE")
    assert (await env.c.delete("/call/alpha/x", headers=_h(env.owner))).status_code == 403


async def test_the_url_passthrough_shape_is_gated_the_same(env):
    """The check runs on the RESOLVED upstream, so the caller can't dodge it by using the other shape."""
    await _rule(env, path_prefix="/admin")
    r = await env.c.get("/call/http://upstream/admin/users", headers=_h(env.member))
    assert r.status_code == 403, r.text


async def test_a_rule_on_a_providers_old_host_blocks_its_new_one_and_rules_are_read_once(env):
    provider = next(p for p in oauth_providers.REGISTRY.values() if p.legacy_base_urls)
    old = provider.legacy_base_urls[0]
    created = await env.c.post("/tools", headers=_h(env.owner),
                               json={"name": "moved", "base_url": provider.base_url, "bindings": []})
    assert created.status_code == 200, created.text
    await _rule(env, host=old)
    with statements_seen() as seen:
        r = await env.c.get("/call/moved/x", headers=_h(env.member))
    assert r.status_code == 403 and "blocked by a policy rule" in r.text
    assert len([s for s in seen if "from denyrule" in s]) == 1


async def test_deleting_the_rule_restores_the_call(env):
    rule = await _rule(env, method="DELETE")
    assert (await env.c.delete("/call/alpha/x", headers=_h(env.member))).status_code == 403
    assert (await env.c.delete(f"/orgs/{env.org_id}/deny/{rule['id']}",
                               headers=_h(env.owner))).status_code == 200
    assert (await env.c.delete("/call/alpha/x", headers=_h(env.member))).status_code == 200


# ---- the local grant is gated too ----------------------------------------------------------
async def test_a_host_rule_blocks_the_local_grant(env):
    await _rule(env, host="upstream")
    r = await env.c.post("/tools/alpha/grant", headers=_h(env.owner), json={"argv": ["alpha"]})
    assert r.status_code == 403 and "blocked by a policy rule" in r.text


# ---- the admin surface ------------------------------------------------------------------------
async def test_rules_are_listed_and_scoped_to_the_org(env):
    await _rule(env, method="DELETE")
    await _rule(env, host="https://api.stripe.com/v1", user_id=env.member_uid)
    rules = (await env.c.get(f"/orgs/{env.org_id}/deny", headers=_h(env.owner))).json()
    assert len(rules) == 2
    assert {r["scope"] for r in rules} == {"org", "member"}
    # a full URL is accepted and reduced to its host, since pasting a base_url is the obvious try
    assert any(r["host"] == "api.stripe.com" for r in rules), rules
    assert all(r["verdict"] == "deny" for r in rules)


async def test_bad_input_is_refused(env):
    for payload in ({}, {"note": "nothing to match on"}, {"method": "TELEPORT"}):
        r = await env.c.post(f"/orgs/{env.org_id}/deny", headers=_h(env.owner), json=payload)
        assert r.status_code == 422, f"{payload} → {r.status_code}"
    r = await env.c.post(f"/orgs/{env.org_id}/deny", headers=_h(env.owner),
                         json={"method": "GET", "user_id": 9999})
    assert r.status_code == 404, "a rule can't target someone who isn't a member"


async def test_only_admins_manage_rules(env):
    assert (await env.c.post(f"/orgs/{env.org_id}/deny", headers=_h(env.member),
                             json={"method": "DELETE"})).status_code == 403
    assert (await env.c.get(f"/orgs/{env.org_id}/deny", headers=_h(env.member))).status_code == 403


async def test_another_orgs_rule_is_never_reachable(env):
    rule = await _rule(env, method="DELETE")
    async with session_maker() as s:
        other = Org(name="Other", slug="other")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        other_id = other.id
    tok, _ = await _mint("o@x.dev", other_id, "owner")
    r = await env.c.delete(f"/orgs/{other_id}/deny/{rule['id']}", headers=_h(tok))
    assert r.status_code == 404, "never confirm another org's ids"


# ---- a path rule holds against every spelling of the path the upstream would route the same ----
@pytest.mark.parametrize("path", [
    "/v1/charges", "/v1/%63harges", "/v1/%2563harges", "/v1/charges%2f", "/v1/charges%2Fch_1",
    "//v1/charges", "/v1//charges", "/v1\\charges", "/v1%5ccharges",
])
async def test_a_path_rule_holds_against_another_spelling_of_the_path(env, path):
    await _rule(env, path_prefix="/v1/charges")
    for call in (f"/call/alpha{path}", f"/call/http://upstream{path}"):
        r = await env.c.post(call, headers=_h(env.member), json={})
        assert r.status_code == 403, (call, r.text)
        assert "policy rule" in r.text


@pytest.mark.parametrize("path", [
    "/v1/x/%2e%2e/charges", "/v1/%2e%2e/v1/charges", "/v1/x/%2E%2E/charges", "/v1/x/.%2e/charges",
    "/v1/x/%252e%252e/charges", "/v1/x%2f..%2fcharges", "/v1/x%5c..%5ccharges",
])
async def test_a_dot_segment_never_reaches_the_upstream(env, path):
    for call in (f"/call/alpha{path}", f"/call/http://upstream{path}"):
        r = await env.c.get(call, headers=_h(env.member))
        assert r.status_code == 400, (call, r.text)
        assert "dot segment" in r.text


@pytest.mark.parametrize("path", ["/v1/customers", "/v1/charges.json/x", "/v1/a..b", "/v1/scope%2fname"])
async def test_a_path_outside_the_rule_still_relays(env, path):
    await _rule(env, path_prefix="/v1/charges")
    r = await env.c.get(f"/call/alpha{path}", headers=_h(env.member))
    assert r.status_code == 200, r.text


async def test_a_call_cannot_climb_out_of_its_tools_base_path(env):
    r = await env.c.post("/tools", headers=_h(env.owner),
                         json={"name": "zoned", "base_url": "http://upstream/anything/zonea"})
    assert r.status_code == 200, r.text
    assert (await env.c.get("/call/zoned/item", headers=_h(env.member))).status_code == 200
    for path in ("/%2e%2e/zoneb", "/%2e%2e/%2e%2e/get"):
        r = await env.c.get(f"/call/zoned{path}", headers=_h(env.member))
        assert r.status_code == 400, (path, r.text)
