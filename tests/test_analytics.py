"""analytics.py — bounded, batched, droppable, and OFF by default.

The module's whole contract is negative space: with no posthog_key it must do nothing, and
with one it must never raise, never block, and never grow without bound. Each test pins one
of those guarantees; the event payload shape (distinct_id / $groups / $lib) is pinned once.
"""

from __future__ import annotations

import asyncio

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.requests import Request
from uvicorn.protocols.http.h11_impl import RequestResponseCycle

from treg import analytics
from treg.application.call.types import CallFailure
from treg.bootstrap_handlers import _pool_saturated
from treg.config import get_settings
from treg.infra import kv
from treg.routers.call import _translate_call_failure


@pytest.fixture(autouse=True)
async def _clean():
    while analytics._installed_fault_handler is not None:
        analytics.remove_fault_handler(analytics._installed_fault_handler)
    analytics._queue.clear()
    analytics._flusher = None
    analytics._fault_windows.clear()
    yield
    analytics._fault_windows.clear()
    # Enabled tests inspect queued payloads but must never send them to a real PostHog host.
    analytics._queue.clear()
    await analytics.drain()
    while analytics._installed_fault_handler is not None:
        analytics.remove_fault_handler(analytics._installed_fault_handler)
    analytics._queue.clear()


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)


@pytest.fixture
def posts(monkeypatch):
    """Record batches instead of talking to PostHog."""
    sent: list[list[dict]] = []

    async def _fake_post(batch):
        sent.append(batch)

    monkeypatch.setattr(analytics, "_post", _fake_post)
    return sent


async def test_disabled_is_a_noop(posts):
    # default settings: no key → capture must not even queue (self-hosters send nothing)
    analytics.capture("a@b.c", "tool_called", {"x": 1})
    await analytics.drain()
    assert posts == []


async def test_batch_shape_and_drain(enabled, posts):
    analytics.capture("a@b.c", "tool_called", {"provider": "tikhub"}, groups={"team": "acme"})
    analytics.capture("a@b.c", "tool_called", {"provider": "dataforseo"})
    await analytics.drain()
    assert len(posts) == 1
    batch = posts[0]
    assert [e["event"] for e in batch] == ["tool_called", "tool_called"]
    first = batch[0]
    assert first["distinct_id"] == "a@b.c"
    assert first["properties"]["provider"] == "tikhub"
    assert first["properties"]["$groups"] == {"team": "acme"}
    assert first["properties"]["$lib"] == "treg-server"
    assert "$groups" not in batch[1]["properties"]  # no groups passed → no key at all


async def test_every_event_carries_build_and_archive_config(enabled, posts, monkeypatch):
    monkeypatch.setattr(get_settings(), "build", "abc1234", raising=False)
    analytics.capture("a@b.c", "tool_called", {"provider": "tikhub"})
    analytics.capture("a@b.c", "topup_started", {"build": "caller-wins"})
    await analytics.drain()
    first, second = posts[0]
    assert first["properties"]["build"] == "abc1234"
    assert len(first["properties"]["archive_config"]) == 12
    assert first["properties"]["archive_config"] == analytics.archive_config_id()
    assert second["properties"]["build"] == "caller-wins"  # an explicit value is never overwritten


