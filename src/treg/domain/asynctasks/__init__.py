"""Pure runtime semantics and state transitions for deferred async settlement."""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit


PENDING = "pending"
SETTLED = "settled"
RELEASED = "released"
TIMED_OUT = "timed_out"
TERMINAL_STATUSES = frozenset({SETTLED, RELEASED, TIMED_OUT})
MAX_AGE = timedelta(hours=24)


class ExtractionError(ValueError):
    """A provider submission no longer matches its frozen async descriptor."""


@dataclass(frozen=True)
class Submission:
    task_id: str
    poll_url: str | None


def json_path(document: object, dotted: str) -> object:
    current = document
    for part in dotted.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


def extract_submission(descriptor: dict, response: object) -> Submission:
    task_id = json_path(response, str(descriptor.get("id_from") or ""))
    if task_id in (None, ""):
        raise ExtractionError("submission response does not contain the async task id")
    poll = descriptor.get("poll") or {}
    poll_url = None
    if poll.get("url_from"):
        value = json_path(response, str(poll["url_from"]))
        if not isinstance(value, str) or not value:
            raise ExtractionError("submission response does not contain the async poll URL")
        parsed = urlsplit(value)
        hosts = {str(host).lower() for host in poll.get("url_hosts") or []}
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in hosts:
            raise ExtractionError("submission poll URL is not on the descriptor allow-list")
        poll_url = value
    return Submission(task_id=str(task_id), poll_url=poll_url)


def answered_on_submission(descriptor: dict | None, document: object) -> str | None:
    """The submission's own status word when it is the whole answer and the provider started no
    job (`answered_on_submission: {path, in}`): Apollo's phone lookup answers `not_attempted` (no
    person matched) or `skipped` (one is already running) beside a `request_id_str` that names
    nothing to poll. None for any other answer."""
    rule = (descriptor or {}).get("answered_on_submission") or {}
    if not rule:
        return None
    value = json_path(document, str(rule.get("path") or ""))
    if value is None or str(value) not in {str(item) for item in rule.get("in", [])}:
        return None
    return str(value)


def terminal_status(descriptor: dict, document: object) -> str:
    """The status word a terminal look reports: the answered submission's own word, else the value
    at the descriptor's `status.path`."""
    answered = answered_on_submission(descriptor, document)
    if answered is not None:
        return answered
    return str(json_path(document, str((descriptor.get("status") or {}).get("path") or "")))


def classify_terminal(descriptor: dict, response: object) -> str:
    if answered_on_submission(descriptor, response) is not None:
        return "success"
    status_rule = descriptor.get("status") or {}
    value = json_path(response, str(status_rule.get("path") or ""))
    if value is None:
        return "progress"
    status = str(value)
    if status in {str(item) for item in status_rule.get("success", [])}:
        return "success"
    if status in {str(item) for item in status_rule.get("billed_failure", [])}:
        return "billed_failure"
    if status in {str(item) for item in status_rule.get("failure", [])}:
        return "failure"
    return "progress"


def is_pending_response(descriptor: dict, status_code: int, response: object) -> bool:
    rule = descriptor.get("pending_response") or {}
    return (status_code == rule.get("status")
            and str(json_path(response, str(rule.get("path") or ""))) == str(rule.get("equals")))


def finished_on_submission(descriptor: dict | None, document: object) -> bool:
    """The submission already carries the finished answer: the descriptor allows it
    (`terminal_on_submission`) and the submission's own status is a success word, or the provider
    started no job (`answered_on_submission`). Such a call is ordinary: settled on the response, no
    wait, no poll, no pending task."""
    descriptor = descriptor or {}
    if answered_on_submission(descriptor, document) is not None:
        return True
    return (descriptor.get("terminal_on_submission") is True
            and classify_terminal(descriptor, document) == "success")


