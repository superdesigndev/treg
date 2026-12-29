"""Read-only queries over ClickHouse's HTTP interface.

Every value is a server-side query parameter in the request body and the login is in headers, so
neither reaches the SQL text, a URL or a log. ClickHouse quotes the values of a query in its error
text, so a failure is logged and raised by its kind alone."""

from __future__ import annotations

import asyncio
import logging

import httpx

from ..config import get_settings
from .tls import cached_ssl_context

log = logging.getLogger("treg.clickhouse")

TIMEOUT_S = 5       # one query, every wait before it included
JOB_TIMEOUT_S = 10  # one query of a job
JOB_TRIES = 3
JOB_RETRY_S = 2.0
JOB_MAX_ROWS = 500_000
_SLOTS = 4          # simultaneous queries of this process
# Sent with every query, so that neither the server's nor the login's own settings can make an answer
# shorter, take a value from a call's earlier copy, or change how an id or a time is written.
_SETTINGS = {
    "wait_end_of_query": 1, "cancel_http_readonly_queries_on_client_close": 1,
    "result_overflow_mode": "throw", "read_overflow_mode": "throw", "timeout_overflow_mode": "throw",
    "group_by_overflow_mode": "throw",
    "use_skip_indexes_if_final_exact_mode": 1,
    "output_format_json_quote_64bit_integers": 0, "date_time_output_format": "simple",
}
_gate: tuple[object, asyncio.Semaphore] | None = None


class ClickHouseUnavailable(Exception):
    """No complete answer: unreachable, slow, busy, failing, or cut off."""


def _slots() -> asyncio.Semaphore:
    global _gate
    loop = asyncio.get_running_loop()
    if _gate is None or _gate[0] is not loop:
        _gate = (loop, asyncio.Semaphore(_SLOTS))
    return _gate[1]


def _text(value: object) -> str:
    """A parameter as ClickHouse reads one: tab-separated text, where a backslash escapes."""
    text = str(value)
    for char, escaped in (("\\", "\\\\"), ("\t", "\\t"), ("\n", "\\n"), ("\r", "\\r"), ("\0", "\\0")):
        text = text.replace(char, escaped)
    return text


async def query(sql: str, params: dict[str, object], *, max_rows: int, timeout_s: float,
                limit_s: int | None = None) -> list[list]:
    """The rows of `sql`, whole or not at all. `{name:Type}` in it is filled from `params`.
    `timeout_s` is what is left of the read's time, the wait for a slot here included. `limit_s` is for a
    job whose query may run longer than `TIMEOUT_S`."""
    limit_s = limit_s or TIMEOUT_S
    s = get_settings()
    form = {"query": (None, f"{sql} FORMAT JSONCompact"),
            **{f"param_{name}": (None, _text(value)) for name, value in params.items()}}
    try:
        async with asyncio.timeout(timeout_s), _slots():
            async with httpx.AsyncClient(timeout=limit_s, verify=cached_ssl_context()) as client:
                answer = await client.post(
                    s.old_calls_url, files=form,
                    params={**_SETTINGS, "max_execution_time": limit_s, "max_result_rows": max_rows},
                    headers={"X-ClickHouse-User": s.old_calls_user, "X-ClickHouse-Key": s.old_calls_password})
        if answer.status_code != 200:
            code = answer.headers.get("X-ClickHouse-Exception-Code", "none")
            raise ClickHouseUnavailable(f"HTTP {answer.status_code}, exception code {code}")
        # One JSON document that counts its own rows: an answer cut off half way does not parse, and
        # an error raised after the first rows leaves another count or an `exception`.
        document = answer.json()
        if "exception" in document or document["rows"] != len(document["data"]):
            raise ClickHouseUnavailable("an incomplete answer")
        return document["data"]
    except ClickHouseUnavailable as exc:
        log.warning("ClickHouse query failed: %s", exc)
        raise
    except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("ClickHouse query failed: %s", type(exc).__name__)
        raise ClickHouseUnavailable(type(exc).__name__) from None


async def job_query(sql: str, params: dict[str, object]) -> list[list]:
    """`query` for a scheduled job, tried again a few times: customers' reads can hold every place for
    a moment."""
    for left in reversed(range(JOB_TRIES)):
        try:
            return await query(sql, params, max_rows=JOB_MAX_ROWS, timeout_s=JOB_TIMEOUT_S, limit_s=JOB_TIMEOUT_S)
        except ClickHouseUnavailable:
            if not left:
                raise
            await asyncio.sleep(JOB_RETRY_S)
    raise AssertionError("unreachable")
