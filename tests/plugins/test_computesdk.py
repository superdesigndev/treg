from datetime import datetime

import pytest

from treg.domain.plugins import Answer, Request, computesdk

_START = {"size": "small", "timeoutMs": 600_000}


def _req(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


def _answer(sandbox: object) -> Answer:
    return Answer(status=201, headers={}, raw=b"", body={"sandbox": sandbox})


@pytest.mark.parametrize("extra", [
    {}, {"timeoutMs": 60_000}, {"timeoutMs": 3_600_000}, {"size": "large"}, {"strategy": "cheapest"},
    {"label": "tests", "image": "python:3.12-slim", "ports": [3000], "region": ["us-east", "us"],
     "regionMode": "prefer", "only": ["e2b"], "requiredCapabilities": ["dockerInSandbox"]},
])
def test_a_start_with_a_size_and_a_lifetime_is_served(extra):
    assert computesdk.create(_req({**_START, **extra})) is None
    assert computesdk.plan(_req({**_START, **extra, "dryRun": True})) is None


@pytest.mark.parametrize("extra, parameter", [
    ({"size": "xlarge"}, "body.size"),
    ({"size": None}, "body.size"),
    ({"timeoutMs": 59_999}, "body.timeoutMs"),
    ({"timeoutMs": 3_600_001}, "body.timeoutMs"),
    ({"timeoutMs": "600000"}, "body.timeoutMs"),
    ({"timeoutMs": 600_000.0}, "body.timeoutMs"),
    ({"timeoutMs": True}, "body.timeoutMs"),
    ({"strategy": "free"}, "body.strategy"),
    ({"strategy": "custom"}, "body.strategy"),
    # Each of these reaches into treg's own account, moves the bill, or runs work before it is paid.
    *(({name: value}, f"body.{name}") for name, value in {
        "secrets": ["OPENAI_API_KEY"], "repos": ["treg/treg"], "modules": ["sub-sandboxes"], "byok": "first",
        "credentialSource": "byok", "snapshotId": "s", "checkpointId": "c", "template": "t", "disk": True,
        "idempotencyKey": "k", "async": True, "prompt": "p", "setupScript": "sleep 1",
        "maxPrice": {"usd": 1, "per": "hour"}, "orderType": "limit", "resources": {"cpus": 64},
        "minLifetimeMs": 86_400_000, "aFieldAddedLater": 1}.items()),
])
def test_a_start_treg_cannot_price_or_isolate_is_refused(extra, parameter):
    for check, body in ((computesdk.create, {**_START, **extra}),
                        (computesdk.plan, {**_START, **extra, "dryRun": True})):
        refused = check(_req(body))
        assert refused is not None and refused["parameter"] == parameter and refused["message"]


@pytest.mark.parametrize("body", [None, [], "x", {}, {"size": "small"}, {"timeoutMs": 600_000}])
def test_a_start_without_a_size_or_a_lifetime_is_refused(body):
    assert computesdk.create(_req(body)) is not None


def test_a_dry_run_is_not_a_start():
    refused = computesdk.create(_req({**_START, "dryRun": True}))
    assert refused["parameter"] == "body.dryRun" and "computesdk.sandboxes.plan" in refused["message"]


@pytest.mark.parametrize("dry_run", [None, False, 1, "true"])
def test_a_plan_without_dry_run_true_is_refused(dry_run):
    assert computesdk.plan(_req({**_START, "dryRun": dry_run}))["parameter"] == "body.dryRun"
    assert computesdk.plan(_req(_START))["parameter"] == "body.dryRun"


def test_the_hold_is_the_whole_lifetime_at_the_sizes_dearest_rate():
    assert computesdk.lifetime_held(_req({"size": "medium", "timeoutMs": 1_800_000})) == {"medium": 0.5}
    assert computesdk.lifetime_held(_req({})) == {"large": 1}


def test_the_bill_is_the_lifetime_given_at_the_rate_placed():
    """The provider may give less than was asked: the answer's own lifetime is what it will charge."""
    placed = {"placement": {"rateUsd": {"perHour": 0.08}}, "timeoutMs": 900_000}
    assert computesdk.lifetime_billed(_req(_START), _answer(placed)) == {"credit": pytest.approx(0.02)}


@pytest.mark.parametrize("sandbox", [
    None, {}, {"timeoutMs": 1}, {"placement": None, "timeoutMs": 1},
    {"placement": {"rateUsd": {"perHour": 0.08}}, "timeoutMs": None},
    {"placement": {"rateUsd": {"perHour": "0.08"}}, "timeoutMs": 1},
])
def test_an_answer_without_a_rate_or_a_lifetime_bills_the_hold(sandbox):
    assert computesdk.lifetime_billed(_req(_START), _answer(sandbox)) is None


_SANDBOX = {
    "id": "sbx_1", "status": "running", "provider": "e2b", "createdAt": "2026-12-23T10:00:00.000Z",
    "timeoutMs": 600_000, "pausedMs": 0, "image": None, "attach": {"region": "us-east"},
    "placement": {"size": "small", "box": {"resources": {"cpus": 1, "memoryMb": 2048}}},
    "capabilities": {"extend": True}, "actor": {"email": "someone@example.com"},
}


def test_what_a_sandbox_is_and_when_it_ends():
    assert computesdk.sandbox({"sandbox": _SANDBOX}) == {
        "id": "sbx_1", "expires_at": datetime(2026, 12, 23, 10, 10),
        "details": {"runs_on": "e2b", "size": "small", "cpus": 1, "memory_mb": 2048,
                    "region": "us-east", "lifetime_ms": 600_000, "extendable": True}}


def test_a_destroyed_sandbox_ended_when_it_was_destroyed():
    early = {**_SANDBOX, "status": "destroyed", "destroyedAt": "2026-12-23T10:03:00Z"}
    assert computesdk.sandbox({"sandbox": early})["expires_at"] == datetime(2026, 12, 23, 10, 3)
    late = {**early, "destroyedAt": "2026-12-23T11:00:00Z"}
    assert computesdk.sandbox({"sandbox": late})["expires_at"] == datetime(2026, 12, 23, 10, 10)
    silent = {**early, "destroyedAt": None}
    assert computesdk.sandbox({"sandbox": silent})["expires_at"] == datetime(2026, 12, 23, 10, 10)


@pytest.mark.parametrize("document", [
    None, [], {}, {"sandbox": None}, {"sandbox": {"id": "sbx_1"}},
    {"sandbox": {**_SANDBOX, "createdAt": "soon"}}, {"sandbox": {**_SANDBOX, "timeoutMs": None}},
    {"sandbox": {**_SANDBOX, "timeoutMs": 10 ** 30}},
])
def test_an_answer_that_describes_no_sandbox_with_a_lifetime_says_nothing(document):
    assert computesdk.sandbox(document) is None