async def test_grouped_and_lifecycle_events_keep_person_processing_while_system_events_do_not(
    enabled, posts,
):
    from treg.application import signup
    from treg.models import User

    analytics.capture("a@b.c", "tool_called", {"provider": "tikhub"}, groups={"team": "acme"})
    analytics.capture("anonymous", "tool_called", {"provider": "tikhub"})
    analytics.capture("org:11", "topup_completed", {"amount_usd": 10}, groups={"team": "acme"})
    signup.track_signup(User(id=7, email="new@b.c"), {7}, method="email", entry_surface="site", client="cli")
    await analytics.drain()

    by_event = [(e["event"], e["distinct_id"], e["properties"]) for e in posts[0]]
    assert by_event[0][:2] == ("tool_called", "a@b.c")
    assert by_event[0][2]["$process_person_profile"] is True
    assert by_event[0][2]["$geoip_disable"] is True
    assert by_event[0][2]["$set"] == {"email": "a@b.c"}

    assert by_event[1][:2] == ("tool_called", "anonymous")
    assert by_event[1][2]["$process_person_profile"] is False
    assert by_event[1][2]["$geoip_disable"] is True
    assert "$set" not in by_event[1][2]

    assert by_event[2][:2] == ("topup_completed", "org:11")
    assert by_event[2][2]["$process_person_profile"] is True
    assert by_event[2][2]["$geoip_disable"] is True
    assert "$set" not in by_event[2][2]

    assert by_event[3][:2] == ("signup_completed", "new@b.c")
    assert by_event[3][2]["$process_person_profile"] is True
    assert by_event[3][2]["$geoip_disable"] is True
    assert by_event[3][2]["$set"] == {"email": "new@b.c"}


async def test_personless_server_events_never_share_an_id_with_person_processed_ones(enabled, posts):
    analytics.capture(analytics.SERVER_DISTINCT_ID, "db_pool_gauge", {"api_peak": 1})
    analytics.capture(analytics.SERVER_DISTINCT_ID, "hint_attached", {"kind": "review"}, groups={"team": "acme"})
    analytics.capture_fault(RuntimeError("boom"), component="scheduler")
    await analytics.drain()

    by_event = {e["event"]: (e["distinct_id"], e["properties"]["$process_person_profile"]) for e in posts[0]}
    assert by_event["hint_attached"] == ("treg-server", True)
    assert by_event["$exception"][0] == "treg-server"
    personless_id, processed = by_event["db_pool_gauge"]
    assert processed is False
    assert personless_id not in {"treg-server", "archive"}


async def test_person_email_set_rules_normalize_and_exclude_non_human_or_personless(enabled, posts):
    caller_set = {"plan": "pro"}
    analytics.capture("Alice@Example.COM.", "signup_completed", {"$set": caller_set})
    analytics.capture("bob@example.com", "topup_started", {"$set": {"email": "override@example.com"}})
    analytics.capture("carol@example.com", "org_renamed", {"org_id": 1})
    analytics.capture("dan@example.com", "tool_called", {"provider": "tikhub"})  # ungrouped -> personless
    analytics.capture(
        "eve@example.com", "tool_called",
        {"provider": "tikhub", "$process_person_profile": False}, groups={"team": "acme"},
    )
    for non_human in (
        "agent@agents.treg.local",
        "0xabc.tempo@payers.treg.local",
        "alex@demo.treg.local",
        "demo@public-demo.treg.local",
        "v1@sandbox.treg.local",
        "local@localhost",
        "org:42",
        "anonymous",
        "treg-server",
        "https://user@example.com/path",
    ):
        analytics.capture(non_human, "tool_called", {"provider": "tikhub"}, groups={"team": "acme"})
    await analytics.drain()

    batch = posts[0]
    assert caller_set == {"plan": "pro"}  # never mutate caller's $set dict
    assert batch[0]["properties"]["$set"] == {"plan": "pro", "email": "alice@example.com"}
    assert batch[1]["properties"]["$set"] == {"email": "override@example.com"}
    assert batch[2]["properties"]["$set"] == {"email": "carol@example.com"}
    assert batch[3]["properties"]["$process_person_profile"] is False
    assert "$set" not in batch[3]["properties"]
    assert batch[4]["properties"]["$process_person_profile"] is False
    assert "$set" not in batch[4]["properties"]
    for event in batch[5:]:
        assert event["properties"]["$process_person_profile"] is True
        assert "$set" not in event["properties"], event["distinct_id"]


