"""Compatibility contracts for clients of the retired comparison feature."""

import json
import subprocess
import sys

import pytest
from httpx import ASGITransport, AsyncClient

from treg import hints
from treg.api import app
from treg.config import Settings
from tests.test_marketplace_call import EP, platform_on  # noqa: F401 - fixture


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("end_user", [False, True])
async def test_comparison_routes_keep_auth_and_legacy_statuses(clients, compact, end_user):
    headers = {"X-Treg-End-User": "example-user"} if end_user else {}
    params = {"compact": "true"} if compact else {}
    vote = {"comparison_id": 1, "choice": "1", "reason": "Matches the request."}
    response = await clients.get("/comparisons/next", params=params, headers=headers)
    assert response.status_code == 204 and response.content == b""
    response = await clients.post("/comparisons", json=vote, headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "Comparison not found in this team."}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as anonymous:
        assert (await anonymous.get("/comparisons/next", params=params, headers=headers)).status_code == 401
        assert (await anonymous.post("/comparisons", json=vote, headers=headers)).status_code == 401


async def test_old_hints_header_still_negotiates_supported_kinds(clients, platform_on, monkeypatch):
    legacy = "feedback,mark,compare"
    assert hints.accepted_kinds(legacy + ",unknown") == {"feedback", "mark"}
    monkeypatch.setattr(hints, "sampled", lambda kind, _ref: kind == "feedback")
    response = await clients.get(f"/call/{EP}?aweme_id=1", headers={"X-Treg-Hints": legacy})
    assert response.status_code == 200
    assert response.headers["X-Treg-Hint"] == "feedback"


def test_removed_settings_ignore_legacy_env(monkeypatch):
    monkeypatch.setenv("TREG_COMPARE_CAPABILITIES", "invalid list")
    monkeypatch.setenv("TREG_COMPARE_JUDGE", "invalid boolean")
    assert not any(name.startswith("compare_") for name in Settings().model_dump())


def test_worker_compare_collect_is_a_no_op(monkeypatch):
    monkeypatch.setenv("TREG_DATABASE_URL", "invalid")
    result = subprocess.run(
        [sys.executable, "-m", "treg.worker", "compare", "collect", "--max-seconds", "5"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "removed"}
    assert result.stderr == ""


def test_callcomparison_covered_in_post_delete_sweep():
    from treg.domain.governance.teams import ORG_ROWS_WITHOUT_FOREIGN_KEY, ORG_SCOPED_MODELS
    from treg.models import CallComparison

    assert CallComparison in ORG_SCOPED_MODELS
    assert CallComparison in ORG_ROWS_WITHOUT_FOREIGN_KEY
