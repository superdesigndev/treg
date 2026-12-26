from treg.domain.plugins import Answer, Request, contactout_hashed

REQUEST = Request(method="POST", query={}, body={"profiles": []})


def test_profiles_matched_counts_profiles_not_hashes():
    doc = {"matches_found": 2, "matches": {"emails": ["a", "b", "c"]}}
    answer = Answer(status=200, headers={}, raw=b"", body=doc)
    assert contactout_hashed.profiles_matched(REQUEST, answer) == 2
