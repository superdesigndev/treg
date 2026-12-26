import pytest

from treg.domain.plugins import Answer, filtrat_finder


@pytest.mark.parametrize("doc,miss", [
    ({"status": "found"}, False), ({"status": "not_found"}, True), ({}, True), ([], True), (None, True)])
def test_not_found_is_any_status_but_found(doc, miss):
    assert filtrat_finder.not_found(None, Answer(status=200, headers={}, raw=b"", body=doc)) is miss