async def test_flusher_reuses_one_tcp_connection_across_batches(enabled, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import threading

    batches: list[int] = []
    client_ports: set[int] = set()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            batches.append(len(payload["batch"]))
            client_ports.add(self.client_address[1])
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(get_settings(), "posthog_host", f"http://127.0.0.1:{server.server_port}", raising=False)
        monkeypatch.setattr(analytics, "_FLUSH_INTERVAL_S", 0.0)
        monkeypatch.setenv("NO_PROXY", "*")
        for i in range(1200):
            analytics.capture("a@b.c", "tool_called", {"i": i})
        assert analytics._flusher is not None
        await analytics._flusher
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert batches == [500, 500, 200]
    assert len(client_ports) == 1


@pytest.mark.parametrize("percent,draw,weight", [
    (100, 0.999, 1.0), (0, 0.0, None), (10, 0.05, 10.0), (10, 0.1, None), (1, 0.009, 100.0),
])
def test_sample_weight_keeps_an_event_with_its_percent_and_weighs_it_back(monkeypatch, percent, draw, weight):
    monkeypatch.setattr(analytics.random, "random", lambda: draw)
    assert analytics.sample_weight(percent) == weight


def test_build_id_prefers_setting_then_host_commit_then_version(monkeypatch):
    for name in analytics._COMMIT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(get_settings(), "build", "", raising=False)
    assert analytics.build_id().startswith("v")  # installed package version
    monkeypatch.setenv("SOURCE_COMMIT", "f" * 50)
    assert analytics.build_id() == "f" * 40
    monkeypatch.setattr(get_settings(), "build", " explicit ", raising=False)
    assert analytics.build_id() == "explicit"


def test_archive_config_id_changes_with_serving_settings(monkeypatch):
    before = analytics.archive_config_id()
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", "one.endpoint,two.endpoint", raising=False)
    changed = analytics.archive_config_id()
    assert changed != before and len(changed) == 12
    monkeypatch.setattr(get_settings(), "archive_hit_repeat_price_percent", 100, raising=False)
    assert analytics.archive_config_id() not in (before, changed)


def test_archive_config_id_identifies_body_read_rollout(monkeypatch):
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'db')
    before = analytics.archive_config_id()
    monkeypatch.setattr(get_settings(), 'archive_body_read_lookup', 'r2-first')
    assert analytics.archive_config_id() != before


async def test_service_started_reports_role_and_archive_settings(enabled, posts, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", "a.b,c.d", raising=False)
    analytics.capture_service_started("all")
    await analytics.drain()
    (event,) = posts[0]
    assert event["event"] == "service_started"
    props = event["properties"]
    assert props["role"] == "all" and props["archive_serve_entries"] == 2
    assert props["archive_mode"] == get_settings().archive_mode
    assert props["build"] == analytics.build_id() and props["archive_config"] == analytics.archive_config_id()


async def test_queue_is_bounded_and_drops_the_newest_past_the_bound(enabled, posts, monkeypatch):
    monkeypatch.setattr(analytics, "_MAX_PENDING", 10)
    for i in range(25):
        analytics.capture("a@b.c", "e", {"i": i})
    await analytics.drain()
    assert [event["properties"]["i"] for batch in posts for event in batch] == list(range(10))


async def test_oversized_drain_splits_batches(enabled, posts, monkeypatch):
    monkeypatch.setattr(analytics, "_BATCH_MAX", 100)
    for i in range(150):
        analytics.capture("a@b.c", "e", {"i": i})
    await analytics.drain()
    assert [len(b) for b in posts] == [100, 50]


async def test_post_failure_is_swallowed_and_capture_never_raises(enabled, monkeypatch):
    async def _boom(batch):
        raise RuntimeError("posthog is down")

    monkeypatch.setattr(analytics, "_post", _boom)
    analytics.capture("a@b.c", "e")
    await analytics.drain()  # must return, not raise
    retried = []
    monkeypatch.setattr(analytics, "_post", lambda batch: retried.append(batch) or asyncio.sleep(0))
    await analytics.drain()
    assert retried == []  # the batch was dropped, not retried

    # capture() itself swallows internal failures — the never-raise contract call sites
    # (the Stripe webhook above all) depend on
    def _explode():
        raise RuntimeError("scheduling broke")

    monkeypatch.setattr(analytics, "_ensure_flusher", _explode)
    analytics.capture("a@b.c", "e")  # must not raise
    monkeypatch.undo()

    def _bad_tls(**kwargs):
        raise RuntimeError("broken CA bundle")

    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)
    monkeypatch.setattr(analytics.httpx, "AsyncClient", _bad_tls)
    analytics.capture("a@b.c", "e")
    await analytics.drain()
    assert analytics._queue == []


