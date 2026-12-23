"""The row count settle plugins share."""

from __future__ import annotations

import pytest

from treg.domain.plugins import rows_billed

_ROWS = [{"id": 1}, {"id": 2}, {"id": 3}]


@pytest.mark.parametrize("rows,asked,billed", [
    (_ROWS, 2, 2), (_ROWS, "2", 2), (_ROWS, 5, 3), ([], 5, 0), ([{"id": 1}, None], 5, 1),
    (_ROWS, None, 3), (_ROWS, "x", 3), (_ROWS, 0, 3), (_ROWS, True, 3), (_ROWS, ["1", "2"], 3),
    (None, 2, None), ("N/A", 2, None),
])
def test_rows_billed_never_exceed_the_count_the_request_names(rows, asked, billed):
    assert rows_billed(rows, asked) == billed
