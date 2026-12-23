"""X's settle plugin."""

from __future__ import annotations

import pytest

from treg.domain.plugins import Answer, x


@pytest.mark.parametrize("body,count", [
    ({"data": [{}, {}, {}]}, 3),
    ({"data": []}, 0),
    ({"data": {"id": "1"}}, 1),
    ({"errors": [{}]}, 0),
    (None, None),
])
def test_resources_counts_what_data_holds(body, count):
    assert x.resources(None, Answer(status=200, headers={}, raw=b"", body=body)) == count