def _exception_events() -> list[dict]:
    return [event for event in analytics._queue if event["event"] == "$exception"]


def test_fault_payload_is_secret_minimal_and_truncated(enabled):
    analytics.capture_fault(RuntimeError("x" * 700), component="scheduler")

    event = _exception_events()[0]
    assert event["distinct_id"] == "treg-server"
    assert event["properties"] == {
        "$exception_list": [{
            "type": "RuntimeError",
            "value": "x" * 500,
            "mechanism": {"handled": False},
        }],
        "component": "scheduler",
        "fault_type": "RuntimeError",
        "fault_occurrences": 1,
        "$lib": "treg-server",
        "$process_person_profile": False,
        "$geoip_disable": True,
        "build": analytics.build_id(),
        "archive_config": analytics.archive_config_id(),
    }
    assert "frames" not in str(event).lower()
    assert "traceback" not in str(event).lower()


@pytest.mark.parametrize("explicit", [False, True])
def test_fault_value_redacts_query_credentials_before_capture(enabled, explicit):
    message = "request failed for https://api.example.com/x?api_key=sk-SECRET&y=1"
    exc = RuntimeError("original" if explicit else message)
    analytics.capture_fault(exc, component="relay", value=message if explicit else None)

    value = _exception_events()[0]["properties"]["$exception_list"][0]["value"]
    assert value == "request failed for https://api.example.com/x?[redacted]"
    assert "sk-SECRET" not in value
    assert "api_key=" not in value


async def test_kv_timeouts_roll_up_by_operation_with_their_own_budget(enabled, monkeypatch):
    store = kv.RedisStore.__new__(kv.RedisStore)
    store._client = SimpleNamespace(exists=AsyncMock(side_effect=TimeoutError))
    ticks = iter([1, 1.25, 2, 3.125, 4, 4.5])
    monkeypatch.setattr(kv, "_clock", lambda: next(ticks))

    assert await store.has_flag("first") is False
    assert await store.call_in_flight("second") is None
    assert await store.has_flag("third") is False

    assert {key: w.pending for key, w in analytics._fault_windows.items()} == {
        ("TimeoutError", "kv.has_flag"): 1,
        ("TimeoutError", "kv.call_in_flight"): 0,
    }
    first, second = _exception_events()
    for event, op, budget, elapsed in (
        (first, "has_flag", kv._OPTIONAL_TIMEOUT_S, 250),
        (second, "call_in_flight", kv._TIMEOUT_S, 1125),
    ):
        props = event["properties"]
        assert props["component"] == "kv" and props["logger"] == f"kv.{op}"
        assert props["fault_type"] == "TimeoutError"
        fields = dict(pair.split("=") for pair in props["$exception_list"][0]["value"].split())
        assert fields["op"] == op
        assert float(fields["timeout_s"]) == budget
        assert float(fields["elapsed_ms"]) == elapsed


async def test_kv_failure_keeps_command_and_connection_details_private(enabled, caplog):
    store = kv.RedisStore.__new__(kv.RedisStore)
    error = ConnectionError("SET private-key private-value at redis://cache.invalid private-token")
    store._client = SimpleNamespace(set=AsyncMock(side_effect=error))
    assert await store.set_text("private-key", "private-value", 60) is False

    props = _exception_events()[0]["properties"]
    assert props["logger"] == "kv.set_text" and props["fault_type"] == "ConnectionError"
    value = props["$exception_list"][0]["value"]
    assert "op=set_text" in value and value in caplog.text
    assert "ConnectionError" in caplog.text
    for detail in ("private-key", "private-value", "redis://", "private-token"):
        assert detail not in caplog.text and detail not in value


