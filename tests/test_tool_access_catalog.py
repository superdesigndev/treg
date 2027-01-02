"""Catalog grants, credential isolation and revocation on a member token."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest
from sqlalchemy import delete, select, update

from test_bounceban_async import EMAIL, VERIFY, VERIFYING, Upstream, _finished, fast_polls  # noqa: F401
from test_call_controls import EP, NAME, ROUTED, _arena, _own_key, _publish_hub_tool, env, gate  # noqa: F401
from test_route_verify import TOMBA_HIT, _bb, _relay
from treg import archive, crypto
from treg.application import callers
from treg.application.call import route, service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import grants, store as catalog_store
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord, DenyRule, IdempotentCall, Membership, Org, ProviderResource, Secret, Tool
from treg.timeutil import utcnow_naive

OTHER = "tomba.people.email.find"


async def _set(env, access):
    async with session_maker() as db:
        await db.execute(update(Membership).where(Membership.id == env.member_id).values(tool_access=access))
        await db.commit()
    callers.clear()


async def _put(env, access):
    return await env.owner.patch(f"/orgs/{env.org_id}/members/{env.user_id}/access", json={"tool_access": access})


async def _direct(env, endpoint=EP):
    r = await env.member.get(f"/call/{endpoint}", params=NAME)
    return r.status_code


async def _routed(env):
    r = await env.member.post(f"/call/{ROUTED}", json=NAME)
    j = r.json()
    tried = [t["endpoint_id"] for t in (j.get("_treg") or {}).get("tried", [])]
    return r.status_code, tried, r.headers.get("x-treg-error-code")


@pytest.mark.parametrize("access,direct,other,routed", [
    (None, 200, 200, 200),                                     # everything
    ([], 403, 403, 403),
    (["alpha"], 403, 403, 403),                                # own tools only: no catalog, as before
    ([EP], 200, 403, 200),                                     # one tool by id; the route may use that one
    ([ROUTED], 403, 403, 200),                                 # a routed tool opens none of its providers
    (["catalog:hunter"], 200, 403, 200),
    (["catalog:treg"], 403, 403, 200),
    (["catalog:all"], 200, 200, 200),
    (["hunter"], 403, 403, 403),                               # an own tool's name is never a provider
])
async def test_what_each_entry_opens_on_tregs_key(env, access, direct, other, routed):
    await _set(env, access)
    assert await _direct(env) == direct
    r = await env.member.get(f"/call/{OTHER}", params=NAME)
    assert r.status_code == other, r.text
    assert (await _routed(env))[0] == routed


async def test_a_refused_routed_call_is_a_403_that_asks_nobody(env):
    await _set(env, ["alpha"])
    status, tried, code = await _routed(env)
    assert (status, tried, code) == (403, [], "tool_access_denied")
    assert not [c for c in env.calls if ":r" in c.ref]


async def _register(env, name="hunter", base="https://api.hunter.io/v2", **options):
    sid = (await env.owner.post("/secrets", json={"name": "key-" + name, "value": "TEAM"})).json()["id"]
    response = await env.owner.post("/tools", json={
        "name": name, "base_url": base, "secret_id": sid, **options})
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.mark.parametrize("registered", [True, False], ids=["own-tool", "bare-secret"])
@pytest.mark.parametrize("access", [[EP], ["catalog:hunter"], ["catalog:all"], [ROUTED], ["catalog:treg"]])
async def test_catalog_grants_cannot_spend_a_withheld_key(env, registered, access):
    if registered:
        await _register(env)
    else:
        await _own_key(env, "hunter")
    await _set(env, access)
    direct = await env.member.get(f"/call/{EP}", params=NAME)
    assert direct.status_code == 403 and direct.headers["x-treg-error-code"] == "tool_access_denied"
    assert len(env.calls) == 1 and env.calls[0].kind == "tool_access_denied"
    preview = (await env.member.get(f"/catalog/endpoints/{EP}/access")).json()
    assert preview["tier"] == "restricted" and preview["detail"]
    routed = await env.member.post(f"/call/{ROUTED}", json=NAME)
    preview = (await env.member.get(f"/catalog/endpoints/{ROUTED}/access")).json()
    if access in ([EP], ["catalog:hunter"]):
        assert routed.status_code == 403 and preview["tier"] == "restricted"
    else:
        assert routed.status_code == 200, routed.text
        assert routed.json()["_treg"]["served_by"] == OTHER
        assert preview["tier"] == "routed" and not preview["own_key"]
        assert all(c["endpoint_id"] != EP for c in preview["plan"])


@pytest.mark.parametrize("cache", [True, False], ids=["snapshot", "tables"])
async def test_a_limited_member_follows_the_teams_setup_from_the_next_call(env, monkeypatch, cache):
    """The team snapshot (`TREG_TEAM_CONFIG_CACHE`) answers for the same own keys, tools and rules the
    access checks read from the tables. Each change is a commit no route here made."""
    monkeypatch.setattr(get_settings(), "team_config_cache", cache)

    async def commit(*rows, drop=None):
        async with session_maker() as db:
            db.add_all(rows)
            if drop is not None:
                await db.execute(delete(drop).where(drop.org_id == env.org_id))
            await db.commit()

    await _set(env, [EP])
    assert await _direct(env) == 200 and (await _routed(env))[0] == 200
    sealed = crypto.encrypt("TEAM")
    await commit(Secret(org_id=env.org_id, name="hunter", kind="env", value=sealed))
    assert await _direct(env) == 403, "the catalog grant does not open the team's own key"
    assert (await _routed(env))[::2] == (403, "tool_access_denied")
    await commit(drop=Secret)
    assert await _direct(env) == 200 and (await _routed(env))[0] == 200

    await commit(Tool(org_id=env.org_id, name="hunter", base_url="https://api.hunter.io/v2",
                      host="api.hunter.io", bindings=[]))
    assert await _direct(env) == 403, "nor the team's own tool"
    await _set(env, ["hunter"])
    assert await _direct(env) == 200
    await commit(DenyRule(org_id=env.org_id, host="api.hunter.io"))
    assert await _direct(env) == 403
    await commit(drop=DenyRule)
    assert await _direct(env) == 200


async def test_own_tool_requires_name_and_project_and_fallback_needs_catalog_access(env):
    project = (await env.owner.post(f"/orgs/{env.org_id}/projects", json={"name": "Sales"})).json()
    await _register(env, project=project["slug"])
    await _register(env, name="unrelated", base="https://api.hunter.io/v2/other")
    await _set(env, ["hunter"])
    assert await _direct(env) == 200
    preview = (await env.member.get(f"/catalog/endpoints/{EP}/access")).json()
    assert preview["tier"] == "tool" and not preview.get("fallback")
    assert (await _routed(env))[0] == 200
    r = await env.owner.patch(f"/orgs/{env.org_id}/members/{env.user_id}/access", json={
        "tool_access": ["hunter", "unrelated", EP], "project_access": []})
    assert r.status_code == 200, r.text
    assert await _direct(env) == 403
    assert (await _routed(env))[0] == 403


async def test_route_is_catalog_only_even_with_a_namesake(env):
    await _register(env, name=EP, base="https://example.invalid")
    await _set(env, [ROUTED])
    r = await env.member.post(f"/call/{ROUTED}", json=NAME, headers={"X-Treg-Route-Prefer": "hunter"})
    assert r.status_code == 200 and r.json()["_treg"]["served_by"] == EP
    assert await _direct(env) == 403
    await _set(env, [EP])
    assert await _direct(env) == 403
    assert (await env.member.get(f"/catalog/endpoints/{EP}/access")).json()["tier"] == "restricted"
    assert (await env.member.get(f"/catalog/endpoints/{ROUTED}/access")).json()["tier"] == "routed"
    assert (await env.member.post(f"/tools/{EP}/grant", json={})).status_code == 403
    assert (await env.member.get("/tools")).json() == []
    assert (await env.owner.get(f"/call/{EP}")).status_code == 200


async def test_renaming_a_namesake_cannot_turn_a_catalog_grant_into_a_team_grant(env):
    tool_id = await _register(env, name=EP, base="https://example.invalid")
    await _set(env, [EP])
    edited = await env.owner.patch(f"/tools/{tool_id}", json={"name": "renamed"})
    assert edited.status_code == 200, edited.text
    callers.clear()
    assert (await env.member.get("/call/renamed")).status_code == 403
    assert await _direct(env) == 200


async def test_the_preflight_says_what_the_call_does(env):
    for access in ([], ["alpha"], [EP], [ROUTED], ["catalog:hunter"], ["catalog:all"], None):
        await _set(env, access)
        for endpoint, call in ((EP, await _direct(env)), (ROUTED, (await _routed(env))[0])):
            tier = (await env.member.get(f"/catalog/endpoints/{endpoint}/access")).json()["tier"]
            assert (tier == "restricted") is (call == 403), (access, endpoint, tier, call)


async def test_the_setter_takes_what_the_gate_honours(env):
    retired = next(e for e in catalog_store.load().by_id.values()
                   if e.get("status") == "retired" and e.get("superseded_by"))
    alias, endpoint = next(iter(catalog_store.load().id_aliases.items()))
    r = await _put(env, [EP, ROUTED, "catalog:exa", "catalog:all", alias])
    assert r.status_code == 200, r.text
    assert r.json()["tool_access"] == sorted([EP, ROUTED, "catalog:exa", "catalog:all", endpoint])
    for bad, says in (("exa", "catalog:exa"), ("catalog:exa.web.search", "exa.web.search"), ("catalog:nope", "nope"),
                      ("nope", "unknown tool/skill(s): nope"),
                      (retired["id"], retired["superseded_by"])):
        r = await _put(env, [bad])
        assert r.status_code == 422 and says in r.json()["detail"], (bad, r.text)
    await _set(env, [retired["id"]])
    assert (await _put(env, [retired["id"], EP])).json()["tool_access"] == sorted([retired["id"], EP])
    assert (await _put(env, [EP] * 500)).json()["tool_access"] == [EP]
    assert (await _put(env, [EP] * 501)).status_code == 422
    assert (await env.owner.post("/skills", json={"name": "catalog:all"})).status_code == 422


async def test_exclusions_validate_the_whole_list_and_keep_stored_exceptions(env):
    cat = catalog_store.load()
    alias, current = next((a, i) for a, i in cat.id_aliases.items()
                          if a.startswith("branddev.") and not cat.by_id[i].get("status"))
    entries = ["catalog:except:treg", "catalog:except:" + alias, "catalog:all", "catalog:except:hunter"]
    result = await _put(env, entries)
    assert result.status_code == 200, result.text
    assert result.json()["tool_access"] == sorted([entries[0], "catalog:except:" + current, *entries[2:]])
    missing = await _put(env, [EP, "catalog:except:hunter"])
    assert missing.status_code == 422 and "require catalog:all" in missing.json()["detail"]
    assert (await _put(env, ["catalog:all"] + ["catalog:except:treg"] * 499)).status_code == 200
    assert (await _put(env, ["catalog:all"] + ["catalog:except:treg"] * 500)).status_code == 422
    retired = next(e for e in cat.by_id.values() if e.get("status") == "retired" and e.get("superseded_by"))
    for invalid, reason in (("unknown", "unknown"), (retired["id"], retired["superseded_by"]),
                            ("minimax.video-gen.task.status", "only checks jobs"),
                            ("minimax.video-gen.result.retrieve", "only checks jobs")):
        result = await _put(env, ["catalog:all", "catalog:except:" + invalid])
        assert result.status_code == 422 and reason in result.json()["detail"], result.text
    search = await env.member.get("/catalog/search", params={"q": "minimax.video-gen.task.status", "limit": 5})
    assert search.status_code == 200
    reader_row = next(r for r in search.json()["results"] if r["id"] == "minimax.video-gen.task.status")
    assert reader_row.get("job_reader") is True
    stored = ["catalog:all", "catalog:except:unknown", "catalog:except:" + retired["id"]]
    await _set(env, stored)
    assert (await _put(env, [*stored, EP])).json()["tool_access"] == sorted([*stored, EP])


@pytest.mark.parametrize("blocked", ["hunter", EP])
async def test_exclusions_override_positive_grants_and_filter_the_route_and_preview(env, blocked):
    await _set(env, ["catalog:all", "catalog:hunter", EP, ROUTED, "catalog:except:" + blocked])
    direct = await env.member.get(f"/call/{EP}", params=NAME)
    assert direct.status_code == 403 and direct.headers["x-treg-error-code"] == "tool_access_denied"
    assert (await env.member.get(f"/catalog/endpoints/{EP}/access")).json()["tier"] == "restricted"
    assert await _direct(env, OTHER) == 200
    assert await _routed(env) == (200, [OTHER], None)
    plan = (await env.member.get(f"/catalog/endpoints/{ROUTED}/access")).json()["plan"]
    assert plan and all(item["endpoint_id"] != EP for item in plan)


async def test_excluding_all_available_children_refuses_the_route(env):
    await _set(env, ["catalog:all", ROUTED, "catalog:except:hunter", "catalog:except:tomba"])
    assert await _routed(env) == (403, [], "tool_access_denied")
    assert not [c for c in env.calls if ":r" in c.ref]
    assert (await env.member.get(f"/catalog/endpoints/{ROUTED}/access")).json()["tier"] == "restricted"


@pytest.mark.parametrize("blocked", [ROUTED, "treg", "treg.previous"])
async def test_excluded_route_stops_before_children_but_keeps_direct_access(env, monkeypatch, blocked):
    cat = catalog_store.load()
    monkeypatch.setattr(catalog_store, "_CACHE", replace(cat, id_aliases={"treg.previous": ROUTED}))
    await _set(env, ["catalog:all", EP, ROUTED, "catalog:except:" + blocked])
    assert await _routed(env) == (403, [], "tool_access_denied")
    assert not [c for c in env.calls if ":r" in c.ref]
    assert (await env.member.get(f"/catalog/endpoints/{ROUTED}/access")).json()["tier"] == "restricted"
    assert await _direct(env) == 200


async def test_former_ids_and_providers_follow_successor_chains(env, monkeypatch):
    cat = catalog_store.load()
    old = {"id": "previous.find", "provider": "previous", "status": "retired", "superseded_by": "middle.find"}
    middle = {"id": "middle.find", "provider": "middle", "status": "retired", "superseded_by": EP}
    monkeypatch.setattr(catalog_store, "_CACHE", replace(
        cat, by_id={**cat.by_id, old["id"]: old, middle["id"]: middle},
        id_aliases={"first.find": old["id"], "renamed.find": EP}))
    for name in ("first.find", "first", "previous.find", "previous", "middle.find", "middle", "renamed.find", "renamed"):
        await _set(env, ["catalog:all", "catalog:except:" + name])
        assert await _direct(env) == 403, name
    assert await _direct(env, OTHER) == 200


async def test_excluding_catalog_calls_keeps_granted_team_tools_but_never_opens_a_bare_key(env):
    await _register(env)
    await _own_key(env, "tomba")
    await _set(env, ["catalog:all", "catalog:except:hunter", "hunter"])
    assert await _direct(env) == 200
    assert await _direct(env, OTHER) == 403
    preview = (await env.member.get(f"/catalog/endpoints/{EP}/access")).json()
    assert preview["tier"] == "tool" and not preview.get("fallback")
    assert await _routed(env) == (200, [EP], None)


async def test_excluded_route_or_serving_child_cannot_replay_a_saved_answer(env):
    async def call():
        return await env.member.post(f"/call/{ROUTED}", json=NAME,
                                     headers={"Idempotency-Key": "again", "X-Treg-Route-Prefer": "hunter"})

    await _set(env, ["catalog:all"])
    assert (await call()).json()["_treg"]["served_by"] == EP
    for blocked in (ROUTED, "hunter"):
        await _set(env, ["catalog:all", "catalog:except:" + blocked])
        denied = await call()
        assert denied.status_code == 403 and denied.headers["x-treg-error-code"] == "tool_access_denied"


async def test_a_stored_entry_survives_an_unrelated_change(env):
    await _set(env, ["deleted-tool", "gone.catalog.id"])
    r = await _put(env, ["deleted-tool", "gone.catalog.id", EP])
    assert r.status_code == 200 and "deleted-tool" in r.json()["tool_access"]
    r = await env.owner.patch(f"/orgs/{env.org_id}/members/{env.user_id}/access", json={"local_run_enabled": False})
    assert r.json()["tool_access"] == sorted(["deleted-tool", "gone.catalog.id", EP]), "an omitted list is kept"


async def test_omitting_any_access_field_preserves_it(env):
    path = f"/orgs/{env.org_id}/members/{env.user_id}/access"
    await env.owner.patch(path, json={"local_run_enabled": False, "project_access": [], "tool_access": [EP]})
    changed = (await env.owner.patch(path, json={"project_access": None})).json()
    assert changed["tool_access"] == [EP] and changed["local_run_enabled"] is False
    assert (await _put(env, None)).json()["tool_access"] is None


async def test_agent_rotation_can_keep_removed_tools_but_cannot_add_them(env):
    path = f"/orgs/{env.org_id}/agents"
    fresh = (await env.owner.post(path, json={"name": "scoped", "tool_access": [EP]})).json()
    async with session_maker() as db:
        await db.execute(update(Membership).where(Membership.user_id == fresh["user_id"]).values(
            tool_access=["removed"]))
        await db.commit()
    body = {"name": "scoped", "tool_access": ["removed", ROUTED]}
    result = await env.owner.post(path, json=body)
    assert result.status_code == 200 and result.json()["tool_access"] == ["removed", ROUTED]
    assert (await env.owner.post(path, json={**body, "name": "other"})).status_code == 422


def test_starter_and_route_aliases_cover_only_their_declared_readers():
    cat = catalog_store.load()
    starter = next(e for e in cat.endpoints if (e.get("async") or {}).get("result", {}).get("fetch"))
    root = {"id": "treg.example", "provider": "treg", "routed_children": [starter["id"]]}
    cat = replace(cat, endpoints=[*cat.endpoints, root], id_aliases={
        "example.old": starter["id"], "treg.old": root["id"]})
    for reader in [starter["async"]["poll"]["endpoint"], starter["async"]["result"]["fetch"]]:
        assert {starter["id"], "example.old", reader} <= grants.names_of(cat, reader)
        assert not grants.excluded(cat, cat.by_id[reader], ["catalog:all", "catalog:except:example.old",
                                                            "catalog:except:" + starter["id"]])
        assert {"treg.example", "treg.old", "catalog:treg"} <= grants.openers_of(cat, cat.by_id[reader], None)
    assert "treg.old" not in grants.openers_of(cat, starter, None)
    assert "treg.old" in grants.openers_of(cat, starter, root["id"])


async def test_anonymous_and_former_ids(env, monkeypatch):
    ep = "greenhouse.companies.jobs"
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "greenhouse")
    get_settings.cache_clear()
    cat = catalog_store.load()
    monkeypatch.setattr(catalog_store, "_CACHE", replace(cat, id_aliases={"jobs.old": ep}))
    for access, status in (([], 403), (["jobs.old"], 200), ([ep], 200), (["catalog:greenhouse"], 200),
                           (["catalog:all", "catalog:except:jobs"], 403),
                           (["catalog:all", "catalog:except:jobs.old"], 403)):
        await _set(env, access)
        r = await env.member.get("/call/" + ep, params={"board_token": "example"})
        assert r.status_code == status, r.text
    assert (await _put(env, ["jobs.old"])).json()["tool_access"] == [ep]


@pytest.mark.parametrize("routed", [False, True])
async def test_replay_after_revocation_is_denied_without_destroying_the_answer(env, routed):
    async def call():
        headers = {"Idempotency-Key": "repeat", "X-Treg-Route-Prefer": "hunter"}
        if routed:
            return await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
        return await env.member.get(f"/call/{EP}", params=NAME, headers=headers)

    grant = [ROUTED] if routed else [EP]
    await _set(env, grant)
    first = await call()
    assert first.status_code == 200, first.text
    await _set(env, [OTHER])
    denied = await call()
    assert denied.status_code == 403 and denied.headers["x-treg-error-code"] == "tool_access_denied"
    async with session_maker() as db:
        row = (await db.execute(select(IdempotentCall).where(
            IdempotentCall.membership_id == env.member_id))).scalar_one()
        assert row.status == "done" and row.call_ref == first.headers["x-treg-call-id"]
    await _set(env, grant)
    replay = await call()
    assert replay.headers.get("x-treg-idempotent-replay") == "true" and replay.content == first.content


async def test_archived_replay_rechecks_the_provider_that_served_the_route(env, monkeypatch):
    headers = {"Idempotency-Key": "archived", "X-Treg-Route-Prefer": "hunter"}

    async def call():
        return await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)

    await _set(env, [ROUTED])
    first = await call()
    assert first.json()["_treg"]["served_by"] == EP
    async with session_maker() as db:
        await db.execute(update(IdempotentCall).where(IdempotentCall.membership_id == env.member_id).values(
            response_body=None, archive_key_hash="key", archive_content_hash=archive.content_hash(first.content)))
        await db.commit()

    async def answer(key, digest):
        assert key == "key" and digest == archive.content_hash(first.content)
        return first.content

    monkeypatch.setattr(archive, "answer_bytes", answer)
    await _set(env, [EP])
    assert (await call()).content == first.content
    await _own_key(env, "hunter")
    await _set(env, [ROUTED])
    assert (await call()).status_code == 403


async def test_resource_listing_respects_a_withheld_credential(env):
    await _own_key(env, "fishaudio")
    await _set(env, ["catalog:all"])
    listing = await env.member.get(f"/orgs/{env.org_id}/provider-resources?provider=fishaudio&kind=voice")
    assert listing.status_code == 403 and not env.calls


@pytest.mark.parametrize("routed,exclude_sibling", [(False, False), (True, False), (False, True)])
async def test_task_uses_current_access_to_its_poll(env, monkeypatch, fast_polls, routed, exclude_sibling):
    monkeypatch.setenv("TREG_PLATFORM_KEY_BOUNCEBAN", "platform-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "bounceban")
    get_settings.cache_clear()
    provider = Upstream(VERIFYING)
    monkeypatch.setattr(service, "relay", provider)
    monkeypatch.setattr(route, "ROUTED_ASYNC_WAIT_SECONDS", 0.05)
    root = "treg.people.email.verify"
    await _set(env, [root if routed else VERIFY])
    if routed:
        submitted = await env.member.post(f"/call/{root}", json={"email": EMAIL})
        assert submitted.status_code == 202, submitted.text
    else:
        submitted = await env.member.get(f"/call/{VERIFY}", params={"email": EMAIL})
        assert submitted.status_code == 200, submitted.text
    path = "/tasks/" + submitted.headers["x-treg-call-id"]
    assert (await env.member.post(path, content=submitted.content)).json()["state"] == "pending"
    if exclude_sibling:
        cat = catalog_store.load()
        sibling = {**cat.by_id[VERIFY], "id": "bounceban.other"}
        monkeypatch.setattr(catalog_store, "_CACHE", replace(
            cat, endpoints=[*cat.endpoints, sibling], by_id={**cat.by_id, sibling["id"]: sibling}))
        assert (await _put(env, ["catalog:all", "catalog:except:bounceban.other"])).status_code == 200
    provider.polls = [_finished("deliverable")]
    assert (await env.member.get(path)).json()["state"] == "succeeded"
    seen = provider.seen.copy()
    await _set(env, [])
    assert (await env.member.get(path)).status_code == 404
    assert (await env.member.post(path, content=submitted.content)).status_code == 404
    assert provider.seen == seen


async def test_agentline_billing_requires_an_owned_task_even_with_the_starter(env, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "agentline")
    monkeypatch.setenv("TREG_PLATFORM_KEY_AGENTLINE", "platform-key")
    get_settings.cache_clear()
    await _set(env, ["agentline.calls.create"])
    async with session_maker() as db:
        other = Org(name="Other", slug="other")
        db.add(other)
        await db.flush()
        db.add(AsyncTaskRecord(call_id="other-call", org_id=other.id, provider="agentline",
                               endpoint_id="agentline.calls.create", task_id="call_other", reserved_micro=0,
                               descriptor=catalog_store.load().by_id["agentline.calls.create"]["async"],
                               next_check_at=utcnow_naive()))
        await db.commit()
    response = await env.member.get("/call/agentline.calls.billing", params={"call_id": "call_other"})
    assert response.status_code == 403 and "async_resource_not_owned" in response.text


async def test_route_grant_covers_nested_verification_only_inside_the_parent(env, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_BOUNCEBAN", "platform-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tomba,bounceban")
    get_settings.cache_clear()
    seen = []
    monkeypatch.setattr(service, "relay", _relay({"tomba": [TOMBA_HIT], "bounceban": [_bb("deliverable")]}, seen))
    await _set(env, [ROUTED])
    response = await env.member.post(f"/call/{ROUTED}", json=NAME, headers={"X-Treg-Route-Verify": "true"})
    assert response.json()["_treg"]["verification"]["checked"] is True
    assert (await env.member.post("/call/treg.people.email.verify", json={"email": EMAIL})).status_code == 403
    assert (await env.member.get("/call/" + VERIFY, params={"email": EMAIL})).status_code == 403
    assert seen == ["tomba", "bounceban"]


async def test_arena_legs_do_not_inherit_routed_grants(env):
    await _set(env, [ROUTED])
    await _arena(env)
    assert [c.kind for c in env.calls] == ["tool_access_denied"]


async def test_unrestricted_bare_secret_access_and_owner_exemption(env):
    await _own_key(env, "hunter")
    await _set(env, None)
    assert await _direct(env) == 200
    assert (await env.member.get(f"/catalog/endpoints/{EP}/access")).json()["tier"] == "credential"
    async with session_maker() as db:
        await db.execute(update(Membership).where(Membership.id == env.member_id).values(role="owner", tool_access=[]))
        await db.commit()
    callers.clear()
    assert await _direct(env) == 200
    assert await _direct(env, OTHER) == 200


async def test_routed_path_scoped_own_tool_matches_mapped_path_params(env, monkeypatch):
    sid = (await env.owner.post("/secrets", json={"name": "gh-board-key", "value": "TEAM"})).json()["id"]
    created = await env.owner.post("/tools", json={
        "name": "discord-board", "base_url": "https://boards-api.greenhouse.io/v1/boards/discord", "secret_id": sid,
    })
    assert created.status_code == 200, created.text
    seen = []

    async def fake_relay(request, upstream_url, tool, secrets, client, **kwargs):
        seen.append(upstream_url)
        payload = json.dumps({"jobs": [{"id": 1, "title": "Engineer", "absolute_url": "https://example.com/1"}]}).encode()

        async def stream():
            yield payload

        async def close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), stream(), close)

    monkeypatch.setattr(service, "relay", fake_relay)
    await _set(env, ["discord-board"])
    headers = {"Idempotency-Key": "path-scoped-own-tool-1"}
    response = await env.member.post("/call/treg.companies.jobs", json={"ats": "greenhouse", "board": "discord"},
                                     headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["_treg"]["tier"] == "tool"
    assert any("boards-api.greenhouse.io/v1/boards/discord/jobs" in u for u in seen)

    # Identical idempotent retry rechecks the mapped path-scoped own tool and replays without re-calling upstream.
    replay = await env.member.post("/call/treg.companies.jobs", json={"ats": "greenhouse", "board": "discord"},
                                   headers=headers)
    assert replay.status_code == 200 and len(seen) == 1

    # Revoking access blocks the replay while keeping the stored idempotency row intact.
    await _set(env, [])
    revoked = await env.member.post("/call/treg.companies.jobs", json={"ats": "greenhouse", "board": "discord"},
                                    headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"

    await _set(env, ["discord-board"])
    denied = await env.member.post("/call/treg.companies.jobs", json={"ats": "greenhouse", "board": "other"})
    assert denied.status_code == 403 and denied.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_tools_and_bundles_mark_catalog_id_collisions_not_grantable(env):
    sid = (await env.owner.post("/secrets", json={"name": "k", "value": "v"})).json()["id"]
    for name in (EP, "my.dotted.api"):
        r = await env.owner.post("/tools", json={"name": name, "base_url": "https://example.com", "secret_id": sid})
        assert r.status_code == 200, r.text
    for name in (OTHER, "my.dotted.skill"):
        r = await env.owner.post("/skills", json={"name": name, "recipe": "# r"})
        assert r.status_code == 200, r.text
    tools = {t["name"]: t for t in (await env.owner.get("/tools")).json()}
    bundles = {b["name"]: b for b in (await env.owner.get("/bundles")).json()}
    assert tools[EP].get("grantable") is False
    assert "grantable" not in tools["my.dotted.api"]
    assert bundles[OTHER].get("grantable") is False
    assert "grantable" not in bundles["my.dotted.skill"]


async def test_routed_miss_idempotent_replay_rechecks_attempted_children(env, monkeypatch):
    seen = []

    async def miss_relay(request, upstream_url, tool, secrets, client, **kwargs):
        seen.append(upstream_url)
        payload = json.dumps({"data": {"email": None}}).encode()

        async def stream():
            yield payload

        async def close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), stream(), close)

    monkeypatch.setattr(service, "relay", miss_relay)
    await _set(env, [EP])
    headers = {"Idempotency-Key": "routed-miss-1"}
    first = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["_treg"]["served_by"] is None
    assert len(seen) == 1

    replay = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert replay.status_code == 200 and len(seen) == 1

    await _set(env, [])
    revoked = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_hub_recipe_idempotent_replay_rechecks_step_access(env):
    await _publish_hub_tool(env)
    await _set(env, [EP])
    headers = {"Idempotency-Key": "hub-replay-1"}
    first = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    steps_after_first = sum(1 for c in env.calls if c.entry.value == "hub_step")

    replay = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert replay.status_code == 200
    assert sum(1 for c in env.calls if c.entry.value == "hub_step") == steps_after_first
    assert replay.json()["run_id"] == first.json()["run_id"]

    await _set(env, [])
    revoked = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_managed_resource_idempotent_replay_uses_platform_tier_with_bare_secret(env, monkeypatch):
    await _own_key(env, "fishaudio")
    async with session_maker() as db:
        db.add(ProviderResource(org_id=env.org_id, provider="fishaudio", resource_kind="voice",
                                upstream_id="voice_1", source_call_id="c-voice"))
        await db.commit()
    seen = []

    async def tts_relay(request, upstream_url, tool, secrets, client, **kwargs):
        seen.append(upstream_url)

        async def stream():
            yield b"ID3-audio-bytes"

        async def close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"audio/mpeg"),), stream(), close)

    monkeypatch.setattr(service, "relay", tts_relay)
    ep = "fishaudio.tts.s2-1-pro"
    await _set(env, [ep])
    headers = {"Idempotency-Key": "fish-managed-1", "model": "s2.1-pro"}
    body = {"text": "hello", "reference_id": "voice_1"}
    first = await env.member.post(f"/call/{ep}", json=body, headers=headers)
    assert first.status_code == 200, first.text
    assert len(seen) == 1

    replay = await env.member.post(f"/call/{ep}", json=body, headers=headers)
    assert replay.status_code == 200 and len(seen) == 1

    await _set(env, [])
    revoked = await env.member.post(f"/call/{ep}", json=body, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_routed_verification_replay_rechecks_verifier_access(env, monkeypatch):
    sid = (await env.owner.post("/secrets", json={"name": "bb-key", "value": "TEAM-BB"})).json()["id"]
    created = await env.owner.post("/tools", json={
        "name": "my-bounceban", "base_url": "https://api.bounceban.com/v1", "secret_id": sid,
    })
    assert created.status_code == 200, created.text
    seen = []
    monkeypatch.setattr(service, "relay", _relay({"tomba": [TOMBA_HIT], "bounceban": [_bb("deliverable")]}, seen))
    await _set(env, [OTHER, "my-bounceban"])
    headers = {"Idempotency-Key": "verify-replay-1", "X-Treg-Route-Verify": "true"}
    first = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["_treg"]["verification"]["served_by"] == VERIFY
    assert seen == ["tomba", "bounceban"]

    replay = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert replay.status_code == 200 and seen == ["tomba", "bounceban"]

    await _set(env, [OTHER])
    revoked = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_hub_routed_step_replay_fails_closed_when_child_grant_swapped(env):
    manifest = {"name": "routed-email", "summary": "Routed email lookup.",
                "inputs": {"full_name": {"type": "string", "example": "Patrick Collison"},
                           "domain": {"type": "string", "example": "stripe.com"}},
                "uses": [ROUTED],
                "steps": [{"name": "find", "call": ROUTED,
                           "input": {"full_name": "$input.full_name", "domain": "$input.domain"}}],
                "output": {"email": "$find.output.email"}, "price_usd": 0.01}
    r = await env.owner.post("/hub/tools", json={"manifest": manifest, "readme": "x",
                                                 "check": {"inputs": NAME, "fields": ["email"]}})
    assert r.status_code in (200, 201), r.text
    tool_id = r.json()["tool_id"]
    from treg.models import HubTool
    async with session_maker() as db:
        await db.execute(update(HubTool).where(HubTool.tool_id == tool_id).values(status="live"))
        await db.commit()

    await _set(env, [EP])
    headers = {"Idempotency-Key": "hub-routed-1"}
    first = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text

    assert "catalog_children" not in first.json()["trace"][0]
    run_id = first.json()["run_id"]
    run = await env.member.get(f"/hub/runs/{run_id}")
    assert run.status_code == 200 and "catalog_children" not in run.json()["trace"][0]

    await _set(env, [OTHER])
    swapped = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert swapped.status_code == 403 and swapped.headers.get("x-treg-error-code") == "tool_access_denied"

    await _set(env, ["catalog:all", "catalog:except:hunter"])
    excluded = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert excluded.status_code == 403 and excluded.headers.get("x-treg-error-code") == "tool_access_denied"

    await _set(env, ["catalog:all", "catalog:except:tomba"])
    assert (await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)).status_code == 200

    from treg.models import HubRun
    async with session_maker() as db:
        row = (await db.execute(select(HubRun).where(HubRun.run_id == run_id))).scalar_one()
        row.trace = [{k: v for k, v in item.items() if k != "catalog_children"} for item in row.trace]
        await db.commit()
    assert (await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)).status_code == 403

    # Holding the routed grant itself or unrestricted access allows replaying the saved hub run.
    await _set(env, [ROUTED])
    allowed = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert allowed.status_code == 200 and allowed.json()["run_id"] == first.json()["run_id"]

    await _set(env, None)
    unrestricted = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert unrestricted.status_code == 200 and unrestricted.json()["run_id"] == first.json()["run_id"]


async def test_hub_replay_reauthorizes_recorded_version_not_latest(env):
    await _publish_hub_tool(env)
    await _set(env, [EP])
    headers = {"Idempotency-Key": "hub-version-1"}
    first = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["recipe"].endswith("@1")

    # Publish v2 using OTHER instead of EP, then swap caller's grant EP -> OTHER.
    v2_manifest = {"name": "email-of", "summary": "The work email of a person.",
                   "inputs": {"full_name": {"type": "string", "example": "Patrick Collison"},
                              "domain": {"type": "string", "example": "stripe.com"}},
                   "uses": [OTHER],
                   "steps": [{"name": "find", "call": OTHER,
                              "input": {"full_name": "$input.full_name", "domain": "$input.domain"}}],
                   "output": {"email": "$find.data.email"}, "price_usd": 0.01}
    r = await env.owner.post("/hub/tools", json={"manifest": v2_manifest, "readme": "x",
                                                 "check": {"inputs": NAME, "fields": ["email"]}})
    assert r.status_code in (200, 201), r.text
    from treg.models import HubTool
    async with session_maker() as db:
        await db.execute(update(HubTool).where(HubTool.tool_id == env.hub_tool, HubTool.version == 2).values(status="live"))
        await db.commit()

    await _set(env, [OTHER])
    swapped = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert swapped.status_code == 403 and swapped.headers.get("x-treg-error-code") == "tool_access_denied"

    await _set(env, [EP])
    still_allowed = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert still_allowed.status_code == 200 and still_allowed.json()["run_id"] == first.json()["run_id"]


async def test_hub_replay_reauthorizes_executed_steps_only_not_skipped_dependencies(env):
    manifest = {
        "name": "conditional-email",
        "summary": "Find email, optionally run fallback when secondary input is given.",
        "inputs": {
            "full_name": {"type": "string", "example": "Patrick Collison"},
            "domain": {"type": "string", "example": "stripe.com"},
            "backup_domain": {"type": "string", "default": ""},
        },
        "uses": [EP, OTHER],
        "steps": [
            {"name": "primary", "call": EP,
             "input": {"full_name": "$input.full_name", "domain": "$input.domain"}},
            {"name": "backup", "call": OTHER, "skip_if_empty": "$input.backup_domain",
             "input": {"full_name": "$input.full_name", "domain": "$input.backup_domain"}},
        ],
        "output": {"email": "$primary.data.email"},
        "price_usd": 0.01,
    }
    r = await env.owner.post("/hub/tools", json={"manifest": manifest, "readme": "x",
                                                 "check": {"inputs": NAME, "fields": ["email"]}})
    assert r.status_code in (200, 201), r.text
    tool_id = r.json()["tool_id"]
    from treg.models import HubTool
    async with session_maker() as db:
        await db.execute(update(HubTool).where(HubTool.tool_id == tool_id).values(status="live"))
        await db.commit()

    # Member holds only EP (not OTHER); the backup step is skipped, so both initial call and replay succeed.
    await _set(env, [EP])
    headers = {"Idempotency-Key": "hub-conditional-1"}
    first = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    steps_after_first = sum(1 for c in env.calls if c.entry.value == "hub_step")

    replay = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert replay.status_code == 200 and replay.json()["run_id"] == first.json()["run_id"]
    assert sum(1 for c in env.calls if c.entry.value == "hub_step") == steps_after_first

    # Revoking the executed step EP still blocks replay.
    await _set(env, [])
    revoked = await env.member.post(f"/call/{tool_id}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_vendor_path_platform_replay_requires_catalog_grant_after_late_own_tool(env):
    await _set(env, [EP])
    headers = {"Idempotency-Key": "vendor-path-late-tool-1"}
    first = await env.member.get("/call/hunter/email-finder", params=NAME, headers=headers)
    assert first.status_code == 200, first.text

    # Register an own tool named "hunter" afterward and swap the caller's grant from EP to only "hunter".
    await _register(env, name="hunter", base="https://api.hunter.io/v2")
    await _set(env, ["hunter"])
    revoked = await env.member.get("/call/hunter/email-finder", params=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"

    # Holding both the own tool and the catalog grant still replays the saved platform answer.
    await _set(env, ["hunter", EP])
    allowed = await env.member.get("/call/hunter/email-finder", params=NAME, headers=headers)
    assert allowed.status_code == 200 and allowed.json() == first.json()


async def test_hub_replay_preserves_platform_serving_tier_after_late_own_tool(env):
    await _publish_hub_tool(env)
    await _set(env, [EP])
    headers = {"Idempotency-Key": "hub-late-tool-1"}
    first = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text

    # Registering an own Hunter tool and revoking EP must not replay the saved platform-tier hub run.
    await _register(env, name="hunter", base="https://api.hunter.io/v2")
    await _set(env, ["hunter"])
    revoked = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_hub_replay_retains_path_params_for_path_scoped_own_tool(env):
    await _register(env, name="discord-board", base="https://boards-api.greenhouse.io/v1/boards/discord")
    manifest = {
        "name": "board-jobs",
        "summary": "List jobs on a Greenhouse board.",
        "inputs": {"board_token": {"type": "string", "example": "discord"}},
        "uses": ["greenhouse.companies.jobs"],
        "steps": [
            {"name": "jobs", "call": "greenhouse.companies.jobs",
             "input": {"board_token": "$input.board_token"}},
        ],
        "output": {"jobs": "$jobs"},
        "price_usd": 0.01,
    }
    r = await env.owner.post("/hub/tools", json={
        "manifest": manifest, "readme": "x",
        "check": {"inputs": {"board_token": "discord"}, "fields": ["jobs"]},
    })
    assert r.status_code in (200, 201), r.text
    tool_id = r.json()["tool_id"]
    from treg.models import HubTool
    async with session_maker() as db:
        await db.execute(update(HubTool).where(HubTool.tool_id == tool_id).values(status="live"))
        await db.commit()

    await _set(env, ["discord-board"])
    headers = {"Idempotency-Key": "hub-path-scoped-1"}
    first = await env.member.post(f"/call/{tool_id}", json={"board_token": "discord"}, headers=headers)
    assert first.status_code == 200, first.text
    assert all("path_params" not in step for step in first.json().get("trace", []))

    replay = await env.member.post(f"/call/{tool_id}", json={"board_token": "discord"}, headers=headers)
    assert replay.status_code == 200 and replay.json()["run_id"] == first.json()["run_id"]

    await _set(env, [])
    revoked = await env.member.post(f"/call/{tool_id}", json={"board_token": "discord"}, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_hub_replay_preserves_managed_resource_platform_tier_with_bare_secret(env, monkeypatch):
    await _own_key(env, "fishaudio")
    async with session_maker() as db:
        db.add(ProviderResource(org_id=env.org_id, provider="fishaudio", resource_kind="voice",
                                upstream_id="voice_hub_1", source_call_id="c-voice-hub"))
        await db.commit()
    seen = []

    async def tts_relay(request, upstream_url, tool, secrets, client, **kwargs):
        seen.append(upstream_url)

        async def stream():
            yield b'{"ok":true}'

        async def close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), stream(), close)

    monkeypatch.setattr(service, "relay", tts_relay)
    ep = "fishaudio.tts.s2-1-pro"
    manifest = {
        "name": "speak-managed",
        "summary": "Synthesize speech with a managed voice.",
        "inputs": {"text": {"type": "string", "example": "hello"},
                   "reference_id": {"type": "string", "example": "voice_hub_1"}},
        "uses": [ep],
        "steps": [
            {"name": "tts", "call": ep,
             "input": {"text": "$input.text", "reference_id": "$input.reference_id"}},
        ],
        "output": {"ok": "$tts.ok"},
        "price_usd": 0.01,
    }
    r = await env.owner.post("/hub/tools", json={
        "manifest": manifest, "readme": "x",
        "check": {"inputs": {"text": "hello", "reference_id": "voice_hub_1"}, "fields": ["ok"]},
    })
    assert r.status_code in (200, 201), r.text
    tool_id = r.json()["tool_id"]
    from treg.models import HubTool
    async with session_maker() as db:
        await db.execute(update(HubTool).where(HubTool.tool_id == tool_id).values(status="live"))
        await db.commit()

    await _set(env, [ep])
    headers = {"Idempotency-Key": "hub-fish-managed-1", "model": "s2.1-pro"}
    body = {"text": "hello", "reference_id": "voice_hub_1"}
    first = await env.member.post(f"/call/{tool_id}", json=body, headers=headers)
    assert first.status_code == 200, first.text
    calls_after_first = len(seen)

    replay = await env.member.post(f"/call/{tool_id}", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json()["run_id"] == first.json()["run_id"]
    assert len(seen) == calls_after_first

    await _set(env, [])
    revoked = await env.member.post(f"/call/{tool_id}", json=body, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_routed_pending_kept_replay_rechecks_kept_contributor(env):
    headers = {"Idempotency-Key": "pending-kept-1"}
    await _set(env, [EP, OTHER])
    first = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    pending_replay = json.dumps({
        "_treg": {
            "served_by": OTHER,
            "outcome": "pending",
            "kept": {"served_by": EP, "provider": "hunter", "outcome": "weak", "output": {}, "raw": {}},
            "tried": [{"endpoint_id": EP, "provider": "hunter", "outcome": "weak"}],
        },
    }).encode()
    async with session_maker() as db:
        await db.execute(update(IdempotentCall).where(
            IdempotentCall.membership_id == env.member_id).values(response_body=pending_replay, response_status=202))
        await db.commit()

    allowed = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert allowed.status_code == 202 and allowed.headers.get("x-treg-idempotent-replay") == "true"

    await _set(env, [OTHER])
    revoked = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_own_key_fallback_replay_rechecks_catalog_grant(env):
    sid = (await env.owner.post("/secrets", json={"name": "hk-fb", "value": "TEAM-BAD"})).json()["id"]
    created = await env.owner.post("/tools", json={
        "name": "my-hunter", "base_url": "https://api.hunter.io/v2", "secret_id": sid,
    })
    assert created.status_code == 200, created.text
    env.provider.own_status = 401
    await _set(env, ["my-hunter", EP])
    headers = {"Idempotency-Key": "fallback-replay-1"}
    first = await env.member.get(f"/call/{EP}", params=NAME, headers=headers)
    assert first.status_code == 200, first.text
    assert first.headers.get("x-treg-served-via") == "own-key-fallback"

    replay = await env.member.get(f"/call/{EP}", params=NAME, headers=headers)
    assert replay.status_code == 200

    # Revoking the catalog grant while keeping the own-tool grant must block replaying the fallback answer.
    await _set(env, ["my-hunter"])
    revoked = await env.member.get(f"/call/{EP}", params=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_routed_platform_replay_still_requires_catalog_grant_after_own_tool_added(env):
    headers = {"Idempotency-Key": "routed-platform-tier-1"}
    await _set(env, [EP])
    first = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["_treg"]["tier"] == "platform"

    sid = (await env.owner.post("/secrets", json={"name": "hk-late", "value": "TEAM"})).json()["id"]
    created = await env.owner.post("/tools", json={
        "name": "late-hunter", "base_url": "https://api.hunter.io/v2", "secret_id": sid,
    })
    assert created.status_code == 200, created.text
    await _set(env, ["late-hunter"])
    revoked = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"


async def test_routed_mixed_own_key_and_platform_merge_replay_uses_individual_tiers(env):
    sid = (await env.owner.post("/secrets", json={"name": "hk-merge", "value": "TEAM"})).json()["id"]
    created = await env.owner.post("/tools", json={
        "name": "own-hunter", "base_url": "https://api.hunter.io/v2", "secret_id": sid,
    })
    assert created.status_code == 200, created.text
    headers = {"Idempotency-Key": "mixed-merge-1"}
    await _set(env, ["own-hunter", OTHER])
    first = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text

    # Simulate a merged replay where own-hunter contributed free (tier=tool) and OTHER was billed on platform.
    merged_replay = json.dumps({
        "_treg": {
            "served_by": OTHER,
            "tier": "platform",
            "merged_from": [EP, OTHER],
            "tried": [
                {"endpoint_id": EP, "provider": "hunter", "outcome": "weak", "charged_micro": 0},
                {"endpoint_id": OTHER, "provider": "tomba", "outcome": "hit", "charged_micro": 1000},
            ],
        },
    }).encode()
    async with session_maker() as db:
        await db.execute(update(IdempotentCall).where(
            IdempotentCall.membership_id == env.member_id).values(response_body=merged_replay))
        await db.commit()

    # Unchanged grants (own-hunter + OTHER catalog grant) must still allow replaying the merged result.
    replay = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert replay.status_code == 200 and replay.headers.get("x-treg-idempotent-replay") == "true"

    # Revoking own-hunter blocks replay.
    await _set(env, [OTHER])
    assert (await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)).status_code == 403

    # Revoking OTHER blocks replay even if own-hunter stays granted.
    await _set(env, ["own-hunter"])
    assert (await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)).status_code == 403


async def test_routed_terminal_failure_replay_reads_detail_contributors(env):
    headers = {"Idempotency-Key": "routed-failure-1"}
    await _set(env, [EP])
    first = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert first.status_code == 200, first.text
    failure_replay = json.dumps({
        "detail": {
            "error": "route_failed",
            "served_by": None,
            "charged_micro": 1000,
            "tried": [{"endpoint_id": EP, "provider": "hunter", "outcome": "error", "charged_micro": 1000}],
        },
    }).encode()
    async with session_maker() as db:
        await db.execute(update(IdempotentCall).where(
            IdempotentCall.membership_id == env.member_id).values(response_body=failure_replay, response_status=502))
        await db.commit()

    replay = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert replay.status_code == 502 and replay.headers.get("x-treg-idempotent-replay") == "true"

    await _set(env, [])
    revoked = await env.member.post(f"/call/{ROUTED}", json=NAME, headers=headers)
    assert revoked.status_code == 403 and revoked.headers.get("x-treg-error-code") == "tool_access_denied"