def artifact(descriptor: dict, terminal: object) -> dict:
    """What a successful terminal response lets the caller retrieve, read per the descriptor.

    `result.path` mode yields the raw value plus the first URL-shaped string in it; `result.fetch`
    mode yields the retrieval target as `{endpoint, name, value}` (the artifact lives behind one
    more call and treg never downloads media) for the caller to format. `ttl_note` passes through
    so every display can say how long the address stays valid. Shared by the CLI awaiter, the
    settlement worker's views and the dashboard - one reading of the descriptor, not three.
    """
    rule = (descriptor or {}).get("result") or {}
    view: dict = {"result": None, "result_url": None, "fetch": None,
                  "ttl_note": str(rule["ttl_note"]) if rule.get("ttl_note") else None}
    if rule.get("path"):
        value = json_path(terminal, str(rule["path"]))
        view["result"] = value
        candidates = value if isinstance(value, list) else [value]
        view["result_url"] = next(
            (item for item in candidates
             if isinstance(item, str) and item.startswith(("https://", "http://"))), None)
        return view
    fetch_rule = rule.get("fetch_param") or {}
    value = json_path(terminal, str(fetch_rule.get("value_from") or ""))
    if rule.get("fetch") and fetch_rule.get("name") and value not in (None, ""):
        view["fetch"] = {"endpoint": str(rule["fetch"]), "name": str(fetch_rule["name"]),
                         "value": str(value)}
    return view


def poll_inputs(param: dict, task_id: object) -> tuple[tuple[tuple[str, str], ...], dict | None]:
    """Where a static poll carries the task id: (query items, JSON body). A body id is the whole
    JSON object a POST poll sends (Icypeas reads a search by `{"id": ...}`); a path or query id
    rides as a query item, and the call path fills a path parameter from it."""
    name, value = str(param.get("name") or ""), str(task_id)
    if param.get("in") == "body":
        return (), {name: value}
    return ((name, value),), None


def poll_command(endpoint: str, param: dict, task_id: object) -> str:
    """The `treg call` line that polls a task by hand, shell-safe like `fetch_command`."""
    query, body = poll_inputs(param, task_id)
    if body is not None:
        return f"treg call {shlex.quote(endpoint)} --data {shlex.quote(json.dumps(body))}"
    name, value = query[0]
    return f"treg call {shlex.quote(endpoint)} -p {shlex.quote(name + '=' + value)}"


def fetch_command(fetch: dict) -> str:
    """The `treg call` line that retrieves a fetch-mode artifact, shell-safe: the value is the
    provider's, so it is quoted wherever a human might paste the line (CLI stderr, the dashboard)."""
    return f"treg call {shlex.quote(str(fetch['endpoint']))} -p " \
           f"{shlex.quote(str(fetch['name']) + '=' + str(fetch['value']))}"


def shown(value: object, limit: int = 120) -> str:
    """A provider string made safe to print on a terminal: control characters and escape bytes
    are shown as escapes so a task id or status value cannot forge lines or drive the terminal."""
    text = str(value)
    text = "".join(ch if ch.isprintable() and ch not in "\x7f" else ch.encode("unicode_escape").decode()
                   for ch in text)
    return text if len(text) <= limit else text[:limit] + "…"


def next_check(now: datetime, attempts: int) -> datetime:
    """First retry is 30 seconds; later retries grow to the frozen 60-second ceiling."""
    return now + timedelta(seconds=min(60, 30 + max(0, attempts) * 10))


def max_age(descriptor: dict | None) -> timedelta:
    """How long a task is polled: the descriptor's `max_age` seconds when the provider asks to stop
    sooner (BounceBan: stop after five minutes and submit again), never more than MAX_AGE."""
    seconds = (descriptor or {}).get("max_age")
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
        return min(MAX_AGE, timedelta(seconds=seconds))
    return MAX_AGE


def expired(created_at: datetime, now: datetime, descriptor: dict | None = None) -> bool:
    return now - created_at >= max_age(descriptor)


def next_failure_check(now: datetime, failures: int) -> datetime:
    """Provider failures retry after 2, 4, 8, then at most 15 minutes."""
    return now + timedelta(seconds=min(900, 120 * 2 ** min(3, max(0, failures - 1))))
