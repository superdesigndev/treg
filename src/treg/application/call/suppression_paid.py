"""People opt-out, enforce mode: limits on the answers treg pays for and then withholds.

A question whose answer on treg's key was withheld for a listed person is remembered by the worker
for an hour and answered 451 again before the provider is called; a list reload that removes an
entry forgets every one. A team with more than `suppression_paid_refusals_per_hour` answers on
treg's key withheld in an hour (for a listed person, a scan past the time limit, or an answer the
scan cannot read) has its people tools on treg's key paused for an hour (429). The count and the pause live in
the shared store, else in this worker (docs/context/architecture/suppression.md)."""
from __future__ import annotations

import time

from ...config import get_settings
from ...infra import kv
from . import suppression
from .suppression_answer import opted_out
from .types import CallFailure

HOUR_S = 3600
_MEMORY_MAX = 10_000
_local = kv.LocalStore()
_memory: dict[tuple[int, str, str], float] = {}
_memory_list = -1
_clock = time.monotonic

PAUSED = {
    "error": "suppression_refusal_limit",
    "message": ("Too many answers for this team were withheld for the people opt-out, and treg paid "
                "for them. People tools on treg's key are paused for up to an hour. Your own keys still "
                "work."),
}


def _count_key(org_id: int) -> str:
    return f"treg:optout-paid:{org_id}"


def _pause_key(org_id: int) -> str:
    return f"treg:optout-paused:{org_id}"


def _current_memory() -> dict[tuple[int, str, str], float]:
    """This worker's remembered questions, forgotten whole when the list lost an entry."""
    global _memory, _memory_list
    shrunk = suppression.list_shrinks()
    if shrunk != _memory_list:
        _memory, _memory_list = {}, shrunk
    return _memory


async def note(org_id: int, endpoint_id: str, params_hash: str, *, remember: bool = True) -> None:
    """After an answer on treg's key was withheld. `remember` only when a listed person was found."""
    if remember:
        memory = _current_memory()
        now = _clock()
        if len(memory) >= _MEMORY_MAX:
            for question in [q for q, until in memory.items() if until <= now] or list(memory):
                memory.pop(question, None)
        memory[(org_id, endpoint_id, params_hash)] = now + HOUR_S
    count = await kv.store().use(_count_key(org_id), HOUR_S)
    shared = count is not None
    if count is None:
        count = await _local.use(_count_key(org_id), HOUR_S)
    if count > get_settings().suppression_paid_refusals_per_hour:
        if not (shared and await kv.store().set_flag(_pause_key(org_id), HOUR_S)):
            await _local.set_flag(_pause_key(org_id), HOUR_S)


async def refuse_if_held(org_id: int, endpoint_id: str, params_hash: str) -> None:
    """Before the hold on treg's key: 451 for a remembered question, 429 while the team is paused."""
    until = _current_memory().get((org_id, endpoint_id, params_hash))
    if until is not None and until > _clock():
        refused = opted_out(own_key=False)
        refused.rule = "repeat"
        raise refused
    if await _local.has_flag(_pause_key(org_id)) or await kv.store().has_flag(_pause_key(org_id)):
        raise CallFailure("suppression_refusal_limit", status_code=429, detail=PAUSED, retry_after_s=HOUR_S)


def reset() -> None:
    global _local, _memory, _memory_list
    _local, _memory, _memory_list = kv.LocalStore(), {}, -1
