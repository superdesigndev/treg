"""Wisewand on treg's own key: the platform-key slot.

Writing, pricing, checking and reading an article may run on treg's key; listing stays on the
caller's own key (on a shared account it would list every team's articles). On the shared key a
team reads only the articles it wrote: the status and detail rows require the poll and fetch ids
the write row's async block hands out.
"""
from __future__ import annotations

from treg import oauth_providers as P
from treg.config import Settings
from treg.domain.capacity import collectors as C
from treg.domain.capacity import policy as CP
from treg.domain.capacity import signatures as S
from treg.domain.catalog import store as cs

SHARED = {
    "wisewand.web.article.write",
    "wisewand.web.article.estimate",
    "wisewand.web.article.status",
    "wisewand.web.article.detail",
}
OWN = {"wisewand.web.article.list"}


def _rows() -> dict[str, dict]:
    cat = cs.load()
    return {ep["id"]: ep for ep in cat.endpoints if ep.get("provider") == "wisewand"}


def test_the_slot_setting_exists_and_is_empty_by_default():
    assert "platform_key_wisewand" in Settings.model_fields
    assert Settings.model_fields["platform_key_wisewand"].default == ""
    assert P.get("wisewand").base_url == "https://api.wisewand.ai"


def test_every_shared_row_is_platform_eligible_and_the_list_is_not():
    cat = cs.load()
    rows = _rows()
    assert set(rows) == SHARED | OWN
    assert {i for i, ep in rows.items() if cat.platform_eligible(ep)} == SHARED
    assert all(rows[i]["scope"] == "own_account" for i in OWN)


def test_on_the_shared_key_a_team_reads_only_the_articles_it_wrote():
    rows = _rows()
    desc = rows["wisewand.web.article.write"]["async"]
    poll = desc["poll"]["endpoint"]
    fetch = desc["result"]["fetch"]
    assert (poll, fetch) == ("wisewand.web.article.status", "wisewand.web.article.detail")
    # treg records the fetch id only when the detail row reads the id the write returned
    # (application/asynctasks.py: fetch_param.value_from == id_from).
    assert desc["result"]["fetch_param"]["value_from"] == desc["id_from"]
    assert rows[poll]["resource_ownership"]["requires"] == {"kind": f"poll:{poll}", "param": "id"}
    assert rows[fetch]["resource_ownership"]["requires"] == {"kind": f"fetch:{fetch}", "param": "id"}


def test_an_unknown_article_is_a_declared_miss_on_both_reads():
    rows = _rows()
    for rid in ("wisewand.web.article.status", "wisewand.web.article.detail"):
        assert 404 in rows[rid]["miss"]["status"], rid


def test_treg_knows_when_its_wisewand_key_runs_out_of_credits():
    # No collector: the balance comes back only on the estimate, which needs an article body.
    assert "POST /v1/articles/cost" in C.NO_BALANCE_API["wisewand"]
    for out in (b'{"name":"BadRequest","message":"Not enough credits"}',
                b'{"name": "BadRequest", "message": "Not enough credits"}'):
        assert S.classify("wisewand", 400, {}, out).kind == "balance"
    assert S.classify("wisewand", 400, {}, b'{"name": "BadRequest", "message": "subject"}') is None
    # On the shared key, a caller's own words echoed back in a 400 must never lock the key for
    # every team: only the whole out-of-credits body counts.
    echo = b'{"error":"Bad Request","validation_errors":[{"found":{"message":"Not enough credits"}}]}'
    assert not S.is_exhausting(S.classify("wisewand", 400, {}, echo))
    policy = CP.default_policy("wisewand", has_key=True)
    assert (policy.capacity_type, policy.funding_mode, policy.source) == ("credits", "subscription", "manual")
