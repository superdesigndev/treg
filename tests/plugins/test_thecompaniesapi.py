"""TheCompaniesAPI's settle plugin."""

from __future__ import annotations

import pytest

from treg.domain.plugins import Answer, Request, thecompaniesapi


@pytest.mark.parametrize("query,body,companies", [
    ({"size": "2"}, {"companies": [{}, {}, {}]}, 2),
    ({"size": "5"}, {"companies": [{}, {}, {}]}, 3),
    ({}, {"companies": [{}, {}, {}]}, 3),
    ({"size": "5"}, {"companies": []}, 0),
    ({"size": "5"}, {"message": "unexpected"}, None),
    ({"size": "5"}, None, None),
])
def test_companies_returned_never_exceed_the_size_asked_for(query, body, companies):
    request = Request(method="GET", query=query, body=None)
    assert thecompaniesapi.companies_returned(request, Answer(200, {}, b"", body)) == companies
