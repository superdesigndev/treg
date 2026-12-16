from treg import oauth_providers
from treg.domain.catalog import store


def test_every_searchapi_tool_can_run_on_treg_key():
    cat = store.load()
    rows = [e for e in cat.endpoints if e.get("provider") == "searchapi"]
    assert rows
    assert [e["id"] for e in rows if not cat.platform_eligible(e)] == []


def test_treg_key_is_sent_as_a_bearer_header():
    bindings = oauth_providers.platform_bindings(oauth_providers.get("searchapi"))
    assert ("Authorization", "Bearer {secret}") in {(b["name"], b["format"]) for b in bindings}
