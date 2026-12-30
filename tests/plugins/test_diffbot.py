import pytest

from treg.domain.plugins import Answer, Request, diffbot


def _request(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


@pytest.mark.parametrize("body,held,billed", [
    ({"content": "twelve chars"}, 12, 12), ({"url": "https://acme.example"}, 100_000, 1), (None, 100_000, 1)])
def test_text_is_priced_by_its_characters(body, held, billed):
    assert diffbot.text_characters(_request(body)) == held
    assert diffbot.text_billed(_request(body), Answer(status=200, headers={}, raw=b"", body={})) == billed
