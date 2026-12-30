"""Calls kept in the archive's tables, as nearly all are: their erasures work as they did before any call was
kept as an object, with a bucket configured and without."""

from __future__ import annotations

import argparse
import json

import pytest
from sqlalchemy import select

from treg import audit, worker
from treg.application import call_data_erasure, call_object_worker
from treg.infra.db import session_maker
from treg.models import ArchiveKey, ArchiveKeyOrg, ArchiveSnapshot, AsyncTaskRecord, CallRecord, CallRecordRemoval
from treg.timeutil import utcnow_naive
from test_call_data_erasure_old_calls import answers_on_file, keys_left
from test_call_object_worker import bucket  # noqa: F401
from test_call_objects import no_bucket  # noqa: F401
from test_old_calls import (  # noqa: F401
    call, ch, clickhouse_login, copy, drop_old_calls, needs_clickhouse, store, team, text_column,
)

A = "a" * 32
CHILD = f"{A}:fallback"
ASKED = "https://api.example.test/p?q=1"


@pytest.fixture(params=[True, False], ids=["bucket", "no-bucket"], autouse=True)
def with_or_without_a_bucket(request):
    request.getfixturevalue("bucket" if request.param else "no_bucket")


async def erase(org: int, *refs: str) -> None:
    plan = await call_data_erasure.dry_run(org, list(refs))
    assert plan.errors == []
    assert (await call_data_erasure.execute(org, list(refs), plan.fingerprint)).errors == []


async def late_row(org: int, ref: str, key_hash: str) -> None:
    audit.record_call(org_id=org, user_email="a", tool_name="x", method="GET", path=ASKED, status_code=200, telemetry={
        "call_ref": ref, "endpoint_id": "serp.0", "params_hash": "p", "archive_key_hash": key_hash,
        "archive_content_hash": f"body-{key_hash}", "error_request": "asked"})
    await audit.drain()


async def test_what_a_deleted_team_left_in_the_archive_can_be_erased(clients, team, capsys):
    gone = team + 1000
    key = ArchiveKey(key_hash="k", endpoint_id="serp.0", provider="serp", policy="cache", scope="org")
    await store(key)
    await store(ArchiveSnapshot(key_id=key.id, version=1, content_hash="c", size_bytes=1, origin_org_id=gone))
    for dry_run in (True, False):
        assert await worker._admin_erase_archive(argparse.Namespace(org=gone, dry_run=dry_run)) == 0
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["keys"] == 1
    assert await keys_left() == []


@pytest.mark.parametrize("ref", [A, CHILD])
async def test_a_row_after_the_erasure_still_leads_to_its_answer_for_the_next_one(clients, team, ref):
    """An own-key fallback can answer after its parent was erased. What it stored must stay findable."""
    await store(call(team, 5, call_ref=A, endpoint_id="serp.0", archive_key_hash="k"))
    await answers_on_file(team, "k")
    await erase(team, A)
    await late_row(team, ref, "late")
    await answers_on_file(team, "late")
    async with session_maker() as db:
        row = (await db.execute(select(CallRecord.path, CallRecord.params_hash, CallRecord.archive_key_hash,
                                       CallRecord.error_request).where(CallRecord.tool_name == "x").order_by(CallRecord.id.desc()))).first()
    assert tuple(row) == (ASKED, "p", "late", "asked")
    assert [r for r in (await call_data_erasure.find_calls(team, [ASKED]))["call_refs"]] == [ref]
    await erase(team, ref)
    async with session_maker() as db:
        assert (await db.execute(select(ArchiveKeyOrg.key_hash))).all() == []
    assert await keys_left() == []


async def test_the_delete_of_an_object_that_never_was_leaves_a_late_row_alone(clients, team, request):
    """A call with no row yet may be kept as an object, so where there is a bucket one is deleted."""
    if "no-bucket" in request.node.name:
        pytest.skip("nothing is queued")
    await store(AsyncTaskRecord(call_id=A, org_id=team, endpoint_id="serp.0", provider="serp", reserved_micro=0,
                                next_check_at=utcnow_naive(), status="settled", settled_micro=0))
    plan = await call_data_erasure.dry_run(team, [A])
    assert plan.call_objects == [A]
    assert (await call_data_erasure.execute(team, [A], plan.fingerprint)).errors == []
    await late_row(team, A, "late")
    await answers_on_file(team, "late")
    assert (await call_object_worker.run(max_seconds=20))["deleted"] == 1
    await erase(team, A)
    assert await keys_left() == []


@needs_clickhouse
async def test_a_late_row_is_as_whole_when_only_clickhouse_has_it(clients, team, ch, text_column):
    await store(call(team, -60, call_ref=CHILD, archive_key_hash="late"), CallRecordRemoval(org_id=team, call_ref=A, trimmed=True))
    await answers_on_file(team, "late")
    await copy(ch)
    await drop_old_calls()
    await erase(team, CHILD)
    assert await keys_left() == []
