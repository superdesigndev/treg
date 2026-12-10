import pytest

from treg.domain.plugins import Request, theirstack


def _req(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


@pytest.mark.parametrize(("body", "refused"), [
    ({"limit": 1}, False),
    ({"limit": 1, "blur_company_data": False}, False),
    ({"limit": 1, "blur_company_data": "true"}, False),
    ({"limit": 1, "blur_company_data": True}, True),
    ({}, False),
])
def test_unblurred_refuses_only_blurred_company_data(body, refused):
    reason = theirstack.unblurred(_req(body))
    assert (reason is not None) is refused
    if refused:
        assert reason["parameter"] == "body.blur_company_data"


@pytest.mark.parametrize(("body", "refused"), [
    ({"company_domain": "stripe.com"}, False),
    ({"company_name": "Stripe", "limit": 1}, False),
    ({"company_linkedin_url": "https://www.linkedin.com/company/stripe/"}, False),
    ({"company_domain": "stripe.com", "company_name": "Stripe"}, True),
    ({"company_domain": ""}, True),
    ({}, True),
    ({"company_domain": "stripe.com", "company_name_or": ["Stripe"]}, True),
    ({"company_domain": "stripe.com", "company_id": "1"}, True),
    ({"company_name_or": ["Stripe", "Google"]}, True),
])
def test_one_company_takes_exactly_one_singular_identifier(body, refused):
    assert (theirstack.one_company(_req(body)) is not None) is refused
