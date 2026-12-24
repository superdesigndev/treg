"""Enforce mode: limits on the withheld answers treg pays for. Every person is made up."""
from __future__ import annotations

import pytest

from treg.application.call import suppression, suppression_paid, suppression_scan
from treg.application.call.types import CallFailure
from treg.config import get_settings
from treg.infra import kv

from test_archive import _own_key
from test_marketplace_call import EP
from test_suppression_answer import JANE, ONE_PERSON, WITHOUT_JANE_BYTES, _unblock, _vendor, enforce  # noqa: F401
from test_suppression_call import _block, suppression_on  # noqa: F401
from test_suppression_rehearse import people_tool, platform_on  # noqa: F401


@pytest.fixture(autouse=True)
def _fresh():
    suppression_paid.reset()
    yield
    suppression_paid.reset()


async def _refusal(org_id: int, endpoint_id: str = "x.find", params_hash: str = "q") -> str | None:
    try:
        await suppression_paid.refuse_if_held(org_id, endpoint_id, params_hash)
    except CallFailure as exc:
        return f"{exc.status_code} {exc.kind}"
    return None


async def test_a_remembered_question_is_refused_and_only_for_its_team():
    await suppression_paid.note(1, "x.find", "q")
    assert await _refusal(1) == "451 opted_out_answer"
    assert await _refusal(1, params_hash="other") is None
    assert await _refusal(2) is None


async def test_a_list_that_lost_an_entry_forgets_every_question(monkeypatch):
    await suppression_paid.note(1, "x.find", "q")
    monkeypatch.setattr(suppression._list, "shrinks", suppression._list.shrinks + 1)
    assert await _refusal(1) is None


async def test_a_list_reload_that_loses_an_entry_is_counted(clients, suppression_on):
    await _block(*JANE)
    before = suppression.list_shrinks()
    await suppression._list.refresh()
    assert suppression.list_shrinks() == before
    await _unblock()
    assert suppression.list_shrinks() == before + 1


async def test_over_the_limit_the_team_is_paused_and_other_teams_are_not(monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_paid_refusals_per_hour", 2)
    for n in range(2):
        await suppression_paid.note(1, "x.find", f"q{n}")
    assert await _refusal(1, params_hash="new") is None
    await suppression_paid.note(1, "x.find", "q2")
    assert await _refusal(1, params_hash="new") == "429 suppression_refusal_limit"
    assert await _refusal(2, params_hash="new") is None


async def test_a_withheld_answer_with_no_listed_person_counts_but_is_not_remembered(monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_paid_refusals_per_hour", 1)
    await suppression_paid.note(1, "x.find", "q", remember=False)
    assert await _refusal(1, params_hash="q") is None and suppression_paid._memory == {}
    await suppression_paid.note(1, "x.find", "q", remember=False)
    assert await _refusal(1, params_hash="q") == "429 suppression_refusal_limit"


async def test_a_paid_scan_timeout_counts_toward_the_pause(clients, enforce, monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_paid_refusals_per_hour", 1)
    await _block(*JANE)

    def fails(*a):
        raise ValueError("scan failed")

    monkeypatch.setattr(suppression_scan, "judge", fails)
    calls: list = []
    _vendor(monkeypatch, ONE_PERSON, calls=calls)
    for n in range(2):
        refused = await clients.get(f"/call/{EP}?aweme_id={n}")
        assert refused.json()["detail"]["error"] == "suppression_answer_timeout"
    assert suppression_paid._memory == {}
    paused = await clients.get(f"/call/{EP}?aweme_id=9")
    assert paused.status_code == 429 and calls == [1, 1]


class _Down:
    """A shared store that cannot answer."""

    async def use(self, key, ttl_s):
        return None

    async def set_flag(self, key, ttl_s):
        return False

    async def has_flag(self, key):
        return False


async def test_with_the_shared_store_down_each_worker_counts_alone(monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_paid_refusals_per_hour", 1)
    monkeypatch.setattr(kv, "store", lambda: _Down())
    for n in range(2):
        await suppression_paid.note(1, "x.find", f"q{n}")
    assert await _refusal(1, params_hash="new") == "429 suppression_refusal_limit"


async def test_the_same_question_again_is_refused_before_the_provider_is_called(clients, enforce, monkeypatch):
    await _block(*JANE)
    calls: list = []
    _vendor(monkeypatch, ONE_PERSON, calls=calls)
    first = await clients.get(f"/call/{EP}?aweme_id=7")
    again = await clients.get(f"/call/{EP}?aweme_id=7")
    assert (first.status_code, again.status_code) == (451, 451) and calls == [1]
    assert again.json()["detail"]["error"] == "opted_out_answer"


async def test_a_paused_team_still_uses_its_own_key(clients, enforce, monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_paid_refusals_per_hour", 1)
    await _block(*JANE)
    _vendor(monkeypatch, ONE_PERSON)
    for n in range(2):
        assert (await clients.get(f"/call/{EP}?aweme_id={n}")).status_code == 451
    calls: list = []
    _vendor(monkeypatch, WITHOUT_JANE_BYTES, calls=calls)
    paused = await clients.get(f"/call/{EP}?aweme_id=9")
    assert paused.status_code == 429 and paused.json()["detail"]["error"] == "suppression_refusal_limit"
    assert calls == []
    await _own_key(clients)
    assert (await clients.get(f"/call/{EP}?aweme_id=9")).status_code == 200 and calls == [1]


async def test_an_own_key_refusal_is_not_counted(clients, enforce, monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_paid_refusals_per_hour", 1)
    await _block(*JANE)
    await _own_key(clients)
    _vendor(monkeypatch, ONE_PERSON)
    for _ in range(3):
        assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 451
    assert suppression_paid._memory == {}
