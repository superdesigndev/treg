"""Staff routes for the people opt-out list: superadmin only, values never echoed, and an add
reaches the call path."""
from __future__ import annotations

import pytest

from treg.application.call import suppression as call_suppression
from treg.config import get_settings

ADMIN = "staff-token-for-tests"
KEY = "test-suppression-key"


@pytest.fixture
def staff(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("TREG_SUPPRESSION_ENABLED", "true")
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", KEY)
    get_settings.cache_clear()
    call_suppression.reset()
    yield {"X-Treg-Token": ADMIN}
    call_suppression.reset()
    get_settings.cache_clear()


async def test_add_check_list_remove(clients, staff):
    add = await clients.post("/admin/suppression", headers=staff, json={
        "kind": "email", "value": "Jane.Doe+news@Acme.com", "note": "email request",
        "request_received_at": "2026-11-27T09:00:00Z", "actor": "shirley@superdesign.dev"})
    assert add.status_code == 200, add.text
    entry = add.json()
    assert entry["created"] is True and entry["ref"].startswith("SUP-")
    assert entry["added_by"] == "admin:shirley@superdesign.dev"
    assert entry["request_received_at"] == "2026-11-27T09:00:00"
    assert "acme" not in add.text.lower()

    again = await clients.post("/admin/suppression", headers=staff,
                               json={"kind": "email", "value": "jane.doe@acme.com"})
    assert again.json()["created"] is False and again.json()["id"] == entry["id"]

    hit = await clients.post("/admin/suppression/check", headers=staff,
                             json={"kind": "email", "value": "JANE.DOE@acme.com"})
    assert hit.json()["blocked"] is True and hit.json()["entry"]["ref"] == entry["ref"]
    miss = await clients.post("/admin/suppression/check", headers=staff,
                              json={"kind": "email", "value": "john@acme.com"})
    assert miss.json() == {"blocked": False}

    listed = (await clients.get("/admin/suppression", headers=staff)).json()["items"]
    assert [i["ref"] for i in listed] == [entry["ref"]]
    assert "acme" not in str(listed).lower()

    gone = await clients.delete(f"/admin/suppression/{entry['id']}", headers=staff)
    assert gone.json()["removed"] is True
    assert (await clients.post("/admin/suppression/check", headers=staff,
                               json={"kind": "email", "value": "jane.doe@acme.com"})).json() == {"blocked": False}


@pytest.mark.parametrize("body, status", [
    ({"kind": "name", "value": "Jane"}, 422),
    ({"kind": "phone", "value": "123"}, 422),
    ({"kind": "email", "value": "jane@acme.com", "note": "asked by jane@acme.com"}, 422),
])
async def test_bad_adds_are_refused(clients, staff, body, status):
    r = await clients.post("/admin/suppression", headers=staff, json=body)
    assert r.status_code == status, r.text


async def test_without_a_key_nothing_is_added(clients, staff, monkeypatch):
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "")
    get_settings.cache_clear()
    r = await clients.post("/admin/suppression", headers=staff,
                           json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 503


async def test_members_cannot_reach_the_list(clients, staff):
    r = await clients.post("/admin/suppression", json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code in (401, 403)
    r = await clients.get("/admin/suppression")
    assert r.status_code in (401, 403)


async def test_an_add_reaches_the_call_path(clients, staff, monkeypatch):
    from test_suppression_call import _call, forager  # noqa: F401
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER", "PLATFORM-FORAGER")
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER_ACCOUNT", "1234")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "forager")
    get_settings.cache_clear()
    await call_suppression.warm()
    ok, _ = await _call(clients, monkeypatch, {"person_id": 7}, ["+15555550100"])
    assert ok.status_code == 200, ok.text
    await clients.post("/admin/suppression", headers=staff,
                       json={"kind": "phone", "value": "+1 (555) 555-0100", "note": "phone request"})
    await call_suppression.warm()  # the next background reload, made now
    refused, _ = await _call(clients, monkeypatch, {"person_id": 7}, ["+15555550100"])
    assert refused.status_code == 451, refused.text
