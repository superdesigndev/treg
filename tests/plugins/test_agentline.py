import pytest

from treg.domain.plugins import Request, agentline


def _req(body: object, number_id: object = "num_1") -> Request:
    return Request(method="PUT", query={"number_id": number_id}, body=body)


@pytest.mark.parametrize("body", [
    {"increase_by_usd": 5},
    {"increase_by_usd": 0.12, "idempotency_key": "num_1:credit-1"},
])
def test_inbound_credit_takes_an_amount_and_an_optional_purchase_id(body):
    assert agentline.inbound_credit(_req(body)) is None


@pytest.mark.parametrize("body", [
    {"cap_usd": 100},
    {"increase_by_usd": 5, "cap_usd": 100},
    {"increase_by_usd": 5, "idempotency_key": ""},
    {"increase_by_usd": 5, "idempotency_key": 7},
    {"increase_by_usd": 5, "idempotency_key": "num_1:" + "x" * 195},
    {"increase_by_usd": 5, "idempotency_key": "credit-1"},
    {"increase_by_usd": 5, "idempotency_key": "num_2:credit-1"},
    {"increase_by_usd": 5, "idempotency_key": "num_1credit-1"},
    [5],
    None,
])
def test_inbound_credit_refuses_any_other_shape(body):
    refused = agentline.inbound_credit(_req(body))
    assert refused is not None and refused["parameter"] == "body" and refused["message"]


def test_inbound_credit_without_a_number_id_takes_no_purchase_id():
    assert agentline.inbound_credit(_req({"increase_by_usd": 5, "idempotency_key": ":x"}, None)) is not None
    assert agentline.inbound_credit(_req({"increase_by_usd": 5}, None)) is None