def _occurrences() -> int:
    """What a `sum(fault_occurrences)` query in PostHog would return."""
    return sum(e["properties"]["fault_occurrences"] for e in _exception_events())


def test_a_storm_costs_one_event_per_window_but_reports_every_occurrence(enabled, monkeypatch):
    """The point of the rollup: cost is bounded, the COUNT is not approximated. The old token
    bucket emitted ~10/minute and pinned the dashboard at its own refill rate, so the graph of a
    two-hour incident was a flat line at the limiter."""
    now = [100.0]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: now[0])

    for _ in range(100):
        analytics.capture_fault(PoolTimeoutError("pool full"), component="db_pool")
    assert len(_exception_events()) == 1  # one event stands for the window

    now[0] += analytics._FAULT_WINDOW_S
    analytics._emit_fault_summaries()
    assert len(_exception_events()) == 2
    assert _occurrences() == 100  # ...and nothing was approximated away


def test_a_fault_recurring_all_hour_costs_a_dozen_events_and_keeps_its_count(enabled, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: now[0])

    for _ in range(3600):
        analytics.capture_fault(TimeoutError("op=use timeout_s=1.0"), component="kv")
        now[0] += 1.0
        analytics._emit_fault_summaries()
    analytics._emit_fault_summaries(force=True)

    assert len(_exception_events()) <= 13
    assert _occurrences() == 3600


def test_a_loud_fault_cannot_silence_an_unrelated_one(enabled, monkeypatch):
    """The bug the global bucket had: one key exhausting a shared budget dropped every OTHER key,
    including a first sighting — the highest-information event there is, and the one least likely
    to recur and carry its own count out later."""
    now = [100.0]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: now[0])

    for _ in range(500):
        analytics.capture_fault(PoolTimeoutError("pool full"), component="db_pool")
    analytics.capture_fault(RuntimeError("something new"), component="scheduler")

    assert [e["properties"]["fault_type"] for e in _exception_events()] == [
        "TimeoutError", "RuntimeError"]


def test_the_key_ledger_is_bounded(enabled, monkeypatch):
    """Cardinality is what caps the cost now that volume does not, so it must be finite."""
    monkeypatch.setattr(analytics, "_FAULT_MAX_KEYS", 5)
    for i in range(50):
        analytics.capture_fault(RuntimeError("x"), component=f"site-{i}")
    assert len(analytics._fault_windows) == 5


def test_eviction_never_discards_a_count_that_was_never_reported(enabled, monkeypatch):
    """Bounding the ledger must not reintroduce the loss this rewrite exists to remove: a window
    holding occurrences nobody has seen is not eligible for eviction, even over the cap."""
    monkeypatch.setattr(analytics, "_FAULT_MAX_KEYS", 3)
    for i in range(3):
        for _ in range(4):  # first reports, next three land in `pending`
            analytics.capture_fault(RuntimeError("x"), component=f"loud-{i}")
    for i in range(20):
        analytics.capture_fault(RuntimeError("x"), component=f"quiet-{i}")

    holding = {k: w.pending for k, w in analytics._fault_windows.items() if w.pending}
    assert sorted(k[1] for k in holding) == ["loud-0", "loud-1", "loud-2"]
    assert set(holding.values()) == {3}


