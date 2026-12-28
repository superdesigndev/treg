import pytest

from treg.domain.plugins import Answer, limadata


@pytest.mark.parametrize("doc,miss", [
    ({"results": [{"content": "# Title"}]}, False), ({"results": [{"content": ""}, {"content": "text"}]}, False),
    ({"results": [{"content": ""}]}, True), ({"results": []}, True), ({"error": "x"}, True), (None, True),
])
def test_no_page_needs_every_page_empty(doc, miss):
    assert limadata.no_page(None, Answer(status=200, headers={}, raw=b"", body=doc)) is miss