def test_a_full_ledger_still_rolls_up_a_newly_seen_key(enabled, monkeypatch):
    """A new window is the only one with an empty count when every other key is holding one, so an
    eviction scan looking for `not pending` picks the key it just created. That key then never
    stays in the ledger: each occurrence opens a window, loses it, and reports on its own. The
    rollup would be off exactly during a broad storm, which is the case the cap exists for."""
    monkeypatch.setattr(analytics, "_FAULT_MAX_KEYS", 3)
    for i in range(3):
        for _ in range(2):
            analytics.capture_fault(RuntimeError("x"), component=f"loud-{i}")
    assert all(w.pending for w in analytics._fault_windows.values())  # ledger full, all holding

    analytics._queue.clear()
    for _ in range(50):
        analytics.capture_fault(RuntimeError("newcomer"), component="new-site")

    assert len(_exception_events()) == 1     # one report, 49 rolled up — not 50 reports
    assert _occurrences() == 1
    assert ("RuntimeError", "new-site") in analytics._fault_windows


def test_a_summary_shares_the_fingerprint_of_the_event_it_summarises(enabled, monkeypatch):
    """PostHog fingerprints on type + value. A summary carrying a LATER occurrence's message lands
    in a different issue from its own first report, so `sum(fault_occurrences)` splits and anyone
    filtering by issue — the normal way to read Error Tracking — gets a number that is quietly low.
    Constant messages hide this; any `str(exc)` carrying an id, path or URL does not."""
    now = [100.0]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: now[0])

    for message in ("first for /a", "second for /b", "third for /c"):
        analytics.capture_fault(RuntimeError(message), component="relay")
    now[0] += analytics._FAULT_WINDOW_S
    analytics._emit_fault_summaries()

    values = [e["properties"]["$exception_list"][0]["value"] for e in _exception_events()]
    assert values == ["first for /a", "first for /a"]
    assert _occurrences() == 3


async def test_a_shutdown_does_not_take_the_counts_with_it(enabled, posts, monkeypatch):
    """A storm that stops, or a process that restarts mid-incident, used to lose its accumulated
    count: the old code released it only on the back of the NEXT event for that key. Restarting is
    what you do during an incident, so the counts died exactly when they were worth the most."""
    now = [100.0]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: now[0])

    for _ in range(30):
        analytics.capture_fault(PoolTimeoutError("pool full"), component="db_pool")
    analytics._queue.clear()  # the window's one reported event is already on its way

    await analytics.drain()  # sweeps unconditionally: after this there is no later
    sent = [e for batch in posts for e in batch if e["event"] == "$exception"]
    assert [e["properties"]["fault_occurrences"] for e in sent] == [29]


def test_faults_yield_to_analytics_only_when_the_queue_is_actually_backing_up(enabled, monkeypatch):
    """The old rate limit shed at full speed against an empty queue — it fired on elapsed time,
    while the resource it existed to protect was at ~1% of its bound."""
    monkeypatch.setattr(analytics, "_MAX_PENDING", 10)
    analytics.capture_fault(RuntimeError("first"), component="quiet")
    assert len(_exception_events()) == 1  # queue empty: no reason to drop anything

    for i in range(9):
        analytics.capture("a@b.c", "tool_called", {"i": i})
    analytics.capture_fault(RuntimeError("second"), component="congested")
    assert len(_exception_events()) == 1  # past the share: counted, not queued


def test_handler_recursion_guard_swallows_capture_failure(enabled, monkeypatch):
    calls = 0

    def broken_capture(*args, **kwargs):
        nonlocal calls
        calls += 1
        logging.getLogger("capture.failure").error("capture failed too")
        raise RuntimeError("broken fault capture")

    handler = analytics.install_fault_handler()
    monkeypatch.setattr(analytics, "capture", broken_capture)
    logging.getLogger("background.worker").error("original failure")
    assert calls == 1
    analytics.remove_fault_handler(handler)


def test_handler_ignores_analytics_logger_and_children(enabled):
    handler = analytics.install_fault_handler()
    logging.getLogger("treg.analytics").error("self failure")
    logging.getLogger("treg.analytics.sender").error("child failure")
    assert _exception_events() == []
    analytics.remove_fault_handler(handler)


def test_bare_error_log_does_not_forward_formatted_arguments(enabled):
    handler = analytics.install_fault_handler()
    logging.getLogger("background.worker").error("request body was %s", "secret-value")
    analytics.remove_fault_handler(handler)

    event = _exception_events()[0]
    assert event["properties"]["fault_type"] == "background.worker"
    assert event["properties"]["$exception_list"][0]["value"] == "background.worker"
    assert "secret-value" not in str(event)


def test_handler_is_installed_only_while_enabled(enabled):
    root = logging.getLogger()
    uvicorn_error = logging.getLogger("uvicorn.error")
    handler = analytics.install_fault_handler()
    assert handler in root.handlers
    assert handler in uvicorn_error.handlers

    analytics.remove_fault_handler(handler)
    assert handler not in root.handlers
    assert handler not in uvicorn_error.handlers


def test_disabled_handler_install_does_not_touch_logging():
    root_handlers = list(logging.getLogger().handlers)
    uvicorn_handlers = list(logging.getLogger("uvicorn.error").handlers)
    assert analytics.install_fault_handler() is None
    assert logging.getLogger().handlers == root_handlers
    assert logging.getLogger("uvicorn.error").handlers == uvicorn_handlers


class _Transport:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _Cycle:
    """Small protocol shell: exercise Uvicorn's real run_asgi logging without a socket."""

    def __init__(self, scope: dict):
        self.logger = logging.getLogger("uvicorn.error")
        self.scope = scope
        self.transport = _Transport()
        self.response_started = False
        self.response_complete = False
        self.disconnected = False
        self.on_response = lambda: None

    async def receive(self):
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(self, message):
        if message["type"] == "http.response.start":
            self.response_started = True
        elif message["type"] == "http.response.body" and not message.get("more_body", False):
            self.response_complete = True

    async def send_500_response(self):
        self.response_started = True
        self.response_complete = True


def _scope(path: str, query: bytes = b"") -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": query,
        "root_path": "", "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 1234), "server": ("test", 80), "state": {},
    }


async def _run_through_uvicorn(app: FastAPI, path: str, query: bytes = b"") -> _Cycle:
    cycle = _Cycle(_scope(path, query))
    await RequestResponseCycle.run_asgi(cycle, app)
    return cycle


async def test_unhandled_route_exception_reaches_handler_via_uvicorn(enabled):
    app = FastAPI()

    @app.get("/boom")
    async def boom():
        raise RuntimeError("route exploded")

    handler = analytics.install_fault_handler()
    cycle = await _run_through_uvicorn(app, "/boom")
    analytics.remove_fault_handler(handler)

    assert cycle.transport.closed
    event = _exception_events()[0]
    assert event["properties"]["component"] == "asgi"
    assert event["properties"]["logger"] == "uvicorn.error"
    assert event["properties"]["fault_type"] == "RuntimeError"


async def test_typed_refusals_auth_and_validation_are_not_faults(enabled):
    app = FastAPI()

    @app.get("/call-refusal")
    async def call_refusal():
        failure = CallFailure("tool_access_denied", status_code=403, detail="not allowed")
        raise _translate_call_failure(failure)

    @app.get("/auth-refusal")
    async def auth_refusal():
        raise HTTPException(status_code=401, detail="not authenticated")

    @app.get("/validated")
    async def validated(count: int):
        return {"count": count}

    handler = analytics.install_fault_handler()
    await _run_through_uvicorn(app, "/call-refusal")
    await _run_through_uvicorn(app, "/auth-refusal")
    await _run_through_uvicorn(app, "/validated", b"count=not-an-int")
    analytics.remove_fault_handler(handler)
    assert _exception_events() == []


async def test_typed_pool_saturation_is_explicitly_captured(enabled):
    request = Request(_scope("/health"))
    response = await _pool_saturated(request, PoolTimeoutError("QueuePool limit reached"))
    assert response.status_code == 503
    assert _exception_events()[0]["properties"]["component"] == "db_pool"
